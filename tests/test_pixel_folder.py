import hashlib
import itertools
import os
import tempfile
import threading
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

from sqlalchemy import delete as sql_delete
from sqlalchemy import select
from sqlalchemy import update as sql_update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from darkroom.domain import accounts, dedupe, pixel_folder, pixel_source, pixels
from darkroom.providers import immich
from darkroom.storage import db
from darkroom.storage.models import DedupeDecision, Event, Export, GoogleAccount, ManagedAssetVersion, MediaItem, Person, Pixel, PixelCopy, PixelPerson
from darkroom.storage.paths import Photos
from tests.shared import add_person, another_writer_holds_the_lock, every_pixel, impatient_engine, no_managed_reads, own_database, writers_during

NOW = 1_700_000_000.0
OWNER = "11111111-1111-4111-8111-111111111111"
ASSET = "aaaaaaaa-aaaa-4aaa-8aaa-000000000001"


def sha1(data: bytes) -> str:
    return hashlib.sha1(data, usedforsecurity=False).hexdigest()


def kept_tree(root: Path) -> dict[str, str]:
    return {str(path.relative_to(root)): sha1(path.read_bytes()) for path in sorted(root.rglob("*"))
            if path.is_file() and not str(path.relative_to(root)).startswith("_")}


class PixelFolderTests(unittest.TestCase):
    def setUp(self):
        self.opened = Session(own_database(self), expire_on_commit=False)
        self.addCleanup(self.opened.close)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.photos = Photos(self.root)
        self.counter = itertools.count(1)
        self.jo, self.sam = add_person(self.opened, "jo"), add_person(self.opened, "sam")
        self.jo_account, self.jo_pixel = self.account("jo@x.test", self.jo, (self.jo,))
        self.sam_account, self.sam_pixel = self.account("sam@x.test", self.sam, (self.sam,))

    def account(self, email: str, person: int, served: tuple[int, ...]) -> tuple[int, int]:
        account = GoogleAccount(email=email, default_person_id=person, created=1.0)
        self.opened.add(account)
        self.opened.flush()
        pixel = Pixel(name="Pixel", google_account_id=account.id, created=1.0)
        self.opened.add(pixel)
        self.opened.flush()
        self.opened.add_all(PixelPerson(pixel_id=pixel.id, person_id=each) for each in served)
        self.opened.flush()
        return account.id, pixel.id

    def item(self, person: int, size: int = 100) -> MediaItem:
        number = next(self.counter)
        slug = "jo" if person == self.jo else "sam"
        data = f"{slug}-{number}".encode().ljust(size, b".")
        path = self.root / slug / "originals" / "2024" / f"IMG_{number:04d}.HEIC"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        item = MediaItem(person_id=person, source="phone", path=f"{slug}/originals/2024/{path.name}", sha1=sha1(data), bytes=size, indexed_at=1.0)
        self.opened.add(item)
        self.opened.flush()
        return item

    def match(self, item: MediaItem, account_id: int, person_id: int | None = None, tier: int = 1, by: str = "auto", at: float = NOW) -> DedupeDecision:
        export = Export(account_id=account_id, kind="manual")
        self.opened.add(export)
        self.opened.flush()
        row = DedupeDecision(export_id=export.id, account_id=account_id, source_path=f"Takeout/{next(self.counter)}.HEIC",
                             person_id=item.person_id if person_id is None else person_id, matched_item_id=item.id, tier=tier, reason="test",
                             decided_by=by, decided_at=at)
        self.opened.add(row)
        self.opened.flush()
        return row

    def copies(self, pixel_id: int) -> list[PixelCopy]:
        return list(self.opened.execute(select(PixelCopy).where(PixelCopy.pixel_id == pixel_id).order_by(PixelCopy.id)).scalars())

    def copy_path(self, pixel_id: int, item: MediaItem) -> Path:
        slug = item.path.split("/")[0]
        return self.root / "_pixels" / str(pixel_id) / slug / "2024" / Path(item.path).name

    def tend(self, cap: int = pixel_folder.DEFAULT_CAP_BYTES, at: float = NOW) -> pixel_folder.Tended:
        return pixel_folder.tend(self.opened, self.photos, cap, at, no_managed_reads, every_pixel(self.opened))

    def test_a_queued_photo_is_copied_from_originals_to_each_pixel_that_serves_the_person(self):
        item = self.item(self.jo)
        before = kept_tree(self.root)
        self.assertEqual(pixel_folder.queue(self.opened, item, NOW), 1)
        self.assertEqual(self.tend().placed, 1)
        self.assertEqual(self.copy_path(self.jo_pixel, item).read_bytes(), (self.root / item.path).read_bytes())
        self.assertEqual([(c.state, c.name) for c in self.copies(self.jo_pixel)], [("placed", f"2024/{Path(item.path).name}")])
        self.assertEqual(self.copies(self.sam_pixel), [])
        self.assertEqual(kept_tree(self.root), before)

    def test_a_tend_touches_only_the_pixels_it_is_given_and_leaves_a_pixel_it_was_not_given_alone(self):
        item = self.item(self.jo)
        pixel_folder.queue(self.opened, item, NOW)
        before = kept_tree(self.root)
        others = every_pixel(self.opened) - {self.jo_pixel}
        self.assertEqual(pixel_folder.tend(self.opened, self.photos, pixel_folder.DEFAULT_CAP_BYTES, NOW, no_managed_reads, others).placed, 0)
        self.assertEqual(pixel_folder.tend(self.opened, self.photos, pixel_folder.DEFAULT_CAP_BYTES, NOW, no_managed_reads, frozenset()).placed, 0)
        self.assertEqual([copy.state for copy in self.copies(self.jo_pixel)], ["queued"])
        self.assertEqual(kept_tree(self.root), before)
        self.assertEqual(pixel_folder.tend(self.opened, self.photos, pixel_folder.DEFAULT_CAP_BYTES, NOW, no_managed_reads, {self.jo_pixel}).placed, 1)

    def test_a_confirming_match_in_the_pixels_own_account_prunes_the_copy_only(self):
        item = self.item(self.jo)
        pixel_folder.queue(self.opened, item, NOW)
        self.tend()
        before = kept_tree(self.root)
        self.match(item, self.jo_account, at=NOW + 10)
        tended = self.tend(at=NOW + 20)
        self.assertEqual(tended.pruned, 1)
        self.assertFalse(self.copy_path(self.jo_pixel, item).exists())
        self.assertEqual([(c.state, c.pruned_at) for c in self.copies(self.jo_pixel)], [("pruned", NOW + 20)])
        self.assertEqual(kept_tree(self.root), before)
        self.assertTrue((self.root / item.path).is_file())

    def test_a_tend_names_the_pixels_whose_folder_it_placed_or_pruned_a_file_in_and_no_other(self):
        item = self.item(self.jo)
        self.assertEqual(self.tend().changed, set())
        pixel_folder.queue(self.opened, item, NOW)
        self.assertEqual(self.tend().changed, {self.jo_pixel})
        self.assertEqual(self.tend(at=NOW + 10).changed, set())
        self.match(item, self.jo_account, at=NOW + 20)
        tended = self.tend(at=NOW + 30)
        self.assertEqual((tended.pruned, tended.changed), (1, {self.jo_pixel}))
        skipped = self.item(self.sam)
        self.match(skipped, self.sam_account, at=NOW + 40)
        pixel_folder.queue(self.opened, skipped, NOW + 50)
        self.assertEqual(self.tend(at=NOW + 60).changed, set())
        both = pixel_folder.Tended(changed={1})
        both.add(pixel_folder.Tended(changed={2}))
        self.assertEqual(both.changed, {1, 2})

    def test_a_match_in_another_persons_takeout_does_not_prune(self):
        item = self.item(self.jo)
        pixel_folder.queue(self.opened, item, NOW)
        self.tend()
        self.match(item, self.sam_account, at=NOW + 10)
        self.match(item, self.sam_account, person_id=self.sam, at=NOW + 10)
        self.match(item, self.jo_account, person_id=self.sam, at=NOW + 10)
        self.assertEqual(self.tend(at=NOW + 20).pruned, 0)
        self.assertTrue(self.copy_path(self.jo_pixel, item).is_file())
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["placed"])

    def test_only_an_unreversed_automatic_tier_1_or_2_match_prunes(self):
        item = self.item(self.jo)
        pixel_folder.queue(self.opened, item, NOW)
        self.tend()
        self.match(item, self.jo_account, tier=4, at=NOW + 10)
        self.match(item, self.jo_account, tier=3, at=NOW + 10)
        self.match(item, self.jo_account, by="owner", at=NOW + 10)
        dedupe.reverse(self.opened, self.match(item, self.jo_account, at=NOW + 10).id, NOW + 11, "owner")
        self.assertEqual(self.tend(at=NOW + 20).pruned, 0)
        self.assertTrue(self.copy_path(self.jo_pixel, item).is_file())
        self.match(item, self.jo_account, tier=2, at=NOW + 30)
        self.assertEqual(self.tend(at=NOW + 40).pruned, 1)

    def test_a_shared_pixel_prunes_one_persons_copy_without_touching_anothers(self):
        self.opened.add(PixelPerson(pixel_id=self.jo_pixel, person_id=self.sam))
        self.opened.flush()
        mine, theirs = self.item(self.jo), self.item(self.sam)
        pixel_folder.queue(self.opened, mine, NOW)
        pixel_folder.queue(self.opened, theirs, NOW)
        self.tend()
        self.match(mine, self.jo_account, at=NOW + 10)
        self.match(theirs, self.sam_account, at=NOW + 10)
        self.assertEqual(self.tend(at=NOW + 20).pruned, 2)
        self.assertFalse(self.copy_path(self.jo_pixel, mine).exists())
        self.assertTrue(self.copy_path(self.jo_pixel, theirs).is_file())
        self.assertFalse(self.copy_path(self.sam_pixel, theirs).exists())

    def test_a_match_reversed_after_pruning_requeues_the_photo_from_originals(self):
        item = self.item(self.jo)
        pixel_folder.queue(self.opened, item, NOW)
        self.tend()
        decision = self.match(item, self.jo_account, at=NOW + 10)
        self.tend(at=NOW + 20)
        self.assertFalse(self.copy_path(self.jo_pixel, item).exists())
        before = kept_tree(self.root)
        dedupe.reverse(self.opened, decision.id, NOW + 30, "owner")
        self.assertEqual([(c.state, c.requeued) for c in self.copies(self.jo_pixel)], [("queued", 1)])
        self.assertEqual(self.opened.execute(select(Event.type).where(Event.type == "pixel_copy_requeued")).scalars().all(), ["pixel_copy_requeued"])
        self.assertEqual(self.tend(at=NOW + 40).placed, 1)
        self.assertEqual(self.copy_path(self.jo_pixel, item).read_bytes(), (self.root / item.path).read_bytes())
        self.assertEqual(kept_tree(self.root), before)

    def test_reversing_one_of_two_matches_keeps_the_photo_pruned(self):
        item = self.item(self.jo)
        pixel_folder.queue(self.opened, item, NOW)
        self.tend()
        first = self.match(item, self.jo_account, at=NOW + 10)
        self.match(item, self.jo_account, at=NOW + 11)
        self.tend(at=NOW + 20)
        dedupe.reverse(self.opened, first.id, NOW + 30, "owner")
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["pruned"])
        self.assertFalse(self.copy_path(self.jo_pixel, item).exists())

    def test_a_reversed_match_leaves_the_photo_pruned_on_a_pixel_that_no_longer_serves_the_person(self):
        item = self.item(self.jo)
        pixel_folder.queue(self.opened, item, NOW)
        self.tend()
        decision = self.match(item, self.jo_account, at=NOW + 10)
        self.tend(at=NOW + 20)
        self.opened.delete(self.opened.get(PixelPerson, (self.jo_pixel, self.jo)))
        self.opened.flush()
        dedupe.reverse(self.opened, decision.id, NOW + 30, "owner")
        self.assertEqual([(c.state, c.requeued) for c in self.copies(self.jo_pixel)], [("pruned", 0)])
        tended = self.tend(at=NOW + 40)
        self.assertEqual((tended.placed, tended.failed), (0, 0))
        self.assertFalse(self.copy_path(self.jo_pixel, item).exists())

    def test_reversing_a_match_in_another_account_requeues_nothing(self):
        item = self.item(self.jo)
        pixel_folder.queue(self.opened, item, NOW)
        self.tend()
        self.match(item, self.jo_account, at=NOW + 10)
        self.tend(at=NOW + 20)
        dedupe.reverse(self.opened, self.match(item, self.sam_account, at=NOW + 21).id, NOW + 30, "owner")
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["pruned"])

    def test_the_size_cap_defers_further_batches_until_earlier_photos_are_pruned(self):
        items = [self.item(self.jo) for _ in range(5)]
        for each in items:
            pixel_folder.queue(self.opened, each, NOW)
        tended = self.tend(cap=250)
        self.assertEqual((tended.placed, tended.deferred), (2, 3))
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["placed", "placed", "queued", "queued", "queued"])
        self.assertFalse(self.copy_path(self.jo_pixel, items[2]).exists())
        tended = self.tend(cap=250, at=NOW + 5)
        self.assertEqual((tended.placed, tended.deferred), (0, 3))
        self.match(items[0], self.jo_account, at=NOW + 10)
        tended = self.tend(cap=250, at=NOW + 20)
        self.assertEqual((tended.pruned, tended.placed, tended.deferred), (1, 1, 2))
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["pruned", "placed", "placed", "queued", "queued"])

    def test_a_photo_bigger_than_the_cap_waits_for_an_empty_folder(self):
        small, big = self.item(self.jo, 100), self.item(self.jo, 400)
        pixel_folder.queue(self.opened, small, NOW)
        pixel_folder.queue(self.opened, big, NOW + 1)
        self.assertEqual(self.tend(cap=250).placed, 1)
        self.match(small, self.jo_account, at=NOW + 10)
        tended = self.tend(cap=250, at=NOW + 20)
        self.assertEqual((tended.pruned, tended.placed), (1, 1))
        self.assertTrue(self.copy_path(self.jo_pixel, big).is_file())

    def test_a_photo_already_confirmed_for_the_pixels_account_is_not_queued(self):
        item = self.item(self.jo)
        self.match(item, self.jo_account)
        self.assertEqual(pixel_folder.queue(self.opened, item, NOW), 0)
        self.assertEqual([(c.state, c.name) for c in self.copies(self.jo_pixel)], [("pruned", None)])
        self.match(item, self.sam_account)
        self.assertEqual(pixel_folder.queue(self.opened, self.item(self.jo), NOW), 1)

    def test_a_queued_photo_confirmed_before_it_was_placed_is_skipped(self):
        item = self.item(self.jo)
        pixel_folder.queue(self.opened, item, NOW)
        self.match(item, self.jo_account, at=NOW + 1)
        self.assertEqual(self.tend(at=NOW + 2).skipped, 1)
        self.assertFalse(self.copy_path(self.jo_pixel, item).exists())
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["pruned"])

    def test_an_immich_photo_is_sent_even_when_a_match_exists_and_pruned_only_on_a_later_match(self):
        item = self.item(self.jo)
        self.match(item, self.jo_account, at=NOW - 100)
        self.assertEqual(pixel_folder.queue(self.opened, item, NOW, always_send=True), 1)
        self.assertEqual(self.tend(at=NOW).placed, 1)
        self.assertEqual(self.tend(at=NOW + 10).pruned, 0)
        self.assertTrue(self.copy_path(self.jo_pixel, item).is_file())
        self.match(item, self.jo_account, at=NOW + 20)
        self.assertEqual(self.tend(at=NOW + 30).pruned, 1)

    def test_a_photo_confirmed_before_it_was_queued_is_sent_once_that_match_is_reversed(self):
        item = self.item(self.jo)
        decision = self.match(item, self.jo_account, at=NOW - 10)
        self.assertEqual(pixel_folder.queue(self.opened, item, NOW), 0)
        self.assertEqual(self.tend(at=NOW + 1).placed, 0)
        dedupe.reverse(self.opened, decision.id, NOW + 2, "owner")
        self.assertEqual(self.tend(at=NOW + 3).placed, 1)
        self.assertEqual(self.copy_path(self.jo_pixel, item).read_bytes(), (self.root / item.path).read_bytes())

    def test_an_immich_arrival_puts_a_withheld_photo_back_in_the_queue(self):
        item = self.item(self.jo)
        self.match(item, self.jo_account, at=NOW - 10)
        pixel_folder.queue(self.opened, item, NOW)
        self.assertEqual(pixel_folder.queue(self.opened, item, NOW + 1, always_send=True), 1)
        self.assertEqual([(c.state, c.always_send) for c in self.copies(self.jo_pixel)], [("queued", True)])
        self.assertEqual(self.tend(at=NOW + 2).placed, 1)
        self.assertEqual(pixel_folder.queue(self.opened, item, NOW + 3, always_send=True), 0)
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["placed"])

    def test_each_placed_copy_is_kept_when_a_later_one_fails_the_pass(self):
        first, second = self.item(self.jo), self.item(self.jo)
        pixel_folder.queue(self.opened, first, NOW)
        pixel_folder.queue(self.opened, second, NOW)
        self.opened.commit()
        real = pixel_folder.paths.publish_pixel_copy
        calls = []

        def stops_on_the_second(*args: object) -> str:
            calls.append(args)
            if len(calls) == 2:
                raise RuntimeError("the process stopped")
            return real(*args)

        with mock.patch.object(pixel_folder.paths, "publish_pixel_copy", stops_on_the_second), self.assertRaises(RuntimeError):
            self.tend()
        self.opened.rollback()
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["placed", "queued"])
        self.assertEqual(self.tend(at=NOW + 1).placed, 1)

    def test_a_reversal_from_another_connection_waits_for_a_prune_in_flight_and_then_requeues_the_photo(self):
        item = self.item(self.jo)
        pixel_folder.queue(self.opened, item, NOW)
        self.tend()
        decision = self.match(item, self.jo_account, at=NOW + 10)
        self.opened.commit()
        other = impatient_engine(self, self.opened.get_bind().engine, 0.2)
        real, attempts = pixel_folder.prune_copy, []

        def reversed_meanwhile(*args: object) -> bool:
            with Session(other) as elsewhere:
                try:
                    dedupe.reverse(elsewhere, decision.id, NOW + 15, "owner")
                    elsewhere.commit()
                    attempts.append("reversed")
                except OperationalError:
                    elsewhere.rollback()
                    attempts.append("locked")
            return real(*args)

        with mock.patch.object(pixel_folder, "prune_copy", reversed_meanwhile):
            self.assertEqual(self.tend(at=NOW + 20).pruned, 1)
        self.assertEqual(attempts, ["locked"])
        with Session(other) as elsewhere:
            dedupe.reverse(elsewhere, decision.id, NOW + 30, "owner")
            elsewhere.commit()
        self.opened.expire_all()
        self.assertEqual([(c.state, c.requeued) for c in self.copies(self.jo_pixel)], [("queued", 1)])
        self.assertEqual(self.tend(at=NOW + 40).placed, 1)
        self.assertTrue(self.copy_path(self.jo_pixel, item).is_file())

    def test_a_reversal_from_another_connection_waits_for_a_skip_in_flight_and_then_requeues_the_photo(self):
        item = self.item(self.jo)
        pixel_folder.queue(self.opened, item, NOW)
        decision = self.match(item, self.jo_account, at=NOW + 1)
        self.opened.commit()
        other = impatient_engine(self, self.opened.get_bind().engine, 0.2)
        real, attempts = pixel_folder.confirms_copy, []

        def reversed_meanwhile(*args: object) -> bool:
            found = real(*args)
            if not attempts:
                attempts.append("trying")
                with Session(other) as elsewhere:
                    try:
                        dedupe.reverse(elsewhere, decision.id, NOW + 3, "owner")
                        elsewhere.commit()
                        attempts.append("reversed")
                    except OperationalError:
                        elsewhere.rollback()
                        attempts.append("locked")
            return found

        with mock.patch.object(pixel_folder, "confirms_copy", reversed_meanwhile):
            self.assertEqual(self.tend(at=NOW + 2).skipped, 1)
        self.assertEqual(attempts, ["trying", "locked"])
        with Session(other) as elsewhere:
            dedupe.reverse(elsewhere, decision.id, NOW + 4, "owner")
            elsewhere.commit()
        self.opened.expire_all()
        self.assertEqual([(c.state, c.requeued) for c in self.copies(self.jo_pixel)], [("queued", 1)])
        self.assertEqual(self.tend(at=NOW + 5).placed, 1)

    def test_taking_the_person_off_the_pixel_while_a_copy_is_being_placed_is_refused_once_it_is_placed(self):
        self.opened.add(PixelPerson(pixel_id=self.jo_pixel, person_id=self.sam))
        item = self.item(self.jo)
        pixel_folder.queue(self.opened, item, NOW)
        self.opened.commit()
        engine = self.opened.get_bind()
        copying, go, outcome = threading.Event(), threading.Event(), []
        real = pixel_folder.paths.publish_pixel_copy

        def slow_publish(*args: object) -> str:
            copying.set()
            go.wait(10)
            return real(*args)

        def take_jo_off() -> None:
            with Session(engine) as elsewhere:
                try:
                    pixels.update(elsewhere, self.jo_pixel, {"people_ids": [self.sam]}, NOW + 1)
                    elsewhere.commit()
                    outcome.append("applied")
                except pixels.StillHasCopies:
                    elsewhere.rollback()
                    outcome.append("refused")

        with mock.patch.object(pixel_folder.paths, "publish_pixel_copy", slow_publish):
            filling = threading.Thread(target=lambda: self.tend(at=NOW + 2))
            filling.start()
            self.assertTrue(copying.wait(10))
            updating = threading.Thread(target=take_jo_off)
            updating.start()
            updating.join(0.5)
            go.set()
            filling.join(20)
            updating.join(40)
        self.assertEqual(outcome, ["refused"])
        self.opened.expire_all()
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["placed"])
        self.assertTrue(pixel_folder.serves(self.opened, self.jo_pixel, self.jo))
        self.assertTrue(self.copy_path(self.jo_pixel, item).is_file())

    def test_another_writer_gets_through_while_a_copy_is_read_from_originals(self):
        item = self.item(self.jo)
        pixel_folder.queue(self.opened, item, NOW)
        pixel_folder.queue(self.opened, self.item(self.jo), NOW)
        self.opened.commit()
        with writers_during(self, self.opened.get_bind().engine, pixel_folder.paths, "write_chunks", "UPDATE pixels SET name = name WHERE id = 0") as seen:
            self.assertEqual(self.tend().placed, 2)
        self.assertEqual(seen, ["committed", "committed"])
        self.assertEqual(self.copy_path(self.jo_pixel, item).read_bytes(), (self.root / item.path).read_bytes())

    def placed_though_changed_while_read(self, change: Callable[[Session, int, MediaItem], object]) -> MediaItem:
        self.opened.add(PixelPerson(pixel_id=self.jo_pixel, person_id=self.sam))
        item = self.item(self.jo)
        pixel_folder.queue(self.opened, item, NOW)
        self.opened.commit()
        copy_id, engine, real = self.copies(self.jo_pixel)[0].id, self.opened.get_bind(), pixel_folder.paths.write_chunks

        def changed_meanwhile(*args: object) -> int:
            with Session(engine) as elsewhere:
                change(elsewhere, copy_id, item)
                elsewhere.commit()
            return real(*args)

        with mock.patch.object(pixel_folder.paths, "write_chunks", changed_meanwhile):
            tended = self.tend(at=NOW + 2)
        self.assertEqual((tended.placed, tended.failed), (0, 0))
        self.assertFalse(self.copy_path(self.jo_pixel, item).exists())
        self.assertFalse(self.copy_path(self.jo_pixel, item).parent.exists())
        self.assertEqual(os.listdir(self.root / "_pixels" / ".incoming"), [])
        self.opened.expire_all()
        self.assertNotIn("placed", [c.state for c in self.copies(self.jo_pixel)])
        return item

    def test_a_copy_whose_person_leaves_the_pixel_while_it_is_read_from_originals_is_not_placed(self):
        self.placed_though_changed_while_read(lambda elsewhere, copy_id, item: pixels.update(elsewhere, self.jo_pixel, {"people_ids": [self.sam]}, NOW + 1))
        self.assertEqual(self.copies(self.jo_pixel), [])

    def test_a_copy_requeued_while_it_is_read_from_originals_is_not_placed_until_the_next_pass(self):
        item = self.placed_though_changed_while_read(
            lambda elsewhere, copy_id, item: elsewhere.execute(sql_update(PixelCopy).where(PixelCopy.id == copy_id).values(requeued=PixelCopy.requeued + 1)))
        self.assertEqual([(c.state, c.requeued) for c in self.copies(self.jo_pixel)], [("queued", 1)])
        self.assertEqual(self.tend(at=NOW + 3).placed, 1)
        self.assertEqual(self.copy_path(self.jo_pixel, item).read_bytes(), (self.root / item.path).read_bytes())

    def test_a_copy_whose_photo_changes_while_it_is_read_from_originals_is_not_placed(self):
        self.placed_though_changed_while_read(
            lambda elsewhere, copy_id, item: elsewhere.execute(sql_update(MediaItem).where(MediaItem.id == item.id).values(sha1="0" * 40)))
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["queued"])

    def test_a_copy_confirmed_in_the_takeout_while_it_is_read_from_originals_is_not_placed_and_is_skipped_next(self):
        def confirmed(elsewhere: Session, copy_id: int, item: MediaItem) -> None:
            export = Export(account_id=self.jo_account, kind="manual")
            elsewhere.add(export)
            elsewhere.flush()
            elsewhere.add(DedupeDecision(export_id=export.id, account_id=self.jo_account, source_path="Takeout/meanwhile.HEIC", person_id=self.jo,
                                         matched_item_id=item.id, tier=1, reason="test", decided_by="auto", decided_at=NOW + 1))

        self.placed_though_changed_while_read(confirmed)
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["queued"])
        self.assertEqual(self.tend(at=NOW + 3).skipped, 1)

    def test_a_copy_given_an_immich_source_while_it_is_read_from_originals_is_not_placed_and_goes_from_immich_next(self):
        def bound(elsewhere: Session, copy_id: int, item: MediaItem) -> None:
            elsewhere.get(Person, self.jo).immich_user_id = OWNER
            version = ManagedAssetVersion(person_id=self.jo, owner_id=OWNER, asset_id=ASSET, sha1=item.sha1, bytes=item.bytes, kind="IMAGE",
                                          state=pixel_source.VERIFIED, metadata_snapshot="{}", seen_at=1.0, bytes_verified_at=1.0)
            elsewhere.add(version)
            elsewhere.flush()
            self.assertEqual(pixel_folder.queue_managed(elsewhere, elsewhere.get(MediaItem, item.id), version.id, NOW + 1, existing_only=True), 0)

        item = self.placed_though_changed_while_read(bound)
        [row] = self.copies(self.jo_pixel)
        self.assertEqual(row.state, "queued")
        self.assertTrue(pixel_source.converted(self.opened, row.id))

        def unreachable(person: object) -> object:
            raise immich.ImmichFailed("Immich is not reachable in this test")

        with mock.patch.object(pixel_folder, "place_managed", wraps=pixel_folder.place_managed) as managed, \
                mock.patch.object(pixel_folder.paths, "staged_original_copy", side_effect=AssertionError("read from originals")) as original:
            tended = pixel_folder.tend(self.opened, self.photos, pixel_folder.DEFAULT_CAP_BYTES, NOW + 3, unreachable, every_pixel(self.opened))
        self.assertEqual((tended.placed, tended.failed), (0, 0))
        self.assertEqual(managed.call_count, 1)
        original.assert_not_called()
        self.assertFalse(self.copy_path(self.jo_pixel, item).exists())
        self.assertEqual(os.listdir(self.root / "_pixels" / ".incoming"), [])
        self.opened.expire_all()
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["queued"])

    def test_a_copy_whose_person_stops_being_served_while_it_is_read_from_originals_is_not_placed(self):
        self.placed_though_changed_while_read(
            lambda elsewhere, copy_id, item: elsewhere.execute(sql_delete(PixelPerson).where(PixelPerson.pixel_id == self.jo_pixel, PixelPerson.person_id == self.jo)))
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["queued"])

    def test_a_copy_whose_photo_moves_while_it_is_read_from_originals_is_not_placed(self):
        self.placed_though_changed_while_read(
            lambda elsewhere, copy_id, item: elsewhere.execute(sql_update(MediaItem).where(MediaItem.id == item.id).values(path="jo/originals/2024/moved.HEIC")))
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["queued"])

    def test_changing_or_deleting_a_pixel_while_another_writer_holds_the_lock_is_busy(self):
        self.opened.commit()
        impatient = impatient_engine(self, self.opened.get_bind().engine, 0.1)
        with another_writer_holds_the_lock(self.opened.get_bind().engine):
            with Session(impatient) as elsewhere:
                with self.assertRaises(accounts.Busy):
                    pixels.update(elsewhere, self.jo_pixel, {"name": "Renamed"}, NOW)
                elsewhere.rollback()
                with self.assertRaises(accounts.Busy):
                    pixels.delete(elsewhere, self.jo_pixel, NOW)

    def test_reviving_a_pruned_copy_waits_for_a_pixel_delete_that_has_checked_and_finds_the_pixel_gone(self):
        item = self.item(self.jo)
        pixel_folder.queue(self.opened, item, NOW)
        self.tend()
        self.match(item, self.jo_account, at=NOW + 10)
        self.assertEqual(self.tend(at=NOW + 20).pruned, 1)
        self.opened.commit()
        engine = self.opened.get_bind().engine
        other = impatient_engine(self, engine, 0.2)
        real, attempts = pixels.require_still_served, []

        def revived_meanwhile(*args: object) -> None:
            real(*args)
            with Session(other) as elsewhere:
                try:
                    pixel_folder.queue(elsewhere, elsewhere.get(MediaItem, item.id), NOW + 25, always_send=True)
                    elsewhere.commit()
                    attempts.append("queued")
                except OperationalError as error:
                    elsewhere.rollback()
                    attempts.append("locked" if db.is_busy(error) else "failed")

        with mock.patch.object(pixels, "require_still_served", revived_meanwhile):
            pixels.delete(self.opened, self.jo_pixel, NOW + 30)
        self.opened.commit()
        self.assertEqual(attempts, ["locked"])
        self.assertEqual(self.copies(self.jo_pixel), [])
        with Session(other) as elsewhere:
            self.assertEqual(pixel_folder.queue(elsewhere, elsewhere.get(MediaItem, item.id), NOW + 40, always_send=True), 0)
            elsewhere.commit()
        self.assertEqual(self.copies(self.jo_pixel), [])

    def test_each_pruned_copy_is_kept_when_a_later_one_fails_the_pass(self):
        first, second = self.item(self.jo), self.item(self.jo)
        pixel_folder.queue(self.opened, first, NOW)
        pixel_folder.queue(self.opened, second, NOW)
        self.tend()
        self.match(first, self.jo_account, at=NOW + 10)
        self.match(second, self.jo_account, at=NOW + 10)
        self.opened.commit()
        real, calls = pixel_folder.prune_copy, []

        def stops_on_the_second(*args: object) -> bool:
            calls.append(args)
            if len(calls) == 2:
                raise RuntimeError("the process stopped")
            return real(*args)

        with mock.patch.object(pixel_folder, "prune_copy", stops_on_the_second), self.assertRaises(RuntimeError):
            self.tend(at=NOW + 20)
        self.opened.rollback()
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["pruned", "placed"])
        self.assertEqual(self.tend(at=NOW + 30).pruned, 1)

    def test_reversing_the_match_that_pruned_an_immich_photo_restores_it_despite_an_older_match(self):
        item = self.item(self.jo)
        self.match(item, self.jo_account, at=NOW - 100)
        pixel_folder.queue(self.opened, item, NOW, always_send=True)
        self.tend(at=NOW)
        newer = self.match(item, self.jo_account, at=NOW + 10)
        self.assertEqual(self.tend(at=NOW + 20).pruned, 1)
        dedupe.reverse(self.opened, newer.id, NOW + 30, "owner")
        self.assertEqual([(c.state, c.requeued) for c in self.copies(self.jo_pixel)], [("queued", 1)])
        self.assertEqual(self.tend(at=NOW + 40).placed, 1)
        self.assertEqual(self.copy_path(self.jo_pixel, item).read_bytes(), (self.root / item.path).read_bytes())

    def test_a_repeat_in_another_accounts_or_persons_takeout_leaves_the_copy_unseen(self):
        item = self.item(self.jo)
        pixel_folder.queue(self.opened, item, NOW, always_send=True)
        self.tend(at=NOW)
        pixel_folder.seen_again(self.opened, self.sam_account, item.id, self.jo, NOW + 10)
        pixel_folder.seen_again(self.opened, self.jo_account, item.id, self.sam, NOW + 10)
        self.assertEqual([c.seen_again_at for c in self.copies(self.jo_pixel)], [None])
        pixel_folder.seen_again(self.opened, self.jo_account, item.id, self.jo, NOW + 10)
        self.assertEqual([c.seen_again_at for c in self.copies(self.jo_pixel)], [NOW + 10])

    def pruned_on(self, item: MediaItem, account_id: int, at: float = NOW + 10) -> DedupeDecision:
        pixel_folder.queue(self.opened, item, NOW)
        self.tend()
        decision = self.match(item, account_id, at=at)
        self.assertEqual(self.tend(at=at + 10).pruned, 1)
        return decision

    def test_a_photo_pruned_on_the_old_accounts_match_is_sent_again_once_the_pixel_moves_account(self):
        item = self.item(self.jo)
        self.pruned_on(item, self.jo_account)
        before = kept_tree(self.root)
        pixels.update(self.opened, self.jo_pixel, {"google_account_id": self.sam_account}, NOW + 30)
        self.assertEqual([(c.state, c.requeued) for c in self.copies(self.jo_pixel)], [("queued", 1)])
        self.assertEqual(self.opened.execute(select(Event.type).where(Event.type == "pixel_copy_requeued")).scalars().all(), ["pixel_copy_requeued"])
        self.assertEqual(self.tend(at=NOW + 40).placed, 1)
        self.assertEqual(self.copy_path(self.jo_pixel, item).read_bytes(), (self.root / item.path).read_bytes())
        self.assertEqual(self.tend(at=NOW + 50).pruned, 0)
        self.assertEqual(kept_tree(self.root), before)

    def test_a_photo_the_new_account_also_confirms_stays_pruned_when_the_pixel_moves_account(self):
        item = self.item(self.jo)
        self.match(item, self.sam_account, person_id=self.jo, at=NOW + 5)
        self.pruned_on(item, self.jo_account)
        pixels.update(self.opened, self.jo_pixel, {"google_account_id": self.sam_account}, NOW + 30)
        self.assertEqual([(c.state, c.requeued) for c in self.copies(self.jo_pixel)], [("pruned", 0)])
        self.assertEqual(self.tend(at=NOW + 40).placed, 0)
        self.assertFalse(self.copy_path(self.jo_pixel, item).exists())

    def test_a_photo_whose_match_was_reversed_while_the_person_was_off_the_pixel_is_sent_once_they_are_back(self):
        pixels.update(self.opened, self.jo_pixel, {"people_ids": [self.jo, self.sam]}, NOW)
        item, kept = self.item(self.jo), self.item(self.jo)
        self.pruned_on(kept, self.jo_account)
        decision = self.pruned_on(item, self.jo_account, at=NOW + 12)
        pixels.update(self.opened, self.jo_pixel, {"people_ids": [self.sam]}, NOW + 30)
        dedupe.reverse(self.opened, decision.id, NOW + 31, "owner")
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["pruned", "pruned"])
        pixels.update(self.opened, self.jo_pixel, {"name": "Renamed"}, NOW + 32)
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["pruned", "pruned"])
        pixels.update(self.opened, self.jo_pixel, {"people_ids": [self.jo, self.sam]}, NOW + 33)
        self.assertEqual([(c.item_id, c.state, c.requeued) for c in self.copies(self.jo_pixel)], [(kept.id, "pruned", 0), (item.id, "queued", 1)])
        self.assertEqual(self.tend(at=NOW + 40).placed, 1)
        self.assertEqual(self.copy_path(self.jo_pixel, item).read_bytes(), (self.root / item.path).read_bytes())
        self.assertFalse(self.copy_path(self.jo_pixel, kept).exists())

    def test_queueing_a_pruned_photo_whose_confirmation_no_longer_holds_sends_it_again(self):
        item = self.item(self.jo)
        self.pruned_on(item, self.jo_account)
        self.assertEqual(pixel_folder.queue(self.opened, item, NOW + 30), 0)
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["pruned"])
        self.opened.get(Pixel, self.jo_pixel).google_account_id = self.sam_account
        self.opened.flush()
        self.assertEqual(pixel_folder.queue(self.opened, item, NOW + 31), 1)
        self.assertEqual([(c.state, c.requeued, c.queued_at) for c in self.copies(self.jo_pixel)], [("queued", 1, NOW + 31)])
        self.assertEqual(self.tend(at=NOW + 40).placed, 1)

    def test_queueing_twice_keeps_one_row_per_pixel(self):
        item = self.item(self.jo)
        pixel_folder.queue(self.opened, item, NOW)
        self.assertEqual(pixel_folder.queue(self.opened, item, NOW, always_send=True), 0)
        self.assertEqual([(c.state, c.always_send) for c in self.copies(self.jo_pixel)], [("queued", True)])

    def test_only_a_photo_in_originals_is_queued(self):
        takeout = MediaItem(person_id=self.jo, source="takeout", path="jo/google-only/2024/01/a.jpg", sha1="a" * 40, bytes=1, indexed_at=1.0)
        elsewhere = MediaItem(person_id=self.jo, source="phone", path="sam/originals/a.jpg", sha1="b" * 40, bytes=1, indexed_at=1.0)
        self.opened.add_all([takeout, elsewhere])
        self.opened.flush()
        for item in (takeout, elsewhere):
            with self.assertRaises(pixel_folder.NotInOriginals):
                pixel_folder.queue(self.opened, item, NOW)
        self.assertEqual(self.copies(self.jo_pixel), [])

    def test_a_changed_copy_is_refused_and_left_in_place(self):
        item = self.item(self.jo)
        pixel_folder.queue(self.opened, item, NOW)
        self.tend()
        self.copy_path(self.jo_pixel, item).write_bytes(b"changed")
        self.match(item, self.jo_account, at=NOW + 10)
        before = kept_tree(self.root)
        self.assertEqual(self.tend(at=NOW + 20).refused, 1)
        self.assertEqual(self.copy_path(self.jo_pixel, item).read_bytes(), b"changed")
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["placed"])
        self.assertEqual(self.opened.execute(select(Event.type).where(Event.type == "pixel_prune_refused")).scalars().all(), ["pixel_prune_refused"])
        self.assertEqual(kept_tree(self.root), before)

    def test_an_original_that_changed_or_a_person_no_longer_served_is_not_placed(self):
        changed, moved = self.item(self.jo), self.item(self.jo)
        pixel_folder.queue(self.opened, changed, NOW)
        pixel_folder.queue(self.opened, moved, NOW)
        (self.root / changed.path).write_bytes(b"not what was indexed")
        self.opened.delete(self.opened.get(PixelPerson, (self.jo_pixel, self.jo)))
        self.opened.add(PixelPerson(pixel_id=self.jo_pixel, person_id=self.sam))
        self.opened.flush()
        self.assertEqual(self.tend().failed, 2)
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["queued", "queued"])
        self.assertFalse((self.root / "_pixels" / str(self.jo_pixel) / "jo").exists())

    def awaiting_replacement(self) -> MediaItem:
        item = self.item(self.jo)
        pixel_folder.queue(self.opened, item, NOW)
        self.tend()
        self.copy_path(self.jo_pixel, item).unlink()
        self.opened.execute(sql_update(PixelCopy).values(state="queued"))
        self.opened.commit()
        return item

    def test_a_copy_awaiting_replacement_counts_as_placed_for_a_pixel_change(self):
        self.awaiting_replacement()
        self.opened.add(PixelPerson(pixel_id=self.jo_pixel, person_id=self.sam))
        self.opened.commit()
        with self.assertRaises(pixels.StillHasCopies):
            pixels.update(self.opened, self.jo_pixel, {"people_ids": [self.sam]}, NOW + 1)
        self.opened.rollback()
        with self.assertRaises(pixels.StillHasCopies):
            pixels.update(self.opened, self.jo_pixel, {"google_account_id": self.sam_account}, NOW + 1)
        self.opened.rollback()
        self.assertEqual([(c.state, c.placed_at) for c in self.copies(self.jo_pixel)], [("queued", NOW)])

    def test_new_contents_leave_a_copy_awaiting_replacement_as_recorded(self):
        item = self.awaiting_replacement()
        recorded = item.sha1
        (self.root / item.path).write_bytes(b"new contents")
        item.sha1, item.bytes = sha1(b"new contents"), 12
        self.assertEqual(pixel_folder.requeue_new_contents(self.opened, item, NOW + 1), 0)
        self.assertEqual([(c.sha1, c.bytes) for c in self.copies(self.jo_pixel)], [(recorded, 100)])
        self.assertEqual(self.tend(at=NOW + 2).failed, 1)
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["queued"])


    def test_a_fully_synced_report_from_syncthing_prunes_nothing(self):
        from darkroom.domain import transport
        from darkroom.providers import syncthing
        from tests.fakes.syncthing import FakeSyncthing

        own, device = (syncthing.device_id_of_certificate(name) for name in (b"made-up darkroom", b"made-up pixel of jo"))
        fake = FakeSyncthing(self, "st-prune-canary-key-9d", own)
        client = syncthing.Client(fake.url, "st-prune-canary-key-9d", timeout=5.0)
        self.opened.get(Pixel, self.jo_pixel).syncthing_device_id = device
        self.opened.commit()
        item = self.item(self.jo)
        pixel_folder.queue(self.opened, item, NOW)
        self.tend(at=NOW + 1)
        folder = transport.folder_of(self.jo_pixel)
        fake.connections = {device: {"connected": True, "type": "tcp-client"}}
        fake.completions = {(folder, device): {"completion": 100, "needItems": 0, "needDeletes": 0, "globalItems": 1}}
        for at in (NOW + 2, NOW + 3):
            transport.reconcile(self.opened, client, self.photos, lambda pixel_id: False, None, at)
        self.assertEqual(self.opened.get(Pixel, self.jo_pixel).last_sync, NOW + 3)
        before = kept_tree(self.root)
        tended = self.tend(at=NOW + 4)
        self.assertEqual((tended.pruned, tended.skipped), (0, 0))
        self.assertEqual([copy.state for copy in self.copies(self.jo_pixel)], ["placed"])
        self.assertTrue(self.copy_path(self.jo_pixel, item).is_file())
        self.assertEqual(kept_tree(self.root), before)


PRUNING_MODULES = ("darkroom/domain/pixel_folder.py", "darkroom/storage/paths.py", "darkroom/domain/takeout_copies.py", "darkroom/domain/ingest/cleanup.py",
                   "darkroom/domain/dedupe.py")
TRANSPORT_NAMES = frozenset({"syncthing", "transport", "PixelTransport"})


def transport_references(source: str) -> set[str]:
    import ast

    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names if TRANSPORT_NAMES & set(alias.name.split("."))}
        elif isinstance(node, ast.ImportFrom):
            modules = [node.module or "", *(f"{node.module}.{alias.name}" for alias in node.names)]
            found |= {name for name in modules if TRANSPORT_NAMES & set(name.split("."))}
        elif isinstance(node, ast.Name | ast.Attribute):
            name = node.id if isinstance(node, ast.Name) else node.attr
            found |= {name} & TRANSPORT_NAMES
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and "pixel_transport" in node.value:
            found.add("pixel_transport")
    return found


class PruningApartFromTheTransportTests(unittest.TestCase):
    def test_the_pruning_modules_neither_import_the_syncthing_provider_or_the_reconciler_nor_read_the_transport_table(self):
        root = Path(__file__).resolve().parent.parent
        for module in PRUNING_MODULES:
            with self.subTest(module=module):
                self.assertEqual(transport_references((root / module).read_text()), set())

    def test_the_check_finds_each_way_of_reaching_the_transport(self):
        for source in ("from darkroom.providers import syncthing\n", "import darkroom.domain.transport\n", "from darkroom.storage.models import PixelTransport\n",
                       "from darkroom.storage import models\nmodels.PixelTransport\n", "x = 'SELECT * FROM pixel_transport'\n"):
            with self.subTest(source=source):
                self.assertTrue(transport_references(source))
        self.assertEqual(transport_references("from darkroom.storage.models import Pixel, PixelCopy\n"), set())

TAKEN = NOW - 300 * 86400.0


class PixelCopyTimeTests(unittest.TestCase):
    setUp = PixelFolderTests.setUp
    account = PixelFolderTests.account
    item = PixelFolderTests.item
    copies = PixelFolderTests.copies
    copy_path = PixelFolderTests.copy_path
    tend = PixelFolderTests.tend
    match = PixelFolderTests.match

    def timed(self, person: int, captured_utc: float | None, mtime: float | None = None, immich_taken: float | None = None) -> MediaItem:
        item = self.item(person)
        item.captured_utc, item.mtime, item.immich_taken_utc = captured_utc, mtime, immich_taken
        self.opened.flush()
        return item

    def originals_times(self) -> dict[str, int]:
        return {str(path.relative_to(self.root)): path.stat().st_mtime_ns for path in sorted(self.root.rglob("*"))
                if path.is_file() and not str(path.relative_to(self.root)).startswith("_")}

    def test_a_copy_is_placed_with_the_photos_capture_time_and_the_original_is_untouched(self):
        item = self.timed(self.jo, TAKEN, mtime=NOW - 10)
        before, times = kept_tree(self.root), self.originals_times()
        pixel_folder.queue(self.opened, item, NOW)
        self.assertEqual(self.tend().placed, 1)
        found = self.copy_path(self.jo_pixel, item).stat()
        self.assertEqual((found.st_mtime, found.st_atime), (TAKEN, TAKEN))
        self.assertEqual((kept_tree(self.root), self.originals_times()), (before, times))

    def test_with_no_capture_time_immichs_time_is_used_and_never_a_written_or_future_time(self):
        from_immich = self.timed(self.jo, None, mtime=NOW - 10, immich_taken=TAKEN)
        future = self.timed(self.jo, NOW + 60, mtime=NOW - 10, immich_taken=TAKEN + 5)
        written = self.timed(self.jo, None, mtime=TAKEN + 9)
        unknown = self.timed(self.jo, NOW + 60, mtime=TAKEN, immich_taken=NOW + 90)
        for each in (from_immich, future, written, unknown):
            pixel_folder.queue(self.opened, each, NOW)
        self.assertEqual(self.tend().placed, 4)
        self.assertEqual(self.copy_path(self.jo_pixel, from_immich).stat().st_mtime, TAKEN)
        self.assertEqual(self.copy_path(self.jo_pixel, future).stat().st_mtime, TAKEN + 5)
        self.assertGreater(self.copy_path(self.jo_pixel, written).stat().st_mtime, NOW + 90)
        self.assertGreater(self.copy_path(self.jo_pixel, unknown).stat().st_mtime, NOW + 90)
        self.assertEqual(self.tend(at=NOW + 10).restamped, 0)

    def test_a_tend_resets_copies_already_in_the_folder_once_and_names_the_pixel_for_a_scan(self):
        stale, untimed = self.timed(self.jo, TAKEN), self.timed(self.jo, None)
        for each in (stale, untimed):
            pixel_folder.queue(self.opened, each, NOW)
        self.tend()
        copy = self.copy_path(self.jo_pixel, stale)
        os.utime(copy, (NOW, NOW))
        untimed_at = self.copy_path(self.jo_pixel, untimed).stat().st_mtime_ns
        before, times = kept_tree(self.root), self.originals_times()
        tended = self.tend(at=NOW + 10)
        self.assertEqual((tended.restamped, tended.unstamped, tended.placed, tended.changed), (1, 0, 0, {self.jo_pixel}))
        self.assertEqual(copy.stat().st_mtime, TAKEN)
        self.assertEqual(self.copy_path(self.jo_pixel, untimed).stat().st_mtime_ns, untimed_at)
        again = self.tend(at=NOW + 20)
        self.assertEqual((again.restamped, again.changed), (0, set()))
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["placed", "placed"])
        self.assertEqual((kept_tree(self.root), self.originals_times()), (before, times))

    def test_a_tend_only_resets_placed_copies_of_the_pixels_it_is_given(self):
        jo_item, sam_item = self.timed(self.jo, TAKEN), self.timed(self.sam, TAKEN)
        for each in (jo_item, sam_item):
            pixel_folder.queue(self.opened, each, NOW)
        self.tend()
        for each, pixel_id in ((jo_item, self.jo_pixel), (sam_item, self.sam_pixel)):
            os.utime(self.copy_path(pixel_id, each), (NOW, NOW))
        tended = pixel_folder.tend(self.opened, self.photos, pixel_folder.DEFAULT_CAP_BYTES, NOW + 10, no_managed_reads, {self.jo_pixel})
        self.assertEqual(tended.restamped, 1)
        self.assertEqual(self.copy_path(self.jo_pixel, jo_item).stat().st_mtime, TAKEN)
        self.assertEqual(self.copy_path(self.sam_pixel, sam_item).stat().st_mtime, NOW)
        self.match(jo_item, self.jo_account, at=NOW + 20)
        self.assertEqual(self.tend(at=NOW + 30).pruned, 1)
        self.assertEqual(self.tend(at=NOW + 40).unstamped, 0)

    def test_a_tend_stops_resetting_at_its_time_bound_and_the_next_tend_finishes(self):
        items = [self.timed(self.jo, TAKEN) for _ in range(3)]
        for each in items:
            pixel_folder.queue(self.opened, each, NOW)
        self.tend()
        for each in items:
            os.utime(self.copy_path(self.jo_pixel, each), (NOW, NOW))
        ticks = iter([0.0, 0.0, pixel_folder.RESTAMP_SECONDS])
        with mock.patch.object(pixel_folder, "clock", side_effect=lambda: next(ticks)):
            tended = self.tend(at=NOW + 10)
        self.assertEqual((tended.restamped, tended.restamp_left, tended.changed), (1, 2, {self.jo_pixel}))
        self.assertEqual([self.copy_path(self.jo_pixel, each).stat().st_mtime for each in items], [TAKEN, NOW, NOW])
        again = self.tend(at=NOW + 20)
        self.assertEqual((again.restamped, again.restamp_left), (2, 0))
        self.assertEqual({self.copy_path(self.jo_pixel, each).stat().st_mtime for each in items}, {TAKEN})

    def test_a_copy_swapped_for_a_link_to_the_original_is_refused_and_the_original_keeps_its_time(self):
        item = self.timed(self.jo, TAKEN)
        pixel_folder.queue(self.opened, item, NOW)
        self.tend()
        copy = self.copy_path(self.jo_pixel, item)
        copy.unlink()
        copy.symlink_to(self.root / item.path)
        times = self.originals_times()
        tended = self.tend(at=NOW + 10)
        self.assertEqual((tended.restamped, tended.unstamped, tended.changed), (0, 1, set()))
        self.assertEqual(self.originals_times(), times)
        self.assertTrue(copy.is_symlink())


if __name__ == "__main__":
    unittest.main()

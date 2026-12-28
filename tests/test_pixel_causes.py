import hashlib
import itertools
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import get_args
from unittest import mock
from zoneinfo import ZoneInfo

from sqlalchemy import event, select, update
from sqlalchemy.orm import Session

from darkroom.domain import dedupe, diagnostics, events, pixel_causes, pixel_folder, pixel_source
from darkroom.server import mcp
from darkroom.storage.models import (DedupeDecision, Export, GoogleAccount, ManagedAssetVersion, ManagedBackfillDecision, ManagedBackfillItem, ManagedPixelSource,
                                     MediaItem, Person, Pixel, PixelCopy, PixelPerson, UNKNOWN_SHA1)
from darkroom.storage.paths import Photos
from tests import test_pixel_immich_source
from tests.shared import add_person, another_writer_holds_the_lock, impatient_engine, own_database

NOW = 1_700_000_000.0
DAY = 86400.0
OWNER = "11111111-1111-4111-8111-111111111111"
OTHER_OWNER = "22222222-2222-4222-8222-222222222222"
IMPOSSIBLE_TIME = 5e9
NOTHING = {"copies": 0, "bytes": 0}


def sha1(data: bytes) -> str:
    return hashlib.sha1(data, usedforsecurity=False).hexdigest()


class PlacedWorld(unittest.TestCase):
    origin = test_pixel_immich_source.PixelImmichSourceTests.origin

    def setUp(self):
        self.engine = own_database(self)
        self.opened = Session(self.engine, expire_on_commit=False)
        self.addCleanup(self.opened.close)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.photos = Photos(self.root)
        self.counter = itertools.count(1)
        self.data: dict[int, bytes] = {}
        self.jo, self.sam = add_person(self.opened, "jo"), add_person(self.opened, "sam")
        self.opened.get(Person, self.jo).immich_user_id = OWNER
        self.account, self.pixel = self.account_and_pixel("jo@x.test")
        self.other_account, self.other_pixel = self.account_and_pixel("work@x.test")
        self.opened.commit()

    def account_and_pixel(self, email: str) -> tuple[int, int]:
        account = GoogleAccount(email=email, default_person_id=self.jo, created=1.0)
        self.opened.add(account)
        self.opened.flush()
        pixel = Pixel(name="Pixel", google_account_id=account.id, created=1.0)
        self.opened.add(pixel)
        self.opened.flush()
        self.opened.add(PixelPerson(pixel_id=pixel.id, person_id=self.jo))
        self.opened.flush()
        return account.id, pixel.id

    def item(self, size: int = 40) -> MediaItem:
        number = next(self.counter)
        data = f"generated photo {number}".encode().ljust(size, b".")
        item = MediaItem(person_id=self.jo, source="phone", path=f"jo/originals/2024/made-up-{number:05d}.heic", sha1=sha1(data), bytes=size, indexed_at=1.0)
        self.opened.add(item)
        self.opened.flush()
        self.data[item.id] = data
        return item

    def file_of(self, copy: PixelCopy) -> Path:
        return self.root / "_pixels" / str(copy.pixel_id) / "jo" / str(copy.name)

    def placed(self, always_send: bool = False, at: float = NOW, size: int = 40, pixel_id: int | None = None) -> PixelCopy:
        item = self.item(size)
        copy = PixelCopy(pixel_id=self.pixel if pixel_id is None else pixel_id, item_id=item.id, person_id=self.jo, state="placed", name=item.path.removeprefix("jo/originals/"),
                         bytes=item.bytes, sha1=item.sha1, queued_at=at - 1, placed_at=at, always_send=always_send)
        self.opened.add(copy)
        self.opened.flush()
        path = self.file_of(copy)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.data[item.id])
        return copy

    def export(self, created: float | None, status: str = "imported", account_id: int | None = None) -> Export:
        export = Export(account_id=self.account if account_id is None else account_id, kind="incremental", created_at=created, status=status)
        self.opened.add(export)
        self.opened.flush()
        return export

    def match(self, copy: PixelCopy, export: Export, tier: int = 1, by: str = "auto", at: float | None = None, person_id: int | None = None) -> DedupeDecision:
        decided = DedupeDecision(export_id=export.id, account_id=export.account_id, source_path=f"Takeout/{next(self.counter)}.heic",
                                 person_id=copy.person_id if person_id is None else person_id, matched_item_id=copy.item_id, tier=tier, reason="test", decided_by=by,
                                 decided_at=(export.created_at or NOW) + 5 if at is None else at)
        self.opened.add(decided)
        self.opened.flush()
        return decided

    def version_of(self, copy: PixelCopy, bound: bool = True) -> ManagedAssetVersion:
        version = ManagedAssetVersion(person_id=self.jo, owner_id=OWNER, asset_id=f"aaaaaaaa-aaaa-4aaa-8aaa-{copy.id:012d}", sha1=copy.sha1, bytes=copy.bytes, kind="IMAGE",
                                      state="bytes_verified", metadata_snapshot="{}", seen_at=1.0, bytes_verified_at=1.0)
        self.opened.add(version)
        self.opened.flush()
        if bound:
            self.assertIsNotNone(pixel_source.bind(self.opened, copy, self.opened.get(Pixel, copy.pixel_id), version, NOW))
        return version

    def causes(self, at: float = NOW + 9 * DAY, pixel_id: int | None = None) -> dict[int, str]:
        pixel = self.opened.get(Pixel, self.pixel if pixel_id is None else pixel_id)
        return {row.id: cause for row, cause in pixel_causes.classified(self.opened, pixel, at)}

    def prune(self, at: float = NOW + 9 * DAY) -> set[int]:
        self.opened.commit()
        before = self.states("placed")
        pixel_folder.prune(self.opened, self.photos, self.opened.get(Pixel, self.pixel), at)
        return before - self.states("placed")

    def states(self, state: str) -> set[int]:
        return set(self.opened.execute(select(PixelCopy.id).where(PixelCopy.pixel_id == self.pixel, PixelCopy.state == state)).scalars())

    def view(self, at: float = NOW + 9 * DAY, pixel_id: int | None = None) -> dict[str, dict[str, object]]:
        wanted = self.pixel if pixel_id is None else pixel_id
        return next(found for found in diagnostics.pixel_summaries(self.opened, at) if found["pixel_id"] == wanted)


class EveryCauseTests(PlacedWorld):
    def refuse_the_prune_of(self, copy: PixelCopy) -> None:
        self.file_of(copy).write_bytes(b"other bytes")
        self.assertEqual(self.prune(), set())

    def one_copy_in_every_cause(self) -> dict[int, tuple[str, int]]:
        sizes = itertools.count(1000)
        made: dict[int, tuple[str, int]] = {}

        def add(cause: str, **values: object) -> PixelCopy:
            size = next(sizes)
            copy = self.placed(size=size, **values)
            made[copy.id] = (cause, size)
            return copy

        before, during, after = NOW - DAY, NOW + DAY, NOW + 2 * DAY
        older, newer, broken = self.export(before), self.export(during), self.export(IMPOSSIBLE_TIME)
        refused = add("prune_refused")
        self.match(refused, newer)
        self.refuse_the_prune_of(refused)
        replaced, unknown = add("contents_changed"), add("contents_changed", always_send=True)
        self.match(replaced, newer)
        self.opened.get(MediaItem, replaced.item_id).sha1 = "b" * 40
        self.opened.get(MediaItem, unknown.item_id).sha1 = UNKNOWN_SHA1
        self.match(add("ready"), older)
        self.match(add("ready", always_send=True), newer, tier=2)
        self.match(add("ready", always_send=True), self.export(NOW))
        again = add("ready", always_send=True)
        self.match(again, older)
        again.seen_again_at = NOW
        managed = add("ready")
        self.match(managed, newer)
        self.version_of(managed)
        gone = add("source_unrecorded")
        self.match(gone, newer)
        self.version_of(gone).state = "trashed"
        same = add("seen_before_same_file", always_send=True)
        self.match(same, older)
        self.match(same, self.export(before - DAY), tier=2)
        self.match(add("seen_before_other_file", always_send=True), older, tier=2)
        undated = add("seen_export_date_unusable", always_send=True)
        self.match(undated, broken, at=after)
        self.match(undated, older)
        self.match(add("seen_before_same_file", always_send=True, at=after), broken, at=during)
        weak = add("not_seen_since_export")
        self.match(weak, newer, tier=4)
        self.match(weak, newer, by="owner")
        self.match(weak, newer, person_id=self.sam)
        self.match(weak, self.export(during, account_id=self.other_account))
        dedupe.reverse(self.opened, self.match(weak, newer).id, after, "owner")
        add("not_seen_since_export", always_send=True)
        add("no_export_since", at=after)
        self.export(after + DAY, status="downloading")
        self.export(after + DAY, account_id=self.other_account)
        self.opened.flush()
        return made

    def test_each_cause_is_counted_with_its_bytes_and_the_real_prune_takes_exactly_the_ready_copies(self):
        made = self.one_copy_in_every_cause()
        self.assertEqual({cause for cause, _size in made.values()}, set(pixel_causes.CAUSES))
        self.assertEqual(self.causes(), {copy_id: cause for copy_id, (cause, _size) in made.items()})
        view = self.view()
        self.assertEqual(view["placed_copies"], {cause: {"copies": sum(found == cause for found, _size in made.values()),
                                                         "bytes": sum(size for found, size in made.values() if found == cause)} for cause in pixel_causes.CAUSES})
        self.assertEqual(sum(int(counted["copies"]) for counted in view["placed_copies"].values()), view["queue"]["placed"])
        ready = {copy_id for copy_id, (cause, _size) in made.items() if cause == "ready"}
        self.assertEqual(self.prune(), ready)
        self.assertEqual({cause: counted["copies"] for cause, counted in self.view()["placed_copies"].items()} | {"ready": 0},
                         {cause: counted["copies"] for cause, counted in view["placed_copies"].items()} | {"ready": 0})
        self.assertEqual(self.view()["placed_copies"]["ready"], NOTHING)
        self.assertEqual(self.view()["pruned_copies"], {"removed": len(ready), "last_removed": diagnostics.when(NOW + 9 * DAY), "held_back": 0})

    def test_the_ready_copies_are_the_ones_the_prune_takes_in_every_combination(self):
        older, newer, broken, undated = self.export(NOW - DAY), self.export(NOW + DAY), self.export(IMPOSSIBLE_TIME), self.export(None)
        matched: tuple[Callable[[PixelCopy], object], ...] = (
            lambda copy: None, lambda copy: self.match(copy, older), lambda copy: self.match(copy, older, tier=2), lambda copy: self.match(copy, newer),
            lambda copy: self.match(copy, broken, at=NOW + 2 * DAY), lambda copy: self.match(copy, newer, tier=3), lambda copy: self.match(copy, undated, at=NOW + 2 * DAY))
        sources: tuple[Callable[[PixelCopy], object], ...] = (
            lambda copy: None, self.version_of, lambda copy: setattr(self.version_of(copy), "state", "missing"))
        for match, source, always_send, again, changed in itertools.product(matched, sources, (False, True), (None, NOW - DAY, NOW + DAY), (False, True)):
            copy = self.placed(always_send)
            copy.seen_again_at = again
            match(copy)
            source(copy)
            if changed:
                self.opened.get(MediaItem, copy.item_id).sha1 = "c" * 40
        self.opened.flush()
        causes = self.causes()
        self.assertEqual(len(causes), 7 * 3 * 2 * 3 * 2)
        ready = {copy_id for copy_id, cause in causes.items() if cause == "ready"}
        self.assertTrue(ready)
        self.assertEqual(self.prune(), ready)

    def test_every_way_an_immich_source_stops_counting_reads_the_same_in_a_set_as_for_one_copy(self):
        def leaves(copy: PixelCopy, version: ManagedAssetVersion) -> None:
            self.origin(version, "takeout", self.account)

        def named(copy: PixelCopy, version: ManagedAssetVersion, size: int | None = None) -> None:
            backfilled = ManagedBackfillItem(person_id=self.jo, item_id=copy.item_id, outcome="mapped", version_id=version.id, checked_at=1.0, since=1.0)
            self.opened.add(backfilled)
            self.opened.flush()
            self.opened.add(ManagedBackfillDecision(backfill_item_id=backfilled.id, action="source_account", prior_reason="no_source", prior_since=1.0, decided_at=2.0,
                                                    account_id=self.account, sha1=copy.sha1, bytes=copy.bytes if size is None else size))

        def from_the_phone_too(copy: PixelCopy, version: ManagedAssetVersion) -> None:
            leaves(copy, version)
            self.origin(version, "phone", None)

        def rebound(copy: PixelCopy, version: ManagedAssetVersion) -> None:
            copy.requeued += 1
            self.opened.flush()
            self.assertIsNotNone(pixel_source.bind(self.opened, copy, self.opened.get(Pixel, self.pixel), version, NOW))

        cases: dict[str, tuple[str, Callable[[PixelCopy, ManagedAssetVersion], object]]] = {
            "untouched": ("ready", lambda copy, version: None),
            "no longer verified": ("source_unrecorded", lambda copy, version: setattr(version, "state", "offline")),
            "requeued without a new record": ("source_unrecorded", lambda copy, version: setattr(copy, "requeued", 1)),
            "requeued and recorded again": ("ready", rebound),
            "recorded for another account": ("source_unrecorded", lambda copy, version: self.opened.execute(
                update(ManagedPixelSource).where(ManagedPixelSource.copy_id == copy.id).values(google_account_id=self.other_account))),
            "another size": ("source_unrecorded", lambda copy, version: setattr(self.opened.get(MediaItem, copy.item_id), "bytes", copy.bytes + 1)),
            "from this account's Takeout": ("source_unrecorded", leaves),
            "from this account's Takeout and the phone": ("ready", from_the_phone_too),
            "named as this account's": ("source_unrecorded", named),
            "named for other bytes": ("ready", lambda copy, version: named(copy, version, copy.bytes + 1)),
        }
        newer = self.export(NOW + DAY)
        expected, pixel = {}, self.opened.get(Pixel, self.pixel)
        for name, (cause, change) in cases.items():
            copy = self.placed()
            self.match(copy, newer)
            version = self.version_of(copy)
            change(copy, version)
            self.opened.flush()
            expected[copy.id] = (name, cause)
            self.assertEqual(pixel_source.current(self.opened, copy, pixel) is None, cause == "source_unrecorded", name)
        self.assertEqual({copy_id: (name, self.causes()[copy_id]) for copy_id, (name, _cause) in expected.items()}, expected)
        self.assertEqual(self.prune(), {copy_id for copy_id, (_name, cause) in expected.items() if cause == "ready"})

    def test_a_person_given_another_immich_user_loses_every_recorded_source(self):
        copy = self.placed()
        self.match(copy, self.export(NOW + DAY))
        self.version_of(copy)
        self.assertEqual(self.causes(), {copy.id: "ready"})
        self.opened.get(Person, self.jo).immich_user_id = OTHER_OWNER
        self.opened.flush()
        self.assertEqual(self.causes(), {copy.id: "source_unrecorded"})
        self.assertEqual(self.prune(), set())

    def test_a_refused_copy_is_ready_again_once_something_newer_is_recorded_about_it_and_goes_once_the_file_is_right(self):
        copy, other = self.placed(), self.placed()
        kept = self.file_of(copy).read_bytes()
        newer = self.export(NOW + DAY)
        self.match(copy, newer)
        self.refuse_the_prune_of(copy)
        self.assertEqual(self.causes(), {copy.id: "prune_refused", other.id: "not_seen_since_export"})
        events.record(self.opened, NOW, "pixel_copy_source_held", f"pixel {self.pixel}", f"copy {copy.id}: source_unrecorded")
        self.assertEqual(self.causes()[copy.id], "ready")
        self.refuse_the_prune_of(copy)
        self.assertEqual(self.causes()[copy.id], "prune_refused")
        events.record(self.opened, NOW, "pixel_copy_replaced", f"pixel {self.other_pixel}", f"copy {copy.id}")
        self.assertEqual(self.causes()[copy.id], "prune_refused")
        self.file_of(copy).write_bytes(kept)
        self.assertEqual(self.prune(), {copy.id})

    def test_an_export_that_is_not_imported_has_no_date_or_an_impossible_one_gives_takeout_no_chance(self):
        copy = self.placed()
        for created, status in ((NOW + DAY, "announced"), (NOW + DAY, "failed"), (None, "imported"), (IMPOSSIBLE_TIME, "imported"), (NOW + 99 * DAY, "imported"), (NOW, "imported")):
            with self.subTest(created=created, status=status):
                self.export(created, status)
                self.assertEqual(self.causes(), {copy.id: "no_export_since"})
        self.export(NOW + 1)
        self.assertEqual(self.causes(), {copy.id: "not_seen_since_export"})

    def test_a_pixels_copies_are_judged_on_its_own_account_and_counted_apart(self):
        mine, theirs = self.placed(), self.placed(pixel_id=self.other_pixel, size=70)
        newer = self.export(NOW + DAY)
        self.match(mine, newer)
        self.match(theirs, newer)
        self.assertEqual((self.causes(), self.causes(pixel_id=self.other_pixel)), ({mine.id: "ready"}, {theirs.id: "no_export_since"}))
        self.assertEqual(self.view(pixel_id=self.other_pixel)["placed_copies"], {cause: NOTHING for cause in pixel_causes.CAUSES} | {"no_export_since": {"copies": 1, "bytes": 70}})


class BoundedReadTests(PlacedWorld):
    def statements(self, opened: Session) -> int:
        seen: list[str] = []

        def note(connection, cursor, statement, parameters, context, executemany) -> None:
            seen.append(statement)

        event.listen(self.engine, "before_cursor_execute", note)
        try:
            diagnostics.pixel_summaries(opened, NOW + 9 * DAY)
        finally:
            event.remove(self.engine, "before_cursor_execute", note)
        return len(seen)

    def fresh(self) -> Session:
        self.opened.commit()
        opened = Session(self.engine)
        self.addCleanup(opened.close)
        return opened

    def populate(self, rounds: int) -> None:
        older, newer = self.export(NOW - DAY), self.export(NOW + DAY)
        for _ in range(rounds):
            for always_send, export in ((False, newer), (True, newer), (True, older)):
                copy = self.placed(always_send)
                self.match(copy, export)
                self.version_of(copy)
            held = self.placed()
            self.match(held, newer)
            self.version_of(held).state = "missing"
            events.record(self.opened, NOW, "pixel_prune_refused", f"pixel {self.pixel}", f"copy {copy.id}")
            self.placed()

    def test_the_number_of_statements_does_not_grow_with_the_number_of_copies_however_they_are_batched(self):
        self.populate(1)
        few = self.statements(self.fresh())
        self.populate(12)
        with mock.patch.object(pixel_causes, "ROWS_AT_ONCE", 7):
            self.assertEqual(self.statements(self.fresh()), few)
        placed = self.view()["placed_copies"]
        self.assertEqual({cause: counted["copies"] for cause, counted in placed.items() if counted["copies"]},
                         {"ready": 26, "source_unrecorded": 13, "seen_before_same_file": 13, "not_seen_since_export": 13})

    def test_it_reads_while_another_writer_holds_the_write_lock_and_changes_nothing(self):
        self.populate(1)
        self.opened.commit()
        with Session(impatient_engine(self, self.engine, 0.1)) as opened, another_writer_holds_the_lock(self.engine):
            found = diagnostics.pixel_summaries(opened, NOW + 9 * DAY)
            self.assertFalse(opened.new or opened.dirty or opened.deleted)
        self.assertEqual(found[0]["queue"]["placed"], 5)


class PrunedAndTakeoutTests(PlacedWorld):
    def test_copies_removed_after_placing_are_counted_apart_from_those_held_back(self):
        self.assertEqual(self.view()["pruned_copies"], {"removed": 0, "last_removed": None, "held_back": 0})
        first, second = self.placed(), self.placed()
        for copy, at in ((first, NOW + 2 * DAY), (second, NOW + 3 * DAY)):
            self.match(copy, self.export(NOW + DAY))
            self.assertEqual(self.prune(at), {copy.id})
        withheld = self.item()
        self.opened.add(DedupeDecision(export_id=self.export(NOW + DAY).id, account_id=self.account, source_path="Takeout/held.heic", person_id=self.jo,
                                       matched_item_id=withheld.id, tier=1, reason="test", decided_by="auto", decided_at=NOW + 2 * DAY))
        self.opened.flush()
        self.assertEqual(pixel_folder.queue(self.opened, withheld, NOW + 5 * DAY), 1)
        self.assertEqual(self.view(pixel_id=self.other_pixel)["pruned_copies"], {"removed": 0, "last_removed": None, "held_back": 0})
        self.assertEqual(self.view()["pruned_copies"], {"removed": 2, "last_removed": diagnostics.when(NOW + 3 * DAY), "held_back": 1})

    def test_the_takeout_of_the_pixels_account_gives_its_newest_exports_their_statuses_and_the_next_one_due(self):
        self.assertEqual(self.view()["takeout"], {"newest_export_created": None, "newest_imported_export_created": None, "exports_by_status": {}, "next_export_due": None})
        for created, status in ((NOW - 40 * DAY, "imported"), (NOW - 10 * DAY, "imported"), (NOW - 5 * DAY, "failed"), (NOW, "downloading"), (IMPOSSIBLE_TIME, "imported")):
            self.export(created, status)
        self.export(NOW + DAY, "imported", self.other_account)
        account = self.opened.get(GoogleAccount, self.account)
        account.schedule_created, account.schedule_end = NOW - 10 * DAY, NOW + 300 * DAY
        self.opened.flush()
        self.assertEqual(self.view(NOW + DAY)["takeout"], {
            "newest_export_created": "2023-11-14T22:13:20Z", "newest_imported_export_created": "2023-11-04T22:13:20Z",
            "exports_by_status": {"downloading": 1, "failed": 1, "imported": 3}, "next_export_due": "2023-12-04T22:13:20Z"})
        for zone, due in (("UTC", "2024-04-04T22:13:20Z"), ("Europe/London", "2024-04-04T21:13:20Z")):
            self.assertEqual(diagnostics.pixel_summaries(self.opened, NOW + 130 * DAY, ZoneInfo(zone))[0]["takeout"]["next_export_due"], due)
        account.schedule_end = NOW
        self.opened.flush()
        self.assertIsNone(self.view(NOW + DAY)["takeout"]["next_export_due"])


class DescriptionTests(unittest.TestCase):
    def test_the_tool_explains_every_cause_it_can_return(self):
        self.assertEqual(tuple(pixel_causes.CAUSES), get_args(pixel_causes.Cause))
        for cause, text in pixel_causes.CAUSES.items():
            self.assertIn(f"{cause} ({text})", mcp.BY_NAME["pixels"]["description"])


if __name__ == "__main__":
    unittest.main()

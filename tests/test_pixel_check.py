import contextlib
import errno
import hashlib
import os
import shutil
import threading
import unittest
from pathlib import Path
from unittest import mock

from sqlalchemy import select
from sqlalchemy import update as sql_update
from sqlalchemy.orm import Session

from darkroom.domain import pixel_check, pixel_folder, transport, transport_status
from darkroom.providers import syncthing
from darkroom.storage import paths
from darkroom.storage.models import Event, Pixel, PixelCopy, PixelTransport
from tests.fakes.syncthing import FakeSyncthing
from tests import test_pixel_folder
from tests.privacy import no_leaks
from tests.shared import another_writer_holds_the_lock, impatient_engine, writers_during

NOW = test_pixel_folder.NOW


def share_tree(root: Path) -> dict[str, str]:
    found = {}
    for path in sorted(root.rglob("*")):
        name = str(path.relative_to(root))
        if path.is_symlink():
            found[name] = "link:" + os.readlink(path)
        elif path.is_file():
            found[name] = hashlib.sha1(path.read_bytes(), usedforsecurity=False).hexdigest()
        else:
            found[name] = "folder"
    return found


class PlacedCopyCheckTests(unittest.TestCase):
    setUp = test_pixel_folder.PixelFolderTests.setUp
    account = test_pixel_folder.PixelFolderTests.account
    item = test_pixel_folder.PixelFolderTests.item
    match = test_pixel_folder.PixelFolderTests.match
    copies = test_pixel_folder.PixelFolderTests.copies
    copy_path = test_pixel_folder.PixelFolderTests.copy_path
    tend = test_pixel_folder.PixelFolderTests.tend

    def placed(self, count: int = 1, always_send: bool = False, cap: int = pixel_folder.DEFAULT_CAP_BYTES):
        items = [self.item(self.jo) for _ in range(count)]
        for offset, each in enumerate(items):
            pixel_folder.queue(self.opened, each, NOW + offset, always_send=always_send)
        self.tend(cap=cap, at=NOW + 10)
        return items

    def check(self, at: float = NOW + 100) -> pixel_check.Checked:
        return pixel_check.check(self.opened, self.photos, at)

    def held(self, ran: bool = True) -> bool:
        return pixel_check.held(self.opened, self.jo_pixel, ran)

    def events(self, kind: str) -> list[str | None]:
        return list(self.opened.execute(select(Event.detail).where(Event.type == kind).order_by(Event.id)).scalars())

    def state(self) -> list[tuple[str, float | None, float]]:
        return [(c.state, c.placed_at, c.queued_at) for c in self.copies(self.jo_pixel)]

    def assert_requeued_untouched(self, damage):
        (item,) = self.placed()
        damage(self.copy_path(self.jo_pixel, item))
        before = share_tree(self.root)
        self.assertEqual(self.check(), pixel_check.Checked(checked=1, intact=0, requeued=1))
        self.assertEqual(share_tree(self.root), before)
        self.assertEqual(self.state(), [("queued", NOW + 10, NOW)])
        self.assertTrue(self.held())
        self.assertEqual(self.events("pixel_copy_missing"), [f"copy {self.copies(self.jo_pixel)[0].id}"])
        self.assertEqual(self.events("pixel_copy_requeued"), [])
        return item

    def test_a_missing_copy_is_written_again_verified_and_releases_the_hold(self):
        item = self.assert_requeued_untouched(Path.unlink)
        self.assertEqual(self.tend(at=NOW + 200).placed, 1)
        self.assertEqual(self.copy_path(self.jo_pixel, item).read_bytes(), (self.root / item.path).read_bytes())
        self.assertEqual(self.state(), [("placed", NOW + 10, NOW)])
        self.assertEqual(len(self.events("pixel_copy_replaced")), 1)
        self.assertFalse(self.held())

    def test_a_changed_copy_is_requeued_and_left_in_place_while_the_pixel_stays_held(self):
        self.assert_requeued_untouched(lambda path: path.write_bytes(b"changed"))
        before = share_tree(self.root)
        self.assertEqual(self.tend(at=NOW + 200).failed, 1)
        self.assertEqual(share_tree(self.root), before)
        self.assertTrue(self.held())
        self.assertEqual(len(self.events("pixel_copy_replacement_pending")), 1)

    def test_a_copy_of_another_size_is_requeued(self):
        self.assert_requeued_untouched(lambda path: path.write_bytes(path.read_bytes() + b"more"))

    def test_a_link_in_place_of_the_copy_is_requeued_and_never_followed(self):
        def link(path: Path) -> None:
            path.unlink()
            path.symlink_to(self.root / "jo" / "originals" / "2024" / "IMG_0001.HEIC")
        self.assert_requeued_untouched(link)
        before = share_tree(self.root)
        self.assertEqual(self.tend(at=NOW + 200).failed, 1)
        self.assertEqual(share_tree(self.root), before)
        self.assertTrue(self.held())

    def test_a_missing_pixel_folder_requeues_every_copy_and_the_tend_refills_it(self):
        items = self.placed(2)
        shutil.rmtree(self.root / "_pixels" / str(self.jo_pixel))
        self.assertEqual(self.check().requeued, 2)
        self.assertTrue(self.held())
        self.assertEqual(self.tend(at=NOW + 200).placed, 2)
        for each in items:
            self.assertEqual(self.copy_path(self.jo_pixel, each).read_bytes(), (self.root / each.path).read_bytes())
        self.assertFalse(self.held())

    def test_a_copy_whose_recorded_name_is_outside_the_pixel_folder_is_requeued_and_placed_under_its_own_name(self):
        (item,) = self.placed()
        self.opened.execute(sql_update(PixelCopy).values(name="../../jo/originals/2024/x.HEIC"))
        self.opened.commit()
        before = share_tree(self.root)
        self.assertEqual(self.check().requeued, 1)
        self.assertEqual(share_tree(self.root), before)
        self.assertTrue(self.held())
        self.assertEqual(self.tend(at=NOW + 200).placed, 1)
        self.assertEqual([c.name for c in self.copies(self.jo_pixel)], [f"2024/{Path(item.path).name}"])
        self.assertEqual(share_tree(self.root), before)
        self.assertFalse(self.held())

    def test_an_intact_copy_is_never_requeued(self):
        self.placed(2)
        before = share_tree(self.root)
        for at in (NOW + 100, NOW + 200):
            self.assertEqual(self.check(at), pixel_check.Checked(checked=2, intact=2, requeued=0))
        self.assertEqual(share_tree(self.root), before)
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["placed", "placed"])
        self.assertEqual(self.events("pixel_copy_missing"), [])
        self.assertFalse(self.held())
        self.assertTrue(self.held(ran=False))

    def test_an_always_send_copy_with_an_older_match_is_written_again_and_not_pruned_until_a_later_match(self):
        (item,) = self.placed(always_send=True)
        self.match(item, self.jo_account, at=NOW - 100)
        self.copy_path(self.jo_pixel, item).unlink()
        self.check()
        tended = self.tend(at=NOW + 200)
        self.assertEqual((tended.placed, tended.skipped, tended.pruned), (1, 0, 0))
        self.assertTrue(self.copy_path(self.jo_pixel, item).is_file())
        self.assertEqual(self.tend(at=NOW + 300).pruned, 0)
        self.assertEqual(self.state(), [("placed", NOW + 10, NOW)])
        self.match(item, self.jo_account, at=NOW + 400)
        self.assertEqual(self.tend(at=NOW + 500).pruned, 1)

    def test_a_requeued_copy_confirmed_before_it_was_requeued_is_still_written_again(self):
        (item,) = self.placed()
        self.copy_path(self.jo_pixel, item).unlink()
        self.check()
        self.match(item, self.jo_account, at=NOW + 150)
        self.assertEqual(self.tend(at=NOW + 200).placed, 1)
        self.assertTrue(self.copy_path(self.jo_pixel, item).is_file())

    def test_the_hold_stays_while_the_source_is_gone_or_changed_and_lifts_once_the_copy_is_placed(self):
        (item,) = self.placed()
        original = self.root / item.path
        data = original.read_bytes()
        self.copy_path(self.jo_pixel, item).unlink()
        self.check()
        original.write_bytes(b"changed")
        self.assertEqual(self.tend(at=NOW + 200).failed, 1)
        self.assertTrue(self.held())
        original.unlink()
        self.assertEqual(self.tend(at=NOW + 300).failed, 1)
        self.assertTrue(self.held())
        self.assertEqual(len(self.events("pixel_copy_replacement_pending")), 1)
        self.assertEqual(self.state(), [("queued", NOW + 10, NOW)])
        original.write_bytes(data)
        self.assertEqual(self.tend(at=NOW + 400).placed, 1)
        self.assertFalse(self.held())

    def test_a_copy_that_does_not_read_back_as_recorded_keeps_the_hold(self):
        (item,) = self.placed()
        self.copy_path(self.jo_pixel, item).unlink()
        self.check()
        with mock.patch.object(pixel_folder.paths, "pixel_copy_intact", return_value=False):
            self.assertEqual(self.tend(at=NOW + 200).failed, 1)
        self.assertTrue(self.held())
        self.assertEqual(self.state(), [("queued", NOW + 10, NOW)])

    def test_a_requeued_copy_keeps_its_place_ahead_of_later_copies_and_the_cap_it_fitted_under(self):
        first, second = self.placed(2, cap=250)
        later = self.item(self.jo)
        pixel_folder.queue(self.opened, later, NOW + 50)
        self.assertEqual(self.tend(cap=250, at=NOW + 60).deferred, 1)
        self.copy_path(self.jo_pixel, first).unlink()
        self.check()
        tended = self.tend(cap=150, at=NOW + 200)
        self.assertEqual((tended.placed, tended.deferred), (1, 1))
        self.assertTrue(self.copy_path(self.jo_pixel, first).is_file())
        self.assertFalse(self.copy_path(self.jo_pixel, later).exists())
        self.assertEqual([(c.item_id, c.state, c.queued_at) for c in self.copies(self.jo_pixel)],
                         [(first.id, "placed", NOW), (second.id, "placed", NOW + 1), (later.id, "queued", NOW + 50)])
        self.assertFalse(self.held())

    def test_a_requeued_copy_queued_after_a_deferred_one_is_still_placed(self):
        first, _ = self.placed(2, cap=200)
        self.opened.execute(sql_update(PixelCopy).where(PixelCopy.item_id == first.id).values(queued_at=NOW + 70))
        self.opened.commit()
        earlier = self.item(self.jo)
        pixel_folder.queue(self.opened, earlier, NOW + 60)
        self.opened.execute(sql_update(PixelCopy).where(PixelCopy.item_id == earlier.id).values(bytes=1000))
        self.opened.commit()
        self.copy_path(self.jo_pixel, first).unlink()
        self.check()
        tended = self.tend(cap=200, at=NOW + 200)
        self.assertEqual((tended.placed, tended.deferred), (1, 1))
        self.assertTrue(self.copy_path(self.jo_pixel, first).is_file())
        self.assertFalse(self.held())

    def test_a_copy_awaiting_replacement_keeps_its_room_under_the_cap(self):
        first, second = self.placed(2, cap=200)
        original = self.root / first.path
        data = original.read_bytes()
        self.copy_path(self.jo_pixel, first).unlink()
        original.unlink()
        self.check()
        self.assertEqual(self.tend(cap=200, at=NOW + 200).failed, 1)
        later = self.item(self.jo)
        pixel_folder.queue(self.opened, later, NOW + 250)
        self.assertEqual(self.tend(cap=200, at=NOW + 300).deferred, 1)
        self.assertFalse(self.copy_path(self.jo_pixel, later).exists())
        original.write_bytes(data)
        tended = self.tend(cap=200, at=NOW + 400)
        self.assertEqual((tended.placed, tended.deferred), (1, 1))
        self.assertEqual(pixel_folder.used_bytes(self.opened, self.jo_pixel), 200)
        self.assertEqual(self.tend(cap=200, at=NOW + 500).deferred, 1)
        self.assertFalse(self.copy_path(self.jo_pixel, later).exists())
        self.assertTrue(self.copy_path(self.jo_pixel, second).is_file())

    def test_a_pipe_in_place_of_the_copy_never_blocks_the_check_or_the_tend(self):
        (item,) = self.placed()
        copy = self.copy_path(self.jo_pixel, item)
        copy.unlink()
        os.mkfifo(copy)
        before = share_tree(self.root)
        done = threading.Event()
        found = {}

        def check_then_tend() -> None:
            found["checked"] = self.check()
            found["tended"] = self.tend(at=NOW + 200)
            done.set()
        worker = threading.Thread(target=check_then_tend, daemon=True)
        worker.start()
        finished = done.wait(20)
        if not finished:
            with contextlib.suppress(OSError):
                os.close(os.open(copy, os.O_WRONLY | os.O_NONBLOCK))
        worker.join(20)
        self.assertTrue(finished)
        self.assertEqual(found["checked"].requeued, 1)
        self.assertEqual(found["tended"].failed, 1)
        self.assertEqual(share_tree(self.root), before)
        self.assertTrue(self.held())
        self.assertEqual(len(self.events("pixel_copy_replacement_pending")), 1)

    def test_a_replacement_removed_or_swapped_while_it_is_read_back_keeps_the_hold(self):
        def other_file(path: Path) -> None:
            path.unlink()
            path.write_bytes(b"swapped in")

        def link(path: Path) -> None:
            path.unlink()
            path.symlink_to(self.root / "jo" / "originals" / "2024" / "IMG_0001.HEIC")
        (item,) = self.placed()
        copy = self.copy_path(self.jo_pixel, item)
        real = pixel_folder.paths.fd_sha1
        for name, swap in (("removed", Path.unlink), ("other file", other_file), ("link", link)):
            with self.subTest(name):
                with contextlib.suppress(FileNotFoundError):
                    copy.unlink()
                self.opened.execute(sql_update(PixelCopy).values(state="queued"))
                self.opened.commit()
                calls: list[int] = []

                def swapped_on_read_back(fd: int, calls: list[int] = calls, swap=swap) -> str:
                    digest = real(fd)
                    calls.append(fd)
                    if len(calls) == 2:
                        swap(copy)
                    return digest
                with mock.patch.object(pixel_folder.paths, "fd_sha1", side_effect=swapped_on_read_back):
                    self.assertEqual(self.tend(at=NOW + 200).failed, 1)
                self.assertEqual(len(calls), 2)
                self.assertEqual(self.state(), [("queued", NOW + 10, NOW)])
                self.assertTrue(self.held())

    def assert_one_unreadable_copy_holds_only_its_pixel(self, unreadable):
        first, _ = self.placed(2)
        sams = self.item(self.sam)
        pixel_folder.queue(self.opened, sams, NOW)
        self.tend(at=NOW + 10)
        before = share_tree(self.root)
        with unreadable(self.copy_path(self.jo_pixel, first).name):
            self.assertEqual(self.check(), pixel_check.Checked(checked=3, intact=2, requeued=1))
        self.assertEqual(share_tree(self.root), before)
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["queued", "placed"])
        self.assertTrue(self.held())
        self.assertFalse(pixel_check.held(self.opened, self.sam_pixel, True))
        later = self.item(self.sam)
        pixel_folder.queue(self.opened, later, NOW + 150)
        tended = self.tend(at=NOW + 200)
        self.assertEqual(tended.placed, 2)
        self.assertTrue(self.copy_path(self.sam_pixel, later).is_file())
        self.assertFalse(self.held())

    def test_a_copy_whose_open_is_refused_is_queued_again_and_the_others_carry_on(self):
        real = pixel_folder.paths.open_no_follow

        @contextlib.contextmanager
        def refused(leaf: str):
            def open_refused(name: str, folder: int, flags: int = os.O_RDONLY, mode: int = 0o644) -> int:
                if name == leaf:
                    raise PermissionError(errno.EACCES, "refused")
                return real(name, folder, flags, mode)
            with mock.patch.object(pixel_folder.paths, "open_no_follow", side_effect=open_refused):
                yield
        self.assert_one_unreadable_copy_holds_only_its_pixel(refused)

    def test_a_copy_that_fails_to_read_is_queued_again_and_the_others_carry_on(self):
        real = pixel_folder.paths.fd_sha1

        @contextlib.contextmanager
        def failing(leaf: str):
            calls = []

            def read_fails_once(fd: int) -> str:
                calls.append(fd)
                if len(calls) == 1:
                    raise OSError(errno.EIO, "input/output error")
                return real(fd)
            with mock.patch.object(pixel_folder.paths, "fd_sha1", side_effect=read_fails_once):
                yield
        self.assert_one_unreadable_copy_holds_only_its_pixel(failing)

    def test_a_copy_that_cannot_be_written_back_records_one_pending_event_until_it_is_requeued_again(self):
        (item,) = self.placed()
        original = self.root / item.path
        data = original.read_bytes()
        self.copy_path(self.jo_pixel, item).unlink()
        original.unlink()
        self.check()
        for at in (NOW + 200, NOW + 300, NOW + 400):
            self.assertEqual(self.tend(at=at).failed, 1)
        self.assertEqual(len(self.events("pixel_copy_replacement_pending")), 1)
        original.write_bytes(data)
        self.tend(at=NOW + 500)
        self.copy_path(self.jo_pixel, item).unlink()
        original.unlink()
        self.check(at=NOW + 600)
        self.assertEqual(self.tend(at=NOW + 700).failed, 1)
        self.assertEqual(len(self.events("pixel_copy_replacement_pending")), 2)

    def test_a_copy_that_changed_state_before_its_lock_is_left_alone(self):
        (item,) = self.placed()
        self.copy_path(self.jo_pixel, item).unlink()
        real = pixel_folder.lock_copy

        def pruned_meanwhile(opened, copy_id):
            opened.execute(sql_update(PixelCopy).where(PixelCopy.id == copy_id).values(state="pruned"))
            opened.commit()
            real(opened, copy_id)
        with mock.patch.object(pixel_folder, "lock_copy", side_effect=pruned_meanwhile):
            self.assertEqual(self.check().checked, 0)
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["pruned"])

    def restored_older(self, count: int = 1, always_send: bool = False) -> list:
        items = self.placed(count, always_send=always_send)
        self.opened.execute(sql_update(PixelCopy).values(state="queued", placed_at=None, name=None))
        self.opened.commit()
        return items

    def pixel_folder(self, pixel_id: int | None = None) -> Path:
        return self.root / "_pixels" / str(self.jo_pixel if pixel_id is None else pixel_id)

    def test_a_file_matching_a_queued_copy_is_adopted_with_the_adoption_time_as_its_cutoff(self):
        (item,) = self.restored_older(always_send=True)
        self.match(item, self.jo_account, at=NOW - 100)
        before = share_tree(self.root)
        placed_copies = pixel_check.PlacedCopyCheck()
        self.assertEqual(placed_copies.run(self.opened, self.photos, NOW + 100), pixel_check.Checked(adopted=1))
        self.assertEqual(share_tree(self.root), before)
        self.assertEqual([(c.state, c.placed_at, c.name) for c in self.copies(self.jo_pixel)], [("placed", NOW + 100, f"2024/{Path(item.path).name}")])
        self.assertEqual(self.events("pixel_copy_adopted"), [f"copy {self.copies(self.jo_pixel)[0].id}"])
        self.assertEqual(self.events(pixel_check.UNACCOUNTED), [])
        self.assertFalse(placed_copies.held(self.opened, self.jo_pixel))
        self.assertFalse(placed_copies.due(self.opened, self.photos, NOW + 150))
        tended = self.tend(at=NOW + 200)
        self.assertEqual((tended.placed, tended.skipped, tended.pruned), (0, 0, 0))
        self.assertEqual(share_tree(self.root), before)
        self.assertEqual(self.check(NOW + 300), pixel_check.Checked(checked=1, intact=1))
        self.match(item, self.jo_account, at=NOW + 400)
        self.assertEqual(self.tend(at=NOW + 500).pruned, 1)
        self.assertFalse(self.copy_path(self.jo_pixel, item).exists())

    def test_an_adopted_copy_counts_under_the_cap(self):
        self.restored_older(2)
        self.assertEqual(self.check().adopted, 2)
        self.assertEqual(pixel_folder.used_bytes(self.opened, self.jo_pixel), 200)
        later = self.item(self.jo)
        pixel_folder.queue(self.opened, later, NOW + 150)
        self.assertEqual(self.tend(cap=250, at=NOW + 200).deferred, 1)

    def strays(self) -> list[Path]:
        folder = self.pixel_folder()
        made = [folder / "notes.txt", folder / "jo" / "2024" / "stray.HEIC", folder / "jo" / ".stignore", folder / "elsewhere" / "deep" / "x.jpg"]
        for each in made:
            each.parent.mkdir(parents=True, exist_ok=True)
            each.write_bytes(b"not a copy Darkroom knows")
        return made

    def test_a_file_matching_nothing_holds_the_pixel_untouched_until_it_is_removed_by_hand(self):
        self.placed()
        made = self.strays()
        before = share_tree(self.root)
        placed_copies = pixel_check.PlacedCopyCheck()
        for at in (NOW + 100, NOW + 200):
            self.assertEqual(placed_copies.run(self.opened, self.photos, at), pixel_check.Checked(checked=1, intact=1, unaccounted={self.jo_pixel: 4}))
            self.assertEqual(share_tree(self.root), before)
            self.assertTrue(placed_copies.held(self.opened, self.jo_pixel))
            self.assertFalse(placed_copies.held(self.opened, self.sam_pixel))
            self.assertEqual(placed_copies.held_pixels(self.opened), [self.jo_pixel])
        self.assertEqual(self.events(pixel_check.UNACCOUNTED), ["files 4"])
        for each in made:
            each.unlink()
        self.assertTrue(placed_copies.due(self.opened, self.photos, NOW + 300))
        self.assertEqual(placed_copies.run(self.opened, self.photos, NOW + 300), pixel_check.Checked(checked=1, intact=1))
        self.assertFalse(placed_copies.held(self.opened, self.jo_pixel))
        self.assertFalse(placed_copies.due(self.opened, self.photos, NOW + 400))
        self.assertEqual(self.events(pixel_check.UNACCOUNTED), ["files 4", "files 0"])

    def test_a_narrowed_run_for_another_pixel_keeps_the_stray_files_hold_and_its_folder_unshared(self):
        own, jo_device, sam_device = (syncthing.device_id_of_certificate(f"made-up certificate of {name} in the narrowed check test".encode())
                                      for name in ("darkroom", "jo's pixel", "sam's pixel"))
        fake = FakeSyncthing(self, "narrowed-check-key", own)
        client = syncthing.Client(fake.url, "narrowed-check-key", timeout=5.0)
        self.opened.get(Pixel, self.jo_pixel).syncthing_device_id = jo_device
        self.opened.get(Pixel, self.sam_pixel).syncthing_device_id = sam_device
        self.opened.commit()
        self.placed()
        theirs = self.item(self.sam)
        pixel_folder.queue(self.opened, theirs, NOW)
        self.tend(at=NOW + 20)
        self.strays()
        placed_copies = pixel_check.PlacedCopyCheck()
        self.assertEqual(placed_copies.run(self.opened, self.photos, NOW + 100).unaccounted, {self.jo_pixel: 4})
        listed = placed_copies.listed[self.jo_pixel]
        self.copy_path(self.sam_pixel, theirs).unlink()
        self.assertEqual(placed_copies.run(self.opened, self.photos, NOW + 101).requeued, 1)
        self.assertEqual(placed_copies.scope(self.opened, self.photos, NOW + 200), frozenset({self.sam_pixel}))
        narrowed = placed_copies.run(self.opened, self.photos, NOW + 200)
        self.assertEqual(narrowed.unaccounted, {})
        self.assertTrue(placed_copies.held(self.opened, self.jo_pixel))
        self.assertEqual(placed_copies.unaccounted, {self.jo_pixel: 4})
        self.assertEqual(placed_copies.listed, {self.jo_pixel: listed})
        outcome = transport.reconcile(self.opened, client, self.photos, lambda pixel_id: placed_copies.held(self.opened, pixel_id), None, NOW + 201)
        self.assertIsNone(outcome.failure)
        self.assertNotIn(self.jo_pixel, outcome.resumed)
        self.assertNotIn(transport.folder_of(self.jo_pixel), fake.folders)

    def test_files_matching_nothing_are_rehashed_at_most_daily_until_the_folder_changes_and_hold_the_pixel_throughout(self):
        self.placed()
        made = self.strays()
        placed_copies = pixel_check.PlacedCopyCheck()
        self.assertTrue(placed_copies.due(self.opened, self.photos, NOW + 100))
        self.assertEqual(placed_copies.run(self.opened, self.photos, NOW + 100).unaccounted, {self.jo_pixel: 4})
        day = pixel_check.RECHECK_SECONDS
        for at in (NOW + 100, NOW + 3700, NOW + 100 + day - 1):
            with self.subTest(at=at):
                self.assertFalse(placed_copies.due(self.opened, self.photos, at))
                self.assertTrue(placed_copies.held(self.opened, self.jo_pixel))
                self.assertEqual(placed_copies.held_pixels(self.opened), [self.jo_pixel])
        self.assertTrue(placed_copies.due(self.opened, self.photos, NOW + 100 + day))
        self.assertTrue(placed_copies.due(self.opened, self.photos, NOW + 99))
        (self.pixel_folder() / "jo" / "2024" / "another.HEIC").write_bytes(b"not a copy Darkroom knows")
        self.assertTrue(placed_copies.due(self.opened, self.photos, NOW + 200))
        self.assertEqual(placed_copies.run(self.opened, self.photos, NOW + 200).unaccounted, {self.jo_pixel: 5})
        self.assertFalse(placed_copies.due(self.opened, self.photos, NOW + 300))
        made[0].unlink()
        self.assertTrue(placed_copies.due(self.opened, self.photos, NOW + 300))
        self.assertTrue(placed_copies.held(self.opened, self.jo_pixel))
        self.assertEqual(placed_copies.run(self.opened, self.photos, NOW + 300).unaccounted, {self.jo_pixel: 4})
        self.assertTrue(placed_copies.held(self.opened, self.jo_pixel))
        self.opened.execute(sql_update(PixelCopy).values(state="queued"))
        self.opened.commit()
        self.assertTrue(placed_copies.due(self.opened, self.photos, NOW + 400))

    def test_the_control_entries_are_never_counted(self):
        self.placed()
        folder = self.pixel_folder()
        (folder / ".stignore").write_text("#include .stignore\n")
        (folder / ".stfolder").mkdir()
        (folder / ".stfolder" / "syncthing-folder-1a2b.txt").write_text("marker")
        self.assertEqual(self.check(), pixel_check.Checked(checked=1, intact=1))
        self.assertFalse(pixel_check.PlacedCopyCheck(ran=True, proven={self.jo_pixel}).held(self.opened, self.jo_pixel))

    def test_a_changed_file_at_a_queued_copys_name_is_not_adopted_and_holds_the_pixel(self):
        def changed(path: Path) -> None:
            path.write_bytes(b"changed")

        def hard_linked(path: Path) -> None:
            os.link(path, self.root / "jo" / "elsewhere")

        def linked(path: Path) -> None:
            path.unlink()
            path.symlink_to(self.root / "jo" / "originals" / "2024" / "IMG_0001.HEIC")

        def piped(path: Path) -> None:
            path.unlink()
            os.mkfifo(path)
        for name, damage in (("changed", changed), ("hard link", hard_linked), ("link", linked), ("pipe", piped)):
            with self.subTest(name):
                (item,) = self.restored_older()
                damage(self.copy_path(self.jo_pixel, item))
                before = share_tree(self.root)
                self.assertEqual(self.check(), pixel_check.Checked(unaccounted={self.jo_pixel: 1}))
                self.assertEqual(share_tree(self.root), before)
                self.assertEqual(self.state()[-1][:2], ("queued", None))
                self.assertEqual(self.events("pixel_copy_adopted"), [])
                shutil.rmtree(self.pixel_folder())
                with contextlib.suppress(FileNotFoundError):
                    (self.root / "jo" / "elsewhere").unlink()
                self.opened.execute(sql_update(PixelCopy).values(state="pruned"))
                self.opened.commit()

    def test_a_file_swapped_while_it_is_hashed_is_not_adopted(self):
        (item,) = self.restored_older()
        copy = self.copy_path(self.jo_pixel, item)
        real = pixel_folder.paths.fd_sha1

        def swapped(fd: int) -> str:
            digest = real(fd)
            data = copy.read_bytes()
            copy.unlink()
            copy.write_bytes(data)
            return digest
        with mock.patch.object(pixel_folder.paths, "fd_sha1", side_effect=swapped):
            self.assertEqual(self.check(), pixel_check.Checked(unaccounted={self.jo_pixel: 1}))
        self.assertEqual(self.state(), [("queued", None, NOW)])
        self.assertEqual(self.check().adopted, 1)

    def test_a_copy_that_changed_before_its_adoption_lock_is_left_alone(self):
        self.restored_older()
        real = pixel_folder.lock_copy

        def placed_meanwhile(opened, copy_id):
            opened.execute(sql_update(PixelCopy).where(PixelCopy.id == copy_id).values(sha1="0" * 40))
            opened.commit()
            real(opened, copy_id)
        with mock.patch.object(pixel_folder, "lock_copy", side_effect=placed_meanwhile):
            self.assertEqual(self.check(), pixel_check.Checked(unaccounted={self.jo_pixel: 1}))
        self.assertEqual(self.state(), [("queued", None, NOW)])

    def test_a_copy_whose_item_moved_or_whose_pixel_no_longer_serves_the_person_is_not_adopted(self):
        (item,) = self.restored_older()
        with mock.patch.object(pixel_folder, "serves", return_value=False):
            self.assertEqual(self.check().unaccounted, {self.jo_pixel: 1})
        item.sha1 = "0" * 40
        self.opened.commit()
        self.assertEqual(self.check().unaccounted, {self.jo_pixel: 1})
        self.assertEqual(self.state(), [("queued", None, NOW)])

    def test_a_file_that_cannot_be_read_stays_unaccounted_and_the_others_are_still_adopted(self):
        first, _ = self.restored_older(2)
        leaf = self.copy_path(self.jo_pixel, first).name
        real = pixel_folder.paths.open_no_follow

        def open_refused(name: str, folder: int, flags: int = os.O_RDONLY, mode: int = 0o644) -> int:
            if name == leaf:
                raise PermissionError(errno.EACCES, "refused")
            return real(name, folder, flags, mode)
        with mock.patch.object(pixel_folder.paths, "open_no_follow", side_effect=open_refused):
            self.assertEqual(self.check(), pixel_check.Checked(adopted=1, unaccounted={self.jo_pixel: 1}))
        self.assertEqual([c.state for c in self.copies(self.jo_pixel)], ["queued", "placed"])

    def test_an_unreadable_or_linked_pixel_folder_holds_the_pixel(self):
        self.placed()
        sams = self.pixel_folder(self.sam_pixel)
        sams.symlink_to(self.root / "jo" / "originals")
        with mock.patch.object(pixel_folder.paths.os, "listdir", side_effect=OSError(errno.EIO, "input/output error")):
            self.assertEqual(self.check().unaccounted, {self.jo_pixel: 1, self.sam_pixel: 1})
        self.assertEqual(self.check().unaccounted, {self.sam_pixel: 1})

    def test_no_name_of_an_unaccounted_file_reaches_an_event_or_the_database(self):
        canary = "canary-stray-HEIC-5d2e9a71"
        self.placed()
        (self.pixel_folder() / "jo" / "2024" / f"{canary}.HEIC").write_bytes(b"made up")
        (self.pixel_folder() / canary).mkdir()
        (self.pixel_folder() / canary / "a.jpg").write_bytes(b"made up too")
        with no_leaks(self, canary, database=self.opened.get_bind()):
            checked = self.check()
        self.assertEqual(checked.unaccounted, {self.jo_pixel: 2})
        self.assertEqual(self.events(pixel_check.UNACCOUNTED), ["files 2"])


    def test_a_copy_lost_from_a_pixel_that_holds_nothing_is_noticed_by_the_daily_full_run(self):
        (item,) = self.placed()
        placed_copies = pixel_check.PlacedCopyCheck()
        self.assertEqual(placed_copies.run(self.opened, self.photos, NOW + 100), pixel_check.Checked(checked=1, intact=1))
        self.assertEqual(placed_copies.held_pixels(self.opened), [])
        self.copy_path(self.jo_pixel, item).unlink()
        day = pixel_check.RECHECK_SECONDS
        for at in (NOW + 100, NOW + 3700, NOW + 100 + day - 1):
            with self.subTest(at=at):
                self.assertFalse(placed_copies.due(self.opened, self.photos, at))
                self.assertFalse(placed_copies.held(self.opened, self.jo_pixel))
        self.assertTrue(placed_copies.due(self.opened, self.photos, NOW + 100 + day))
        self.assertEqual(placed_copies.scope(self.opened, self.photos, NOW + 100 + day), None)
        self.assertEqual(placed_copies.run(self.opened, self.photos, NOW + 100 + day), pixel_check.Checked(checked=1, intact=0, requeued=1))
        self.assertEqual(placed_copies.ran_at, NOW + 100 + day)
        self.assertTrue(placed_copies.held(self.opened, self.jo_pixel))
        self.assertEqual(self.events("pixel_copy_missing"), [f"copy {self.copies(self.jo_pixel)[0].id}"])

    def test_the_check_object_holds_every_pixel_until_it_has_run(self):
        self.placed()
        placed_copies = pixel_check.PlacedCopyCheck()
        self.assertTrue(placed_copies.due(self.opened, self.photos, NOW + 200))
        self.assertTrue(placed_copies.held(self.opened, self.sam_pixel))
        self.assertEqual(placed_copies.run(self.opened, self.photos, NOW + 100).intact, 1)
        self.assertFalse(placed_copies.due(self.opened, self.photos, NOW + 200))
        self.assertFalse(placed_copies.held(self.opened, self.jo_pixel))
        self.opened.execute(sql_update(PixelCopy).values(state="queued"))
        self.opened.commit()
        self.assertTrue(placed_copies.due(self.opened, self.photos, NOW + 200))
        self.assertEqual(pixel_check.replacing_pixels(self.opened), [self.jo_pixel])
        self.assertTrue(placed_copies.held(self.opened, self.jo_pixel))
        self.assertFalse(placed_copies.held(self.opened, self.sam_pixel))


class ResumableCheckTests(unittest.TestCase):
    setUp = test_pixel_folder.PixelFolderTests.setUp
    account = test_pixel_folder.PixelFolderTests.account
    item = test_pixel_folder.PixelFolderTests.item
    copies = test_pixel_folder.PixelFolderTests.copies
    copy_path = test_pixel_folder.PixelFolderTests.copy_path
    tend = test_pixel_folder.PixelFolderTests.tend
    placed = PlacedCopyCheckTests.placed

    @contextlib.contextmanager
    def busy_at(self, hash_number: int):
        self.opened.commit()
        engine = self.opened.get_bind()
        busy = Session(impatient_engine(self, engine, 0.1), expire_on_commit=False)
        self.addCleanup(busy.close)
        holder = contextlib.ExitStack()
        self.addCleanup(holder.close)
        real, calls = pixel_check.proof_of, []

        def hashed(*args):
            calls.append(args)
            if len(calls) == hash_number:
                holder.enter_context(another_writer_holds_the_lock(engine))
            return real(*args)

        with mock.patch.object(pixel_check, "proof_of", hashed):
            yield busy
        holder.close()
        busy.close()

    def proofs(self, pixel_id: int) -> list[float | None]:
        self.opened.commit()
        return [copy.checked_at for copy in self.copies(pixel_id)]

    def hashes(self):
        return mock.patch.object(paths, "pixel_copy_proof", wraps=paths.pixel_copy_proof)

    def progress(self, pixel_id: int) -> tuple[float | None, int | None, int | None] | None:
        self.opened.commit()
        row = self.opened.get(PixelTransport, pixel_id, populate_existing=True)
        return None if row is None else (row.checking_since, row.checked_copies, row.copies_to_check)

    def test_a_busy_write_lock_stops_the_check_cleanly_keeps_what_it_proved_and_the_next_run_resumes(self):
        self.placed(3)
        placed_copies = pixel_check.PlacedCopyCheck()
        with self.busy_at(2) as busy:
            stopped = placed_copies.run(busy, self.photos, NOW + 100)
        self.assertTrue(stopped.stopped)
        self.assertEqual((stopped.checked, stopped.intact, stopped.requeued, stopped.hashed, stopped.total), (1, 1, 0, 2, 3))
        self.assertEqual(self.proofs(self.jo_pixel), [NOW + 100, None, None])
        self.assertEqual([copy.state for copy in self.copies(self.jo_pixel)], ["placed"] * 3)
        self.assertFalse(placed_copies.ran)
        self.assertTrue(placed_copies.held(self.opened, self.jo_pixel))
        self.assertTrue(placed_copies.due(self.opened, self.photos, NOW + 160))
        with self.hashes() as hashing:
            resumed = placed_copies.run(self.opened, self.photos, NOW + 160)
        self.assertFalse(resumed.stopped)
        self.assertEqual((resumed.checked, resumed.intact, resumed.hashed, hashing.call_count), (3, 3, 2, 2))
        self.assertEqual(self.proofs(self.jo_pixel), [NOW + 100, NOW + 160, NOW + 160])
        self.assertTrue(placed_copies.ran)
        self.assertEqual(placed_copies.ran_at, NOW + 100)
        self.assertFalse(placed_copies.held(self.opened, self.jo_pixel))
        self.assertFalse(placed_copies.due(self.opened, self.photos, NOW + 200))

    def test_a_restart_part_way_through_resumes_and_hashes_only_what_was_not_yet_proven(self):
        self.placed(3)
        with self.busy_at(3) as busy:
            self.assertTrue(pixel_check.PlacedCopyCheck().run(busy, self.photos, NOW + 100).stopped)
        self.assertEqual(self.proofs(self.jo_pixel), [NOW + 100, NOW + 100, None])
        after_restart = pixel_check.PlacedCopyCheck()
        self.assertTrue(after_restart.held(self.opened, self.jo_pixel))
        with self.hashes() as hashing:
            checked = after_restart.run(self.opened, self.photos, NOW + 3600)
        self.assertEqual(checked, pixel_check.Checked(checked=3, intact=3))
        self.assertEqual((checked.hashed, hashing.call_count, checked.stopped), (1, 1, False))
        self.assertEqual(self.proofs(self.jo_pixel), [NOW + 100, NOW + 100, NOW + 3600])
        self.assertFalse(after_restart.held(self.opened, self.jo_pixel))
        self.assertEqual(after_restart.ran_at, NOW + 100)
        self.assertTrue(after_restart.due(self.opened, self.photos, NOW + 100 + pixel_check.RECHECK_SECONDS))

    def test_a_changed_file_is_hashed_again_even_with_a_recent_proof_and_a_damaged_one_is_requeued(self):
        first, second = self.placed(2)
        pixel_check.PlacedCopyCheck().run(self.opened, self.photos, NOW + 100)
        with self.hashes() as hashing:
            self.assertEqual(pixel_check.PlacedCopyCheck().run(self.opened, self.photos, NOW + 200), pixel_check.Checked(checked=2, intact=2))
        self.assertEqual(hashing.call_count, 0)
        same = self.copy_path(self.jo_pixel, first)
        same.write_bytes(same.read_bytes())
        with self.hashes() as hashing:
            self.assertEqual(pixel_check.PlacedCopyCheck().run(self.opened, self.photos, NOW + 300), pixel_check.Checked(checked=2, intact=2))
        self.assertEqual(hashing.call_count, 1)
        self.assertEqual(self.proofs(self.jo_pixel), [NOW + 300, NOW + 100])
        damaged = self.copy_path(self.jo_pixel, second)
        before = damaged.stat()
        damaged.write_bytes(b"x" * before.st_size)
        os.utime(damaged, ns=(before.st_atime_ns, before.st_mtime_ns))
        placed_copies = pixel_check.PlacedCopyCheck()
        with self.hashes() as hashing:
            self.assertEqual(placed_copies.run(self.opened, self.photos, NOW + 400), pixel_check.Checked(checked=2, intact=1, requeued=1))
        self.assertEqual(hashing.call_count, 1)
        self.assertEqual([(copy.state, copy.checked_at, copy.checked_identity) for copy in self.copies(self.jo_pixel)][1], ("queued", None, None))
        self.assertTrue(placed_copies.held(self.opened, self.jo_pixel))

    def test_a_swapped_or_linked_file_and_a_proof_too_old_from_the_future_or_from_before_a_share_problem_are_hashed_again(self):
        first, second = self.placed(2)
        pixel_check.PlacedCopyCheck().run(self.opened, self.photos, NOW + 100)
        swapped = self.copy_path(self.jo_pixel, first)
        copied = swapped.with_name("copy")
        shutil.copy2(swapped, copied)
        copied.replace(swapped)
        for case, placed_copies, at, hashed in (("swapped", pixel_check.PlacedCopyCheck(), NOW + 200, 1),
                                                ("too old", pixel_check.PlacedCopyCheck(), NOW + 201 + pixel_check.RECHECK_SECONDS, 2),
                                                ("future", pixel_check.PlacedCopyCheck(), NOW + 99, 2),
                                                ("share problem", pixel_check.PlacedCopyCheck(not_before=NOW + 250), NOW + 300, 2)):
            with self.subTest(case=case), self.hashes() as hashing:
                if case in ("too old", "future"):
                    self.opened.execute(sql_update(PixelCopy).values(checked_at=NOW + 200))
                    self.opened.commit()
                checked = placed_copies.run(self.opened, self.photos, at)
                self.assertEqual((checked.checked, checked.intact, hashing.call_count), (2, 2, hashed))
        linked = self.copy_path(self.jo_pixel, second)
        target = linked.with_name("target")
        linked.replace(target)
        linked.symlink_to(target.name)
        placed_copies = pixel_check.PlacedCopyCheck()
        self.assertEqual(placed_copies.run(self.opened, self.photos, NOW + 310), pixel_check.Checked(checked=2, intact=1, requeued=1, unaccounted={self.jo_pixel: 1}))

    def test_the_daily_recheck_hashes_every_copy_again_and_keeps_the_folder_shared_while_it_runs(self):
        self.placed(2)
        placed_copies = pixel_check.PlacedCopyCheck()
        placed_copies.run(self.opened, self.photos, NOW + 100)
        day = NOW + 100 + pixel_check.RECHECK_SECONDS
        self.assertTrue(placed_copies.due(self.opened, self.photos, day))
        with self.busy_at(2) as busy:
            self.assertTrue(placed_copies.run(busy, self.photos, day).stopped)
        self.assertFalse(placed_copies.held(self.opened, self.jo_pixel))
        self.assertIsNone(self.progress(self.jo_pixel)[0])
        with self.hashes() as hashing:
            placed_copies.run(self.opened, self.photos, day + 60)
        self.assertEqual(hashing.call_count, 1)
        self.assertEqual(self.proofs(self.jo_pixel), [day, day + 60])
        self.assertEqual(placed_copies.ran_at, day)

    def test_another_writer_gets_through_while_a_copy_is_hashed_or_its_identity_read(self):
        self.placed(2)
        self.opened.commit()
        engine = self.opened.get_bind()
        with writers_during(self, engine, paths, "pixel_copy_proof") as seen:
            pixel_check.PlacedCopyCheck().run(self.opened, self.photos, NOW + 100)
        self.assertEqual(seen, ["committed", "committed"])
        with writers_during(self, engine, paths, "pixel_copy_identity") as seen:
            pixel_check.PlacedCopyCheck().run(self.opened, self.photos, NOW + 200)
        self.assertEqual(seen, ["committed", "committed"])

    def test_a_pixel_whose_copies_are_proven_is_shared_while_another_is_still_being_checked(self):
        own, jo_device, sam_device = (syncthing.device_id_of_certificate(f"made-up certificate of {name} in the per-pixel check test".encode())
                                      for name in ("darkroom", "jo's pixel", "sam's pixel"))
        fake = FakeSyncthing(self, "per-pixel-check-key", own)
        client = syncthing.Client(fake.url, "per-pixel-check-key", timeout=5.0)
        self.opened.get(Pixel, self.jo_pixel).syncthing_device_id = jo_device
        self.opened.get(Pixel, self.sam_pixel).syncthing_device_id = sam_device
        self.opened.commit()
        self.placed()
        pixel_folder.queue(self.opened, self.item(self.sam), NOW)
        self.tend(at=NOW + 20)
        placed_copies = pixel_check.PlacedCopyCheck()

        def reconcile(at: float) -> transport.Outcome:
            return transport.reconcile(self.opened, client, self.photos, lambda pixel_id: placed_copies.held(self.opened, pixel_id), None, at,
                                       proven=lambda pixel_id: not placed_copies.checking(pixel_id))

        self.assertEqual(reconcile(NOW + 50).resumed, set())
        with self.busy_at(2) as busy:
            self.assertTrue(placed_copies.run(busy, self.photos, NOW + 100).stopped)
        self.assertFalse(placed_copies.held(self.opened, self.jo_pixel))
        self.assertTrue(placed_copies.held(self.opened, self.sam_pixel))
        self.assertEqual(reconcile(NOW + 101).resumed, {self.jo_pixel})
        self.assertFalse(fake.folders[transport.folder_of(self.jo_pixel)]["paused"])
        self.assertNotIn(self.sam_pixel, reconcile(NOW + 102).resumed)
        self.assertEqual((self.opened.get(PixelTransport, self.jo_pixel).error, self.opened.get(PixelTransport, self.sam_pixel).error), (None, transport.CHECKING))
        shown = transport_status.overview(self.opened, NOW + 103).pixels
        self.assertEqual((shown[self.sam_pixel].state, shown[self.sam_pixel].checking_since, shown[self.sam_pixel].checked_copies,
                          shown[self.sam_pixel].copies_to_check), ("checking", NOW + 100, 0, 1))
        self.assertEqual(shown[self.sam_pixel].as_dict(self.sam_pixel, "Pixel")["copies_to_check"], 1)
        placed_copies.run(self.opened, self.photos, NOW + 160)
        self.assertEqual(reconcile(NOW + 161).resumed, {self.jo_pixel, self.sam_pixel})
        self.assertIsNone(self.opened.get(PixelTransport, self.sam_pixel).error)
        self.assertEqual(self.progress(self.sam_pixel), (None, None, None))

    def test_the_progress_of_a_pixel_being_checked_is_kept_across_a_restart_and_cleared_once_it_is_proven(self):
        self.placed(3)
        with mock.patch.object(pixel_check, "PROGRESS_EVERY", 1):
            with self.busy_at(3) as busy:
                pixel_check.PlacedCopyCheck().run(busy, self.photos, NOW + 100)
            self.assertEqual(self.progress(self.jo_pixel), (NOW + 100, 2, 3))
            self.assertEqual(self.progress(self.sam_pixel), None)
            seen = []
            real = pixel_check.note_progress
            with mock.patch.object(pixel_check, "note_progress", side_effect=lambda *a: seen.append(a[1:]) or real(*a)):
                pixel_check.PlacedCopyCheck().run(self.opened, self.photos, NOW + 3600)
        self.assertEqual(seen, [(self.jo_pixel, 0, 3, NOW + 3600), (self.jo_pixel, 1, 3, NOW + 3600), (self.jo_pixel, 2, 3, NOW + 3600),
                                (self.sam_pixel, 0, 0, NOW + 3600)])
        self.assertEqual(self.progress(self.jo_pixel), (None, None, None))
        self.assertEqual(self.progress(self.sam_pixel), (None, None, None))

    def test_a_pixel_added_after_a_completed_pass_is_held_as_checking_until_the_next_narrowed_run_proves_it(self):
        own, jo_device, *new_devices = (syncthing.device_id_of_certificate(f"made-up certificate of {name} in the added pixel test".encode())
                                        for name in ("darkroom", "jo's pixel", "the new pixel", "the pixel with strays"))
        fake = FakeSyncthing(self, "added-pixel-key", own)
        client = syncthing.Client(fake.url, "added-pixel-key", timeout=5.0)
        self.opened.get(Pixel, self.jo_pixel).syncthing_device_id = jo_device
        self.opened.commit()
        self.placed()
        placed_copies = pixel_check.PlacedCopyCheck()
        placed_copies.run(self.opened, self.photos, NOW + 100)
        self.assertTrue(placed_copies.ran)

        def reconcile(at: float) -> transport.Outcome:
            return transport.reconcile(self.opened, client, self.photos, lambda pixel_id: placed_copies.held(self.opened, pixel_id), None, at,
                                       proven=lambda pixel_id: not placed_copies.checking(pixel_id))

        for strays in (False, True):
            with self.subTest(strays=strays):
                _, added = self.account(f"new-{strays}@x.test", self.jo, (self.jo,))
                self.opened.get(Pixel, added).syncthing_device_id = new_devices[strays]
                self.opened.commit()
                if strays:
                    (self.root / "_pixels" / str(added) / "jo").mkdir(parents=True)
                    (self.root / "_pixels" / str(added) / "jo" / "stray.jpg").write_bytes(b"made up")
                self.assertTrue(placed_copies.held(self.opened, added))
                self.assertEqual(placed_copies.scope(self.opened, self.photos, NOW + 200), frozenset({added}))
                self.assertTrue(placed_copies.due(self.opened, self.photos, NOW + 200))
                self.assertNotIn(added, reconcile(NOW + 201).resumed)
                self.assertEqual(self.opened.get(PixelTransport, added).error, transport.CHECKING)
                with self.hashes() as hashing:
                    checked = placed_copies.run(self.opened, self.photos, NOW + 300)
                self.assertEqual((checked.checked, hashing.call_count), (0, 0))
                self.assertFalse(placed_copies.checking(added))
                if strays:
                    self.assertTrue(placed_copies.held(self.opened, added))
                    self.assertNotIn(added, reconcile(NOW + 301).resumed)
                    self.assertEqual(self.opened.get(PixelTransport, added).error, transport.HELD)
                else:
                    self.assertFalse(placed_copies.held(self.opened, added))
                    self.assertIn(added, reconcile(NOW + 301).resumed)
                    self.assertIsNone(self.opened.get(PixelTransport, added).error)
                self.assertIn(self.jo_pixel, reconcile(NOW + 302).resumed)

    def test_a_check_that_fails_for_another_reason_than_a_busy_lock_still_fails(self):
        from sqlalchemy.exc import OperationalError
        import sqlite3

        self.placed()
        failure = OperationalError("UPDATE", {}, sqlite3.OperationalError("disk I/O error"))
        with mock.patch.object(pixel_folder, "lock_copy", side_effect=failure), self.assertRaises(OperationalError):
            pixel_check.PlacedCopyCheck().run(self.opened, self.photos, NOW + 100)


class RestartTests(unittest.TestCase):
    def setUp(self):
        import tempfile

        from darkroom import config
        from darkroom.storage.models import GoogleAccount, MediaItem, PixelPerson
        from tests.shared import add_person, bound_share, own_database

        self.engine = own_database(self)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.settings = config.Settings(**{**config.load().__dict__, "photos_root": self.root, "pixel_folder_cap_gb": 1})
        (self.root / "jo/originals").mkdir(parents=True)
        (self.root / "_pixels").mkdir()
        with Session(self.engine, expire_on_commit=False) as opened:
            person = self.person = add_person(opened, "jo")
            account = GoogleAccount(email="jo@x.test", default_person_id=person, created=1.0)
            opened.add(account)
            opened.flush()
            self.pixel = Pixel(name="Pixel", google_account_id=account.id, created=1.0)
            opened.add(self.pixel)
            opened.flush()
            opened.add(PixelPerson(pixel_id=self.pixel.id, person_id=person))
            for number in range(3):
                data = f"photo {number}".encode()
                (self.root / f"jo/originals/{number}.jpg").write_bytes(data)
                copy = self.root / f"_pixels/{self.pixel.id}/jo/{number}.jpg"
                copy.parent.mkdir(parents=True, exist_ok=True)
                copy.write_bytes(data)
                digest = hashlib.sha1(data, usedforsecurity=False).hexdigest()
                item = MediaItem(person_id=person, source="phone", path=f"jo/originals/{number}.jpg", sha1=digest, bytes=len(data), indexed_at=1.0)
                opened.add(item)
                opened.flush()
                opened.add(PixelCopy(pixel_id=self.pixel.id, item_id=item.id, person_id=person, state="placed", name=f"{number}.jpg", bytes=len(data),
                                     sha1=digest, queued_at=1.0, placed_at=2.0))
            opened.commit()
        bound_share(self.engine, self.root)

    def started(self, engine=None):
        from darkroom.server import jobs

        return jobs.build(self.settings, engine or self.engine)

    def tend(self, scheduler, at: float) -> int:
        with mock.patch.object(paths, "pixel_copy_proof", wraps=paths.pixel_copy_proof) as hashing:
            scheduler.run_one("pixels.tend", at)
        return hashing.call_count

    def held(self, scheduler, pixel_id: int | None = None) -> bool:
        with Session(self.engine) as opened:
            return scheduler.placed_copies.held(opened, self.pixel.id if pixel_id is None else pixel_id)

    def test_a_restart_with_an_unchanged_share_trusts_the_proofs_the_last_process_kept(self):
        first = self.started()
        self.assertEqual(self.tend(first, 1000.0), 3)
        self.assertFalse(self.held(first))
        after_restart = self.started()
        self.assertTrue(self.held(after_restart))
        self.assertEqual(self.tend(after_restart, 4600.0), 0)
        self.assertFalse(self.held(after_restart))

    def test_a_tend_stopped_by_a_busy_lock_and_then_a_restart_hashes_only_the_copies_not_yet_proven(self):
        from tests.shared import another_writer_holds_the_lock

        holder = contextlib.ExitStack()
        self.addCleanup(holder.close)
        real, calls = pixel_check.proof_of, []

        def hashed(*args):
            calls.append(args)
            if len(calls) == 2:
                holder.enter_context(another_writer_holds_the_lock(self.engine))
            return real(*args)

        busy = impatient_engine(self, self.engine, 0.1)
        first = self.started(busy)
        real_check = pixel_check.check

        def checked_then_released(*args):
            try:
                return real_check(*args)
            finally:
                holder.close()

        with mock.patch.object(pixel_check, "proof_of", hashed), mock.patch.object(pixel_check, "check", checked_then_released):
            first.run_one("pixels.tend", 1000.0)
        self.assertTrue(self.held(first))
        with Session(self.engine) as opened:
            self.assertEqual([copy.checked_at for copy in opened.query(PixelCopy).order_by(PixelCopy.id)], [1000.0, None, None])
        after_restart = self.started()
        self.assertEqual(self.tend(after_restart, 4600.0), 2)
        self.assertFalse(self.held(after_restart))

    def test_a_share_bound_again_or_failing_since_the_proofs_were_made_is_hashed_again_after_a_restart(self):
        from darkroom.storage import share, stored_settings

        first = self.started()
        self.assertEqual(self.tend(first, 1000.0), 3)
        with Session(self.engine) as opened:
            stored_settings.record_share(opened, "b" * 32, 2000.0)
            opened.commit()
        (self.root / share.SHARE_SENTINEL_FILE).unlink()
        share.write_sentinel(self.root, share.sentinel_content("b" * 32))
        self.assertEqual(self.tend(self.started(), 4600.0), 3)
        sentinel = share.read_sentinel(self.root)
        (self.root / share.SHARE_SENTINEL_FILE).unlink()
        failing = self.started()
        failing.run_one("pixels.tend", 8200.0)
        self.assertEqual(self.tend(failing, 8200.0), 0)
        share.write_sentinel(self.root, sentinel)
        self.assertEqual(self.tend(self.started(), 11800.0), 3)
        self.assertEqual(self.tend(self.started(), 15400.0), 0)

    def test_a_share_failure_or_a_rebind_while_running_makes_the_next_tend_hash_unchanged_copies_again(self):
        from darkroom.storage import share, stored_settings

        running = self.started()
        self.assertEqual(self.tend(running, 1000.0), 3)
        sentinel = share.read_sentinel(self.root)
        (self.root / share.SHARE_SENTINEL_FILE).unlink()
        self.assertEqual(self.tend(running, 4600.0), 0)
        self.assertTrue(self.held(running))
        share.write_sentinel(self.root, sentinel)
        self.assertEqual(self.tend(running, 8200.0), 3)
        self.assertFalse(self.held(running))
        with Session(self.engine) as opened:
            stored_settings.record_share(opened, "b" * 32, 9000.0)
            opened.commit()
        (self.root / share.SHARE_SENTINEL_FILE).unlink()
        share.write_sentinel(self.root, share.sentinel_content("b" * 32))
        self.assertEqual(self.tend(running, 11800.0), 3)
        self.assertEqual(self.tend(running, 15400.0), 0)

    def test_a_pixel_added_while_running_is_proven_by_a_tend_the_syncthing_reconcile_wakes_and_its_folder_is_left_alone_until_then(self):
        from darkroom.domain import pixel_folder
        from darkroom.server import jobs
        from darkroom.storage.models import PixelPerson

        running = self.started()
        self.tend(running, 1000.0)
        with Session(self.engine, expire_on_commit=False) as opened:
            added = Pixel(name="New", google_account_id=self.pixel.google_account_id, created=2000.0)
            opened.add(added)
            opened.flush()
            opened.add(PixelPerson(pixel_id=added.id, person_id=self.person))
            opened.commit()
        self.assertTrue(self.held(running, added.id))
        self.assertFalse(self.held(running))
        with Session(self.engine) as opened:
            jobs.wake_for_unchecked_pixels(running, opened)
        self.assertTrue(running.jobs["pixels.tend"].wake_pending)
        with mock.patch.object(pixel_folder, "fill", wraps=pixel_folder.fill) as filled, mock.patch.object(pixel_check.PlacedCopyCheck, "due", return_value=False):
            running.run_one("pixels.tend", 2100.0)
        self.assertNotIn(added.id, [call.args[2].id for call in filled.call_args_list])
        self.assertIn(self.pixel.id, [call.args[2].id for call in filled.call_args_list])
        running.run_one("pixels.tend", 2200.0)
        self.assertFalse(self.held(running, added.id))
        running.jobs["pixels.tend"].wake_pending = False
        with Session(self.engine) as opened:
            jobs.wake_for_unchecked_pixels(running, opened)
        self.assertFalse(running.jobs["pixels.tend"].wake_pending)

    def test_the_registered_syncthing_reconcile_job_wakes_the_tend_for_a_newly_added_pixel_and_not_once_it_is_proven(self):
        from darkroom.server import jobs
        from darkroom.storage.models import PixelPerson

        running = jobs.for_serving(self.settings, self.engine, 0.0)
        self.addCleanup(running.stop)
        self.tend(running, 1000.0)
        tend_job = running.jobs["pixels.tend"]
        tend_job.wake_pending = False
        running.run_one("syncthing.reconcile", 1500.0)
        self.assertFalse(tend_job.wake_pending)
        with Session(self.engine, expire_on_commit=False) as opened:
            added = Pixel(name="New", google_account_id=self.pixel.google_account_id, created=2000.0)
            opened.add(added)
            opened.flush()
            opened.add(PixelPerson(pixel_id=added.id, person_id=self.person))
            opened.commit()
        running.run_one("syncthing.reconcile", 2050.0)
        self.assertTrue(tend_job.wake_pending)
        self.tend(running, 2100.0)
        self.assertFalse(self.held(running, added.id))
        tend_job.wake_pending = False
        running.run_one("syncthing.reconcile", 2150.0)
        self.assertFalse(tend_job.wake_pending)


if __name__ == "__main__":
    unittest.main()

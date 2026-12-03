import hashlib
import io
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from darkroom.domain import transfer_library
from darkroom.providers import immich
from darkroom.storage import thumb_cache
from tests import test_transfer_cameras as base
from tests.fakes.immich import FakeAsset
from tests.shared import fetch

ASSET = "aaaaaaaa-aaaa-4aaa-8aaa-000000000001"
OTHER_ASSET = "aaaaaaaa-aaaa-4aaa-8aaa-000000000002"
SHA = "a" * 40
OTHER_SHA = "b" * 40


def shots(*numbers):
    return list(numbers)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Loader:
    def __init__(self, *numbers):
        self.calls = 0
        self.answer = shots(*numbers)

    def __call__(self):
        self.calls += 1
        return self.answer


class ListingCacheTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.cache = transfer_library.ListingCache(ttl=120.0, limit=3, clock=self.clock)
        self.owner = "11111111-1111-4111-8111-111111111111"
        self.other_owner = "22222222-2222-4222-8222-222222222222"

    def test_a_second_listing_inside_the_ttl_is_served_without_loading(self):
        load = Loader(1)
        self.assertIs(self.cache.get(1, self.owner, "key", load), load.answer)
        self.clock.now += 119
        self.assertIs(self.cache.get(1, self.owner, "key", load), load.answer)
        self.assertEqual(load.calls, 1)

    def test_a_listing_is_loaded_again_once_the_ttl_has_passed(self):
        load = Loader(1)
        self.cache.get(1, self.owner, "key", load)
        self.clock.now += 120
        self.cache.get(1, self.owner, "key", load)
        self.assertEqual(load.calls, 2)

    def test_invalidating_a_person_drops_only_that_person(self):
        first, second = Loader(1), Loader(2)
        self.cache.get(1, self.owner, "key", first)
        self.cache.get(2, self.other_owner, "other", second)
        self.cache.invalidate(1)
        self.cache.get(1, self.owner, "key", first)
        self.cache.get(2, self.other_owner, "other", second)
        self.assertEqual((first.calls, second.calls), (2, 1))

    def test_invalidating_everyone_drops_every_entry(self):
        load = Loader(1)
        self.cache.get(1, self.owner, "key", load)
        self.cache.invalidate()
        self.cache.get(1, self.owner, "key", load)
        self.assertEqual(load.calls, 2)

    def test_two_people_never_share_an_entry(self):
        first, second = Loader(1), Loader(2)
        self.assertIs(self.cache.get(1, self.owner, "key", first), first.answer)
        self.assertIs(self.cache.get(2, self.other_owner, "other", second), second.answer)
        self.assertIs(self.cache.get(2, self.owner, "key", second), second.answer)
        self.assertEqual((first.calls, second.calls), (1, 2))

    def test_a_changed_key_or_owner_for_a_person_drops_the_old_entry(self):
        load = Loader(1)
        self.cache.get(1, self.owner, "key", load)
        self.cache.get(1, self.owner, "new key", load)
        self.assertEqual(load.calls, 2)
        self.cache.get(1, self.other_owner, "new key", load)
        self.assertEqual(load.calls, 3)
        self.assertEqual(list(self.cache.entries), [(1, self.other_owner)])
        self.cache.get(1, self.owner, "new key", load)
        self.assertEqual(load.calls, 4)

    def test_the_cache_is_bounded_and_drops_the_least_recently_used(self):
        loads = {person: Loader(person) for person in range(1, 5)}
        for person in (1, 2, 3):
            self.cache.get(person, self.owner, "key", loads[person])
        self.cache.get(1, self.owner, "key", loads[1])
        self.cache.get(4, self.owner, "key", loads[4])
        self.assertEqual(len(self.cache.entries), 3)
        self.cache.get(2, self.owner, "key", loads[2])
        self.cache.get(1, self.owner, "key", loads[1])
        self.assertEqual((loads[1].calls, loads[2].calls), (1, 2))

    def test_an_invalidation_during_a_load_leaves_nothing_cached_and_the_next_get_loads_again(self):
        stale = shots(1)
        fresh = Loader(2)

        def invalidating():
            self.cache.invalidate(1)
            return stale

        self.assertIs(self.cache.get(1, self.owner, "key", invalidating), stale)
        self.assertEqual(len(self.cache.entries), 0)
        self.assertIs(self.cache.get(1, self.owner, "key", fresh), fresh.answer)
        self.assertEqual(fresh.calls, 1)

    def test_an_invalidation_of_everyone_during_a_load_also_leaves_nothing_cached(self):
        def invalidating():
            self.cache.invalidate()
            return shots(1)

        self.cache.get(1, self.owner, "key", invalidating)
        self.assertEqual(len(self.cache.entries), 0)

    def test_expired_entries_are_dropped_without_another_listing(self):
        self.cache.get(1, self.owner, "key", Loader(1))
        self.cache.get(2, self.owner, "key", Loader(2))
        self.clock.now += 100
        self.cache.get(3, self.owner, "key", Loader(3))
        self.clock.now += 30
        self.cache.drop_expired()
        self.assertEqual(list(self.cache.entries), [(3, self.owner)])

    def test_a_failed_load_caches_nothing(self):
        def broken():
            raise immich.ImmichFailed("down")

        with self.assertRaises(immich.ImmichFailed):
            self.cache.get(1, self.owner, "key", broken)
        self.assertEqual(len(self.cache.entries), 0)

    def test_an_invalidation_of_another_person_during_a_load_still_caches_it(self):
        listed = shots(1)
        load = Loader(1)

        def invalidating_someone_else():
            self.cache.invalidate(2)
            return listed

        self.assertIs(self.cache.get(1, self.owner, "key", invalidating_someone_else), listed)
        self.assertIs(self.cache.get(1, self.owner, "key", load), listed)
        self.assertEqual(load.calls, 0)

    def concurrently(self, load, people=(1, 1)):
        started, release = threading.Event(), threading.Event()
        calls = []

        def slow():
            calls.append(1)
            started.set()
            release.wait(5)
            return load()

        found = [None] * len(people)

        def asking(position, person):
            try:
                found[position] = self.cache.get(person, self.owner, "key", slow)
            except immich.ImmichFailed as error:
                found[position] = error

        first = threading.Thread(target=asking, args=(0, people[0]))
        first.start()
        started.wait(5)
        others = [threading.Thread(target=asking, args=(position, person)) for position, person in enumerate(people) if position > 0]
        for thread in others:
            thread.start()
        deadline = time.monotonic() + 5
        while len(self.cache.flights) < len(set(people)) and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.05)
        release.set()
        for thread in (first, *others):
            thread.join(5)
        return found, calls

    def test_two_requests_for_one_persons_listing_at_once_share_one_load(self):
        load = Loader(1)
        found, calls = self.concurrently(load)
        self.assertEqual((len(calls), load.calls), (1, 1))
        self.assertIs(found[0], load.answer)
        self.assertIs(found[1], load.answer)
        self.assertEqual(self.cache.flights, {})

    def test_two_people_at_once_each_get_their_own_load(self):
        found, calls = self.concurrently(Loader(1), people=(1, 2))
        self.assertEqual((len(calls), len(found)), (2, 2))
        self.assertEqual(sorted(slot[0] for slot in self.cache.entries), [1, 2])

    def test_a_shared_load_that_fails_fails_every_waiting_request_and_caches_nothing(self):
        def broken():
            raise immich.ImmichFailed("down")

        found, calls = self.concurrently(broken)
        self.assertEqual(len(calls), 1)
        self.assertTrue(all(isinstance(each, immich.ImmichFailed) for each in found))
        self.assertEqual((self.cache.entries, self.cache.flights), ({}, {}))

    def test_a_request_after_an_invalidation_does_not_join_the_load_already_running(self):
        stale, fresh = shots(1), Loader(2)
        loaded = []

        def invalidated_meanwhile():
            self.cache.invalidate(1)
            loaded.append(self.cache.get(1, self.owner, "key", fresh))
            return stale

        self.assertIs(self.cache.get(1, self.owner, "key", invalidated_meanwhile), stale)
        self.assertEqual((loaded, fresh.calls), ([fresh.answer], 1))
        self.assertIs(self.cache.get(1, self.owner, "key", Loader(3)), fresh.answer)

    def test_peeking_never_loads_and_sees_only_a_fresh_listing_for_the_same_key(self):
        self.assertIsNone(self.cache.peek(1, self.owner, "key"))
        load = Loader(1)
        self.cache.get(1, self.owner, "key", load)
        self.assertIs(self.cache.peek(1, self.owner, "key"), load.answer)
        self.assertIsNone(self.cache.peek(1, self.other_owner, "key"))
        self.cache.get(1, self.owner, "key", load)
        self.assertIsNone(self.cache.peek(1, self.owner, "another key"))
        self.cache.get(1, self.owner, "key", load)
        self.clock.now += 120
        self.assertIsNone(self.cache.peek(1, self.owner, "key"))
        self.assertEqual(load.calls, 3)


def picture(colour=(10, 20, 30)):
    out = io.BytesIO()
    Image.new("RGB", (64, 48), colour).save(out, "JPEG")
    return out.getvalue()


def valid(data):
    return transfer_library.decodes(data)


class ThumbCacheTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data_dir = Path(folder.name)
        self.cache = thumb_cache.ThumbCache(self.data_dir, sweep_every=1)

    def files(self):
        return sorted(path.relative_to(self.data_dir).as_posix() for path in self.data_dir.rglob("*") if path.is_file())

    def test_a_picture_is_stored_under_cache_transfer_thumbs_by_person_asset_and_sha1(self):
        self.assertTrue(self.cache.write(7, ASSET, SHA, picture()))
        self.assertEqual(self.files(), [f"cache/transfer-thumbs/7/{ASSET}-{SHA}.jpg"])
        self.assertEqual(self.cache.read(7, ASSET, SHA, valid), picture())
        self.assertIsNone(self.cache.read(8, ASSET, SHA, valid))
        self.assertIsNone(self.cache.read(7, ASSET, OTHER_SHA, valid))

    def test_nothing_that_is_not_a_canonical_id_a_sha1_and_a_person_number_builds_a_path(self):
        for person, asset, sha in ((7, "../../etc/passwd", SHA), (7, ASSET.upper(), SHA), (7, ASSET, "../" + SHA), (7, ASSET, SHA.upper()), (7, ASSET, SHA[:-1]),
                                   (0, ASSET, SHA), (-1, ASSET, SHA), (True, ASSET, SHA), ("7/../..", ASSET, SHA), (7, f"{ASSET}/..", SHA), (7, ASSET + "\x00", SHA)):
            with self.subTest(person=person, asset=asset, sha=sha):
                self.assertIsNone(self.cache.path_of(person, asset, sha))
                self.assertFalse(self.cache.write(person, asset, sha, picture()))
                self.assertIsNone(self.cache.read(person, asset, sha, valid))
        self.assertEqual(self.files(), [])

    def test_a_path_never_leaves_the_cache_folder(self):
        found = self.cache.path_of(7, ASSET, SHA)
        self.assertEqual(found.parent, self.cache.root / "7")
        self.assertTrue(found.is_relative_to(self.data_dir / "cache" / "transfer-thumbs"))

    def test_a_corrupt_or_partial_file_is_ignored_removed_and_can_be_rebuilt(self):
        self.cache.write(7, ASSET, SHA, picture())
        path = self.cache.path_of(7, ASSET, SHA)
        whole = picture()
        for label, content in (("garbage", b"not a jpeg"), ("empty", b""), ("cut short", whole[:len(whole) // 2]), ("good ends, bad middle", whole[:20] + b"\x00" * 30 + whole[50:]),
                               ("too big", whole + b"\x00" * (thumb_cache.LARGEST + 1))):
            with self.subTest(label):
                path.write_bytes(content)
                self.assertIsNone(self.cache.read(7, ASSET, SHA, valid))
                self.assertFalse(path.exists())
                self.assertTrue(self.cache.write(7, ASSET, SHA, whole))
                self.assertEqual(self.cache.read(7, ASSET, SHA, valid), whole)

    def test_a_name_swapped_for_a_hard_link_during_a_read_never_changes_the_other_inode(self):
        self.assertTrue(self.cache.write(7, ASSET, SHA, picture()))
        path = self.cache.path_of(7, ASSET, SHA)
        other = self.data_dir / "other.jpg"
        other.write_bytes(picture((1, 2, 3)))
        os.utime(other, (1000, 1000))

        def swapping(data):
            path.unlink()
            os.link(other, path)
            return True

        self.assertEqual(self.cache.read(7, ASSET, SHA, swapping), picture())
        self.assertEqual(other.stat().st_mtime, 1000)

    def test_a_link_in_place_of_the_file_is_not_followed(self):
        outside = self.data_dir / "secret.jpg"
        outside.write_bytes(picture())
        path = self.cache.path_of(7, ASSET, SHA)
        path.parent.mkdir(parents=True)
        path.symlink_to(outside)
        self.assertIsNone(self.cache.read(7, ASSET, SHA, valid))
        self.assertTrue(outside.exists())

    def test_a_write_is_atomic_and_leaves_no_temporary_file_when_it_fails(self):
        with mock.patch.object(os, "rename", side_effect=OSError("disk full")):
            self.assertFalse(self.cache.write(7, ASSET, SHA, picture()))
        self.assertEqual(self.files(), [])
        with mock.patch.object(os, "fsync", side_effect=OSError("io")):
            self.assertFalse(self.cache.write(7, ASSET, SHA, picture()))
        self.assertEqual(self.files(), [])

    def test_a_reader_never_sees_a_half_written_file(self):
        seen = []
        real = os.rename

        def checking(source, target, **where):
            seen.append(self.cache.read(7, ASSET, SHA, valid))
            real(source, target, **where)

        with mock.patch.object(os, "rename", checking):
            self.cache.write(7, ASSET, SHA, picture())
        self.assertEqual(seen, [None])
        self.assertEqual(self.cache.read(7, ASSET, SHA, valid), picture())

    def test_a_new_checksum_for_an_asset_replaces_the_old_picture(self):
        self.cache.write(7, ASSET, SHA, picture())
        self.cache.write(7, OTHER_ASSET, SHA, picture())
        self.cache.write(7, ASSET, OTHER_SHA, picture((1, 2, 3)))
        self.assertEqual(self.files(), [f"cache/transfer-thumbs/7/{ASSET}-{OTHER_SHA}.jpg", f"cache/transfer-thumbs/7/{OTHER_ASSET}-{SHA}.jpg"])

    def test_the_oldest_pictures_go_first_when_the_cache_is_over_its_cap(self):
        size = len(picture())
        cache = thumb_cache.ThumbCache(self.data_dir, cap=size * 3, sweep_every=1)
        names = [f"aaaaaaaa-aaaa-4aaa-8aaa-{number:012d}" for number in range(1, 6)]
        for position, name in enumerate(names):
            cache.write(1 + position % 2, name, SHA, picture())
            for path in self.data_dir.rglob(f"{name}-*.jpg"):
                os.utime(path, (1000 + position, 1000 + position))
        cache.sweep()
        left = {path.name for path in self.data_dir.rglob("*.jpg")}
        self.assertLessEqual(len(left), 3)
        self.assertNotIn(f"{names[0]}-{SHA}.jpg", left)
        self.assertIn(f"{names[4]}-{SHA}.jpg", left)

    def test_a_picture_that_is_read_is_kept_longer_than_one_that_is_not(self):
        size = len(picture())
        cache = thumb_cache.ThumbCache(self.data_dir, cap=int(size * 2.5), sweep_every=1000)
        first, second, third = (f"aaaaaaaa-aaaa-4aaa-8aaa-{number:012d}" for number in (1, 2, 3))
        for position, name in enumerate((first, second)):
            cache.write(1, name, SHA, picture())
            os.utime(cache.path_of(1, name, SHA), (1000 + position, 1000 + position))
        cache.read(1, first, SHA, valid)
        cache.write(1, third, SHA, picture())
        cache.sweep()
        self.assertEqual({path.name for path in self.data_dir.rglob("*.jpg")}, {f"{first}-{SHA}.jpg", f"{third}-{SHA}.jpg"})

    def test_an_old_temporary_file_is_swept_and_a_fresh_one_is_kept(self):
        self.cache.write(1, ASSET, SHA, picture())
        folder = self.cache.root / "1"
        old, fresh = folder / f".part-{'1' * 16}", folder / f".part-{'2' * 16}"
        old.write_bytes(b"x")
        fresh.write_bytes(b"x")
        os.utime(old, (time.time() - 2 * thumb_cache.STALE_PART,) * 2)
        self.cache.sweep()
        self.assertEqual((old.exists(), fresh.exists()), (False, True))

    def test_a_cache_that_cannot_be_written_does_not_raise(self):
        blocked = thumb_cache.ThumbCache(self.data_dir / "missing" / "deeper")
        (self.data_dir / "missing").write_text("a file where a folder should be")
        self.assertFalse(blocked.write(1, ASSET, SHA, picture()))
        self.assertIsNone(blocked.read(1, ASSET, SHA, valid))


class CacheCannotReachOriginalsTests(unittest.TestCase):
    NUMBERS = (1, 2, 3)

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.build(Path(folder.name))

    def build(self, data_dir):
        self.data_dir = data_dir
        self.cache = thumb_cache.ThumbCache(self.data_dir, cap=1, sweep_every=1000)
        self.cache.write(7, ASSET, SHA, picture())
        self.originals = self.data_dir / "originals" / "jo"
        self.originals.mkdir(parents=True)
        self.victims = {}
        for number in self.NUMBERS:
            name = f"aaaaaaaa-aaaa-4aaa-8aaa-{number:012d}-{SHA}.jpg"
            path = self.originals / name
            path.write_bytes(b"an original, not a cache file %d" % number)
            os.utime(path, (1000, 1000))
            self.victims[name] = path.read_bytes()
        (self.originals / "IMG_1.jpg").write_bytes(b"photo")
        self.victims["IMG_1.jpg"] = b"photo"
        self.cache_dir = self.data_dir / "cache"
        self.thumbs = self.cache_dir / "transfer-thumbs"
        self.person = self.thumbs / "7"

    def originals_survive(self):
        found = {path.name: path.read_bytes() for path in self.originals.iterdir() if path.is_file() and not path.is_symlink()}
        self.assertEqual(found, self.victims)

    def attack(self):
        self.cache.sweep()
        self.cache.write(7, OTHER_ASSET, SHA, picture())
        self.cache.sweep()
        for name in self.victims:
            asset = name[:36]
            if thumb_cache.canonical(asset):
                self.cache.read(7, asset, SHA, valid)
        self.cache.sweep()
        self.originals_survive()

    def test_a_person_folder_that_is_a_link_to_the_originals_deletes_nothing(self):
        shutil.rmtree(self.person)
        self.person.symlink_to(self.originals)
        self.attack()
        self.assertFalse(self.cache.write(7, ASSET, SHA, picture()))

    def test_a_transfer_thumbs_folder_that_is_a_link_deletes_nothing(self):
        outside = self.data_dir / "outside"
        outside.mkdir()
        (outside / "7").symlink_to(self.originals)
        shutil.rmtree(self.thumbs)
        self.thumbs.symlink_to(outside)
        self.attack()
        self.assertFalse(self.cache.write(7, ASSET, SHA, picture()))

    def test_a_transfer_thumbs_folder_that_is_a_link_to_a_folder_of_person_folders_deletes_nothing(self):
        outside = self.data_dir / "outside"
        (outside / "7").mkdir(parents=True)
        for name in self.victims:
            shutil.copy(self.originals / name, outside / "7" / name)
        shutil.rmtree(self.thumbs)
        self.thumbs.symlink_to(outside)
        self.attack()
        self.assertEqual({path.name for path in (outside / "7").iterdir()}, set(self.victims))

    def test_a_cache_folder_that_is_a_link_deletes_nothing(self):
        outside = self.data_dir / "outside"
        (outside / "transfer-thumbs").mkdir(parents=True)
        (outside / "transfer-thumbs" / "7").symlink_to(self.originals)
        shutil.rmtree(self.cache_dir)
        self.cache_dir.symlink_to(outside)
        self.attack()
        self.assertFalse(self.cache.write(7, ASSET, SHA, picture()))

    def test_a_cache_folder_that_is_a_file_deletes_nothing_and_refuses(self):
        shutil.rmtree(self.cache_dir)
        self.cache_dir.write_text("a file")
        self.attack()
        self.assertFalse(self.cache.write(7, ASSET, SHA, picture()))
        self.assertEqual(self.cache_dir.read_text(), "a file")

    def swapped(self, step, when):
        targets = {"cache": self.cache_dir, "transfer-thumbs": self.thumbs, "7": self.person}
        real = thumb_cache.open_below
        done = []

        def swap(name):
            if name not in targets or done:
                return
            done.append(name)
            target = targets[name]
            os.rename(target, target.with_name(target.name + ".moved"))
            target.symlink_to(self.originals if name == "7" else self.data_dir / "originals")

        def open_below(name, parent, create):
            if name == step and when == "before":
                swap(name)
            fd = real(name, parent, create)
            if name == step and when == "after":
                swap(name)
            return fd

        return mock.patch.object(thumb_cache, "open_below", open_below), done

    def test_a_folder_swapped_for_a_link_at_any_step_deletes_nothing(self):
        for step in ("cache", "transfer-thumbs", "7"):
            for when in ("before", "after"):
                for action in ("sweep", "write", "read"):
                    with self.subTest(step=step, when=when, action=action), tempfile.TemporaryDirectory() as folder:
                        self.build(Path(folder))
                        patched, done = self.swapped(step, when)
                        with patched:
                            if action == "sweep":
                                self.cache.sweep()
                            elif action == "write":
                                self.cache.write(7, OTHER_ASSET, SHA, picture())
                                self.cache.sweep()
                            else:
                                self.cache.read(7, "aaaaaaaa-aaaa-4aaa-8aaa-000000000001", SHA, valid)
                        self.assertEqual(done, [step])
                        self.originals_survive()

    def test_a_hard_linked_file_is_never_deleted(self):
        linked = f"aaaaaaaa-aaaa-4aaa-8aaa-000000000003-{SHA}.jpg"
        os.link(self.originals / linked, self.person / linked)
        os.utime(self.person / linked, (1000, 1000))
        self.attack()
        self.assertTrue((self.person / linked).exists())
        self.assertEqual((self.person / linked).read_bytes(), self.victims[linked])
        corrupt = self.cache.read(7, "aaaaaaaa-aaaa-4aaa-8aaa-000000000003", SHA, valid)
        self.assertIsNone(corrupt)
        self.assertTrue((self.person / linked).exists())

    def test_a_file_that_is_not_named_exactly_like_a_cache_file_is_never_deleted(self):
        asset = "aaaaaaaa-aaaa-4aaa-8aaa-000000000009"
        names = ("notes.jpg", f"{asset}-{SHA.upper()}.jpg", f"{asset}-{SHA}.jpeg", f"{asset.upper()}-{SHA}.jpg", f"{asset}-{SHA[:-1]}.jpg", f"{asset}-{SHA}.jpg.bak",
                 ".part-xyz", f".part-{'a' * 16}x", f"x{asset}-{SHA}.jpg", f"aaaaaaaa-aaaa-aaaa-aaaa-000000000009-{SHA}.jpg ", "..jpg", "7")
        for name in names:
            (self.person / name).write_bytes(b"not a cache file")
            os.utime(self.person / name, (1000, 1000))
        self.attack()
        for name in names:
            self.assertTrue((self.person / name).exists(), name)

    def test_a_folder_named_like_a_cache_file_is_never_removed_or_entered(self):
        named = self.person / f"aaaaaaaa-aaaa-4aaa-8aaa-000000000009-{SHA}.jpg"
        named.mkdir()
        (named / "inner.jpg").write_bytes(b"inner")
        temp = self.person / f".part-{'b' * 16}"
        temp.mkdir()
        os.utime(temp, (1000, 1000))
        self.attack()
        self.assertEqual((named / "inner.jpg").read_bytes(), b"inner")
        self.assertTrue(temp.is_dir())

    def test_a_link_named_like_a_cache_file_is_left_alone_and_its_target_survives(self):
        link = self.person / f"aaaaaaaa-aaaa-4aaa-8aaa-000000000003-{SHA}.jpg"
        link.symlink_to(self.originals / link.name)
        self.attack()
        self.assertTrue(link.is_symlink())

    def test_an_over_cap_sweep_still_evicts_the_oldest_cache_files_and_only_those(self):
        names = []
        for number in range(11, 15):
            name = f"aaaaaaaa-aaaa-4aaa-8aaa-{number:012d}"
            self.cache.write(7, name, SHA, picture())
            os.utime(self.person / f"{name}-{SHA}.jpg", (1000 + number, 1000 + number))
            names.append(f"{name}-{SHA}.jpg")
        bigger = thumb_cache.ThumbCache(self.data_dir, cap=len(picture()) * 3, sweep_every=1000)
        bigger.sweep()
        left = {path.name for path in self.person.iterdir()}
        self.assertEqual(left, {names[-1], f"{ASSET}-{SHA}.jpg"})
        self.originals_survive()


def sha_of(number):
    return hashlib.sha1(base.jpeg(), usedforsecurity=False).hexdigest()


class ListingThroughTheRoutesTests(base.TransferCase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(transfer_library.transfer_cameras, "survey", wraps=transfer_library.transfer_cameras.survey)
        self.surveys = patch.start()
        self.addCleanup(patch.stop)
        self.person_signed_in()
        self.library()

    def searches(self):
        return [1] * self.surveys.call_count

    def test_the_camera_list_and_the_grid_share_one_listing_of_the_library(self):
        camera = self.cameras()[1]["cameras"][0]["id"]
        self.call("GET", f"/api/transfer/cameras/{camera}/photos")
        self.call("GET", f"/api/transfer/cameras/{camera}/photos?from=2016-04-01")
        self.cameras()
        self.assertEqual(len(self.searches()), 1)

    def test_a_listing_is_read_again_after_the_ttl_or_an_invalidation(self):
        clock = base.transfer_library.LISTINGS.clock
        now = [clock()]
        with mock.patch.object(transfer_library.LISTINGS, "clock", lambda: now[0]):
            self.cameras()
            now[0] += transfer_library.LISTING_TTL + 1
            self.cameras()
            self.assertEqual(len(self.searches()), 2)
            transfer_library.invalidate_library(1_000_000)
            self.cameras()
            self.assertEqual(len(self.searches()), 2)
            transfer_library.invalidate_library()
            self.cameras()
            self.assertEqual(len(self.searches()), 3)

    def counts(self):
        found = self.fake.requests()
        return found.count(("GET", "/api/users/me")), found.count(("GET", "/api/api-keys/me"))

    def test_the_key_is_checked_once_per_request_on_a_hit_and_on_a_miss(self):
        for label, change in (("a miss", lambda: None), ("a hit", lambda: None), ("another hit", lambda: None)):
            with self.subTest(label):
                before = self.counts()
                searched = len(self.searches())
                change()
                self.assertEqual(self.cameras()[0], 200)
                after = self.counts()
                self.assertEqual((after[0] - before[0], after[1] - before[1]), (1, 1))
                self.assertEqual(len(self.searches()) - searched, 1 if label == "a miss" else 0)
        camera = self.cameras()[1]["cameras"][0]["id"]
        before = self.counts()
        self.assertEqual(self.call("GET", f"/api/transfer/cameras/{camera}/photos")[0], 200)
        self.assertEqual(tuple(b - a for a, b in zip(before, self.counts(), strict=True)), (1, 1))

    def test_a_key_changed_after_the_listing_was_cached_is_refused_with_no_metadata(self):
        status, listed = self.cameras()
        camera = listed["cameras"][0]["id"]
        self.assertEqual((status, bool(listed["cameras"])), (200, True))
        self.assertEqual(self.call("GET", f"/api/transfer/cameras/{camera}/photos")[0], 200)
        self.fake.state.key_permissions[base.KEY] = (*base.GRANTS, "asset.delete")
        searched = len(self.searches())
        for path in ("/api/transfer/cameras", f"/api/transfer/cameras/{camera}/photos"):
            with self.subTest(path):
                status, body = self.call("GET", path)
                self.assertEqual(status, 502)
                self.assertIn("permissions", body["error"])
                self.assertEqual(set(body), {"error"})
        self.assertEqual(len(self.searches()), searched)
        self.fake.state.key_permissions.pop(base.KEY)
        self.assertEqual(self.cameras()[0], 200)

    def test_a_key_that_immich_now_refuses_is_refused_for_the_cached_listing_too(self):
        self.cameras()
        self.fake.mode("401")
        status, body = self.cameras()
        self.assertEqual(status, 502)
        self.assertEqual(set(body), {"error"})
        self.assertNotIn(base.KEY, body["error"])

    def test_a_photo_added_in_immich_shows_after_an_invalidation(self):
        before = self.cameras()[1]["cameras"][0]["count"]
        self.add(30)
        self.assertEqual(self.cameras()[1]["cameras"][0]["count"], before)
        transfer_library.invalidate_library()
        self.assertEqual(self.cameras()[1]["cameras"][0]["count"], before + 1)


class ThumbThroughTheRoutesTests(base.TransferCase):
    def setUp(self):
        super().setUp()
        self.made = self.person_signed_in()
        self.library()
        self.folder = Path(self.extra_env["DARKROOM_DATA_DIR"]) / "cache" / "transfer-thumbs" / str(self.made["id"])
        self.sha = sha_of(1)

    def cached_files(self):
        return sorted(path.name for path in self.folder.glob("*")) if self.folder.exists() else []

    def get(self, wanted, headers=None):
        status, found, data = fetch(self.base, "GET", f"/api/transfer/photos/{wanted}/thumb", headers)
        self.replies.append(data)
        return status, found, data

    def test_the_first_request_downloads_once_and_the_second_is_served_from_disk(self):
        first = self.get(asset_id := base.asset_id(1))
        self.assertEqual(first[0], 200)
        self.assertEqual(len(self.fake.downloads()), 1)
        self.assertEqual(self.cached_files(), [f"{asset_id}-{self.sha}.jpg"])
        second = self.get(asset_id)
        self.assertEqual((second[0], second[2]), (200, first[2]))
        self.assertEqual(len(self.fake.downloads()), 1)
        self.assertEqual(Image.open(io.BytesIO(second[2])).format, "JPEG")

    def test_the_etag_is_the_checksum_and_a_matching_request_gets_a_304(self):
        status, found, _ = self.get(base.asset_id(1))
        self.assertEqual(found["ETag"], f'"{self.sha}"')
        self.assertEqual(found.get_all("Cache-Control"), ["private, no-cache"])
        for sent in (f'"{self.sha}"', f'W/"{self.sha}"', f'"other", "{self.sha}"'):
            with self.subTest(sent):
                status, found, data = self.get(base.asset_id(1), {"If-None-Match": sent})
                self.assertEqual((status, data, found["ETag"], found.get_all("Cache-Control")), (304, b"", f'"{self.sha}"', ["private, no-cache"]))
        status, _, data = self.get(base.asset_id(1), {"If-None-Match": '"' + "c" * 40 + '"'})
        self.assertEqual(status, 200)
        self.assertTrue(data)
        self.assertEqual(len(self.fake.downloads()), 1)

    def test_a_304_is_never_given_for_a_photo_that_is_not_the_persons_own(self):
        self.get(base.asset_id(1))
        self.fake.state.assets[0].trashed = True
        status, _, data = self.get(base.asset_id(1), {"If-None-Match": f'"{self.sha}"'})
        self.assertEqual((status, b"JFIF" in data), (404, False))

    def test_a_photo_that_stops_being_the_persons_own_after_caching_is_a_404(self):
        self.get(base.asset_id(1))
        self.assertEqual(self.cached_files(), [f"{base.asset_id(1)}-{self.sha}.jpg"])
        for label, change in (("trashed", lambda asset: setattr(asset, "trashed", True)), ("another owner", lambda asset: setattr(asset, "owner_id", base.OTHER)),
                              ("external library", lambda asset: setattr(asset, "library_id", "lib-x")), ("a video", lambda asset: setattr(asset, "kind", "VIDEO"))):
            with self.subTest(label):
                asset = self.fake.state.assets[0]
                before = (asset.trashed, asset.owner_id, asset.library_id, asset.kind)
                change(asset)
                status, _, data = self.get(base.asset_id(1))
                self.assertEqual((status, b"JFIF" in data), (404, False))
                asset.trashed, asset.owner_id, asset.library_id, asset.kind = before
        self.assertEqual(self.get(base.asset_id(1))[0], 200)
        self.assertEqual(len(self.fake.downloads()), 1)

    def test_a_key_changed_after_caching_gets_neither_the_cached_picture_nor_a_304(self):
        first = self.get(base.asset_id(1))[2]
        self.assertTrue(first)
        self.fake.state.key_permissions[base.KEY] = (*base.GRANTS, "asset.delete")
        for headers in (None, {"If-None-Match": f'"{self.sha}"'}):
            with self.subTest(headers):
                status, found, data = self.get(base.asset_id(1), headers)
                self.assertEqual(status, 502)
                self.assertNotEqual(data, first)
                self.assertIsNone(found.get("ETag"))
                self.assertNotIn(b"JFIF", data)
        self.fake.state.key_permissions.pop(base.KEY)
        self.fake.mode("401")
        self.assertEqual(self.get(base.asset_id(1), {"If-None-Match": f'"{self.sha}"'})[0], 502)

    def test_the_key_is_checked_once_for_a_cached_picture_and_for_a_new_one(self):
        for wanted in (base.asset_id(1), base.asset_id(1), base.asset_id(2)):
            before = (self.fake.requests().count(("GET", "/api/users/me")), self.fake.requests().count(("GET", "/api/api-keys/me")))
            self.assertEqual(self.get(wanted)[0], 200)
            after = (self.fake.requests().count(("GET", "/api/users/me")), self.fake.requests().count(("GET", "/api/api-keys/me")))
            self.assertEqual((after[0] - before[0], after[1] - before[1]), (1, 1))

    def test_an_asset_whose_bytes_change_gets_a_new_picture_and_a_new_etag(self):
        self.get(base.asset_id(1))
        asset = self.fake.state.assets[0]
        asset.data = base.jpeg(colour=(5, 200, 5))
        asset.checksum = None
        new = hashlib.sha1(asset.data, usedforsecurity=False).hexdigest()
        status, found, _ = self.get(base.asset_id(1))
        self.assertEqual((status, found["ETag"]), (200, f'"{new}"'))
        self.assertEqual(len(self.fake.downloads()), 2)
        self.assertEqual(self.cached_files(), [f"{base.asset_id(1)}-{new}.jpg"])

    def test_a_corrupt_or_partial_cache_file_is_ignored_and_rebuilt(self):
        path = self.folder / f"{base.asset_id(1)}-{self.sha}.jpg"
        first = self.get(base.asset_id(1))[2]
        for label, content in (("garbage", b"garbage"), ("cut short", first[:len(first) // 2]), ("empty", b"")):
            with self.subTest(label):
                path.write_bytes(content)
                before = len(self.fake.downloads())
                status, _, data = self.get(base.asset_id(1))
                self.assertEqual((status, data), (200, first))
                self.assertEqual(len(self.fake.downloads()), before + 1)
                self.assertEqual(path.read_bytes(), first)

    def test_a_request_can_not_name_a_path(self):
        for wanted in ("..%2F..%2Fetc%2Fpasswd", "not-an-id", base.asset_id(1).upper(), f"{base.asset_id(1)}%2F..", "%2e%2e"):
            with self.subTest(wanted):
                self.assertEqual(self.get(wanted)[0], 404)
        self.assertEqual(self.cached_files(), [])
        root = Path(self.extra_env["DARKROOM_DATA_DIR"]) / "cache"
        self.assertEqual([path for path in root.rglob("*") if path.is_file()], [])

    def test_the_cache_is_derived_data_outside_the_originals_and_gone_when_deleted(self):
        self.get(base.asset_id(1))
        data_dir = Path(self.extra_env["DARKROOM_DATA_DIR"])
        written = [path.relative_to(data_dir).parts[0] for path in data_dir.rglob("*.jpg")]
        self.assertEqual(set(written), {"cache"})
        for path in self.folder.glob("*"):
            path.unlink()
        status, _, data = self.get(base.asset_id(1))
        self.assertEqual((status, bool(data)), (200, True))
        self.assertEqual(len(self.fake.downloads()), 2)

    def test_a_placeholder_is_not_cached_and_has_no_etag(self):
        self.fake.add_asset(FakeAsset(base.asset_id(20), base.OWNER, b"not a picture", "IMG_4120.JPG", exif=base.exif("Example", "DemoPhone 1", "2016-03-05")))
        status, found, data = self.get(base.asset_id(20))
        self.assertEqual((status, found.get("ETag")), (200, None))
        self.assertEqual(Image.open(io.BytesIO(data)).size, transfer_library.thumbs.PLACEHOLDER_SIZE)
        self.assertEqual(self.cached_files(), [])

    def test_a_cache_that_cannot_be_written_still_serves_the_picture(self):
        with mock.patch.object(os, "rename", side_effect=OSError("disk full")):
            status, _, data = self.get(base.asset_id(1))
        self.assertEqual((status, Image.open(io.BytesIO(data)).format), (200, "JPEG"))
        self.assertEqual(self.cached_files(), [])

    def test_no_more_than_three_originals_are_downloaded_at_once(self):
        for number in range(40, 48):
            self.add(number)
        lock = threading.Lock()
        running = {"now": 0, "peak": 0}
        real = transfer_library.ImmichSource.download

        def slow(source, asset):
            with lock:
                running["now"] += 1
                running["peak"] = max(running["peak"], running["now"])
            time.sleep(0.15)
            try:
                return real(source, asset)
            finally:
                with lock:
                    running["now"] -= 1

        results = []
        with mock.patch.object(transfer_library.ImmichSource, "download", slow):
            threads = [threading.Thread(target=lambda n=n: results.append(self.get(base.asset_id(n))[0])) for n in range(40, 48)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(results, [200] * 8)
        self.assertEqual(running["peak"], transfer_library.DOWNLOADS_AT_ONCE)
        self.assertEqual(transfer_library.DOWNLOADS_AT_ONCE, 3)

    def test_nothing_is_sent_to_immich_that_the_allowlist_refuses(self):
        self.get(base.asset_id(1))
        self.get(base.asset_id(1))
        paths = {path for _, path in self.fake.requests()}
        self.assertFalse([path for path in paths if path.endswith("/thumbnail") or "asset.view" in path])
        self.assertEqual({method for method, _ in self.fake.requests()}, {"GET"})

    def test_the_picture_and_the_304_leak_no_key_or_other_photo(self):
        with base.no_leaks(self, base.KEY, base.OTHER_KEY, base.SECRET_NAME, "Secret Cam", database=self.engine, replies=self.replies):
            self.get(base.asset_id(1))
            self.get(base.asset_id(1))
            self.get(base.asset_id(1), {"If-None-Match": f'"{self.sha}"'})
            self.get(base.asset_id(9))


if __name__ == "__main__":
    unittest.main()

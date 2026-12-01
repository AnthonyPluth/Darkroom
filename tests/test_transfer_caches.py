import hashlib
import io
import os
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
    return immich.LibraryShots(tuple(numbers), True)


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

    def test_a_failed_load_caches_nothing(self):
        def broken():
            raise immich.ImmichFailed("down")

        with self.assertRaises(immich.ImmichFailed):
            self.cache.get(1, self.owner, "key", broken)
        self.assertEqual(len(self.cache.entries), 0)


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

    def test_a_link_in_place_of_the_file_is_not_followed(self):
        outside = self.data_dir / "secret.jpg"
        outside.write_bytes(picture())
        path = self.cache.path_of(7, ASSET, SHA)
        path.parent.mkdir(parents=True)
        path.symlink_to(outside)
        self.assertIsNone(self.cache.read(7, ASSET, SHA, valid))
        self.assertTrue(outside.exists())

    def test_a_write_is_atomic_and_leaves_no_temporary_file_when_it_fails(self):
        with mock.patch.object(os, "replace", side_effect=OSError("disk full")):
            self.assertFalse(self.cache.write(7, ASSET, SHA, picture()))
        self.assertEqual(self.files(), [])
        with mock.patch.object(os, "fsync", side_effect=OSError("io")):
            self.assertFalse(self.cache.write(7, ASSET, SHA, picture()))
        self.assertEqual(self.files(), [])

    def test_a_reader_never_sees_a_half_written_file(self):
        seen = []
        real = os.replace

        def checking(source, target):
            seen.append(self.cache.read(7, ASSET, SHA, valid))
            real(source, target)

        with mock.patch.object(os, "replace", checking):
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
        old, fresh = folder / ".part-old", folder / ".part-fresh"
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


def sha_of(number):
    return hashlib.sha1(base.jpeg(), usedforsecurity=False).hexdigest()


class ListingThroughTheRoutesTests(base.TransferCase):
    def setUp(self):
        super().setUp()
        self.person_signed_in()
        self.library()

    def searches(self):
        return [1 for method, path in self.fake.requests() if method == "POST" and path == "/api/search/metadata"]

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
        self.assertIn("private, max-age=3600", found.get_all("Cache-Control"))
        for sent in (f'"{self.sha}"', f'W/"{self.sha}"', f'"other", "{self.sha}"'):
            with self.subTest(sent):
                status, found, data = self.get(base.asset_id(1), {"If-None-Match": sent})
                self.assertEqual((status, data, found["ETag"], "private, max-age=3600" in found.get_all("Cache-Control")), (304, b"", f'"{self.sha}"', True))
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
        with mock.patch.object(os, "replace", side_effect=OSError("disk full")):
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

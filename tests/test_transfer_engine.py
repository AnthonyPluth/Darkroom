import dataclasses
import hashlib
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from sqlalchemy import insert, select, update
from sqlalchemy.orm import Session

from darkroom.domain import backfill, immich_reconcile, managed_metadata, transfer_engine, transfer_ledger
from darkroom.providers import immich
from darkroom.server import jobs
from darkroom.storage import secretbox
from darkroom.storage.models import Event, ManagedAssetVersion, ManagedImportIntent, ManagedImportReceipt, MediaItem, Person, Transfer, TransferItem
from tests.fakes.immich import FakeAsset, FakeImmich, FakePerson, extract
from tests.fixtures import media as fixtures
from tests.fixtures.media import TINY_VIDEO
from tests.privacy import no_leaks
from tests.shared import settings_from, shared_database

OWNER = "11111111-1111-4111-8111-111111111111"
RECEIVER = "22222222-2222-4222-8222-222222222222"
JO_KEY = "transfer-jo-key-canary"
SAM_KEY = "transfer-sam-key-canary"
ADMIN_KEY = "transfer-admin-key-canary"
SECRET = "transfer-secret-key-canary"
NOW = 1_800_000_000.0
GRANTS = ("asset.download", "asset.read", "asset.upload", "server.about", "user.read")
DELETE = ("DELETE", "/api/assets")
NO_PAUSE = transfer_engine.Tools(pause=lambda seconds: None)


class Crash(BaseException):
    pass


def sha1(data):
    return hashlib.sha1(data, usedforsecurity=False).hexdigest()


def seed_rows(engine):
    with engine.begin() as connection:
        for number, (name, slug, user, key) in enumerate((("Jo", "jo", OWNER, JO_KEY), ("Sam", "sam", RECEIVER, SAM_KEY)), start=1):
            connection.execute(insert(Person).values(id=number, name=name, slug=slug, originals_path=f"{slug}/originals", google_only_path=f"{slug}/google-only",
                                                      created=1.0, immich_user_id=user, immich_api_key_sealed=secretbox.seal(key, SECRET)))


class TransferWorld(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.settings = dataclasses.replace(settings_from(), data_dir=self.folder / "data", secret_key=SECRET)
        self.engine = shared_database(self, "transfer-engine", seed_rows, migrate=True)
        self.fake = FakeImmich([FakePerson("jo", OWNER, "lib-jo", JO_KEY), FakePerson("sam", RECEIVER, "lib-sam", SAM_KEY)], ADMIN_KEY).start()
        self.addCleanup(self.fake.stop)
        self.fake.state.version, self.fake.state.permissions, self.fake.state.admins = "v3.4.1", GRANTS, ("jo",)
        self.client = immich.Client(self.fake.url, ADMIN_KEY, timeout=5)
        self.opened = Session(self.engine, expire_on_commit=False)
        self.addCleanup(self.opened.close)
        self.counter = 0

    def person(self, slug):
        self.opened.expire_all()
        return self.opened.execute(select(Person).where(Person.slug == slug)).scalar_one()

    def jpeg(self, **tags):
        self.counter += 1
        fields = {"taken": f"2021:03:0{self.counter} 10:00:00", "offset": "+01:00", "gps": (45.4, 12.3), "colour": (self.counter, 9, 9)} | tags
        path = fixtures.make_jpeg(self.folder / f"scratch-{self.counter}.jpg", **fields)
        data = path.read_bytes()
        path.unlink()
        return data

    def photo(self, **fields):
        data = fields.pop("data", None) or self.jpeg()
        asset = FakeAsset(str(uuid.uuid4()), OWNER, data, name=fields.pop("name", f"IMG_{self.counter:04d}.JPG"), exif=extract(data, None), **fields)
        return self.fake.add_asset(asset)

    def live(self):
        data = self.jpeg()
        video_id, still_id = str(uuid.uuid4()), str(uuid.uuid4())
        video_exif = {"dateTimeOriginal": "2021-03-05T08:00:00.000Z", "timeZone": "UTC+02:00", "latitude": None, "longitude": None, "description": None}
        video = self.fake.add_asset(FakeAsset(video_id, OWNER, TINY_VIDEO.read_bytes(), name="IMG_7002.MOV", kind="VIDEO", visibility="hidden", exif=video_exif))
        still = self.fake.add_asset(FakeAsset(still_id, OWNER, data, name="IMG_7002.JPG", exif=extract(data, None), live_video_id=video_id))
        return still, video

    def readers(self):
        return transfer_engine.readers_of(self.settings, self.person("jo"), self.person("sam"), self.client)

    def plan(self, *assets):
        return transfer_engine.plan(self.opened, self.person("jo"), self.person("sam"), [asset.id for asset in assets], self.readers(), NOW)

    def tick(self, times=1, at=NOW):
        found = None
        for step in range(times):
            found = transfer_engine.run_all(self.opened, self.settings, at + step, self.client, NO_PAUSE)
        return found

    def finish(self, limit=12, at=NOW):
        for _ in range(limit):
            self.tick(at=at)
            if not self.items(("planned", "verified", "trash_requested")):
                return
        self.fail("the transfer did not finish")

    def items(self, states=None):
        self.opened.expire_all()
        query = select(TransferItem).order_by(TransferItem.id)
        if states is not None:
            query = query.where(TransferItem.state.in_(states))
        return list(self.opened.execute(query).scalars())

    def states(self):
        return [item.state for item in self.items()]

    def owned(self, user):
        return [asset for asset in self.fake.state.assets if asset.owner_id == user]

    def deletes(self):
        return [request for request in self.fake.requests() if request == DELETE]

    def untouched(self, *assets):
        self.assertEqual(self.deletes(), [])
        self.assertEqual(self.fake.state.trashes, [])
        self.assertFalse(any(asset.trashed for asset in assets))

    def spool(self):
        folder = self.settings.data_dir / transfer_engine.SPOOL_FOLDER
        return sorted(folder.iterdir()) if folder.exists() else []


class MoveTests(TransferWorld):
    def test_a_photo_is_uploaded_verified_and_only_then_trashed_one_id_without_force(self):
        source = self.photo()
        with no_leaks(self, JO_KEY, SAM_KEY, ADMIN_KEY, SECRET, database=self.engine):
            self.plan(source)
            self.finish()
        (item,) = self.items()
        self.assertEqual((item.state, item.reason, item.source_sha1), ("trashed", None, sha1(source.data)))
        (copy,) = self.owned(RECEIVER)
        self.assertEqual((sha1(copy.data), copy.trashed, copy.name), (sha1(source.data), False, source.name))
        self.assertEqual(copy.exif["dateTimeOriginal"], source.exif["dateTimeOriginal"])
        self.assertEqual(managed_metadata.zone_offset(copy.exif["timeZone"], 0), managed_metadata.zone_offset(source.exif["timeZone"], 0))
        self.assertTrue(source.trashed)
        self.assertEqual(self.fake.state.trashes, [{"ids": [source.id], "force": False}])
        self.assertEqual(self.spool(), [])
        self.opened.expire_all()
        self.assertEqual(self.opened.execute(select(Transfer.state)).scalar_one(), "finished")
        intent = self.opened.execute(select(ManagedImportIntent)).scalar_one()
        self.assertEqual((intent.kind, intent.owner_id, intent.export_id, intent.person_id), ("transfer", RECEIVER, None, 2))
        self.assertEqual([row.state for row in self.opened.execute(select(ManagedImportReceipt)).scalars()], ["committed"])

    def test_a_second_run_changes_nothing_and_a_replanned_photo_is_not_taken_twice(self):
        source = self.photo()
        self.plan(source)
        self.finish()
        requests = len(self.fake.requests())
        self.tick(3)
        self.assertEqual(len(self.fake.requests()), requests)
        again = transfer_engine.plan(self.opened, self.person("jo"), self.person("sam"), [source.id], self.readers(), NOW + 10)
        self.assertEqual(self.items(("planned",)), [])
        self.assertEqual(len(self.owned(RECEIVER)), 1)
        self.assertIsNotNone(again.id)

    def test_a_photo_the_target_already_has_counts_as_the_copy(self):
        source = self.photo()
        self.fake.add_asset(FakeAsset(str(uuid.uuid4()), RECEIVER, source.data, name="IMG_OWN.JPG", exif=dict(source.exif)))
        self.plan(source)
        self.finish()
        self.assertEqual(self.states(), ["trashed"])
        self.assertEqual(len(self.owned(RECEIVER)), 1)
        self.assertTrue(source.trashed)

    def test_the_date_place_and_description_of_the_source_travel_with_the_photo(self):
        source = self.photo()
        source.exif = dict(source.exif) | {"description": "A made-up quay", "latitude": 12.5, "longitude": 3.25}
        self.plan(source)
        self.finish()
        (copy,) = self.owned(RECEIVER)
        self.assertEqual((copy.exif["description"], round(copy.exif["latitude"], 4), round(copy.exif["longitude"], 4)), ("A made-up quay", 12.5, 3.25))
        self.assertEqual(self.states(), ["trashed"])

    def test_a_live_photo_moves_as_one_unit_and_stays_linked(self):
        still, video = self.live()
        self.plan(still)
        self.finish()
        (item,) = self.items()
        self.assertEqual((item.state, item.video_asset_id, item.video_sha1), ("trashed", video.id, sha1(video.data)))
        copies = {asset.kind: asset for asset in self.owned(RECEIVER)}
        self.assertEqual(set(copies), {"IMAGE", "VIDEO"})
        self.assertEqual((copies["IMAGE"].live_video_id, copies["VIDEO"].visibility), (copies["VIDEO"].id, "hidden"))
        self.assertTrue(still.trashed and video.trashed)
        self.assertEqual(sorted(body["ids"][0] for body in self.fake.state.trashes), sorted([still.id, video.id]))

    def test_a_video_on_its_own_and_a_hidden_video_are_refused_and_nothing_is_sent(self):
        _, hidden = self.live()
        alone = self.fake.add_asset(FakeAsset(str(uuid.uuid4()), OWNER, TINY_VIDEO.read_bytes(), name="MOV_1.MOV", kind="VIDEO"))
        self.plan(alone, hidden)
        self.assertEqual(self.states(), ["refused", "refused"])
        self.tick(3)
        self.untouched(alone, hidden)
        self.assertEqual(self.owned(RECEIVER), [])


class RefusalTests(TransferWorld):
    def test_a_key_that_cannot_trash_refuses_the_whole_transfer_before_anything_is_sent(self):
        source = self.photo()
        self.fake.state.admins = ()
        with self.assertRaisesRegex(transfer_engine.Refused, "only when the person's Immich user is an administrator"):
            self.plan(source)
        self.assertEqual(self.items(), [])
        self.assertEqual(self.opened.execute(select(Transfer.id)).all(), [])
        self.assertNotIn(("POST", "/api/assets"), self.fake.requests())
        self.untouched(source)

    def test_a_transfer_to_oneself_or_to_a_person_without_a_key_is_refused(self):
        source = self.photo()
        readers = self.readers()
        with self.assertRaises(transfer_engine.Refused):
            transfer_engine.plan(self.opened, self.person("jo"), self.person("jo"), [source.id], readers, NOW)
        sam = self.person("sam")
        sam.immich_api_key_sealed = None
        self.opened.commit()
        with self.assertRaisesRegex(transfer_engine.Refused, "no Immich user and key"):
            transfer_engine.plan(self.opened, self.person("jo"), sam, [source.id], readers, NOW)
        self.untouched(source)

    def test_the_provider_trashes_only_for_an_administrator_one_canonical_id_and_never_force(self):
        source = self.photo()
        reader = immich.ManagedReader(self.client, JO_KEY, OWNER, access="read_or_import")
        self.fake.state.admins = ()
        with self.assertRaises(immich.NotPermitted):
            reader.transfer_trash(source.id)
        self.assertNotIn(DELETE, self.fake.requests())
        self.fake.state.admins = ("jo",)
        for bad in (immich.ManagedReader(self.client, JO_KEY, OWNER, access="import"), immich.ManagedReader(self.client, JO_KEY, OWNER, access="read", form="all")):
            with self.assertRaises(immich.NotPermitted):
                bad.transfer_trash(source.id)
        with self.assertRaises(immich.ImmichFailed):
            reader.transfer_trash("not-an-id")
        self.assertNotIn(DELETE, self.fake.requests())
        reader.transfer_trash(source.id)
        self.assertEqual(self.fake.state.trashes, [{"ids": [source.id], "force": False}])
        self.assertTrue(reader.is_in_trash(source.id))


class NotConfirmedTests(TransferWorld):
    def reach(self, state):
        source = self.photo()
        self.plan(source)
        for _ in range(8):
            if self.states() == [state]:
                return source
            self.tick()
        self.fail(f"never reached {state}: {self.states()}")

    def test_an_upload_that_fails_leaves_the_source_untouched_and_retries_later(self):
        source = self.photo()
        self.plan(source)
        self.fake.state.intercept = lambda method, path, slug: 500 if (method, path, slug) == ("POST", "/api/assets", "sam") else None
        self.tick(4)
        self.assertEqual(self.states(), ["planned"])
        self.untouched(source)
        self.fake.state.intercept = None
        self.finish()
        self.assertEqual(self.states(), ["trashed"])

    def test_metadata_that_does_not_arrive_leaves_the_source_untouched(self):
        source = self.photo()
        self.fake.state.wrong_zone = False
        self.plan(source)
        self.fake.state.ignore_updates = False
        with mock.patch.object(type(self.fake.state), "extraction_delay", 0.0):
            self.fake.state.extraction_delay = 3600.0
            self.tick(4)
        self.assertEqual(self.states(), ["planned"])
        self.untouched(source)

    def test_a_copy_that_differs_from_the_source_in_date_is_refused_and_the_source_stays(self):
        source = self.photo()
        self.plan(source)
        with mock.patch.object(transfer_engine, "matches_source", return_value=False):
            self.tick(6)
        self.assertEqual(self.states(), ["refused"])
        self.assertIn("differs", self.items()[0].reason)
        self.untouched(source)

    def test_a_target_copy_that_vanishes_before_the_trash_stops_it_with_no_delete_sent(self):
        source = self.reach("verified")
        (copy,) = self.owned(RECEIVER)
        copy.trashed = True
        self.tick(3)
        self.assertEqual(self.states(), ["verified"])
        self.untouched(source)

    def test_a_source_that_changed_after_it_was_chosen_is_refused(self):
        source = self.photo()
        self.plan(source)
        source.data = b"another file"
        source.checksum = None
        self.tick(3)
        self.assertEqual(self.states(), ["refused"])
        self.untouched(source)
        self.assertEqual(self.owned(RECEIVER), [])

    def test_a_source_that_left_the_library_is_refused(self):
        source = self.photo()
        self.plan(source)
        source.trashed = True
        self.tick(3)
        self.assertEqual(self.states(), ["refused"])
        self.assertEqual(self.deletes(), [])

    def stays_requested(self, change):
        source = self.reach("trash_requested")
        change()
        self.tick(3)
        self.assertEqual(self.states(), ["trash_requested"])
        self.assertFalse(source.trashed)
        self.assertIsNotNone(self.items()[0].reason)
        self.assertGreater(self.items()[0].attempts, 0)

    def test_a_delete_that_immich_refuses_keeps_the_request_and_never_says_trashed(self):
        def refuse():
            self.fake.state.trash_status = 403
        self.stays_requested(refuse)

    def test_a_delete_that_fails_keeps_the_request_and_never_says_trashed(self):
        def fail():
            self.fake.state.trash_status = 500
        self.stays_requested(fail)

    def test_a_delete_that_is_accepted_but_leaves_the_photo_out_of_the_trash_is_not_confirmed(self):
        def ignore():
            self.fake.state.trash_ignored = True
        self.stays_requested(ignore)
        self.assertGreater(len(self.fake.state.trashes), 0)

    def test_losing_the_administrator_right_before_the_trash_sends_no_delete_at_all(self):
        source = self.reach("trash_requested")
        self.fake.state.admins = ()
        self.tick(3)
        self.assertEqual(self.states(), ["trash_requested"])
        self.untouched(source)
        self.fake.state.admins = ("jo",)
        self.finish()
        self.assertEqual(self.states(), ["trashed"])


class CrashTests(TransferWorld):
    def run_until_done(self):
        self.opened.rollback()
        self.opened.close()
        self.finish(20)

    def check_end(self, *sources):
        self.assertEqual(self.states(), ["trashed"] * len(self.items()))
        self.assertTrue(all(source.trashed for source in sources))
        self.assertEqual(len([a for a in self.owned(RECEIVER)]), sum(2 if source.live_video_id else 1 for source in sources))
        self.assertEqual(self.spool(), [])

    def test_a_crash_at_every_database_step_resumes_without_a_second_copy_or_a_lost_photo(self):
        probe = self.photo()
        self.plan(probe)
        calls = 0
        real = transfer_engine.Engine.move

        def counting(engine, *args, **kwargs):
            nonlocal calls
            calls += 1
            return real(engine, *args, **kwargs)
        with mock.patch.object(transfer_engine.Engine, "move", counting):
            self.finish()
        steps = calls
        self.assertGreaterEqual(steps, 3)
        for crash_at in range(1, steps + 1):
            with self.subTest(crash_at=crash_at):
                self.fake.state.assets.clear()
                self.fake.state.trashes.clear()
                self.opened.execute(update(TransferItem).values(state="refused", reason="again"))
                self.opened.commit()
                source = self.photo()
                self.plan(source)
                seen = 0

                def crashing(engine, *args, wanted=crash_at, **kwargs):
                    nonlocal seen
                    seen += 1
                    if seen == wanted:
                        raise Crash
                    return real(engine, *args, **kwargs)
                with mock.patch.object(transfer_engine.Engine, "move", crashing):
                    with self.assertRaises(Crash):
                        for _ in range(12):
                            self.tick()
                self.run_until_done()
                self.opened = Session(self.engine, expire_on_commit=False)
                self.addCleanup(self.opened.close)
                live = [item for item in self.items() if item.source_asset_id == source.id]
                self.assertEqual([item.state for item in live], ["trashed"])
                self.assertEqual(len(self.owned(RECEIVER)), 1)
                self.assertTrue(source.trashed)

    def test_a_crash_after_the_upload_was_sent_finds_the_asset_by_its_checksum_instead_of_sending_twice(self):
        source = self.photo()
        self.plan(source)
        real = immich.Client.upload

        def lost(client, key, body):
            real(client, key, body)
            raise Crash
        with mock.patch.object(immich.Client, "upload", lost), self.assertRaises(Crash):
            self.tick()
        self.assertEqual(len(self.owned(RECEIVER)), 1)
        self.opened.rollback()
        self.tick(2)
        self.assertEqual(self.states(), ["planned"])
        self.finish(20, at=NOW + 2 * transfer_engine.managed_upload.LEASE_SECONDS)
        self.assertEqual(len(self.owned(RECEIVER)), 1)
        self.assertEqual(self.states(), ["trashed"])

    def test_a_crash_between_the_two_trash_calls_of_a_pair_finishes_the_second_one_later(self):
        still, video = self.live()
        self.plan(still)
        real = immich.ManagedReader.transfer_trash
        count = 0

        def second_crashes(reader, asset_id):
            nonlocal count
            count += 1
            if count == 2:
                raise Crash
            return real(reader, asset_id)
        with mock.patch.object(immich.ManagedReader, "transfer_trash", second_crashes), self.assertRaises(Crash):
            self.finish()
        self.assertEqual(sorted((still.trashed, video.trashed)), [False, True])
        self.assertEqual(len(self.owned(RECEIVER)), 2)
        self.opened.rollback()
        self.finish(20)
        self.assertTrue(still.trashed and video.trashed)
        self.assertEqual(self.states(), ["trashed"])


class HalfPairTests(TransferWorld):
    def test_a_pair_whose_copies_are_not_linked_is_never_trashed_in_either_half(self):
        still, video = self.live()
        self.fake.state.keep_unlinked = True
        self.plan(still)
        self.tick(8)
        self.assertNotEqual(self.states(), ["trashed"])
        self.untouched(still, video)

    def test_a_pair_whose_video_upload_fails_is_never_trashed_in_either_half(self):
        still, video = self.live()
        self.plan(still)
        sent = 0

        def second_upload_fails(method, path, slug):
            nonlocal sent
            if (method, path, slug) == ("POST", "/api/assets", "sam"):
                sent += 1
                return 500 if sent > 1 else None
            return None
        self.fake.state.intercept = second_upload_fails
        self.tick(8)
        self.assertEqual(self.states(), ["planned"])
        self.untouched(still, video)

    def test_both_copies_are_verified_in_the_target_before_the_first_delete_is_sent(self):
        still, _video = self.live()
        self.plan(still)
        real = immich.Client.trash_asset
        seen = []

        def watching(client, key, asset_id):
            seen.append(sorted(asset.kind for asset in self.owned(RECEIVER) if not asset.trashed))
            return real(client, key, asset_id)
        with mock.patch.object(immich.Client, "trash_asset", watching):
            self.finish()
        self.assertEqual(seen, [["IMAGE", "VIDEO"], ["IMAGE", "VIDEO"]])


class SkipTests(TransferWorld):
    def moved(self):
        source = self.photo()
        self.plan(source)
        self.finish()
        return source

    def media_item(self, source):
        with self.engine.begin() as connection:
            return connection.execute(insert(MediaItem).values(person_id=1, path="jo/originals/immich/IMG_0001.JPG", source="phone", sha1=sha1(source.data), bytes=len(source.data),
                                                               mtime=1.0, indexed_at=1.0)).inserted_primary_key[0]

    def test_the_ledger_covers_a_request_a_trash_and_a_restore_but_not_a_refusal_or_a_plan(self):
        source = self.photo()
        self.plan(source)
        self.assertFalse(transfer_ledger.transferred(self.opened, 1, sha1(source.data)))
        for state, covered in (("verified", False), ("trash_requested", True)):
            self.opened.execute(update(TransferItem).values(state=state, trash_requested_at=1.0 if covered else None))
            self.opened.commit()
            self.assertEqual(transfer_ledger.transferred(self.opened, 1, sha1(source.data)), covered)
        source.trashed = False
        self.assertTrue(transfer_ledger.transferred(self.opened, 1, sha1(source.data)))
        self.assertFalse(transfer_ledger.transferred(self.opened, 2, sha1(source.data)))
        self.assertFalse(transfer_ledger.transferred(self.opened, 1, None))

    def test_the_backfill_skips_a_moved_photo_even_after_the_source_is_restored(self):
        source = self.photo()
        item_id = self.media_item(source)
        self.plan(source)
        left = lambda: self.opened.scalars(select(MediaItem.id).where(*backfill.left_to_do(self.person("jo")))).all()
        self.assertEqual(left(), [item_id])
        self.finish()
        self.assertEqual(left(), [])
        source.trashed = False
        self.assertEqual(left(), [])
        self.assertEqual([row.id for row in backfill.takeout_sources(self.opened, self.person("jo"))], [])

    def test_the_pixel_queue_is_not_offered_a_moved_photo(self):
        source = self.photo()
        item_id = self.media_item(source)
        queue = immich_reconcile.PixelFolderQueue()
        with mock.patch("darkroom.domain.pixel_folder.pixels_serving", return_value=True), mock.patch("darkroom.domain.pixel_folder.queue") as queued:
            self.assertTrue(queue.offer(self.opened, self.person("jo"), self.opened.get(MediaItem, item_id), NOW))
            queued.reset_mock()
            self.plan(source)
            self.finish()
            self.assertFalse(queue.offer(self.opened, self.person("jo"), self.opened.get(MediaItem, item_id), NOW))
            queued.assert_not_called()

    def test_the_moved_source_version_stops_counting_for_parity(self):
        source = self.photo()
        with self.engine.begin() as connection:
            connection.execute(insert(ManagedAssetVersion).values(person_id=1, owner_id=OWNER, asset_id=source.id, sha1=sha1(source.data), bytes=len(source.data), kind="IMAGE",
                                                                   state="bytes_verified", metadata_snapshot="{}", seen_at=1.0, bytes_verified_at=1.0))
        self.plan(source)
        self.finish()
        self.assertEqual(self.opened.execute(select(ManagedAssetVersion.state)).scalar_one(), "superseded")


class SpoolTests(TransferWorld):
    def test_the_spool_is_empty_after_a_failure_and_stale_files_are_cleared_at_the_start_of_a_run(self):
        source = self.photo()
        self.plan(source)
        stale = transfer_engine.spool_directory(self.settings) / "original-stale"
        stale.write_bytes(b"left by a crash")
        self.fake.state.intercept = lambda method, path, slug: 500 if (method, path, slug) == ("POST", "/api/assets", "sam") else None
        self.tick(2)
        self.assertEqual(self.spool(), [])

    def test_a_size_that_does_not_match_what_immich_reports_is_refused(self):
        source = self.photo(reported_size=3)
        self.plan(source)
        self.tick(3)
        self.assertNotEqual(self.states(), ["trashed"])
        self.assertEqual(self.owned(RECEIVER), [])
        self.untouched(source)


class DriftTests(TransferWorld):
    EDITS = {"date": {"dateTimeOriginal": "2021-03-01T09:00:30.000Z"}, "place": {"latitude": 10.0, "longitude": 10.0}, "description": {"description": "edited later"}}

    def reach(self, state, *assets):
        self.plan(*assets)
        for _ in range(10):
            if self.states() == [state]:
                return
            self.tick()
        self.fail(f"never reached {state}: {self.states()}")

    def edit(self, asset, **fields):
        asset.exif = dict(asset.exif) | fields

    def refused(self, *sources):
        self.assertEqual(self.states(), ["refused"])
        self.assertEqual(self.items()[0].reason, transfer_engine.DRIFTED)
        self.untouched(*sources)
        self.tick(3)
        self.assertEqual(self.states(), ["refused"])
        self.untouched(*sources)
        self.opened.expire_all()
        self.assertEqual(self.opened.execute(select(Event.type).where(Event.type == "transfer_item_drifted")).all(), [("transfer_item_drifted",)])

    def test_a_source_edited_after_it_was_verified_is_never_trashed_whatever_was_edited(self):
        for state in ("verified", "trash_requested"):
            for name, fields in self.EDITS.items():
                with self.subTest(state=state, edited=name):
                    self.setUp()
                    source = self.photo()
                    self.reach(state, source)
                    self.edit(source, **fields)
                    self.tick(3)
                    self.refused(source)

    def test_a_target_edited_after_it_was_verified_is_never_trashed(self):
        for name, fields in self.EDITS.items():
            with self.subTest(edited=name):
                self.setUp()
                source = self.photo()
                self.reach("verified", source)
                (copy,) = self.owned(RECEIVER)
                self.edit(copy, **fields)
                self.tick(3)
                self.refused(source)

    def test_a_pair_member_edited_after_it_was_verified_trashes_neither_half(self):
        for member in ("video", "still"):
            with self.subTest(member=member):
                self.setUp()
                still, video = self.live()
                self.reach("verified", still)
                self.edit(video if member == "video" else still, **self.EDITS["date"])
                self.tick(3)
                self.refused(still, video)

    def test_a_pair_member_edited_between_the_two_trash_calls_keeps_the_second_half_and_never_loops_silently(self):
        still, video = self.live()
        self.reach("trash_requested", still)
        real = immich.Client.trash_asset
        calls = 0

        def edit_after_the_first(client, key, asset_id):
            nonlocal calls
            real(client, key, asset_id)
            calls += 1
            if calls == 1:
                self.edit(video, **self.EDITS["description"])
        with mock.patch.object(immich.Client, "trash_asset", edit_after_the_first):
            self.tick(3)
        self.assertEqual(self.states(), ["trash_requested"])
        self.assertEqual(self.items()[0].reason, transfer_engine.DRIFTED_AFTER_A_HALF)
        self.assertEqual((calls, sorted((still.trashed, video.trashed))), (1, [False, True]))
        self.tick(3)
        self.assertEqual(calls, 1)

    def test_an_unchanged_photo_still_trashes_after_the_recheck(self):
        source = self.photo()
        self.reach("trash_requested", source)
        self.tick(2)
        self.assertEqual(self.states(), ["trashed"])
        self.assertTrue(source.trashed)


class JobTests(TransferWorld):
    def test_the_job_is_registered_runs_on_its_own_thread_and_does_nothing_without_a_transfer(self):
        settings = dataclasses.replace(self.settings, immich_url=self.fake.url, immich_admin_key=ADMIN_KEY)
        scheduler = jobs.build(settings, self.engine)
        job = scheduler.jobs["transfers.tick"]
        self.assertEqual((job.interval, job.own_thread), (jobs.TRANSFER_TICK_SECONDS, True))
        scheduler.run_one("transfers.tick", NOW)
        self.assertEqual(self.fake.requests(), [])
        source = self.photo()
        self.plan(source)
        for step in range(6):
            scheduler.run_one("transfers.tick", NOW + step)
        self.assertEqual(self.states(), ["trashed"])
        self.assertTrue(source.trashed)

    def test_the_job_does_nothing_while_immich_is_not_configured(self):
        scheduler = jobs.build(dataclasses.replace(self.settings, immich_url=""), self.engine)
        source = self.photo()
        self.plan(source)
        requests = len(self.fake.requests())
        scheduler.run_one("transfers.tick", NOW)
        self.assertEqual((len(self.fake.requests()), self.states()), (requests, ["planned"]))


class MatchTests(unittest.TestCase):
    def test_a_copy_matches_its_source_only_in_date_place_and_description(self):
        source = immich.Extracted("2021-03-05T08:00:00.000Z", "UTC+02:00", 45.4, 12.3, "quay")
        same = immich.Extracted("2021-03-05T08:00:00.400Z", "UTC+02:00", 45.4, 12.3, "quay")
        self.assertTrue(transfer_engine.matches_source(source, same))
        for other in (immich.Extracted("2021-03-05T08:00:05.000Z", "UTC+02:00", 45.4, 12.3, "quay"), immich.Extracted("2021-03-05T08:00:00.000Z", "UTC+00:00", 45.4, 12.3, "quay"),
                      immich.Extracted("2021-03-05T08:00:00.000Z", "UTC+02:00", None, None, "quay"), immich.Extracted("2021-03-05T08:00:00.000Z", "UTC+02:00", 45.4, 12.3, None),
                      immich.Extracted(None, None, 45.4, 12.3, "quay"), None):
            self.assertFalse(transfer_engine.matches_source(source, other))
        self.assertTrue(transfer_engine.matches_source(None, None))
        self.assertTrue(transfer_engine.matches_source(immich.Extracted(None, None, None, None, None), immich.Extracted(None, None, None, None, None)))

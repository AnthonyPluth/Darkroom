import contextlib
import dataclasses
import sys
import hashlib
import tempfile
import threading
import types
import unittest
import uuid
from pathlib import Path
from unittest import mock

from sqlalchemy import Update, event, insert, select, update
from sqlalchemy.orm import Session

from darkroom.domain import backfill, holds, immich_reconcile, managed_metadata, transfer_engine, transfer_ledger, transfer_library
from darkroom.providers import immich
from darkroom.server import jobs
from darkroom.storage import secretbox
from darkroom.storage.models import (Event, GoogleAccount, ManagedAssetVersion, ManagedImportIntent, ManagedImportReceipt, ManagedPixelSource, MediaItem, Person, Pixel,
                                     PixelCopy, Transfer, TransferCameraMove, TransferItem)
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
UNHURRIED = 86400.0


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
            found = transfer_engine.run_all(self.opened, self.settings, at + step, self.client, NO_PAUSE, budget=UNHURRIED, steps=1, workers=1)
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
        self.assertEqual(again, transfer_engine.Plan(None, 0, 0, 0, 1))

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


class IntoGuardTests(TransferWorld):
    def test_a_page_is_never_planned_into_another_pairs_transfer(self):
        other = Transfer(source_person_id=self.person("sam").id, target_person_id=self.person("jo").id, created_at=NOW, updated_at=NOW)
        self.opened.add(other)
        self.opened.commit()
        asset = self.photo()
        with self.assertRaisesRegex(transfer_engine.Refused, "belongs to other people"):
            transfer_engine.plan(self.opened, self.person("jo"), self.person("sam"), [asset.id], self.readers(), NOW, into=other.id)
        self.opened.rollback()
        self.assertEqual(self.opened.execute(select(TransferItem)).scalars().all(), [])
        self.assertEqual(self.opened.get(Transfer, other.id).state, "active")
        with self.assertRaisesRegex(transfer_engine.Refused, "belongs to other people"):
            transfer_engine.plan(self.opened, self.person("jo"), self.person("sam"), [asset.id], self.readers(), NOW, into=999_999)


class ListingHoldTests(TransferWorld):
    def test_a_photo_is_not_trashed_when_a_camera_move_starts_listing_just_before_the_trash(self):
        asset = self.photo()
        self.plan(asset)
        real = transfer_engine.Engine.copies_intact
        started = []

        def starting(engine, halves):
            real(engine, halves)
            if not started and sys._getframe(1).f_code.co_name == "trash":
                started.append(1)
                with Session(self.engine) as other:
                    other.add(TransferCameraMove(source_person_id=self.person("jo").id, target_person_id=self.person("sam").id, camera_id="c", created_at=NOW, updated_at=NOW))
                    other.commit()

        with mock.patch.object(transfer_engine.Engine, "copies_intact", starting):
            self.tick(times=8)
        self.assertEqual([row.state for row in self.opened.execute(select(TransferItem)).scalars()], ["trash_requested"])
        self.assertNotIn(("DELETE", "/api/assets"), self.fake.requests())
        self.opened.expire_all()
        self.assertEqual(self.opened.execute(select(TransferItem.reason)).scalar_one(), transfer_engine.LISTING_HOLD)
        self.opened.execute(update(TransferCameraMove).values(state="done"))
        self.opened.commit()
        self.tick(times=8)
        self.assertEqual([row.state for row in self.opened.execute(select(TransferItem)).scalars()], ["trashed"])


class FinishedMarkTests(TransferWorld):
    def unfinished(self, transfer_id):
        with self.engine.connect() as reading:
            return reading.execute(select(TransferItem.id).where(TransferItem.transfer_id == transfer_id, TransferItem.state.not_in(transfer_engine.TERMINAL))).first() is not None

    def waiting_for_the_lock(self):
        if self.engine.dialect.name != "postgresql":
            return False
        with self.engine.connect() as reading:
            return reading.exec_driver_sql("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND NOT granted)").scalar_one()

    def test_a_chunk_planned_into_the_transfer_while_it_is_being_marked_finished_is_carried_later(self):
        first, late = self.photo(), self.photo()
        moved = self.plan(first).transfer.id
        with Session(self.engine, expire_on_commit=False) as loading:
            jo, sam = loading.get(Person, 1), loading.get(Person, 2)
            loading.expunge_all()
        readers = transfer_engine.readers_of(self.settings, jo, sam, self.client)
        planner, errors = [], []

        def plan_late():
            try:
                with Session(self.engine, expire_on_commit=False) as other:
                    transfer_engine.plan(other, jo, sam, [late.id], readers, NOW, into=moved)
            except BaseException as error:
                errors.append(error)

        def between(connection, statement, *_):
            if planner or not isinstance(statement, Update) or statement.table.name != Transfer.__tablename__ or self.unfinished(moved):
                return
            planner.append(threading.Thread(target=plan_late))
            planner[0].start()
            for _ in range(2000):
                if not planner[0].is_alive() or self.waiting_for_the_lock():
                    return
                planner[0].join(0.01)
            self.fail("the planner neither finished nor waited for the write lock")

        event.listen(self.engine, "before_execute", between)
        self.addCleanup(event.remove, self.engine, "before_execute", between)
        for step in range(12):
            self.tick(at=NOW + step)
            if planner:
                planner[0].join(20)
            self.opened.expire_all()
            if self.opened.get(Transfer, moved).state == "finished":
                self.assertFalse(self.unfinished(moved))
        self.assertEqual((len(planner), errors), (1, []))
        self.assertEqual(self.states(), ["trashed", "trashed"])
        self.assertEqual(self.opened.get(Transfer, moved).state, "finished")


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
        for bad in (immich.ManagedReader(self.client, JO_KEY, OWNER, access="import"), immich.ManagedReader(self.client, JO_KEY, OWNER, access="read"), immich.ManagedReader(self.client, JO_KEY, OWNER, access="fill")):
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
        self.finish(at=NOW + 100000)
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
        self.finish(at=NOW + 100000)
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


class Reaching(TransferWorld):
    def reach(self, state, *assets):
        self.plan(*assets)
        for _ in range(10):
            if self.states() == [state]:
                return
            self.tick()
        self.fail(f"never reached {state}: {self.states()}")

    def edit(self, asset, **fields):
        asset.exif = dict(asset.exif) | fields


class ReplanTests(Reaching):
    def no_offset(self):
        source = self.photo(data=self.jpeg(offset=None, gps=None))
        source.exif = dict(source.exif) | {"timeZone": None}
        return source

    def replan(self, *assets, target="sam", at=NOW + 50):
        return transfer_engine.plan(self.opened, self.person("jo"), self.person(target), [asset.id for asset in assets], self.readers(target), at)

    def readers(self, target="sam"):
        return transfer_engine.readers_of(self.settings, self.person("jo"), self.person(target), self.client)

    def test_a_refused_photo_is_planned_again_and_then_moves(self):
        source = self.no_offset()
        first = self.plan(source)
        self.assertEqual((first.planned, first.reopened, first.refused, first.skipped), (1, 0, 0, 0))
        self.tick()
        self.assertEqual(self.states(), ["refused"])
        source.exif = dict(source.exif) | {"timeZone": "UTC+01:00"}
        again = self.replan(source)
        self.assertEqual((again.planned, again.reopened, again.refused, again.skipped), (0, 1, 0, 0))
        self.assertNotEqual(again.transfer.id, first.transfer.id)
        (item,) = self.items()
        self.assertEqual((item.state, item.attempts, item.reason, item.transfer_id), ("planned", 0, None, again.transfer.id))
        self.finish(at=NOW + 100)
        self.assertEqual(self.states(), ["trashed"])
        self.assertTrue(source.trashed)
        self.assertEqual(len(self.owned(RECEIVER)), 1)

    def test_a_photo_that_gave_up_or_drifted_can_be_planned_again_with_a_clean_backoff(self):
        source = self.photo()
        self.plan(source)
        self.fake.state.intercept = lambda method, path, slug: 500 if (method, path, slug) == ("POST", "/api/assets", "sam") else None
        at = NOW
        for _ in range(transfer_engine.MAX_ATTEMPTS * 2):
            at += 4000
            self.tick(at=at)
        self.assertEqual(self.states(), ["refused"])
        self.fake.state.intercept = None
        again = self.replan(source, at=at + 10)
        self.assertEqual(again.reopened, 1)
        self.finish(at=at + 100)
        self.assertEqual(self.states(), ["trashed"])

    def test_photos_in_progress_or_moved_or_in_the_ledger_are_not_planned_again(self):
        done, running, held = self.photo(), self.photo(), self.photo()
        self.plan(done)
        self.finish()
        self.plan(running)
        self.tick()
        before = [(item.id, item.state, item.transfer_id) for item in self.items()]
        again = self.replan(done, running)
        self.assertEqual((again.transfer, again.planned, again.reopened, again.refused, again.skipped), (None, 0, 0, 0, 2))
        self.assertEqual([(item.id, item.state, item.transfer_id) for item in self.items()], before)
        self.opened.expire_all()
        self.assertEqual(len(self.opened.execute(select(Transfer.id)).all()), 2)
        self.assertIsNotNone(held)

    def test_a_refused_row_is_planned_again_for_another_person(self):
        with self.engine.begin() as connection:
            connection.execute(insert(Person).values(id=3, name="Kim", slug="kim", originals_path="kim/originals", google_only_path="kim/google-only", created=1.0,
                                                      immich_user_id="33333333-3333-4333-8333-333333333333", immich_api_key_sealed=secretbox.seal("kim-key-canary", SECRET)))
        self.fake.state.people.append(FakePerson("kim", "33333333-3333-4333-8333-333333333333", "lib-kim", "kim-key-canary"))
        source = self.no_offset()
        self.plan(source)
        self.tick()
        self.assertEqual(self.states(), ["refused"])
        source.exif = dict(source.exif) | {"timeZone": "UTC+01:00"}
        again = self.replan(source, target="kim")
        self.assertEqual((again.reopened, again.transfer.target_person_id), (1, 3))
        self.finish(at=NOW + 100)
        self.assertEqual(self.states(), ["trashed"])
        self.assertEqual(len([asset for asset in self.fake.state.assets if asset.owner_id == "33333333-3333-4333-8333-333333333333"]), 1)
        self.assertEqual(self.owned(RECEIVER), [])

    def test_a_drift_refusal_can_be_started_again_once_the_source_matches_the_copy_again(self):
        source = self.photo()
        self.reach("trash_requested", source)
        original = dict(source.exif)
        self.edit(source, description="edited later")
        self.tick(3)
        self.assertEqual(self.states(), ["refused"])
        self.assertEqual(self.items()[0].reason, transfer_engine.DRIFTED)
        source.exif = original
        again = self.replan(source, at=NOW + 50)
        self.assertEqual((again.reopened, again.skipped), (1, 0))
        self.finish(at=NOW + 100)
        self.assertEqual(self.states(), ["trashed"])
        self.assertEqual(len(self.owned(RECEIVER)), 1)

    def test_a_transfer_refused_after_its_upload_leaves_no_hold_in_the_holds_count(self):
        source = self.photo()
        self.reach("verified", source)
        self.opened.execute(update(ManagedImportReceipt).values(state="bytes_verified", metadata_evidence=None, metadata_verified_at=None, committed_at=None,
                                                                 metadata_hold="not_enriched"))
        self.opened.commit()
        self.assertEqual(holds.listing(self.opened, None, None, None), ([], 0))
        self.assertEqual(self.opened.execute(select(ManagedImportReceipt.metadata_hold)).scalar_one(), "not_enriched")

    def test_the_plan_reports_what_was_planned_refused_and_skipped(self):
        fine = self.photo()
        video = self.fake.add_asset(FakeAsset(str(uuid.uuid4()), OWNER, TINY_VIDEO.read_bytes(), name="MOV_2.MOV", kind="VIDEO"))
        first = self.plan(fine, video)
        self.assertEqual((first.planned, first.reopened, first.refused, first.skipped, first.planned + first.reopened), (1, 0, 1, 0, 1))
        second = self.replan(fine, video)
        self.assertEqual((second.transfer is not None, second.planned + second.reopened, second.refused, second.skipped), (True, 0, 1, 1))
        third = self.replan(fine)
        self.assertEqual((third.transfer, third.planned + third.reopened, third.refused, third.skipped), (None, 0, 0, 1))


class RetryTests(Reaching):
    def test_the_backoff_is_capped_for_any_attempt_count(self):
        self.assertEqual([transfer_engine.wait_after(count) for count in (0, 2)], [0.0, 0.0])
        for count in (3, 9, 1027, 5000, 10 ** 9):
            self.assertLessEqual(transfer_engine.wait_after(count), transfer_engine.LONGEST_WAIT)
        self.assertEqual((transfer_engine.wait_after(1027), transfer_engine.wait_after(10 ** 9)), (transfer_engine.LONGEST_WAIT, transfer_engine.LONGEST_WAIT))

    def test_an_item_with_an_enormous_attempt_count_does_not_stop_the_run(self):
        first, second = self.photo(), self.photo()
        self.plan(first)
        self.tick()
        self.opened.execute(update(TransferItem).values(attempts=10 ** 6, reason="stuck"))
        self.opened.commit()
        self.plan(second)
        self.tick(3, at=NOW + 10 ** 6)
        self.assertIn("trashed", self.states())

    def test_a_retry_in_the_same_call_resends_the_whole_original(self):
        source = self.photo()
        self.plan(source)
        failed = 0

        def first_upload_answers_500(method, path, slug):
            nonlocal failed
            if (method, path, slug) == ("POST", "/api/assets", "sam") and failed == 0:
                failed += 1
                return 500
            return None
        self.fake.state.intercept = first_upload_answers_500
        self.tick()
        self.assertEqual(failed, 1)
        uploads = [request for request in self.fake.requests() if request == ("POST", "/api/assets")]
        self.assertEqual(len(uploads), 2)
        (copy,) = self.owned(RECEIVER)
        self.assertEqual(sha1(copy.data), sha1(source.data))
        self.assertEqual(self.states(), ["verified"])


class BindingTests(Reaching):
    def rebind_target_to_source(self):
        with self.engine.begin() as connection:
            connection.execute(update(Person).where(Person.slug == "sam").values(immich_user_id=OWNER, immich_api_key_sealed=secretbox.seal(JO_KEY, SECRET)))

    def test_a_target_person_rebound_to_the_sources_immich_user_is_refused_at_every_step_and_nothing_is_trashed(self):
        for state in ("planned", "verified", "trash_requested"):
            with self.subTest(state=state):
                self.setUp()
                source = self.photo()
                if state == "planned":
                    self.plan(source)
                else:
                    self.reach(state, source)
                requests = len(self.fake.requests())
                self.rebind_target_to_source()
                self.tick(3, at=NOW + 1000)
                self.assertEqual(self.states(), [state])
                self.assertEqual(self.items()[0].reason, transfer_engine.SAME_OWNER)
                self.assertEqual((self.deletes(), self.fake.state.trashes), ([], []))
                self.assertEqual(len(self.fake.requests()), requests)
                self.assertFalse(source.trashed)

    def test_the_engine_itself_refuses_when_the_binding_changes_between_runs(self):
        source = self.photo()
        self.reach("verified", source)
        engine_readers = self.readers()
        self.rebind_target_to_source()
        engine = transfer_engine.Engine(self.opened, self.settings, engine_readers, self.person("jo"), self.person("sam"), NOW + 1000, NO_PAUSE)
        self.assertEqual(engine.bound(), transfer_engine.SAME_OWNER)

    def rebind_target_to_a_third_user(self):
        kim = "33333333-3333-4333-8333-333333333333"
        with self.engine.begin() as connection:
            connection.execute(insert(Person).values(id=3, name="Kim", slug="kim", originals_path="kim/originals", google_only_path="kim/google-only", created=1.0,
                                                      immich_user_id=kim, immich_api_key_sealed=secretbox.seal("kim-key-canary", SECRET)))
            connection.execute(update(Person).where(Person.slug == "sam").values(immich_user_id=kim, immich_api_key_sealed=secretbox.seal("kim-key-canary", SECRET)))

    def test_an_engine_whose_people_were_rebound_to_a_third_user_moves_nothing_at_any_step(self):
        for state in ("planned", "verified", "trash_requested"):
            with self.subTest(state=state):
                self.setUp()
                source = self.photo()
                if state == "planned":
                    self.plan(source)
                else:
                    self.reach(state, source)
                engine = transfer_engine.Engine(self.opened, self.settings, self.readers(), self.person("jo"), self.person("sam"), NOW + 1000, NO_PAUSE)
                self.rebind_target_to_a_third_user()
                requests = len(self.fake.requests())
                self.assertEqual(engine.bound(), transfer_engine.BOUND_CHANGED)
                self.assertEqual(engine.advance(self.items()[0].id), state)
                self.assertEqual((self.items()[0].state, self.items()[0].reason), (state, transfer_engine.BOUND_CHANGED))
                self.assertEqual((self.deletes(), self.fake.state.trashes, len(self.fake.requests())), ([], [], requests))
                self.assertFalse(source.trashed)

    def test_the_next_run_goes_on_with_the_settings_as_they_are_then(self):
        source = self.photo()
        self.plan(source)
        engine = transfer_engine.Engine(self.opened, self.settings, self.readers(), self.person("jo"), self.person("sam"), NOW + 1000, NO_PAUSE)
        self.rebind_target_to_a_third_user()
        self.assertEqual(engine.bound(), transfer_engine.BOUND_CHANGED)
        self.fake.state.people.append(FakePerson("kim", "33333333-3333-4333-8333-333333333333", "lib-kim", "kim-key-canary"))
        self.finish(at=NOW + 2000)
        self.assertEqual(self.states(), ["trashed"])
        self.assertEqual(len(self.owned("33333333-3333-4333-8333-333333333333")), 1)

    def test_a_copy_receipt_that_names_the_original_is_refused_before_anything_is_read_from_the_copy(self):
        source = self.photo()
        self.plan(source)
        engine = transfer_engine.Engine(self.opened, self.settings, self.readers(), self.person("jo"), self.person("sam"), NOW, NO_PAUSE)
        item = engine.item(self.items()[0].id)
        still, _ = engine.custody(item)
        row = types.SimpleNamespace(source_sha1=sha1(source.data), state="committed", asset_id=source.id)
        requests = len(self.fake.requests())
        engine.confirm(item, still, None, [row])
        self.assertEqual((self.items()[0].state, self.items()[0].reason), ("planned", transfer_engine.COPY_IS_ORIGINAL))
        self.assertEqual((len(self.fake.requests()), self.deletes()), (requests, []))

    def test_two_people_without_an_immich_user_keep_their_own_reason_and_are_not_called_the_same_user(self):
        source = self.photo()
        self.plan(source)
        with self.engine.begin() as connection:
            connection.execute(update(Person).values(immich_user_id=None, immich_api_key_sealed=None))
        self.tick(2, at=NOW + 1000)
        self.assertEqual(self.states(), ["planned"])
        self.assertNotEqual(self.items()[0].reason, transfer_engine.SAME_OWNER)

    def test_a_trashed_transfer_drops_the_library_listings_of_both_people(self):
        self.addCleanup(transfer_library.LISTINGS.invalidate)
        source = self.photo()
        self.plan(source)

        loads = []

        def listed():
            return transfer_library.LISTINGS.get(1, OWNER, JO_KEY, lambda: loads.append(1) or [])

        listed()
        listed()
        self.assertEqual(len(loads), 1)
        self.finish()
        self.assertEqual(self.states(), ["trashed"])
        listed()
        self.assertEqual(len(loads), 2)

    def test_an_upload_that_answers_with_the_source_asset_is_never_a_copy(self):
        source = self.photo()
        self.plan(source)
        self.fake.state.upload_answer = {"id": source.id, "status": "duplicate"}
        self.tick(6)
        self.assertNotEqual(self.states(), ["trashed"])
        self.assertEqual((self.deletes(), self.fake.state.trashes), ([], []))
        self.assertFalse(source.trashed)

    def test_a_receipt_that_names_the_original_as_its_copy_is_never_trashed_for_any_half(self):
        for pair in (False, True):
            with self.subTest(pair=pair):
                self.setUp()
                if pair:
                    source, video = self.live()
                else:
                    source = self.photo()
                    video = None
                self.reach("verified", source)
                self.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.source_sha1 == sha1(source.data)).values(asset_id=source.id))
                self.opened.commit()
                self.tick(3, at=NOW + 1000)
                self.assertEqual((self.deletes(), self.fake.state.trashes), ([], []))
                self.assertFalse(source.trashed or (video is not None and video.trashed))
                self.assertNotEqual(self.states(), ["trashed"])

    def test_a_copy_that_sits_in_the_source_library_is_never_trusted(self):
        source = self.photo()
        self.reach("trash_requested", source)
        (copy,) = self.owned(RECEIVER)
        copy.owner_id = OWNER
        self.tick(3, at=NOW + 1000)
        self.assertEqual((self.deletes(), self.fake.state.trashes), ([], []))
        self.assertFalse(source.trashed)

    def test_a_target_key_that_now_belongs_to_another_user_stops_the_transfer(self):
        with self.engine.begin() as connection:
            connection.execute(insert(Person).values(id=3, name="Kim", slug="kim", originals_path="kim/originals", google_only_path="kim/google-only", created=1.0,
                                                      immich_user_id="33333333-3333-4333-8333-333333333333", immich_api_key_sealed=secretbox.seal("kim-key-canary", SECRET)))
        self.fake.state.people.append(FakePerson("kim", "33333333-3333-4333-8333-333333333333", "lib-kim", "kim-key-canary"))
        source = self.photo()
        self.reach("trash_requested", source)
        with self.engine.begin() as connection:
            connection.execute(update(Person).where(Person.slug == "sam").values(immich_api_key_sealed=secretbox.seal("kim-key-canary", SECRET)))
        self.tick(3, at=NOW + 1000)
        self.assertEqual(self.states(), ["trash_requested"])
        self.assertEqual((self.deletes(), self.fake.state.trashes), ([], []))
        self.assertFalse(source.trashed)

    def same_owner_engine(self):
        self.opened.expire_all()
        jo, sam = (self.opened.execute(select(Person).where(Person.slug == slug)).scalar_one() for slug in ("jo", "sam"))
        readers = transfer_engine.Readers(immich.ManagedReader(self.client, JO_KEY, OWNER, access="read_or_import"),
                                          immich.ManagedReader(self.client, JO_KEY, OWNER, access="import"))
        return transfer_engine.Engine(self.opened, self.settings, readers, jo, sam, NOW + 1000, NO_PAUSE)

    def point_receipts_at(self, mapping):
        for sha, asset_id in mapping.items():
            self.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.source_sha1 == sha).values(asset_id=asset_id))
        self.opened.commit()

    def test_the_identity_checks_hold_even_when_both_readers_are_the_same_user(self):
        for pair in (False, True):
            for state in ("verified", "trash_requested"):
                with self.subTest(pair=pair, state=state):
                    self.setUp()
                    still, video = self.live() if pair else (self.photo(), None)
                    self.reach(state, still)
                    halves = [still] + ([video] if video else [])
                    self.point_receipts_at({sha1(half.data): half.id for half in halves})
                    item = self.items()[0]
                    engine = self.same_owner_engine()
                    (engine.request if state == "verified" else engine.trash)(item)
                    self.assertEqual((self.deletes(), self.fake.state.trashes), ([], []))
                    self.assertEqual(self.items()[0].reason, transfer_engine.COPY_IS_ORIGINAL)
                    self.assertFalse(still.trashed or (video is not None and video.trashed))

    def test_a_copy_that_is_a_second_asset_of_the_source_user_is_never_trusted(self):
        source = self.photo()
        self.reach("trash_requested", source)
        twin = self.fake.add_asset(FakeAsset(str(uuid.uuid4()), OWNER, source.data, name="TWIN.JPG", exif=dict(source.exif)))
        self.point_receipts_at({sha1(source.data): twin.id})
        item = self.items()[0]
        self.same_owner_engine().trash(item)
        self.assertEqual((self.deletes(), self.fake.state.trashes), ([], []))
        self.assertEqual(self.items()[0].reason, transfer_engine.COPY_IN_SOURCE_LIBRARY)
        self.assertFalse(source.trashed)

    def test_two_different_owners_still_move_normally(self):
        source = self.photo()
        self.plan(source)
        self.finish()
        self.assertEqual(self.states(), ["trashed"])
        self.assertNotEqual(self.owned(RECEIVER)[0].id, source.id)


class DriftTests(Reaching):
    EDITS = {"date": {"dateTimeOriginal": "2021-03-01T09:00:30.000Z"}, "place": {"latitude": 10.0, "longitude": 10.0}, "description": {"description": "edited later"}}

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

    def test_a_zone_lost_on_either_side_after_the_copy_is_drift_and_nothing_is_trashed(self):
        for state in ("verified", "trash_requested"):
            for where in ("copy", "source"):
                with self.subTest(state=state, lost_on=where):
                    self.setUp()
                    source = self.photo()
                    self.reach(state, source)
                    target = self.owned(RECEIVER)[0] if where == "copy" else source
                    self.edit(target, timeZone=None)
                    self.tick(3)
                    self.refused(source)

    def test_a_pair_member_that_lost_its_zone_trashes_neither_half(self):
        still, video = self.live()
        self.reach("verified", still)
        self.edit({asset.kind: asset for asset in self.owned(RECEIVER)}["VIDEO"], timeZone=None)
        self.tick(3)
        self.refused(still, video)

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


class PreTrashTests(Reaching):
    def stays(self, *sources, state="trash_requested"):
        self.tick(3)
        self.assertEqual(self.deletes(), [])
        self.assertEqual(self.fake.state.trashes, [])
        self.assertEqual(self.states(), [state])
        self.assertFalse(any(source.trashed for source in sources))

    def test_a_target_copy_that_is_trashed_gone_or_changed_after_the_request_stops_the_delete(self):
        changes = {"trashed": lambda copy: setattr(copy, "trashed", True), "other bytes": lambda copy: setattr(copy, "data", b"not the original"),
                   "other owner": lambda copy: setattr(copy, "owner_id", OWNER), "other size": lambda copy: setattr(copy, "reported_size", 3),
                   "in a library": lambda copy: setattr(copy, "library_id", "lib-sam"), "offline": lambda copy: setattr(copy, "offline", True),
                   "gone": lambda copy: self.fake.state.assets.remove(copy)}
        for label, change in changes.items():
            with self.subTest(label=label):
                self.setUp()
                source = self.photo()
                self.reach("trash_requested", source)
                (copy,) = self.owned(RECEIVER)
                change(copy)
                self.stays(source)

    def test_a_source_that_changed_after_the_request_stops_the_delete(self):
        changes = {"other bytes": lambda source: setattr(source, "data", b"another file"), "other owner": lambda source: setattr(source, "owner_id", RECEIVER),
                   "in a library": lambda source: setattr(source, "library_id", "lib-jo"), "hidden": lambda source: setattr(source, "visibility", "hidden"),
                   "offline": lambda source: setattr(source, "offline", True)}
        for label, change in changes.items():
            with self.subTest(label=label):
                self.setUp()
                source = self.photo()
                self.reach("trash_requested", source)
                change(source)
                self.tick(3)
                self.assertEqual(self.deletes(), [])
                self.assertNotEqual(self.states(), ["trashed"])
                self.assertFalse(source.trashed)

    def test_a_source_that_the_owner_already_trashed_is_not_trashed_again_by_darkroom(self):
        source = self.photo()
        self.reach("trash_requested", source)
        source.trashed = True
        self.tick(3)
        self.assertEqual((self.deletes(), self.states()), ([], ["trashed"]))

    def test_the_key_losing_the_administrator_right_after_the_request_sends_no_delete(self):
        source = self.photo()
        self.reach("trash_requested", source)
        self.fake.state.admins = ()
        self.stays(source)

    def test_a_pair_with_one_half_no_longer_verified_trashes_neither_half(self):
        changes = {"video trashed": lambda copies: setattr(copies["VIDEO"], "trashed", True), "video other bytes": lambda copies: setattr(copies["VIDEO"], "data", b"x"),
                   "still other bytes": lambda copies: setattr(copies["IMAGE"], "data", b"x"), "unlinked": lambda copies: setattr(copies["IMAGE"], "live_video_id", None),
                   "video shown": lambda copies: setattr(copies["VIDEO"], "visibility", "timeline")}
        for label, change in changes.items():
            with self.subTest(label=label):
                self.setUp()
                still, video = self.live()
                self.reach("trash_requested", still)
                change({asset.kind: asset for asset in self.owned(RECEIVER)})
                self.stays(still, video)

    def test_a_pair_whose_video_source_changed_after_the_request_trashes_neither_half(self):
        still, video = self.live()
        self.reach("trash_requested", still)
        video.visibility = "timeline"
        self.tick(3)
        self.assertEqual(self.deletes(), [])
        self.assertFalse(still.trashed or video.trashed)

    def test_a_copy_that_goes_between_the_two_trash_calls_of_a_pair_keeps_the_second_half(self):
        still, video = self.live()
        self.reach("trash_requested", still)
        real = immich.Client.trash_asset
        calls = 0
        copies = {asset.kind: asset for asset in self.owned(RECEIVER)}

        def lose_the_copy_after_the_first(client, key, asset_id):
            nonlocal calls
            real(client, key, asset_id)
            calls += 1
            if calls == 1:
                copies["VIDEO"].trashed = True
        with mock.patch.object(immich.Client, "trash_asset", lose_the_copy_after_the_first):
            self.tick(3)
        self.assertEqual((calls, self.states(), sorted((still.trashed, video.trashed))), (1, ["trash_requested"], [False, True]))
        self.assertIsNotNone(self.items()[0].reason)

    def test_a_photo_that_a_pixel_still_depends_on_is_not_trashed_until_that_copy_is_gone(self):
        source = self.photo()
        self.reach("verified", source)
        with self.engine.begin() as connection:
            connection.execute(insert(GoogleAccount).values(id=1, email="jo@example.test", default_person_id=1, created=1.0))
            connection.execute(insert(Pixel).values(id=1, name="Pixel", google_account_id=1, created=1.0))
            connection.execute(insert(MediaItem).values(id=1, person_id=1, source="phone", path="jo/originals/immich/IMG.JPG", sha1=sha1(source.data), bytes=len(source.data), indexed_at=1.0))
            connection.execute(insert(PixelCopy).values(id=1, pixel_id=1, item_id=1, person_id=1, state="placed", sha1=sha1(source.data), bytes=len(source.data), queued_at=1.0))
            connection.execute(insert(ManagedAssetVersion).values(id=1, person_id=1, owner_id=OWNER, asset_id=source.id, sha1=sha1(source.data), bytes=len(source.data), kind="IMAGE",
                                                                   state="bytes_verified", metadata_snapshot="{}", seen_at=1.0, bytes_verified_at=1.0))
            connection.execute(insert(ManagedPixelSource).values(copy_id=1, pixel_id=1, item_id=1, person_id=1, version_id=1, owner_id=OWNER, asset_id=source.id,
                                                                  sha1=sha1(source.data), bytes=len(source.data), generation=0, google_account_id=1, destination_email="jo@example.test",
                                                                  copy_snapshot="{}", recorded_at=1.0))
        at = NOW + 10
        for _ in range(transfer_engine.MAX_ATTEMPTS + 1):
            at += transfer_engine.POLL_SECONDS + 1
            self.tick(at=at)
            self.assertEqual((self.states(), self.deletes(), self.items()[0].attempts), (["verified"], [], 0))
        self.assertEqual(self.items()[0].reason, transfer_engine.PIXEL_HOLD)
        before = len(self.fake.requests())
        self.tick(5, at=at + 10)
        self.assertEqual(len(self.fake.requests()), before)
        with self.engine.begin() as connection:
            connection.execute(update(PixelCopy).values(state="pruned"))
        self.finish(at=at + 100000)
        self.assertEqual(self.states(), ["trashed"])


class HoldTests(TransferWorld):
    def no_offset(self):
        source = self.photo(data=self.jpeg(offset=None, gps=None))
        source.exif = dict(source.exif) | {"timeZone": None}
        return source

    def downloads(self):
        return len(self.fake.state.served)

    def test_a_photo_with_no_offset_and_no_place_is_refused_once_and_its_original_is_not_downloaded_again(self):
        source = self.no_offset()
        self.plan(source)
        self.tick()
        after_first = self.downloads()
        self.assertEqual(self.states(), ["refused"])
        self.assertIn("offset", self.items()[0].reason)
        self.assertIn("nothing was moved", self.items()[0].reason)
        self.tick(5, at=NOW + 7200)
        self.assertEqual((self.downloads(), self.deletes(), self.fake.state.trashes), (after_first, [], []))
        self.assertNotIn(("POST", "/api/assets"), self.fake.requests())
        self.opened.expire_all()
        self.assertEqual(self.opened.execute(select(Transfer.state)).scalar_one(), "finished")
        self.assertFalse(source.trashed)

    def test_a_live_photo_whose_still_has_no_offset_is_refused_whole_and_downloaded_once(self):
        still, video = self.live()
        self.edit_zone(still)
        self.plan(still)
        self.tick()
        after_first = self.downloads()
        self.assertEqual(self.states(), ["refused"])
        self.tick(5, at=NOW + 7200)
        self.assertEqual((self.downloads(), self.deletes()), (after_first, []))
        self.assertEqual(self.owned(RECEIVER), [])
        self.assertFalse(still.trashed or video.trashed)

    def test_a_photo_with_no_clock_is_refused_not_given_googles_time_when_only_immichs_own_time_is_known(self):
        data = self.jpeg(taken=None, offset=None, gps=None)
        source = self.photo(data=data)
        source.exif = dict(extract(data, None)) | {"dateTimeOriginal": "2021-03-05T10:00:00.000Z", "timeZone": None}
        self.plan(source)
        self.tick()
        self.assertEqual(self.states(), ["refused"])
        self.assertIn("offset", self.items()[0].reason)
        self.assertEqual((self.deletes(), self.fake.state.trashes), ([], []))
        self.assertNotIn(("POST", "/api/assets"), self.fake.requests())
        self.assertFalse(source.trashed)

    def edit_zone(self, still):
        data = self.jpeg(offset=None, gps=None)
        still.data, still.exif = data, dict(extract(data, None)) | {"timeZone": None}

    def test_an_exiftool_failure_is_tried_again_and_does_not_refuse_the_photo_for_good(self):
        source = self.photo()
        self.plan(source)
        broken = transfer_engine.Tools(read=lambda paths: {path: {"Error": "x"} for path in paths}, pause=lambda seconds: None)
        transfer_engine.run_all(self.opened, self.settings, NOW, self.client, broken, budget=UNHURRIED)
        self.assertEqual(self.states(), ["planned"])
        self.assertIsNotNone(self.items()[0].reason)
        self.finish(at=NOW + 100000)
        self.assertEqual(self.states(), ["trashed"])

    def test_a_step_that_keeps_failing_waits_longer_and_longer_downloads_a_bounded_number_of_times_and_gives_up(self):
        source = self.photo()
        self.plan(source)
        self.fake.state.intercept = lambda method, path, slug: 500 if (method, path, slug) == ("POST", "/api/assets", "sam") else None
        self.tick(10)
        self.assertEqual(self.downloads(), transfer_engine.QUICK_ATTEMPTS)
        self.assertEqual(self.states(), ["planned"])
        at = NOW
        for _ in range(transfer_engine.MAX_ATTEMPTS * 2):
            at += 4000
            self.tick(at=at)
        self.assertEqual(self.states(), ["refused"])
        self.assertIn("gave up", self.items()[0].reason)
        self.assertLessEqual(self.downloads(), transfer_engine.MAX_ATTEMPTS)
        self.assertEqual(self.deletes(), [])
        self.assertFalse(source.trashed)


class JobTests(TransferWorld):
    def test_the_job_carries_nothing_once_the_scheduler_is_stopping(self):
        scheduler = jobs.build(dataclasses.replace(self.settings, immich_url=self.fake.url, immich_admin_key=ADMIN_KEY), self.engine)
        source = self.photo()
        self.plan(source)
        scheduler.stopping.set()
        scheduler.run_one("transfers.tick", NOW)
        self.assertEqual(self.states(), ["planned"])
        self.untouched(source)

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

    def test_the_job_waits_a_minute_while_idle_and_five_seconds_while_a_transfer_is_active(self):
        self.assertEqual((jobs.TRANSFER_TICK_SECONDS, jobs.TRANSFER_BUSY_SECONDS, jobs.CAMERA_MOVE_TICK_SECONDS, jobs.CAMERA_MOVE_BUSY_SECONDS, jobs.RUN_NOW_SECONDS),
                         (60.0, 5.0, 60.0, 2.0, 2.0))
        scheduler = jobs.build(dataclasses.replace(self.settings, immich_url=self.fake.url, immich_admin_key=ADMIN_KEY), self.engine, now=NOW)
        scheduler.jobs = {jobs.TRANSFER_JOB: scheduler.jobs[jobs.TRANSFER_JOB]}
        job = scheduler.jobs[jobs.TRANSFER_JOB]

        def ran(at):
            self.assertEqual(scheduler.run_due(at), [jobs.TRANSFER_JOB])
            scheduler.wait()
            return job.next_due

        self.assertEqual(ran(NOW), NOW + 60)
        self.plan(self.photo())
        self.assertEqual(ran(NOW + 60), NOW + 65)
        for _ in range(20):
            if self.states() == ["trashed"]:
                break
            self.assertEqual(ran(job.next_due) - job.started, jobs.TRANSFER_BUSY_SECONDS)
        self.assertEqual(self.states(), ["trashed"])
        last = job.next_due
        self.assertEqual(ran(last), last + 60)

    def test_the_job_does_nothing_while_immich_is_not_configured(self):
        scheduler = jobs.build(dataclasses.replace(self.settings, immich_url=""), self.engine)
        source = self.photo()
        self.plan(source)
        requests = len(self.fake.requests())
        scheduler.run_one("transfers.tick", NOW)
        self.assertEqual((len(self.fake.requests()), self.states()), (requests, ["planned"]))


    def test_a_tick_drops_listings_that_have_expired(self):
        cache = transfer_library.ListingCache(ttl=120.0, clock=lambda: NOW)
        cache.entries[(1, OWNER)] = transfer_library.ListingEntry(NOW - 500, "x", [])
        scheduler = jobs.build(dataclasses.replace(self.settings, immich_url=""), self.engine)
        with mock.patch.object(transfer_library, "LISTINGS", cache):
            scheduler.run_one("transfers.tick", NOW)
        self.assertEqual(len(cache.entries), 0)


class Ticking:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class OnePassTests(TransferWorld):
    def run_once(self, at=NOW, **options):
        return transfer_engine.run_all(self.opened, self.settings, at, self.client, NO_PAUSE, **{"workers": 1, "budget": UNHURRIED} | options)

    def slow_photos(self, clock, seconds):
        real = transfer_engine.Engine.carry

        def carrying(engine, item_id, steps):
            found = real(engine, item_id, steps)
            clock.now += seconds
            return found
        return mock.patch.object(transfer_engine.Engine, "carry", carrying)

    def test_one_run_takes_a_photo_from_planned_to_trashed(self):
        source = self.photo()
        self.plan(source)
        summary = self.run_once()
        self.assertEqual((self.states(), source.trashed, summary.trashed), (["trashed"], True, 1))
        self.assertEqual(self.fake.state.trashes, [{"ids": [source.id], "force": False}])
        self.opened.expire_all()
        self.assertEqual(self.opened.execute(select(Transfer.state)).scalar_one(), "finished")

    def test_one_run_takes_a_live_photo_from_planned_to_trashed(self):
        still, video = self.live()
        self.plan(still)
        self.run_once()
        self.assertEqual((self.states(), still.trashed, video.trashed), (["trashed"], True, True))

    def test_one_run_moves_more_than_five_photos_when_the_budget_allows(self):
        sources = [self.photo() for _ in range(12)]
        self.plan(*sources)
        summary = self.run_once()
        self.assertEqual((self.states(), summary.trashed), (["trashed"] * 12, 12))
        self.assertEqual(len(self.owned(RECEIVER)), 12)

    def test_a_spent_budget_stops_after_the_photo_in_hand_and_the_next_run_carries_on(self):
        sources = [self.photo() for _ in range(4)]
        self.plan(*sources)
        clock = Ticking()
        with self.slow_photos(clock, 100.0):
            self.run_once(budget=30.0, clock=clock)
        self.assertEqual(sorted(self.states()), ["planned"] * 3 + ["trashed"])
        self.assertEqual(len(self.owned(RECEIVER)), 1)
        self.run_once(at=NOW + 1)
        self.assertEqual(self.states(), ["trashed"] * 4)
        self.assertEqual(len(self.owned(RECEIVER)), 4)

    def test_two_transfers_share_the_budget(self):
        first, second = [self.photo() for _ in range(5)], [self.photo() for _ in range(5)]
        one, two = self.plan(*first).transfer.id, self.plan(*second).transfer.id
        clock = Ticking()
        with self.slow_photos(clock, 10.0):
            self.run_once(budget=30.0, clock=clock)
        done = {transfer: sum(1 for item in self.items(("trashed",)) if item.transfer_id == transfer) for transfer in (one, two)}
        self.assertGreaterEqual(done[one], 1)
        self.assertGreaterEqual(done[two], 1)
        self.assertLess(done[one] + done[two], 10)

    def test_immich_unreachable_stops_the_run_at_once(self):
        self.plan(*[self.photo() for _ in range(3)])

        def down(reader, asset_id):
            raise immich.Unavailable("Immich could not be reached")
        with mock.patch.object(immich.ManagedReader, "get_asset", down):
            summary = self.run_once()
        self.assertEqual(sorted(item.attempts for item in self.items()), [0, 0, 1])
        self.assertEqual((self.states(), summary.waiting), (["planned"] * 3, 1))

    def test_immich_unreachable_at_the_recheck_stops_the_run_at_once(self):
        self.plan(*[self.photo() for _ in range(4)])
        self.tick()
        self.assertEqual(self.states(), ["verified"] * 4)

        def down(reader, asset_id, sha1, size):
            raise immich.Unavailable("Immich could not be reached")
        with mock.patch.object(immich.ManagedReader, "verify_stored", down):
            summary = self.run_once(at=NOW + 1)
        self.assertEqual(sorted(item.attempts for item in self.items()), [0, 0, 0, 1])
        self.assertEqual((self.states(), summary.waiting), (["verified"] * 4, 1))
        self.untouched()

    def test_the_camera_list_cache_is_dropped_once_per_run_for_each_person(self):
        self.plan(*[self.photo() for _ in range(5)])
        with mock.patch.object(transfer_library, "invalidate_library") as dropped:
            self.run_once()
        self.assertEqual(sorted(call.args for call in dropped.call_args_list), [(1,), (2,)])

    def test_the_camera_list_cache_is_dropped_when_a_run_raises_after_trashing_a_photo(self):
        self.plan(*[self.photo() for _ in range(3)])
        real = transfer_engine.Engine.carry
        seen = [0]

        def crashing(engine, item_id, steps):
            seen[0] += 1
            if seen[0] == 2:
                raise Crash
            return real(engine, item_id, steps)
        with mock.patch.object(transfer_library, "invalidate_library") as dropped, mock.patch.object(transfer_engine.Engine, "carry", crashing), self.assertRaises(Crash):
            self.run_once()
        self.assertEqual(len(self.items(("trashed",))), 1)
        self.assertEqual(sorted(call.args for call in dropped.call_args_list), [(1,), (2,)])

    def test_a_run_that_leaves_the_transfer_unfinished_keeps_the_camera_list_cache_until_it_finishes(self):
        self.plan(*[self.photo() for _ in range(3)])
        with mock.patch.object(transfer_library, "invalidate_library") as dropped:
            self.assertEqual(self.run_once(budget=0.0, clock=lambda: 0.0).trashed, 1)
            self.assertEqual(self.run_once(at=NOW + 1, budget=0.0, clock=lambda: 0.0).trashed, 1)
            self.assertEqual(dropped.call_args_list, [])
            self.assertEqual(self.run_once(at=NOW + 2).trashed, 1)
        self.assertEqual(len(self.items(("trashed",))), 3)
        self.assertEqual(sorted(call.args for call in dropped.call_args_list), [(1,), (2,)])

    def test_a_run_that_moved_nothing_keeps_the_camera_list_cache(self):
        _, hidden = self.live()
        self.plan(hidden)
        with mock.patch.object(transfer_library, "invalidate_library") as dropped:
            self.run_once()
        self.assertEqual(dropped.call_args_list, [])

    def test_a_restarted_server_carries_on_an_unfinished_move(self):
        sources = [self.photo() for _ in range(6)]
        self.plan(*sources)
        clock = Ticking()
        with self.slow_photos(clock, 20.0):
            self.run_once(budget=30.0, clock=clock)
        self.assertEqual(len(self.items(("trashed",))), 2)
        self.opened.close()
        self.engine.dispose()
        self.opened = Session(self.engine, expire_on_commit=False)
        self.addCleanup(self.opened.close)
        scheduler = jobs.build(dataclasses.replace(self.settings, immich_url=self.fake.url, immich_admin_key=ADMIN_KEY), self.engine)
        scheduler.run_one("transfers.tick", NOW + 60)
        self.assertEqual(self.states(), ["trashed"] * 6)
        self.assertEqual(len(self.owned(RECEIVER)), 6)
        self.assertEqual(len(self.fake.state.trashes), 6)

    def test_a_crash_at_every_database_step_of_one_pass_resumes_without_a_second_copy_or_a_lost_photo(self):
        probe = self.photo()
        self.plan(probe)
        calls = 0
        real = transfer_engine.Engine.move

        def counting(engine, *args, **kwargs):
            nonlocal calls
            calls += 1
            return real(engine, *args, **kwargs)
        with mock.patch.object(transfer_engine.Engine, "move", counting):
            self.run_once()
        self.assertEqual(self.states(), ["trashed"])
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
                with mock.patch.object(transfer_engine.Engine, "move", crashing), self.assertRaises(Crash):
                    self.run_once()
                self.opened.rollback()
                self.opened.close()
                self.opened = Session(self.engine, expire_on_commit=False)
                self.addCleanup(self.opened.close)
                self.run_once(at=NOW + 1)
                live = [item for item in self.items() if item.source_asset_id == source.id]
                self.assertEqual([item.state for item in live], ["trashed"])
                self.assertEqual(len(self.owned(RECEIVER)), 1)
                self.assertTrue(source.trashed)
                self.assertEqual(self.fake.state.trashes, [{"ids": [source.id], "force": False}])


class ParallelTests(TransferWorld):
    def run_once(self, at=NOW, **options):
        return transfer_engine.run_all(self.opened, self.settings, at, self.client, NO_PAUSE, **{"budget": UNHURRIED} | options)

    def fresh_session(self):
        self.opened.rollback()
        self.opened.close()
        self.opened = Session(self.engine, expire_on_commit=False)
        self.addCleanup(self.opened.close)

    def test_several_photos_are_carried_at_the_same_time(self):
        sources = [self.photo() for _ in range(3)]
        self.plan(*sources)
        together = threading.Barrier(3, timeout=20)
        real = transfer_engine.Engine.carry

        def carrying(engine, item_id, steps):
            together.wait()
            return real(engine, item_id, steps)
        with mock.patch.object(transfer_engine.Engine, "carry", carrying):
            summary = self.run_once(workers=3)
        self.assertEqual((self.states(), summary.trashed), (["trashed"] * 3, 3))

    def test_a_run_never_uses_more_workers_than_it_was_given(self):
        self.plan(*[self.photo() for _ in range(8)])
        guard, inside, most = threading.Lock(), [0], [0]
        real = transfer_engine.Engine.carry

        def carrying(engine, item_id, steps):
            with guard:
                inside[0] += 1
                most[0] = max(most[0], inside[0])
            try:
                return real(engine, item_id, steps)
            finally:
                with guard:
                    inside[0] -= 1
        with mock.patch.object(transfer_engine.Engine, "carry", carrying):
            self.run_once(workers=2)
        self.assertEqual(self.states(), ["trashed"] * 8)
        self.assertTrue(1 <= most[0] <= 2)

    def test_each_photo_is_copied_once_and_trashed_once_however_many_workers_run(self):
        sources = [self.photo() for _ in range(12)]
        still, video = self.live()
        self.plan(*sources, still)
        with no_leaks(self, JO_KEY, SAM_KEY, ADMIN_KEY, SECRET, database=self.engine):
            summary = self.run_once()
        self.assertEqual((self.states(), summary.trashed), (["trashed"] * 13, 13))
        copies = self.owned(RECEIVER)
        self.assertEqual(sorted(sha1(copy.data) for copy in copies), sorted(sha1(asset.data) for asset in (*sources, still, video)))
        self.assertEqual(sorted(body["ids"][0] for body in self.fake.state.trashes), sorted(asset.id for asset in (*sources, still, video)))
        self.assertTrue(all(body == {"ids": body["ids"], "force": False} and len(body["ids"]) == 1 for body in self.fake.state.trashes))
        linked = {asset.kind: asset for asset in copies if asset.kind == "VIDEO" or asset.live_video_id}
        self.assertEqual((linked["IMAGE"].live_video_id, linked["VIDEO"].visibility), (linked["VIDEO"].id, "hidden"))
        self.assertEqual(len(self.opened.execute(select(Event).where(Event.type == "transfer_item_trashed")).scalars().all()), 13)
        self.assertEqual(self.spool(), [])
        self.opened.expire_all()
        self.assertEqual(self.opened.execute(select(Transfer.state)).scalar_one(), "finished")

    def test_immich_unreachable_costs_at_most_one_try_for_each_worker(self):
        self.plan(*[self.photo() for _ in range(10)])

        def down(reader, asset_id):
            raise immich.Unavailable("Immich could not be reached")
        with mock.patch.object(immich.ManagedReader, "get_asset", down):
            summary = self.run_once(workers=3)
        tries = sorted(item.attempts for item in self.items())
        self.assertEqual((self.states(), tries[:7]), (["planned"] * 10, [0] * 7))
        self.assertTrue(1 <= sum(tries) <= 3 and max(tries) == 1)
        self.assertEqual(summary.waiting, sum(tries))
        self.untouched()

    def test_a_spent_budget_starts_no_more_photos_and_the_next_run_carries_on(self):
        self.plan(*[self.photo() for _ in range(6)])
        clock = Ticking()
        real = transfer_engine.Engine.carry

        def carrying(engine, item_id, steps):
            found = real(engine, item_id, steps)
            clock.now += 100.0
            return found
        with mock.patch.object(transfer_engine.Engine, "carry", carrying):
            self.run_once(budget=30.0, clock=clock, workers=2)
        done = len(self.items(("trashed",)))
        self.assertTrue(1 <= done <= 2)
        self.assertEqual(len(self.items(("planned",))), 6 - done)
        self.run_once(at=NOW + 1)
        self.assertEqual((self.states(), len(self.owned(RECEIVER))), (["trashed"] * 6, 6))

    def test_a_crash_in_one_worker_ends_the_run_and_the_next_run_finishes_every_photo_once(self):
        real = transfer_engine.Engine.move
        for crash_at in (1, 4, 7, 10):
            with self.subTest(crash_at=crash_at):
                self.fake.state.assets.clear()
                self.fake.state.trashes.clear()
                self.opened.execute(update(TransferItem).values(state="refused", reason="again"))
                self.opened.commit()
                sources = [self.photo() for _ in range(5)]
                self.plan(*sources)
                guard, seen = threading.Lock(), [0]

                def crashing(engine, *args, wanted=crash_at, guard=guard, seen=seen, **kwargs):
                    with guard:
                        seen[0] += 1
                        hit = seen[0] == wanted
                    if hit:
                        raise Crash
                    return real(engine, *args, **kwargs)
                with mock.patch.object(transfer_engine.Engine, "move", crashing), self.assertRaises(Crash):
                    self.run_once(workers=3)
                self.fresh_session()
                self.run_once(at=NOW + 1)
                live = [item for item in self.items() if item.source_asset_id in {source.id for source in sources}]
                self.assertEqual([item.state for item in live], ["trashed"] * 5)
                self.assertEqual(len(self.owned(RECEIVER)), 5)
                self.assertEqual(sorted(body["ids"][0] for body in self.fake.state.trashes), sorted(source.id for source in sources))

    def test_the_camera_list_cache_is_dropped_when_a_worker_crashes_after_a_photo_was_trashed(self):
        self.plan(*[self.photo() for _ in range(3)])
        real = transfer_engine.Engine.carry
        guard, seen, first_done = threading.Lock(), [0], threading.Event()

        def crashing(engine, item_id, steps):
            with guard:
                seen[0] += 1
                hit = seen[0] == 2
            if hit:
                first_done.wait(20)
                raise Crash
            found = real(engine, item_id, steps)
            first_done.set()
            return found
        with mock.patch.object(transfer_library, "invalidate_library") as dropped, mock.patch.object(transfer_engine.Engine, "carry", crashing), self.assertRaises(Crash):
            self.run_once(workers=2)
        self.assertGreaterEqual(len(self.items(("trashed",))), 1)
        self.assertEqual(sorted(call.args for call in dropped.call_args_list), [(1,), (2,)])

    def carried_in(self, **options):
        threads = set()
        real = transfer_engine.Engine.carry

        def carrying(engine, item_id, steps):
            threads.add(threading.get_ident())
            return real(engine, item_id, steps)
        with mock.patch.object(transfer_engine.Engine, "carry", carrying):
            self.run_once(**options)
        return threads

    def test_one_worker_runs_in_the_calling_thread(self):
        self.plan(self.photo(), self.photo())
        self.assertEqual((self.carried_in(workers=1), self.states()), ({threading.get_ident()}, ["trashed"] * 2))

    def test_one_due_photo_runs_in_the_calling_thread_whatever_the_workers(self):
        self.plan(self.photo())
        self.assertEqual((self.carried_in(), self.states()), ({threading.get_ident()}, ["trashed"]))

    def test_workers_starting_together_share_one_transfer_intent(self):
        self.plan(*[self.photo() for _ in range(8)])
        together = threading.Barrier(4, timeout=3)
        real = transfer_engine.intent_for

        def finding(*args, **kwargs):
            if threading.current_thread().name.startswith(transfer_engine.WORKER_PREFIX):
                with contextlib.suppress(threading.BrokenBarrierError):
                    together.wait()
            return real(*args, **kwargs)
        with mock.patch.object(transfer_engine, "intent_for", finding):
            self.run_once(workers=4)
        self.opened.expire_all()
        self.assertEqual(self.states(), ["trashed"] * 8)
        self.assertEqual(len(self.opened.execute(select(ManagedImportIntent).where(ManagedImportIntent.kind == "transfer")).scalars().all()), 1)
        self.assertEqual(len(self.opened.execute(select(ManagedImportReceipt.intent_id).distinct()).scalars().all()), 1)

    def test_a_stopping_server_starts_no_more_photos_and_the_ones_in_hand_finish(self):
        for workers, photos, most in ((1, 4, 1), (3, 9, 3)):
            with self.subTest(workers=workers):
                self.fake.state.assets.clear()
                self.fake.state.trashes.clear()
                self.opened.execute(update(TransferItem).values(state="refused", reason="again"))
                self.opened.commit()
                self.plan(*[self.photo() for _ in range(photos)])
                stopping = threading.Event()
                real = transfer_engine.Engine.carry

                def carrying(engine, item_id, steps, stopping=stopping, real=real):
                    found = real(engine, item_id, steps)
                    stopping.set()
                    return found
                with mock.patch.object(transfer_engine.Engine, "carry", carrying):
                    self.run_once(workers=workers, stopping=stopping.is_set)
                done = len(self.items(("trashed",)))
                self.assertTrue(1 <= done <= most, done)
                self.assertEqual(len(self.items(("planned",))), photos - done)
                self.assertEqual((len(self.owned(RECEIVER)), len(self.fake.state.trashes)), (done, done))

    def test_a_server_already_stopping_carries_nothing(self):
        source = self.photo()
        self.plan(source)
        self.run_once(stopping=lambda: True)
        self.assertEqual(self.states(), ["planned"])
        self.untouched(source)

    def test_a_worker_that_cannot_open_its_session_stops_the_others_and_the_error_is_raised(self):
        self.plan(*[self.photo() for _ in range(6)])
        real = transfer_engine.db.session
        opened = [0]

        def failing(*args, **kwargs):
            opened[0] += 1
            if opened[0] == 1:
                raise OSError("no session for this worker")
            return real(*args, **kwargs)
        with mock.patch.object(transfer_engine.db, "session", failing), self.assertRaises(OSError):
            self.run_once(workers=3)
        self.fresh_session()
        self.run_once(at=NOW + 1)
        self.assertEqual((self.states(), len(self.owned(RECEIVER)), len(self.fake.state.trashes)), (["trashed"] * 6, 6, 6))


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
        at = "2021-03-05T08:00:00.000Z"
        self.assertFalse(transfer_engine.matches_source(immich.Extracted(at, "UTC+02:00", 45.4, 12.3, "quay"), immich.Extracted(at, None, 45.4, 12.3, "quay")))
        self.assertFalse(transfer_engine.matches_source(immich.Extracted(at, None, 45.4, 12.3, "quay"), immich.Extracted(at, "UTC+02:00", 45.4, 12.3, "quay")))
        self.assertFalse(transfer_engine.matches_source(immich.Extracted(at, "UTC+02:00", 45.4, 12.3, "quay"), immich.Extracted(at, "UTC+01:00", 45.4, 12.3, "quay")))
        self.assertTrue(transfer_engine.matches_source(immich.Extracted(at, None, 45.4, 12.3, "quay"), immich.Extracted(at, None, 45.4, 12.3, "quay")))
        self.assertTrue(transfer_engine.matches_source(immich.Extracted(at, "Europe/Rome", 45.4, 12.3, "quay"), immich.Extracted("2021-03-05T08:00:00.000Z", "UTC+01:00", 45.4, 12.3, "quay")))
        self.assertTrue(transfer_engine.matches_source(immich.Extracted(at, "UTC+0100", 45.4, 12.3, "quay"), immich.Extracted(at, "UTC+01:00", 45.4, 12.3, "quay")))
        self.assertTrue(transfer_engine.matches_source(immich.Extracted(None, None, None, None, None), immich.Extracted(None, None, None, None, None)))


class Statements:
    def __init__(self, engine):
        self.engine, self.count = engine, 0

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self.seen)
        return self

    def __exit__(self, *exc):
        event.remove(self.engine, "before_cursor_execute", self.seen)

    def seen(self, *args):
        self.count += 1


class DueTests(TransferWorld):
    def transfer(self):
        made = Transfer(source_person_id=self.person("jo").id, target_person_id=self.person("sam").id, created_at=NOW, updated_at=NOW)
        self.opened.add(made)
        self.opened.commit()
        return made.id

    def seed(self, transfer_id, rows):
        self.opened.execute(insert(TransferItem), [{"transfer_id": transfer_id, "source_person_id": self.person("jo").id, "source_asset_id": str(uuid.uuid4()), "source_sha1": "1" * 40,
                                                    "state": state, "reason": reason, "attempts": attempts, "trash_requested_at": NOW, "trashed_at": NOW, "created_at": NOW, "updated_at": updated}
                                                   for state, reason, attempts, updated in rows])
        self.opened.commit()

    def today(self, transfer_id, now):
        rows = self.opened.execute(select(TransferItem.id, TransferItem.attempts, TransferItem.updated_at, TransferItem.reason)
                                   .where(TransferItem.transfer_id == transfer_id, TransferItem.state.not_in(transfer_engine.TERMINAL)).order_by(TransferItem.updated_at, TransferItem.id)).all()
        return [row.id for row in rows if now >= row.updated_at + (transfer_engine.POLL_SECONDS if row.reason == transfer_engine.PIXEL_HOLD else transfer_engine.wait_after(row.attempts))]

    def test_the_due_items_and_their_order_match_the_rule_at_every_backoff_boundary(self):
        made = self.transfer()
        hold = transfer_engine.PIXEL_HOLD
        rows = [("planned", None, attempts, NOW - offset) for attempts in range(0, 41) for offset in (0.0, 1.0, 30.0, 59.0, 60.0, 61.0, 119.0, 120.0, 240.0, 3599.0, 3600.0, 3601.0)]
        rows += [("planned", hold, attempts, NOW - offset) for attempts in (0, 1, 5, 40) for offset in (0.0, transfer_engine.POLL_SECONDS - 1, transfer_engine.POLL_SECONDS, transfer_engine.POLL_SECONDS + 1)]
        rows += [("planned", "Immich could not be reached", 2, NOW), ("trashed", None, 0, NOW - 9999.0), ("refused", "why", 0, NOW - 9999.0)]
        self.seed(made, rows)
        found = []
        for now in (NOW, NOW + 0.5, NOW + 59.0, NOW + 60.0, NOW + 119.0, NOW + 3599.0, NOW + 3600.0, NOW + 7200.0, NOW + 100_000.0):
            due = transfer_engine.due_items(self.opened, made, now)
            self.assertEqual(due, self.today(made, now), now)
            found.append(len(due))
        self.assertEqual(sorted(found), found)
        self.assertGreater(found[0], 0)
        self.assertLess(found[0], found[-1])

    def test_the_wait_in_the_query_is_the_same_as_wait_after_for_every_attempt_count(self):
        made = self.transfer()
        for attempts in range(0, 41):
            wait = transfer_engine.wait_after(attempts)
            self.seed(made, [("planned", None, attempts, NOW)])
            before, after = transfer_engine.due_items(self.opened, made, NOW + wait - 0.001), transfer_engine.due_items(self.opened, made, NOW + wait)
            self.assertEqual((len(before), len(after)), (0, 1), attempts)
            self.opened.execute(update(TransferItem).where(TransferItem.transfer_id == made).values(state="trashed"))
            self.opened.commit()

    def test_a_pixel_held_photo_is_due_only_from_the_poll_interval(self):
        made = self.transfer()
        self.seed(made, [("planned", transfer_engine.PIXEL_HOLD, 0, NOW)])
        self.assertEqual(transfer_engine.due_items(self.opened, made, NOW + transfer_engine.POLL_SECONDS - 0.001), [])
        self.assertEqual(len(transfer_engine.due_items(self.opened, made, NOW + transfer_engine.POLL_SECONDS)), 1)

    def test_a_tick_over_two_thousand_photos_none_of_them_due_reads_a_fixed_number_of_rows_asks_immich_nothing_and_logs_nothing(self):
        counted = []
        for size in (5, 2000):
            made = self.transfer()
            rows = [("planned", transfer_engine.PIXEL_HOLD if number % 2 else None, 5, NOW) for number in range(size)]
            self.seed(made, rows)
            self.fake.state.requests.clear()
            with mock.patch.object(transfer_engine.monitoring, "log") as log, mock.patch.object(transfer_engine, "clear_spool") as spool, Statements(self.engine) as statements:
                found = transfer_engine.run_all(self.opened, self.settings, NOW + 1, self.client, NO_PAUSE, steps=1, workers=1)
            self.assertEqual(self.fake.requests(), [])
            log.assert_not_called()
            spool.assert_not_called()
            self.assertEqual((found.advanced, found.trashed, found.refused, found.waiting), (0, 0, 0, 0))
            self.assertEqual(self.opened.get(Transfer, made).state, "active")
            counted.append(statements.count)
            self.opened.execute(update(Transfer).where(Transfer.id == made).values(state="finished"))
            self.opened.commit()
        self.assertEqual(counted[0], counted[1])

    def test_a_transfer_with_nothing_left_is_still_finished_and_a_tick_with_something_due_still_logs(self):
        made = self.transfer()
        self.seed(made, [("trashed", None, 0, NOW)])
        with mock.patch.object(transfer_engine.monitoring, "log") as log:
            self.tick()
        self.assertEqual(self.opened.get(Transfer, made, populate_existing=True).state, "finished")
        log.assert_not_called()
        busy = self.transfer()
        self.seed(busy, [("planned", None, 0, NOW)])
        with mock.patch.object(transfer_engine.monitoring, "log") as log:
            self.tick()
        log.assert_called_once()
        self.assertEqual(sorted(log.call_args.kwargs), ["advanced", "refused", "trashed", "waiting"])

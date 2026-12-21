import contextlib
import json
import unittest
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from unittest import mock

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from darkroom.domain import same_shot_resolution as resolution
from darkroom.domain import backfill, hold_resolutions, holds, managed_metadata, managed_upload, review
from darkroom.domain import managed_ingest, xmp
from darkroom.domain.ingest import edited_original, finish_export, hold_apply, offset_release
from darkroom.providers import immich
from darkroom.storage.models import (Alert, Event, Export, ManagedBackfillItem, ManagedHoldResolution, ManagedImportReceipt, ManagedSameShotHold, MediaItem, Person,
                                     ReviewItem, TakeoutEntry)
from tests.fakes.immich import FakeAsset
from tests.fixtures import media as fixtures
from tests.import_world import NOW
from tests.test_backfill import BackfillWorld
from tests.privacy import no_leaks
from tests.test_managed_ingest import KEY, OWNER, SECRET, ManagedWorld

NAME = "IMG_4101.JPG"
CLOCK = "2016:04:24 12:01:08"
GOOGLE = datetime(2016, 4, 24, 17, 1, 8, tzinfo=UTC).timestamp()
FAR_FUTURE = 4_000_000_000
CLOCK_AS_READ = datetime(2016, 4, 24, 12, 1, 8, tzinfo=UTC).timestamp()
OLD_RULE = mock.patch.multiple(managed_metadata, agreed_offset=mock.Mock(return_value=None), google_time=mock.Mock(return_value=None),
                               file_instant=mock.Mock(return_value=None))


def clock_photo(builder, name=NAME, google=GOOGLE):
    path = builder.root / "scratch-clock.jpg"
    fixtures.make_jpeg(path, size=(32, 24), colour=(builder.random.randrange(256), 9, 9), taken=CLOCK)
    data = path.read_bytes()
    path.unlink()
    builder.photo(name, data=data, gps=None, taken=None if google is None else int(google))


def clock_photo_without_google_time(builder):
    clock_photo(builder, google=None)
    builder.items[-1].sidecar_data = None
    builder.items[-1].sidecar_name = None


class ReleaseTests(unittest.TestCase):
    def held(self, build=clock_photo):
        world = ManagedWorld(self)
        with OLD_RULE:
            export = world.run_managed(build, parts=1)
        receipt = world.opened.scalars(select(ManagedImportReceipt)).one()
        self.assertEqual((receipt.state, receipt.metadata_hold, receipt.send_attempts), ("prepared", "unknown_offset", 0))
        self.assertEqual(world.fake.state.assets, [])
        return world, export, receipt.id

    def tick(self, world, now=NOW + 100):
        finish_export.finish_ready(world.opened, world.settings, now, world.tools)
        world.opened.expire_all()

    def receipt(self, world, receipt_id):
        world.opened.expire_all()
        return world.opened.get(ManagedImportReceipt, receipt_id)

    def released(self, world):
        return world.opened.scalars(select(Event.subject).where(Event.type == offset_release.RELEASED_EVENT)).all()

    def test_a_photo_held_for_its_offset_is_released_on_the_next_tick_and_uploaded_with_the_derived_offset(self):
        world, export, receipt_id = self.held()
        before = world.files()
        alert = select(Alert.closed).where(Alert.key == f"managed:held:{export.id}")
        self.assertEqual(world.opened.scalars(alert).all(), [None])
        with no_leaks(self, NAME, KEY, SECRET, world.fake.url):
            self.tick(world)
        receipt = self.receipt(world, receipt_id)
        intended = managed_metadata.intended_of(receipt.expected_metadata)
        self.assertEqual((receipt.state, receipt.metadata_hold, receipt.hold_facts), ("committed", None, None))
        self.assertEqual((intended.taken_from, intended.offset, intended.hold, intended.place_from), ("sidecar_offset", -300, None, None))
        self.assertEqual(self.released(world), [f"receipt {receipt_id}"])
        self.assertEqual(len(world.fake.state.assets), 1)
        self.assertIn(b'exif:DateTimeOriginal="2016-04-24T12:01:08-05:00"', world.fake.state.assets[0].sidecar)
        self.assertEqual(world.files(), before)
        self.assertEqual([closed is not None for closed in world.opened.scalars(alert).all()], [True])

    def test_a_release_is_made_once_and_a_second_tick_changes_nothing(self):
        world, _, receipt_id = self.held()
        self.tick(world)
        self.tick(world, NOW + 200)
        self.assertEqual((len(world.fake.state.assets), self.released(world)), (1, [f"receipt {receipt_id}"]))

    def test_an_owner_skip_stays_authoritative_and_the_photo_stays_held(self):
        world, _, receipt_id = self.held()
        hold_resolutions.resolve(world.opened, receipt_id, "skip", None, None, None, NOW + 50)
        world.opened.commit()
        self.tick(world)
        receipt = self.receipt(world, receipt_id)
        self.assertEqual((receipt.state, receipt.metadata_hold, self.released(world), world.fake.state.assets), ("prepared", "unknown_offset", [], []))
        row = world.opened.scalars(select(ManagedHoldResolution)).one()
        self.assertEqual((row.action, row.state), ("skip", "recorded"))

    def test_an_owner_offset_wins_over_the_derived_one(self):
        world, _, receipt_id = self.held()
        hold_resolutions.resolve(world.opened, receipt_id, "offset", -30, None, None, NOW + 50)
        world.opened.commit()
        self.tick(world)
        receipt = self.receipt(world, receipt_id)
        intended = managed_metadata.intended_of(receipt.expected_metadata)
        self.assertEqual((receipt.state, intended.taken_from, intended.offset, self.released(world)), ("committed", "owner", -30, []))

    def test_an_undone_skip_no_longer_holds_the_photo_back(self):
        world, _, receipt_id = self.held()
        hold_resolutions.resolve(world.opened, receipt_id, "skip", None, None, None, NOW + 50)
        world.opened.commit()
        self.tick(world)
        self.assertEqual(self.receipt(world, receipt_id).metadata_hold, "unknown_offset")
        hold_resolutions.undo(world.opened, receipt_id, None, NOW + 120)
        world.opened.commit()
        self.tick(world, NOW + 200)
        self.assertEqual((self.receipt(world, receipt_id).state, self.released(world)), ("committed", [f"receipt {receipt_id}"]))

    def test_a_photo_whose_google_time_is_unusable_stays_held(self):
        world, _, receipt_id = self.held(lambda builder: clock_photo(builder, google=FAR_FUTURE))
        self.assertEqual(offset_release.held_due(world.opened, NOW), [])
        self.tick(world)
        receipt = self.receipt(world, receipt_id)
        self.assertEqual((receipt.state, receipt.metadata_hold, self.released(world), world.fake.state.assets), ("prepared", "unknown_offset", [], []))

    def test_a_photo_that_started_to_send_or_is_leased_is_not_released(self):
        world, _, receipt_id = self.held()
        world.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.id == receipt_id).values(send_lease_until=NOW + 9999))
        world.opened.commit()
        self.assertEqual(offset_release.held_due(world.opened), [])
        self.tick(world)
        self.assertEqual((self.receipt(world, receipt_id).metadata_hold, self.released(world)), ("unknown_offset", []))

    def test_a_hold_that_changed_after_it_was_read_is_not_cleared(self):
        world, _, receipt_id = self.held()
        original = managed_metadata.intend

        def intend_then_resolve(*args, **kwargs):
            found = original(*args, **kwargs)
            hold_resolutions.resolve(world.opened, receipt_id, "skip", None, None, None, NOW + 60)
            world.opened.commit()
            return found

        with mock.patch.object(managed_metadata, "intend", intend_then_resolve):
            offset_release.apply(world.opened, world.settings, world.photos, NOW + 100, world.tools,
                                 lambda stack, receipt, export, person: finish_export.source_for_resolution(world.opened, world.settings, world.photos, stack, receipt, export, person))
        receipt = self.receipt(world, receipt_id)
        self.assertEqual((receipt.state, receipt.metadata_hold, self.released(world)), ("prepared", "unknown_offset", []))

    def test_a_release_whose_upload_fails_is_sent_again_on_a_later_tick(self):
        world, _, receipt_id = self.held()
        with mock.patch.object(managed_upload, "send", return_value=managed_upload.Report("pending", "retry")):
            self.tick(world)
        receipt = self.receipt(world, receipt_id)
        self.assertEqual((receipt.state, receipt.metadata_hold, world.fake.state.assets), ("prepared", None, []))
        self.assertEqual(offset_release.unsent_due(world.opened), [receipt_id])
        self.tick(world, NOW + 200)
        self.assertEqual((self.receipt(world, receipt_id).state, len(world.fake.state.assets), offset_release.unsent_due(world.opened)), ("committed", 1, []))

    def test_a_copy_that_cannot_be_read_leaves_the_hold_and_an_immich_that_fails_leaves_the_release_to_be_sent_again(self):
        world, _, receipt_id = self.held()
        with mock.patch.object(hold_apply, "tags_of", side_effect=hold_apply.UnreadableSource()):
            self.tick(world)
        receipt = self.receipt(world, receipt_id)
        self.assertEqual((receipt.state, receipt.metadata_hold, self.released(world), world.fake.state.assets), ("prepared", "unknown_offset", [], []))
        with mock.patch.object(managed_ingest, "reader_of", side_effect=immich.ImmichFailed("down")):
            self.tick(world, NOW + 300)
        receipt = self.receipt(world, receipt_id)
        self.assertEqual((receipt.state, receipt.metadata_hold, self.released(world), offset_release.unsent_due(world.opened)), ("prepared", None, [f"receipt {receipt_id}"], [receipt_id]))
        self.tick(world, NOW + 400)
        self.assertEqual(self.receipt(world, receipt_id).state, "committed")

    def test_a_person_whose_key_is_not_the_intents_owner_is_not_released(self):
        world, _, receipt_id = self.held()
        world.opened.execute(update(Person).where(Person.id == world.ids["jo"]).values(immich_user_id="22222222-2222-4222-8222-222222222222"))
        world.opened.commit()
        offset_release.release_one(world.opened, world.settings, world.photos, receipt_id, NOW + 100, world.tools, lambda *args: None)
        self.assertEqual((self.receipt(world, receipt_id).metadata_hold, self.released(world)), ("unknown_offset", []))

    def test_a_snapshot_that_is_not_an_unknown_offset_hold_any_more_is_left_alone(self):
        world, _, receipt_id = self.held()
        world.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.id == receipt_id).values(expected_metadata="{}"))
        world.opened.commit()
        offset_release.release_one(world.opened, world.settings, world.photos, receipt_id, NOW + 100, world.tools, lambda *args: None)
        self.assertEqual((self.receipt(world, receipt_id).metadata_hold, self.released(world)), ("unknown_offset", []))

    def test_a_release_whose_uploads_keep_failing_alerts_a_day_after_the_release_however_often_it_is_retried(self):
        world, _, receipt_id = self.held()
        key = f"managed:release-pending:{receipt_id}"
        alerts_of = select(Alert.message).where(Alert.key == key)
        world.fake.state.intercept = lambda method, path, slug: 500 if (method, path) == ("POST", "/api/assets") else None
        self.tick(world, NOW + 100)
        released = world.opened.scalar(select(Event.time).where(Event.type == offset_release.RELEASED_EVENT))
        for later in (NOW + 40_000, NOW + 80_000):
            self.tick(world, later)
            self.assertGreater(self.receipt(world, receipt_id).updated_at, released)
            self.assertEqual(world.opened.scalars(alerts_of).all(), [])
        self.tick(world, NOW + 100 + offset_release.WAITING_DAY + 10)
        self.tick(world, NOW + 100 + offset_release.WAITING_DAY + 20)
        shown = world.opened.scalars(alerts_of).all()
        self.assertEqual(len(shown), 1)
        self.assertIn("could not finish uploading", shown[0])
        self.assertEqual((self.receipt(world, receipt_id).state, world.fake.state.assets), ("outcome_unknown", []))
        world.fake.state.intercept = None
        self.tick(world, NOW + 100 + offset_release.WAITING_DAY + 30)
        self.assertEqual((self.receipt(world, receipt_id).state, len(world.fake.state.assets)), ("committed", 1))

    def test_every_state_a_released_import_can_be_left_in_ends_committed_or_visibly_waiting(self):
        later = NOW + 5000

        def crashed_in_flight(world, receipt_id):
            world.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.id == receipt_id).values(
                state="outcome_unknown", send_attempts=1, send_lease_until=NOW + 3000))
            world.opened.commit()

        def mismatch_while_extracting(world, receipt_id):
            world.fake.state.extraction_delay = 600
            with mock.patch.object(hold_apply.time, "sleep"):
                self.tick(world, NOW + 50)
                asset = world.fake.state.assets[0]
                asset.ready_at = 0.0
                asset.exif = asset.exif | {"dateTimeOriginal": "2016-04-24T12:01:08Z", "timeZone": None}
                self.tick(world, NOW + 60)
            self.assertEqual(self.receipt(world, receipt_id).metadata_hold, "mismatch")
            asset.exif |= {"dateTimeOriginal": "2016-04-24T17:01:08.000Z", "timeZone": "UTC-05:00"}

        def failed_upload(world, receipt_id):
            world.fake.state.intercept = lambda method, path, slug: 500 if (method, path) == ("POST", "/api/assets") else None
            self.tick(world, NOW + 50)
            world.fake.state.intercept = None

        for name, strand in (("sent_not_verified", mismatch_while_extracting), ("failed_upload", failed_upload), ("crashed_in_flight", crashed_in_flight)):
            with self.subTest(name):
                world, _, receipt_id = self.held()
                with mock.patch.object(managed_upload, "send", return_value=managed_upload.Report("pending", "retry")):
                    self.tick(world, NOW + 40)
                self.assertEqual(self.receipt(world, receipt_id).metadata_hold, None)
                strand(world, receipt_id)
                self.assertIn(receipt_id, offset_release.unsent_due(world.opened))
                self.tick(world, later)
                self.assertEqual(self.receipt(world, receipt_id).state, "committed")
                self.assertEqual(offset_release.unsent_due(world.opened), [])
                self.tick(world, later + 100)
                self.assertEqual(len(world.fake.state.assets), 1)

    def test_every_way_a_released_import_cannot_be_retried_alerts_a_day_after_the_release_and_is_sent_once_repaired(self):
        down = lambda method, path, slug: 500
        breakages = {
            "the copy cannot be read": (lambda world: [path.write_bytes(b"not a zip") for path in world.root.rglob("*.zip")], None),
            "immich is down": (lambda world: setattr(world.fake.state, "intercept", down), lambda world: setattr(world.fake.state, "intercept", None)),
            "the key is missing": (lambda world: world.opened.execute(update(Person).where(Person.id == world.ids["jo"]).values(immich_api_key_sealed=None)), None),
            "the person's immich user changed": (lambda world: world.opened.execute(update(Person).where(Person.id == world.ids["jo"]).values(
                immich_user_id="22222222-2222-4222-8222-222222222222")), None),
        }
        for name, (break_it, repair) in breakages.items():
            with self.subTest(name):
                world, _, receipt_id = self.held()
                saved = {path: path.read_bytes() for path in world.root.rglob("*.zip")}
                person = world.opened.get(Person, world.ids["jo"])
                sealed, user = person.immich_api_key_sealed, person.immich_user_id
                with mock.patch.object(managed_upload, "send", return_value=managed_upload.Report("pending", "retry")):
                    self.tick(world, NOW + 100)
                break_it(world)
                world.opened.commit()
                key = f"managed:release-pending:{receipt_id}"
                self.tick(world, NOW + 200)
                self.assertEqual(world.opened.scalars(select(Alert.id).where(Alert.key == key)).all(), [])
                self.assertEqual(offset_release.unsent_due(world.opened), [receipt_id])
                self.tick(world, NOW + 100 + offset_release.WAITING_DAY + 10)
                self.tick(world, NOW + 100 + offset_release.WAITING_DAY + 20)
                self.assertEqual(len(world.opened.scalars(select(Alert.id).where(Alert.key == key)).all()), 1)
                self.assertEqual(self.receipt(world, receipt_id).state, "prepared")
                for path, data in saved.items():
                    path.write_bytes(data)
                world.opened.execute(update(Person).where(Person.id == world.ids["jo"]).values(immich_api_key_sealed=sealed, immich_user_id=user))
                world.opened.commit()
                if repair is not None:
                    repair(world)
                self.tick(world, NOW + 100 + offset_release.WAITING_DAY + 260)
                self.assertEqual((self.receipt(world, receipt_id).state, len(world.fake.state.assets)), ("committed", 1))

    def test_a_released_import_whose_export_is_no_longer_imported_is_left_to_the_exports_own_retry(self):
        world, _, receipt_id = self.held()
        with mock.patch.object(managed_upload, "send", return_value=managed_upload.Report("pending", "retry")):
            self.tick(world, NOW + 100)
        world.opened.execute(update(Export).values(status="failed"))
        world.opened.commit()
        self.assertEqual(offset_release.unsent_due(world.opened), [])
        self.assertEqual(self.receipt(world, receipt_id).state, "prepared")

    def test_a_released_import_that_ends_in_a_terminal_hold_is_listed_for_the_owner_and_not_sent_again(self):
        world, _, receipt_id = self.held()
        with mock.patch.object(managed_upload, "send", return_value=managed_upload.Report("pending", "retry")):
            self.tick(world, NOW + 40)
        world.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.id == receipt_id).values(metadata_hold="unusable"))
        world.opened.commit()
        self.assertEqual(offset_release.unsent_due(world.opened), [])
        self.tick(world, NOW + 200)
        rows, _ = holds.listing(world.opened, None, None, None)
        self.assertEqual([(row["id"], row["hold"]) for row in rows], [(receipt_id, "unusable")])
        self.assertEqual(world.fake.state.assets, [])

    def test_a_copy_that_cannot_be_read_while_a_release_waits_to_be_sent_logs_and_keeps_it(self):
        world, _, receipt_id = self.held()
        with mock.patch.object(managed_upload, "send", return_value=managed_upload.Report("pending", "retry")):
            self.tick(world)
        with mock.patch.object(hold_apply, "tags_of", side_effect=hold_apply.UnreadableSource()):
            self.tick(world, NOW + 200)
        self.assertEqual((self.receipt(world, receipt_id).state, offset_release.unsent_due(world.opened)), ("prepared", [receipt_id]))

    def test_a_copy_that_cannot_be_read_while_a_release_waits_is_read_again_only_after_a_wait_that_doubles(self):
        world, _, receipt_id = self.held()
        with mock.patch.object(managed_upload, "send", return_value=managed_upload.Report("pending", "retry")):
            self.tick(world)
        with mock.patch.object(hold_apply, "tags_of", side_effect=hold_apply.UnreadableSource()) as read:
            for at in (200, 260, 319, 320, 400, 559, 560):
                self.tick(world, NOW + at)
        self.assertEqual(read.call_count, 3)
        self.assertEqual(len(world.opened.scalars(select(Event.id).where(Event.type == offset_release.UNREADABLE_EVENT, Event.subject == f"receipt {receipt_id}")).all()), 3)
        self.tick(world, NOW + 600)
        self.assertEqual((self.receipt(world, receipt_id).state, offset_release.unsent_due(world.opened)), ("prepared", [receipt_id]))
        self.tick(world, NOW + 560 + 480)
        self.assertEqual(self.receipt(world, receipt_id).state, "committed")

    def test_a_held_copy_that_cannot_be_read_is_read_again_only_after_a_wait(self):
        world, _, receipt_id = self.held()
        with mock.patch.object(hold_apply, "tags_of", side_effect=hold_apply.UnreadableSource()) as read:
            for at in (100, 160, 219, 220):
                self.tick(world, NOW + at)
        self.assertEqual(read.call_count, 2)
        self.assertEqual(self.receipt(world, receipt_id).metadata_hold, "unknown_offset")
        self.tick(world, NOW + 220 + 240)
        self.assertEqual(self.receipt(world, receipt_id).state, "committed")

    def test_the_alert_still_opens_a_day_after_the_release_while_an_unreadable_copy_waits_to_be_read_again(self):
        world, _, receipt_id = self.held()
        with mock.patch.object(managed_upload, "send", return_value=managed_upload.Report("pending", "retry")):
            self.tick(world)
        key = f"managed:release-pending:{receipt_id}"
        with mock.patch.object(hold_apply, "tags_of", side_effect=hold_apply.UnreadableSource()) as read:
            self.tick(world, NOW + 200)
            self.tick(world, NOW + 100 + offset_release.WAITING_DAY - 5)
            self.assertEqual(world.opened.scalars(select(Alert.id).where(Alert.key == key)).all(), [])
            self.tick(world, NOW + 100 + offset_release.WAITING_DAY + 10)
        self.assertEqual(read.call_count, 2)
        self.assertEqual(len(world.opened.scalars(select(Alert.id).where(Alert.key == key)).all()), 1)

    def test_an_immich_that_fails_is_still_tried_on_every_tick(self):
        world, _, _ = self.held()
        with mock.patch.object(managed_upload, "send", return_value=managed_upload.Report("pending", "retry")):
            self.tick(world)
        with mock.patch.object(managed_ingest, "reader_of", side_effect=immich.ImmichFailed("down")) as reader:
            self.tick(world, NOW + 200)
            self.tick(world, NOW + 210)
        self.assertEqual(reader.call_count, 2)

    def test_a_photo_a_normal_import_derived_without_a_hold_is_uploaded_by_the_same_rule(self):
        world = ManagedWorld(self)
        world.run_managed(clock_photo, parts=1)
        receipt = world.opened.scalars(select(ManagedImportReceipt)).one()
        intended = managed_metadata.intended_of(receipt.expected_metadata)
        self.assertEqual((receipt.state, intended.taken_from, intended.offset, offset_release.held_due(world.opened)), ("committed", "sidecar_offset", -300, []))


class BackfillReleaseTests(unittest.TestCase):
    def test_a_backfilled_photo_held_for_its_offset_is_released_and_uploaded_on_the_next_backfill(self):
        world = BackfillWorld(self)
        world.run_managed(clock_photo, parts=1)
        with OLD_RULE:
            world.backfill()
        self.assertEqual((world.report(), world.uploads()), ({"unknown_offset": [NAME]}, []))
        finish_export.finish_ready(world.opened, world.settings, NOW + 150, world.tools)
        world.opened.expire_all()
        self.assertEqual(world.report(), {"pending": [NAME]})
        world.backfill(at=NOW + 200)
        self.assertEqual(world.opened.scalars(select(Alert.key).where(Alert.closed.is_(None))).all(), [])
        receipt = world.opened.scalars(select(ManagedImportReceipt)).one()
        row = world.opened.scalars(select(ManagedBackfillItem)).one()
        self.assertEqual((receipt.state, receipt.metadata_hold, row.outcome, len(world.uploads())), ("committed", None, "mapped", 1))
        self.assertIn(b'exif:DateTimeOriginal="2016-04-24T12:01:08-05:00"', world.fake.state.assets[0].sidecar)

    def test_a_backfilled_video_held_although_its_own_utc_time_is_googles_is_released_and_uploaded(self):
        world = BackfillWorld(self)
        world.run_managed(clocked_video(GOOGLE_UNDATED), parts=1)
        with LEGACY_HOLD:
            world.backfill()
        self.assertEqual((world.report(), world.uploads()), ({"unknown_offset": [CLOCKED_VIDEO]}, []))
        held = world.opened.scalars(select(ManagedImportReceipt)).one()
        facts = holds.facts_of(held.hold_facts)
        self.assertEqual((facts["wall_clock"], facts["file_utc"], facts["google_utc"], facts["place_known"]), (None, GOOGLE_UNDATED, GOOGLE_UNDATED, False))
        self.assertEqual(offset_release.held_due(world.opened, NOW + 150), [held.id])
        finish_export.finish_ready(world.opened, world.settings, NOW + 150, world.tools)
        world.opened.expire_all()
        self.assertEqual(world.report(), {"pending": [CLOCKED_VIDEO]})
        world.backfill(at=NOW + 200)
        receipt = world.opened.scalars(select(ManagedImportReceipt)).one()
        intended = managed_metadata.intended_of(receipt.expected_metadata)
        self.assertEqual((receipt.state, receipt.metadata_hold, len(world.uploads())), ("committed", None, 1))
        self.assertEqual((intended.taken_from, intended.offset, intended.taken_utc), ("google", 0, GOOGLE_UNDATED))
        self.assertEqual(holds.listing(world.opened, None, None, None, NOW + 300)[0], [])

    def test_a_backfill_hold_the_owner_skipped_is_not_released(self):
        world = BackfillWorld(self)
        world.run_managed(clock_photo, parts=1)
        with OLD_RULE:
            world.backfill()
        receipt_id = world.opened.scalars(select(ManagedImportReceipt.id)).one()
        hold_resolutions.resolve(world.opened, receipt_id, "skip", None, None, None, NOW + 120)
        world.opened.commit()
        finish_export.finish_ready(world.opened, world.settings, NOW + 150, world.tools)
        world.backfill(at=NOW + 200)
        world.opened.expire_all()
        self.assertEqual((world.report(), world.uploads(), world.opened.get(ManagedImportReceipt, receipt_id).metadata_hold), ({"unknown_offset": [NAME]}, [], "unknown_offset"))

    def test_a_backfilled_release_whose_uploads_fail_keeps_its_pending_since_time_and_commits_once_immich_answers(self):
        world = BackfillWorld(self)
        world.run_managed(clock_photo, parts=1)
        with OLD_RULE:
            world.backfill()
        world.fake.state.intercept = lambda method, path, slug: 500 if (method, path) == ("POST", "/api/assets") else None
        finish_export.finish_ready(world.opened, world.settings, NOW + 150, world.tools)
        world.backfill(at=NOW + 200)
        world.opened.expire_all()
        row = world.opened.scalars(select(ManagedBackfillItem)).one()
        since = row.since
        self.assertEqual((row.reason, since), ("pending", NOW + 150))
        world.backfill(at=NOW + 300)
        world.opened.expire_all()
        self.assertEqual(world.opened.scalars(select(ManagedBackfillItem.since)).one(), since)
        world.fake.state.intercept = None
        world.backfill(at=NOW + 400)
        world.opened.expire_all()
        self.assertEqual((world.opened.scalars(select(ManagedImportReceipt.state)).one(), world.opened.scalars(select(ManagedBackfillItem.outcome)).one()), ("committed", "mapped"))

    def test_a_backfilled_release_with_immich_down_stays_pending_alerts_after_a_day_and_commits_once_repaired(self):
        world = BackfillWorld(self)
        world.run_managed(clock_photo, parts=1)
        with OLD_RULE:
            world.backfill()
        world.fake.state.intercept = lambda method, path, slug: 500
        finish_export.finish_ready(world.opened, world.settings, NOW + 150, world.tools)
        for at in (NOW + 200, NOW + 40_000, NOW + 80_000):
            world.backfill(at=at)
        self.assertEqual(world.opened.scalars(select(Alert.id).where(Alert.key.like("managed:backfill:%:stuck:%"))).all(), [])
        world.backfill(at=NOW + 150 + backfill.STUCK_SECONDS + 10)
        world.opened.expire_all()
        self.assertEqual((len(world.opened.scalars(select(Alert.id).where(Alert.key.like("managed:backfill:%:stuck:%"))).all()), world.report()), (1, {"pending": [NAME]}))
        world.fake.state.intercept = None
        world.backfill(at=NOW + 150 + backfill.STUCK_SECONDS + 100)
        world.opened.expire_all()
        self.assertEqual(world.opened.scalars(select(ManagedImportReceipt.state)).one(), "committed")


def two_photos(builder):
    clock_photo(builder, "IMG_4101.JPG")
    clock_photo(builder, "IMG_4102.JPG", google=FAR_FUTURE)


class AlertSetTests(unittest.TestCase):
    def open_alerts(self, world):
        world.opened.expire_all()
        return sorted(world.opened.scalars(select(Alert.key).where(Alert.closed.is_(None))).all())

    def held(self, build=clock_photo):
        world = ManagedWorld(self)
        with OLD_RULE:
            export = world.run_managed(build, parts=1)
        receipts = world.opened.scalars(select(ManagedImportReceipt.id).order_by(ManagedImportReceipt.id)).all()
        return world, f"managed:held:{export.id}", receipts

    def tick(self, world, now):
        finish_export.finish_ready(world.opened, world.settings, now, world.tools)
        world.opened.expire_all()

    def test_the_alerts_left_open_are_exactly_those_the_owner_still_has_to_see_after_every_way_a_release_can_end(self):
        pending = mock.patch.object(managed_upload, "send", return_value=managed_upload.Report("pending", "retry"))
        for name in ("commits at once", "commits after a failed upload", "commits after a crash lease", "re-held terminal", "another photo still held", "owner skipped before"):
            with self.subTest(name):
                world, key, receipts = self.held(two_photos if name == "another photo still held" else clock_photo)
                self.assertEqual(self.open_alerts(world), [key])
                first = receipts[0]
                if name == "commits at once":
                    self.tick(world, NOW + 100)
                    self.assertEqual(self.open_alerts(world), [])
                elif name == "commits after a failed upload":
                    world.fake.state.intercept = lambda method, path, slug: 500 if (method, path) == ("POST", "/api/assets") else None
                    self.tick(world, NOW + 100)
                    self.assertEqual(self.open_alerts(world), [key])
                    world.fake.state.intercept = None
                    self.tick(world, NOW + 200)
                    self.assertEqual(self.open_alerts(world), [])
                elif name == "commits after a crash lease":
                    with pending:
                        self.tick(world, NOW + 100)
                    world.opened.execute(update(ManagedImportReceipt).values(state="outcome_unknown", send_attempts=1, send_lease_until=NOW + 3000))
                    world.opened.commit()
                    self.tick(world, NOW + 200)
                    self.assertEqual(self.open_alerts(world), [key])
                    self.tick(world, NOW + 4000)
                    self.assertEqual(self.open_alerts(world), [])
                elif name == "re-held terminal":
                    with pending:
                        self.tick(world, NOW + 100)
                    world.opened.execute(update(ManagedImportReceipt).values(metadata_hold="unusable"))
                    world.opened.commit()
                    self.tick(world, NOW + 200)
                    self.assertEqual(self.open_alerts(world), [key])
                elif name == "another photo still held":
                    self.tick(world, NOW + 100)
                    self.assertEqual((world.opened.get(ManagedImportReceipt, first).state, world.opened.get(ManagedImportReceipt, receipts[1]).metadata_hold),
                                     ("committed", "unknown_offset"))
                    self.assertEqual(self.open_alerts(world), [key])
                else:
                    hold_resolutions.resolve(world.opened, first, "skip", None, None, None, NOW + 50)
                    world.opened.commit()
                    self.tick(world, NOW + 100)
                    self.assertEqual(self.open_alerts(world), [key])


class OtherConsumerTests(unittest.TestCase):
    def test_a_derived_offset_photo_released_from_a_same_shot_hold_is_retried_only_by_the_same_shot_path_and_its_alert_closes(self):
        world = ManagedWorld(self)
        stamp = datetime.fromtimestamp(GOOGLE + 0.4, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        world.fake.add_asset(FakeAsset(str(uuid.uuid4()), OWNER, b"neighbour bytes " + uuid.uuid4().bytes, name="NEIGHBOUR.JPG", file_created_at=stamp))
        export = world.create(clock_photo, parts=1)
        world.ingest_all(export, (1,))
        with mock.patch.object(managed_metadata, "complete_receipt", return_value=managed_upload.Report("pending", "waiting")):
            world.finish(export)
        receipt = world.opened.scalars(select(ManagedImportReceipt)).one()
        receipt.metadata_hold = "same_shot"
        world.opened.add(ManagedSameShotHold(person_id=world.ids["jo"], owner_id=OWNER, receipt_id=receipt.id, found_at=NOW, candidates="{}"))
        world.opened.commit()
        world.finish(export)
        hold = world.opened.scalars(select(ManagedSameShotHold)).one()
        receipt_id = hold.receipt_id
        intended = managed_metadata.intended_of(world.opened.get(ManagedImportReceipt, receipt_id).expected_metadata)
        self.assertEqual((intended.taken_from, intended.latitude), ("sidecar_offset", None))
        resolution.release_pending(world.opened, NOW + 100)
        key = f"managed:same-shot-upload:{hold.id}"
        world.fake.state.intercept = lambda method, path, slug: 500 if (method, path) == ("POST", "/api/assets") else None
        for at in (NOW + 110, NOW + 100 + offset_release.WAITING_DAY + 10):
            finish_export.finish_ready(world.opened, world.settings, at, world.tools)
            self.assertEqual(offset_release.unsent_due(world.opened), [])
        world.opened.expire_all()
        self.assertEqual(len(world.opened.scalars(select(Alert.id).where(Alert.key == key)).all()), 1)
        self.assertEqual(world.opened.scalars(select(Alert.id).where(Alert.key == f"managed:release-pending:{receipt_id}")).all(), [])
        world.fake.state.intercept = None
        finish_export.finish_ready(world.opened, world.settings, NOW + 100 + offset_release.WAITING_DAY + 20, world.tools)
        world.opened.expire_all()
        self.assertEqual((world.opened.get(ManagedImportReceipt, receipt_id).state, len(world.fake.state.assets)), ("committed", 2))
        self.assertEqual(world.opened.scalars(select(Alert.key).where(Alert.closed.is_(None))).all(), [])

    def test_only_an_unsent_import_receipt_nothing_else_owns_is_retried_by_the_release(self):
        owned = {
            "baseline": (True, lambda world, receipt_id: None),
            "a kept photo": (False, lambda world, receipt_id: world.opened.execute(update(ManagedImportReceipt).values(resource_key="review:1", compound_key="review:1"))),
            "a backfilled photo": (False, lambda world, receipt_id: world.opened.execute(update(ManagedImportReceipt).values(
                resource_key="backfill:media-item:1", compound_key="backfill:media-item:1"))),
            "a Live Photo member": (False, lambda world, receipt_id: world.opened.execute(update(ManagedImportReceipt).values(compound_key="live-photo:1"))),
            "an owner resolution": (False, lambda world, receipt_id: world.opened.add(ManagedHoldResolution(
                receipt_id=receipt_id, hold="unknown_offset", action="skip", state="recorded", decided_at=NOW))),
            "a same-shot hold": (False, lambda world, receipt_id: world.opened.add(ManagedSameShotHold(
                person_id=world.ids["jo"], owner_id=OWNER, receipt_id=receipt_id, found_at=NOW, candidates="[]", status="upload", resolved_at=NOW))),
            "an export being imported": (False, lambda world, receipt_id: world.opened.execute(update(Export).values(status="importing"))),
            "a terminal hold": (False, lambda world, receipt_id: world.opened.execute(update(ManagedImportReceipt).values(metadata_hold="not_enriched"))),
            "a nonterminal hold": (True, lambda world, receipt_id: world.opened.execute(update(ManagedImportReceipt).values(metadata_hold="mismatch"))),
            "a committed photo": (False, lambda world, receipt_id: world.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.id == receipt_id).values(
                state="committed", asset_id="a", upload_outcome="created", verified_sha1=ManagedImportReceipt.source_sha1, verified_bytes=ManagedImportReceipt.expected_bytes,
                bytes_verified_at=1.0, metadata_evidence="{}", metadata_verified_at=1.0, committed_at=1.0))),
        }
        for name, (retried, change) in owned.items():
            with self.subTest(name):
                world = ManagedWorld(self)
                world.run_managed(clock_photo, parts=1)
                world.opened.execute(update(ManagedImportReceipt).values(state="prepared", asset_id=None, upload_outcome=None, verified_sha1=None, verified_bytes=None,
                                                                       bytes_verified_at=None, metadata_evidence=None, metadata_verified_at=None, committed_at=None))
                receipt_id = world.opened.scalars(select(ManagedImportReceipt.id)).one()
                change(world, receipt_id)
                world.opened.commit()
                self.assertEqual(offset_release.unsent_due(world.opened), [receipt_id] if retried else [])


class AlertSweepTests(unittest.TestCase):
    def test_a_pending_alert_closes_exactly_when_the_release_stops_being_responsible_for_the_receipt_and_no_other_alert_is_touched(self):
        ends = {
            "still waiting": (True, lambda world, receipt_id: None),
            "committed": (False, lambda world, receipt_id: world.opened.execute(update(ManagedImportReceipt).values(
                state="committed", asset_id="a", upload_outcome="created", verified_sha1=ManagedImportReceipt.source_sha1, verified_bytes=ManagedImportReceipt.expected_bytes,
                bytes_verified_at=1.0, metadata_evidence="{}", metadata_verified_at=1.0, committed_at=1.0))),
            "terminal hold": (False, lambda world, receipt_id: world.opened.execute(update(ManagedImportReceipt).values(metadata_hold="unusable"))),
            "nonterminal hold": (True, lambda world, receipt_id: world.opened.execute(update(ManagedImportReceipt).values(metadata_hold="mismatch"))),
            "same-shot hold": (False, lambda world, receipt_id: world.opened.add(ManagedSameShotHold(
                person_id=world.ids["jo"], owner_id=OWNER, receipt_id=receipt_id, found_at=NOW, candidates="[]", status="pending"))),
            "owner resolution": (False, lambda world, receipt_id: world.opened.add(ManagedHoldResolution(
                receipt_id=receipt_id, hold="unknown_offset", action="skip", state="recorded", decided_at=NOW))),
        }
        others = ("managed:held:1", "managed:same-shot-upload:1")
        for name, (ours, change) in ends.items():
            for before in ("none", "release-pending", "held", "same-shot-upload", "all"):
                with self.subTest(end=name, before=before):
                    world = ManagedWorld(self)
                    world.run_managed(clock_photo, parts=1)
                    world.opened.execute(update(ManagedImportReceipt).values(state="prepared", asset_id=None, upload_outcome=None, verified_sha1=None, verified_bytes=None,
                                                                           bytes_verified_at=None, metadata_evidence=None, metadata_verified_at=None, committed_at=None))
                    receipt_id = world.opened.scalars(select(ManagedImportReceipt.id)).one()
                    world.opened.execute(update(Alert).values(closed=NOW))
                    change(world, receipt_id)
                    shown = {"none": [], "release-pending": [f"managed:release-pending:{receipt_id}"], "held": [others[0]], "same-shot-upload": [others[1]],
                             "all": [f"managed:release-pending:{receipt_id}", *others]}[before]
                    for key in shown:
                        world.opened.add(Alert(key=key, kind="failure", subject="x", message="x", opened=NOW))
                    world.opened.commit()
                    offset_release.close_alerts(world.opened, NOW + 10)
                    left = sorted(world.opened.scalars(select(Alert.key).where(Alert.closed.is_(None))).all())
                    expected = [key for key in shown if key not in (f"managed:release-pending:{receipt_id}",) or ours]
                    self.assertEqual(left, sorted(expected))

    def test_an_alert_for_a_receipt_that_no_longer_exists_or_has_a_bad_key_is_closed(self):
        world = ManagedWorld(self)
        world.opened.add(Alert(key="managed:release-pending:999", kind="failure", subject="x", message="x", opened=NOW))
        world.opened.add(Alert(key="managed:release-pending:abc", kind="failure", subject="x", message="x", opened=NOW))
        world.opened.commit()
        self.assertEqual(offset_release.close_alerts(world.opened, NOW + 10), 2)

    def test_the_finish_tick_closes_the_pending_alert_of_a_receipt_any_consumer_committed(self):
        world = ManagedWorld(self)
        world.run_managed(clock_photo, parts=1)
        receipt_id = world.opened.scalars(select(ManagedImportReceipt.id)).one()
        world.opened.add(Alert(key=f"managed:release-pending:{receipt_id}", kind="failure", subject="x", message="x", opened=NOW))
        world.opened.commit()
        finish_export.finish_ready(world.opened, world.settings, NOW + 10, world.tools)
        world.opened.expire_all()
        self.assertEqual(world.opened.scalars(select(Alert.key).where(Alert.closed.is_(None))).all(), [])


EDITED = "IMG_4101-edited.JPG"
DISAGREEING = GOOGLE + 7 * 60


def edited_pair(own_sidecar, google=GOOGLE):
    def build(builder):
        clock_photo(builder, google=google)
        path = builder.root / "scratch-edit.jpg"
        fixtures.make_jpeg(path, size=(32, 24), colour=(200, 9, 9))
        fixtures.set_tags(path, {"CreateDate": CLOCK})
        data = path.read_bytes()
        path.unlink()
        if own_sidecar:
            builder.photo(EDITED, data=data, gps=None, taken=int(google))
        else:
            builder.add(EDITED, data, "Photos from 2019", 0, None, None, None, "")
            builder.manifest.edited_of[EDITED] = NAME
    return build


def sidecar_of(world, name):
    return next(asset.sidecar for asset in world.fake.state.assets if asset.name == name)


ORIGINAL_UTC = datetime(2016, 4, 24, 19, 1, 8, tzinfo=UTC).timestamp()


def edit_of(originals, edited=EDITED):
    def build(builder):
        for index, name in enumerate(originals):
            path = builder.root / "scratch-original.jpg"
            fixtures.make_jpeg(path, size=(32, 24), colour=(40 * index, 90, 9), taken=CLOCK, offset="-07:00")
            data = path.read_bytes()
            path.unlink()
            builder.photo(name, data=data, gps=None, taken=0)
        path = builder.root / "scratch-edit.jpg"
        fixtures.make_jpeg(path, size=(32, 24), colour=(200, 9, 9))
        fixtures.set_tags(path, {"CreateDate": CLOCK})
        data = path.read_bytes()
        path.unlink()
        builder.add(edited, data, "Photos from 2019", 0, None, None, None, "")
    return build


def replace_row(row):
    return ManagedImportReceipt(id=row.id, state=row.state, metadata_hold=row.metadata_hold, expected_metadata=row.expected_metadata)


class EditedOriginalTests(unittest.TestCase):
    def receipts(self, world):
        world.opened.expire_all()
        found = {}
        for row in world.opened.scalars(select(ManagedImportReceipt)):
            entry = world.opened.get(TakeoutEntry, holds.number_after(row.resource_key, "takeout-entry:"))
            found[review.name_of(entry.name)] = row
        return found

    def ticked(self, build):
        world = ManagedWorld(self)
        world.run_managed(build, parts=1)
        row = self.receipts(world)[EDITED]
        held = replace_row(row)
        before = world.files()
        start = len(world.fake.requests())
        with no_leaks(self, EDITED, KEY, SECRET, world.fake.url):
            finish_export.finish_ready(world.opened, world.settings, NOW + 100, world.tools)
            finish_export.finish_ready(world.opened, world.settings, NOW + 200, world.tools)
        requests = world.fake.requests()[start:]
        self.assertEqual(world.files(), before)
        self.assertEqual([(method, path) for method, path in requests if method not in ("GET", "POST") or ("/api/assets/" in path and method != "GET")], [])
        self.assertFalse(any(asset.trashed for asset in world.fake.state.assets))
        return world, held

    def test_an_edited_copy_held_with_no_usable_google_time_takes_its_originals_time_on_the_next_tick(self):
        for name, original in (("same extension", NAME), ("extension in another case", "IMG_4101.jpg")):
            with self.subTest(name):
                world, held = self.ticked(edit_of((original,)))
                self.assertEqual(held.metadata_hold, "unknown_offset")
                rows = self.receipts(world)
                first, edit = (managed_metadata.intended_of(rows[key].expected_metadata) for key in (original, EDITED))
                self.assertEqual((first.taken_from, first.taken_utc, first.offset), ("media", ORIGINAL_UTC, -420))
                self.assertEqual((rows[EDITED].state, rows[EDITED].metadata_hold), ("committed", None))
                self.assertEqual((edit.taken_from, edit.taken_utc, edit.offset, edit.hold), ("original", ORIGINAL_UTC, -420, None))
                self.assertIn(b'exif:DateTimeOriginal="2016-04-24T12:01:08-07:00"', sidecar_of(world, EDITED))
                events = world.opened.execute(select(Event.subject, Event.detail).where(Event.type == offset_release.RELEASED_EVENT)).all()
                self.assertEqual([tuple(row) for row in events], [(f"receipt {held.id}", offset_release.ORIGINAL_TEXT)])

    def test_an_edited_copy_with_no_original_or_two_that_could_be_it_takes_no_originals_time_and_goes_with_its_own_clock(self):
        for name, originals in (("no original", ()), ("two originals told apart only by the extension's case", (NAME, "IMG_4101.jpg")),
                                ("an original with another name", ("IMG_4101-other.JPG",))):
            with self.subTest(name):
                world, held = self.ticked(edit_of(originals))
                self.assertEqual(held.metadata_hold, "unknown_offset")
                edit = self.receipts(world)[EDITED]
                intended = managed_metadata.intended_of(edit.expected_metadata)
                self.assertEqual((edit.state, edit.metadata_hold, intended.taken_from, intended.offset), ("committed", None, managed_metadata.CLOCK, None))
                self.assertEqual(intended.taken_utc, CLOCK_AS_READ)
                self.assertEqual(offset_release.held_due(world.opened, NOW + 300), [])

    def test_a_backfilled_edited_copy_takes_its_originals_time_and_one_with_two_candidates_goes_with_its_own_clock(self):
        for name, originals, expected in (("one original", (NAME,), ({}, "original")), ("two candidates", (NAME, "IMG_4101.jpg"), ({}, None))):
            with self.subTest(name):
                world = BackfillWorld(self)
                world.run_managed(edit_of(originals), parts=1)
                world.backfill()
                self.assertEqual(world.report(), {"unknown_offset": [EDITED]})
                before = world.library()
                with no_leaks(self, EDITED, KEY, SECRET, world.fake.url):
                    finish_export.finish_ready(world.opened, world.settings, NOW + 150, world.tools)
                    world.backfill(at=NOW + 200)
                world.opened.expire_all()
                found = {managed_metadata.intended_of(row.expected_metadata).taken_from for row in world.opened.scalars(select(ManagedImportReceipt))
                         if row.resource_key.startswith(holds.BACKFILL_SINGLE) and managed_metadata.intended_of(row.expected_metadata).hold is None
                         and managed_metadata.intended_of(row.expected_metadata).taken_from == "original"}
                self.assertEqual((world.report(), next(iter(found), None)), expected)
                self.assertEqual(world.library(), before)
                self.assertFalse(any(asset.trashed for asset in world.fake.state.assets))

    def test_a_backfilled_edited_copy_never_takes_the_time_of_a_same_named_photo_from_another_export(self):
        world = BackfillWorld(self)
        world.run_managed(edit_of((NAME,)), parts=1)
        world.backfill()
        self.assertEqual(world.report(), {"unknown_offset": [EDITED]})
        original = world.google_only_item(NAME)
        world.opened.execute(update(MediaItem).where(MediaItem.id == original.id).values(export_id=None))
        world.opened.commit()
        before = world.library()
        with no_leaks(self, EDITED, KEY, SECRET, world.fake.url):
            finish_export.finish_ready(world.opened, world.settings, NOW + 150, world.tools)
            world.backfill(at=NOW + 200)
        world.opened.expire_all()
        edited = world.google_only_item(EDITED)
        receipt = world.opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.resource_key == f"{holds.BACKFILL_SINGLE}{edited.id}")).one()
        self.assertEqual((receipt.state, receipt.metadata_hold, managed_metadata.intended_of(receipt.expected_metadata).taken_from),
                         ("committed", None, managed_metadata.CLOCK))
        self.assertEqual((world.library(), any(asset.trashed for asset in world.fake.state.assets)), (before, False))

    def test_an_original_held_again_while_its_edited_copy_is_released_leaves_the_copy_held(self):
        world = ManagedWorld(self)
        world.run_managed(edit_of((NAME,)), parts=1)
        rows = self.receipts(world)
        original_id, edited_id = rows[NAME].id, rows[EDITED].id
        self.assertEqual(rows[EDITED].metadata_hold, "unknown_offset")
        real = edited_original.time_of
        calls = []

        def withdrawn_after_reading(opened, receipt):
            found = real(opened, receipt)
            if receipt.id == edited_id and found is not None and not calls:
                calls.append(found)
                with world.engine.begin() as connection:
                    connection.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.id == original_id).values(metadata_hold="unknown_offset"))
            return found

        world.opened.commit()
        with mock.patch.object(edited_original, "time_of", side_effect=withdrawn_after_reading):
            pictures = finish_export.Pictures()

            def source(stack, receipt, export, person):
                return finish_export.source_for_resolution(world.opened, world.settings, world.photos, stack, receipt, export, person, pictures)

            self.assertEqual(offset_release.release_one(world.opened, world.settings, world.photos, edited_id, NOW + 100, world.tools, source, send=False),
                             "not_released")
        world.opened.expire_all()
        edit = world.opened.get(ManagedImportReceipt, edited_id)
        self.assertEqual((len(calls), edit.state, edit.metadata_hold, edit.send_attempts), (1, "prepared", "unknown_offset", 0))
        self.assertEqual(world.opened.scalars(select(Event.subject).where(Event.type == offset_release.RELEASED_EVENT)).all(), [])
        self.assertNotIn(EDITED, [asset.name for asset in world.fake.state.assets])

    def test_an_edited_copy_whose_original_is_held_too_stays_held(self):
        def build(builder):
            clock_photo(builder, google=FAR_FUTURE)
            edit_of(())(builder)
        world, _held = self.ticked(build)
        rows = self.receipts(world)
        self.assertEqual((rows[NAME].metadata_hold, rows[EDITED].metadata_hold, rows[EDITED].state), ("unknown_offset", "unknown_offset", "prepared"))
        self.assertEqual(world.fake.state.assets, [])


class EditedCopyTests(unittest.TestCase):
    def committed(self, world):
        world.opened.expire_all()
        return sorted((row.state, row.metadata_hold) for row in world.opened.scalars(select(ManagedImportReceipt)))

    def test_an_edited_copy_whose_only_clock_is_a_create_date_is_uploaded_with_the_offset_googles_time_gives(self):
        for own in (True, False):
            with self.subTest(own_sidecar=own):
                world = ManagedWorld(self)
                world.run_managed(edited_pair(own), parts=1)
                self.assertEqual(self.committed(world), [("committed", None), ("committed", None)])
                for name in (NAME, EDITED):
                    self.assertIn(b'exif:DateTimeOriginal="2016-04-24T12:01:08-05:00"', sidecar_of(world, name))
                self.assertEqual(offset_release.held_due(world.opened), [])

    def test_an_edited_copy_held_before_for_its_offset_is_released_and_uploaded_by_the_next_tick(self):
        for own in (True, False):
            with self.subTest(own_sidecar=own):
                world = ManagedWorld(self)
                with OLD_RULE:
                    world.run_managed(edited_pair(own), parts=1)
                self.assertEqual(self.committed(world), [("prepared", "unknown_offset")] * 2)
                self.assertEqual(len(offset_release.held_due(world.opened)), 2)
                finish_export.finish_ready(world.opened, world.settings, NOW + 100, world.tools)
                self.assertEqual(self.committed(world), [("committed", None), ("committed", None)])
                self.assertIn(b'exif:DateTimeOriginal="2016-04-24T12:01:08-05:00"', sidecar_of(world, EDITED))

    def test_an_edited_copy_whose_create_date_and_google_do_not_agree_is_uploaded_with_googles_time(self):
        for own in (True, False):
            with self.subTest(own_sidecar=own):
                world = ManagedWorld(self)
                world.run_managed(edited_pair(own, DISAGREEING), parts=1)
                self.assertEqual(self.committed(world), [("committed", None), ("committed", None)])
                found = [managed_metadata.intended_of(row.expected_metadata) for row in world.opened.scalars(select(ManagedImportReceipt))]
                self.assertEqual([(intended.taken_from, intended.taken_utc, intended.offset) for intended in found], [("google", DISAGREEING, 0)] * 2)
                self.assertEqual(offset_release.held_due(world.opened), [])

    def test_a_backfilled_edited_copy_is_uploaded_with_the_derived_offset_and_one_held_before_is_released(self):
        for own in (True, False):
            with self.subTest(own_sidecar=own, held_before=False):
                world = BackfillWorld(self)
                world.run_managed(edited_pair(own), parts=1)
                world.backfill()
                self.assertEqual((world.report(), self.committed(world)), ({}, [("committed", None), ("committed", None)]))
                self.assertIn(b'exif:DateTimeOriginal="2016-04-24T12:01:08-05:00"', sidecar_of(world, EDITED))
            with self.subTest(own_sidecar=own, held_before=True):
                world = BackfillWorld(self)
                world.run_managed(edited_pair(own), parts=1)
                with OLD_RULE:
                    world.backfill()
                self.assertEqual(world.report(), {"unknown_offset": [EDITED, NAME]})
                finish_export.finish_ready(world.opened, world.settings, NOW + 150, world.tools)
                world.opened.expire_all()
                self.assertEqual(world.report(), {"pending": [EDITED, NAME]})
                world.backfill(at=NOW + 200)
                self.assertEqual((world.report(), self.committed(world)), ({}, [("committed", None), ("committed", None)]))
                self.assertEqual(world.opened.scalars(select(Alert.key).where(Alert.closed.is_(None))).all(), [])

    def test_keeping_both_of_an_edited_copy_whose_only_clock_is_a_create_date_takes_the_offset_googles_time_gives_or_googles_time_as_utc(self):
        google = datetime(2017, 7, 14, 7, 40, tzinfo=UTC)
        for name, clock, expected in (("agreeing", "2017:07:14 02:40:00", ("sidecar_offset", -300, None)), ("scan date", "2017:07:14 02:47:00", ("google", 0, None))):
            with self.subTest(name):
                world = ManagedWorld(self)
                world.run_managed()
                held = world.opened.scalars(select(ReviewItem)).one()
                self.assertEqual(xmp.GoogleMetadata.of(held.sidecar_json).taken_utc, google.timestamp())
                def read(found, clock=clock):
                    return {path: {"ExifIFD:CreateDate": clock} for path in found}
                review.resolve(world.opened, world.photos, held.id, "keep_both", NOW + 5, review.FileEffects(), read)
                receipt = world.opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.resource_key == f"review:{held.id}")).one()
                intended = managed_metadata.intended_of(receipt.expected_metadata)
                self.assertEqual((intended.taken_from, intended.offset, intended.hold), expected)
                self.assertEqual(intended.taken_utc, google.timestamp())


UNDATED = "IMG_4102.JPG"
GOOGLE_UNDATED = datetime(2016, 4, 24, 17, 1, 8, tzinfo=UTC).timestamp()
UNUSABLE_GOOGLE = datetime(2999, 4, 24, 17, 1, 8, tzinfo=UTC).timestamp()
UNUSABLE_WALL = "2999-04-24T17:01:08"


def undated_photo(tags, taken=GOOGLE_UNDATED, **fields):
    def build(builder):
        path = builder.root / "scratch-undated.jpg"
        fixtures.make_jpeg(path, size=(32, 24), colour=(builder.random.randrange(256), 9, 9))
        if tags:
            fixtures.set_tags(path, tags)
        data = path.read_bytes()
        path.unlink()
        builder.photo(UNDATED, data=data, gps=None, taken=None if taken is None else int(taken), **fields)
    return build


CLOCKED_VIDEO = "VID_4102.mp4"


def clocked_video(taken):
    def build(builder):
        path = fixtures.make_video(builder.root / "scratch-clocked.mp4", quicktime_utc="2016:04:24 17:01:08")
        data = path.read_bytes() + bytes([builder.random.randrange(256)])
        path.unlink()
        builder.photo(CLOCKED_VIDEO, data=data, gps=None, taken=int(taken))
    return build


class NoClockTests(unittest.TestCase):
    CASES = (("no date at all", {}), ("only a ModifyDate", {"ModifyDate": "2016:04:24 12:01:08"}))

    def held(self, tags):
        world = ManagedWorld(self)
        world.run_managed(undated_photo(tags, UNUSABLE_GOOGLE), parts=1)
        receipt = world.opened.scalars(select(ManagedImportReceipt)).one()
        self.assertEqual((receipt.state, receipt.metadata_hold), ("prepared", "unknown_offset"))
        self.assertEqual(world.fake.state.assets, [])
        return world, receipt.id

    def facts(self, world, receipt_id):
        world.opened.expire_all()
        return json.loads(world.opened.get(ManagedImportReceipt, receipt_id).hold_facts)

    def test_a_file_with_no_clock_stays_held_and_its_facts_say_it_has_no_clock(self):
        for name, tags in self.CASES:
            with self.subTest(name):
                world, receipt_id = self.held(tags)
                facts = self.facts(world, receipt_id)
                self.assertEqual((facts["wall_clock"], facts["file_utc"], facts["google_utc"], facts["place_known"]), (None, None, UNUSABLE_GOOGLE, False))
                self.assertEqual(offset_release.held_due(world.opened), [])

    def test_a_file_with_no_clock_is_not_read_again_by_the_release_tick(self):
        for name, tags in self.CASES:
            with self.subTest(name):
                world, receipt_id = self.held(tags)
                reads = mock.Mock(side_effect=world.tools.read)
                tools = replace(world.tools, read=reads)
                finish_export.finish_ready(world.opened, world.settings, NOW + 100, tools)
                finish_export.finish_ready(world.opened, world.settings, NOW + 200, tools)
                self.assertEqual(reads.call_count, 0)
                self.assertEqual(self.facts(world, receipt_id)["wall_clock"], None)
                self.assertEqual(world.fake.state.assets, [])

    def test_a_hold_saved_with_googles_instant_as_its_clock_is_refreshed_once_and_stays_held(self):
        for name, tags in self.CASES:
            with self.subTest(name):
                world, receipt_id = self.held(tags)
                old = {**self.facts(world, receipt_id), "wall_clock": UNUSABLE_WALL}
                world.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.id == receipt_id).values(hold_facts=json.dumps(old, sort_keys=True)))
                world.opened.commit()
                self.assertEqual(offset_release.held_due(world.opened), [receipt_id])
                reads = mock.Mock(side_effect=world.tools.read)
                tools = replace(world.tools, read=reads)
                finish_export.finish_ready(world.opened, world.settings, NOW + 100, tools)
                self.assertGreater(reads.call_count, 0)
                self.assertEqual(self.facts(world, receipt_id)["wall_clock"], None)
                self.assertEqual(offset_release.held_due(world.opened), [])
                spent = reads.call_count
                finish_export.finish_ready(world.opened, world.settings, NOW + 200, tools)
                self.assertEqual(reads.call_count, spent)
                receipt = world.opened.get(ManagedImportReceipt, receipt_id)
                self.assertEqual((receipt.state, receipt.metadata_hold), ("prepared", "unknown_offset"))
                self.assertEqual(world.fake.state.assets, [])

    def stale(self, tags):
        world, receipt_id = self.held(tags)
        old = json.dumps({**self.facts(world, receipt_id), "wall_clock": UNUSABLE_WALL}, sort_keys=True)
        world.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.id == receipt_id).values(hold_facts=old))
        world.opened.commit()
        return world, receipt_id, old

    def apply_with(self, world, during):
        original = managed_metadata.intend

        def intend_then_change(*args, **kwargs):
            found = original(*args, **kwargs)
            during()
            world.opened.commit()
            return found

        with mock.patch.object(managed_metadata, "intend", intend_then_change):
            offset_release.apply(world.opened, world.settings, world.photos, NOW + 100, world.tools,
                                 lambda stack, receipt, export, person: finish_export.source_for_resolution(world.opened, world.settings, world.photos, stack, receipt, export, person))
        world.opened.expire_all()

    def elsewhere(self, world, receipt_id, values):
        with Session(world.opened.get_bind()) as other:
            other.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.id == receipt_id).values(**values))
            other.commit()

    def test_a_refresh_writes_nothing_when_the_owner_chose_an_offset_while_the_file_was_read_and_the_choice_stays_pending(self):
        for name, tags in self.CASES:
            with self.subTest(name):
                world, receipt_id, old = self.stale(tags)
                self.apply_with(world, lambda world=world, receipt_id=receipt_id: hold_resolutions.resolve(world.opened, receipt_id, "offset", -300, None, None, NOW + 60))
                receipt = world.opened.get(ManagedImportReceipt, receipt_id)
                self.assertEqual((receipt.hold_facts, receipt.state, receipt.metadata_hold), (old, "prepared", "unknown_offset"))
                resolution = world.opened.scalars(select(ManagedHoldResolution).where(ManagedHoldResolution.receipt_id == receipt_id)).one()
                self.assertEqual(resolution.state, "recorded")
                self.assertEqual(offset_release.held_due(world.opened), [])
                finish_export.finish_ready(world.opened, world.settings, NOW + 200, world.tools)
                world.opened.expire_all()
                resolution = world.opened.scalars(select(ManagedHoldResolution).where(ManagedHoldResolution.receipt_id == receipt_id)).one()
                self.assertNotEqual(resolution.state, "superseded")

    def test_a_refresh_writes_nothing_when_the_receipt_changed_while_the_file_was_read(self):
        changes = (("updated_at", {"updated_at": NOW + 50}), ("a send attempt", {"send_attempts": 1}), ("a lease", {"send_lease_until": NOW + 1000}))
        for name, tags in self.CASES:
            for change, values in changes:
                with self.subTest(name, change=change):
                    world, receipt_id, old = self.stale(tags)
                    self.apply_with(world, lambda world=world, receipt_id=receipt_id, values=values: self.elsewhere(world, receipt_id, values))
                    receipt = world.opened.get(ManagedImportReceipt, receipt_id)
                    self.assertEqual((receipt.hold_facts, receipt.metadata_hold), (old, "unknown_offset"))

    def test_a_clock_that_equals_googles_instant_is_still_released(self):
        world = ManagedWorld(self)
        world.run_managed(lambda builder: clock_photo(builder, google=GOOGLE_UNDATED - 5 * 3600), parts=1)
        receipt = world.opened.scalars(select(ManagedImportReceipt)).one()
        self.assertEqual((receipt.state, receipt.metadata_hold), ("committed", None))


LEGACY_HOLD = mock.patch.multiple(managed_metadata, automatic_google_instant=mock.Mock(return_value=None), file_instant=mock.Mock(return_value=None))
AUTOMATIC_TEXT = managed_ingest.AUTO_GOOGLE_TEXT


class AutomaticGoogleTimeTests(unittest.TestCase):
    CASES = NoClockTests.CASES

    def events(self, world):
        world.opened.expire_all()
        return [tuple(row) for row in world.opened.execute(select(Event.subject, Event.detail).where(Event.type == managed_ingest.AUTO_GOOGLE_EVENT)).all()]

    def receipt(self, world):
        world.opened.expire_all()
        return world.opened.scalars(select(ManagedImportReceipt)).one()

    def listed(self, world):
        return holds.listing(world.opened, None, None, None, NOW)[0]

    def assert_sent_with_googles_time(self, world, receipt):
        intended = managed_metadata.intended_of(receipt.expected_metadata)
        self.assertEqual((receipt.state, receipt.metadata_hold, receipt.hold_facts), ("committed", None, None))
        self.assertEqual((intended.taken_from, intended.offset, intended.taken_utc, intended.hold), ("google", 0, GOOGLE_UNDATED, None))
        self.assertEqual(len(world.fake.state.assets), 1)
        sidecar = world.fake.state.assets[0].sidecar
        self.assertIn(b'exif:DateTimeOriginal="2016-04-24T17:01:08+00:00"', sidecar)
        self.assertIn(b'photoshop:DateCreated="2016-04-24T17:01:08+00:00"', sidecar)
        self.assertEqual(self.listed(world), [])

    def test_a_photo_with_no_clock_and_a_usable_google_time_is_sent_with_it_at_once_and_never_held_for_review(self):
        for name, tags in self.CASES:
            with self.subTest(name):
                world = ManagedWorld(self)
                with no_leaks(self, UNDATED, KEY, SECRET, world.fake.url):
                    world.run_managed(undated_photo(tags), parts=1)
                receipt = self.receipt(world)
                self.assert_sent_with_googles_time(world, receipt)
                self.assertEqual(self.events(world), [(f"receipt {receipt.id}", AUTOMATIC_TEXT)])
                self.assertEqual(world.opened.scalars(select(Event).where(Event.type == offset_release.RELEASED_EVENT)).all(), [])
                self.assertEqual(offset_release.held_due(world.opened), [])

    def test_the_automatic_time_is_distinguishable_from_a_persons_choice(self):
        world = ManagedWorld(self)
        world.run_managed(undated_photo({}), parts=1)
        self.assertEqual(managed_metadata.intended_of(self.receipt(world).expected_metadata).taken_from, "google")
        self.assertEqual(world.opened.scalars(select(ManagedHoldResolution)).all(), [])

    def held_before(self, tags=None, **fields):
        world = ManagedWorld(self)
        with LEGACY_HOLD:
            world.run_managed(undated_photo({} if tags is None else tags, **fields), parts=1)
        receipt = self.receipt(world)
        self.assertEqual((receipt.state, receipt.metadata_hold, world.fake.state.assets), ("prepared", "unknown_offset", []))
        self.assertTrue(holds.no_clock(receipt.metadata_hold, holds.facts_of(receipt.hold_facts)))
        self.assertEqual(self.events(world), [])
        return world, receipt.id

    def tick(self, world, now=NOW + 100):
        finish_export.finish_ready(world.opened, world.settings, now, world.tools)
        world.opened.expire_all()

    def test_a_photo_already_held_with_no_clock_and_googles_time_is_released_by_the_next_tick(self):
        for name, tags in self.CASES:
            with self.subTest(name):
                world, receipt_id = self.held_before(tags)
                self.assertEqual(offset_release.held_due(world.opened), [receipt_id])
                before = world.files()
                with no_leaks(self, UNDATED, KEY, SECRET, world.fake.url):
                    self.tick(world)
                self.assert_sent_with_googles_time(world, self.receipt(world))
                self.assertEqual(self.events(world), [(f"receipt {receipt_id}", managed_ingest.RELEASED_GOOGLE_TEXT)])
                self.assertEqual(world.files(), before)

    def assert_video_sent_with_googles_time(self, world, receipt, taken):
        intended = managed_metadata.intended_of(receipt.expected_metadata)
        self.assertEqual((receipt.state, receipt.metadata_hold, receipt.hold_facts), ("committed", None, None))
        self.assertEqual((intended.taken_from, intended.offset, intended.taken_utc, intended.hold), ("google", 0, taken, None))
        self.assertEqual(len(world.fake.state.assets), 1)
        self.assertEqual(self.listed(world), [])

    def test_a_video_whose_own_utc_time_is_under_five_seconds_from_googles_is_sent_at_once_and_never_held(self):
        for apart in (0, 2, -4):
            with self.subTest(apart=apart):
                world = ManagedWorld(self)
                with no_leaks(self, CLOCKED_VIDEO, KEY, SECRET, world.fake.url):
                    world.run_managed(clocked_video(GOOGLE_UNDATED + apart), parts=1)
                receipt = self.receipt(world)
                self.assert_video_sent_with_googles_time(world, receipt, GOOGLE_UNDATED + apart)
                self.assertEqual(self.events(world), [(f"receipt {receipt.id}", AUTOMATIC_TEXT)])
                self.assertEqual(offset_release.held_due(world.opened), [])

    def test_a_video_whose_own_utc_time_is_five_seconds_or_more_from_googles_is_sent_with_googles_time_and_one_held_before_is_released(self):
        for apart in (5, -5, 3600):
            for held_before in (False, True):
                with self.subTest(apart=apart, held_before=held_before):
                    world = ManagedWorld(self)
                    with OLD_RULE if held_before else contextlib.nullcontext():
                        world.run_managed(clocked_video(GOOGLE_UNDATED + apart), parts=1)
                    if held_before:
                        receipt = self.receipt(world)
                        self.assertEqual((receipt.state, receipt.metadata_hold, world.fake.state.assets), ("prepared", "unknown_offset", []))
                        self.assertEqual(offset_release.held_due(world.opened, NOW), [receipt.id])
                        self.tick(world)
                    receipt = self.receipt(world)
                    self.assert_video_sent_with_googles_time(world, receipt, GOOGLE_UNDATED + apart)
                    self.assertEqual(self.events(world), [(f"receipt {receipt.id}", managed_ingest.RELEASED_GOOGLE_TEXT if held_before else AUTOMATIC_TEXT)])

    def test_a_video_already_held_whose_own_utc_time_agrees_with_googles_is_released_by_the_next_tick(self):
        world = ManagedWorld(self)
        with LEGACY_HOLD:
            world.run_managed(clocked_video(GOOGLE_UNDATED + 1), parts=1)
        receipt = self.receipt(world)
        self.assertEqual((receipt.state, receipt.metadata_hold, world.fake.state.assets), ("prepared", "unknown_offset", []))
        self.assertEqual(holds.facts_of(receipt.hold_facts)["file_utc"], GOOGLE_UNDATED)
        self.assertEqual(offset_release.held_due(world.opened), [receipt.id])
        before = world.files()
        with no_leaks(self, CLOCKED_VIDEO, KEY, SECRET, world.fake.url):
            self.tick(world)
        self.assert_video_sent_with_googles_time(world, self.receipt(world), GOOGLE_UNDATED + 1)
        self.assertEqual(self.events(world), [(f"receipt {receipt.id}", managed_ingest.RELEASED_GOOGLE_TEXT)])
        self.assertEqual(world.files(), before)

    def test_the_sweep_is_safe_to_repeat(self):
        world, receipt_id = self.held_before()
        for step in range(4):
            self.tick(world, NOW + 100 + step)
        self.assertEqual((len(world.fake.state.assets), self.events(world), offset_release.held_due(world.opened)), (1, [(f"receipt {receipt_id}", managed_ingest.RELEASED_GOOGLE_TEXT)], []))
        self.assertEqual(world.fake.requests().count(("POST", "/api/assets")), 1)
        self.assert_sent_with_googles_time(world, self.receipt(world))

    def test_an_upload_that_failed_after_the_release_is_resumed_without_a_second_event(self):
        world, receipt_id = self.held_before()
        with mock.patch.object(hold_apply, "send", return_value=False):
            self.tick(world)
        receipt = self.receipt(world)
        self.assertEqual((receipt.state, receipt.metadata_hold, world.fake.state.assets), ("prepared", None, []))
        self.assertEqual(offset_release.unsent_due(world.opened), [receipt_id])
        self.tick(world, NOW + 200)
        self.assert_sent_with_googles_time(world, self.receipt(world))
        self.assertEqual(self.events(world), [(f"receipt {receipt_id}", managed_ingest.RELEASED_GOOGLE_TEXT)])

    def assert_clock_gave_way(self, world, receipt, text):
        intended = managed_metadata.intended_of(receipt.expected_metadata)
        self.assertEqual((receipt.state, receipt.metadata_hold, receipt.hold_facts), ("committed", None, None))
        self.assertEqual((intended.taken_from, intended.offset, intended.taken_utc, intended.hold), ("google", 0, DISAGREEING, None))
        self.assertEqual(len(world.fake.state.assets), 1)
        stamp = datetime.fromtimestamp(DISAGREEING, UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00").encode()
        self.assertIn(b'exif:DateTimeOriginal="' + stamp + b'"', world.fake.state.assets[0].sidecar)
        self.assertEqual(self.events(world), [(f"receipt {receipt.id}", text)])
        self.assertEqual((self.listed(world), world.opened.scalars(select(ManagedHoldResolution)).all()), ([], []))

    def test_a_clock_that_disagrees_with_googles_time_is_sent_with_googles_time_at_once_and_never_held_for_review(self):
        world = ManagedWorld(self)
        with no_leaks(self, NAME, KEY, SECRET, world.fake.url):
            world.run_managed(lambda builder: clock_photo(builder, google=DISAGREEING), parts=1)
        self.assert_clock_gave_way(world, self.receipt(world), AUTOMATIC_TEXT)
        self.assertEqual(offset_release.held_due(world.opened), [])

    def test_a_photo_held_before_for_a_clock_that_disagrees_is_released_with_googles_time_by_the_next_tick_and_its_file_is_untouched(self):
        world = ManagedWorld(self)
        with OLD_RULE:
            world.run_managed(lambda builder: clock_photo(builder, google=DISAGREEING), parts=1)
        receipt = self.receipt(world)
        self.assertEqual((receipt.state, receipt.metadata_hold, world.fake.state.assets, self.events(world)), ("prepared", "unknown_offset", [], []))
        self.assertEqual(offset_release.held_due(world.opened, NOW), [receipt.id])
        before = world.files()
        with no_leaks(self, NAME, KEY, SECRET, world.fake.url):
            self.tick(world)
            self.tick(world, NOW + 200)
        self.assert_clock_gave_way(world, self.receipt(world), managed_ingest.RELEASED_GOOGLE_TEXT)
        self.assertEqual((world.files(), world.fake.requests().count(("POST", "/api/assets"))), (before, 1))

    def test_a_held_clock_that_disagrees_stays_with_the_owner_once_the_owner_decided_and_stays_held_without_a_usable_google_time(self):
        for name, google, action in (("an owner's offset", DISAGREEING, "offset"), ("skipped", DISAGREEING, "skip"), ("no usable Google time", 32503680000, None)):
            with self.subTest(name):
                world = ManagedWorld(self)
                with OLD_RULE:
                    world.run_managed(lambda builder, google=google: clock_photo(builder, google=google), parts=1)
                receipt = self.receipt(world)
                self.assertEqual(receipt.metadata_hold, "unknown_offset")
                if action is not None:
                    hold_resolutions.resolve(world.opened, receipt.id, action, -300 if action == "offset" else None, None, None, NOW + 50)
                    world.opened.commit()
                self.assertEqual(offset_release.held_due(world.opened, NOW), [])
                self.tick(world)
                intended = managed_metadata.intended_of(self.receipt(world).expected_metadata)
                self.assertEqual((intended.taken_from, intended.offset), ("owner", -300) if action == "offset" else (None, None))
                self.assertEqual(self.events(world), [])

    def test_a_release_recorded_with_the_earlier_wording_is_still_resumed(self):
        world, receipt_id = self.held_before()
        with mock.patch.object(hold_apply, "send", return_value=False):
            self.tick(world)
        world.opened.execute(update(Event).where(Event.type == managed_ingest.AUTO_GOOGLE_EVENT).values(detail="held with no clock before, Google's time used as UTC"))
        world.opened.commit()
        self.assertEqual(offset_release.unsent_due(world.opened), [receipt_id])
        self.tick(world, NOW + 200)
        self.assert_sent_with_googles_time(world, self.receipt(world))

    def test_a_file_with_no_clock_and_no_google_time_is_still_held_for_review(self):
        world = ManagedWorld(self)
        world.run_managed(lambda builder: builder.photo(UNDATED, form=None), parts=1)
        receipt = self.receipt(world)
        self.assertEqual((receipt.state, receipt.metadata_hold, world.fake.state.assets, self.events(world)), ("prepared", "no_instant", [], []))
        self.tick(world)
        self.assertEqual((self.receipt(world).metadata_hold, world.fake.state.assets, self.events(world), len(self.listed(world))), ("no_instant", [], [], 1))

    def test_a_google_time_that_is_zero_or_out_of_range_is_never_used_and_the_no_clock_card_stays(self):
        for name, taken, hold in (("zero", 0, "no_instant"), ("far future", UNUSABLE_GOOGLE, "unknown_offset"),
                                  ("before 1900", datetime(1850, 1, 1, tzinfo=UTC).timestamp(), "unknown_offset")):
            with self.subTest(name):
                world = ManagedWorld(self)
                world.run_managed(undated_photo({}, taken), parts=1)
                receipt = self.receipt(world)
                self.assertEqual((receipt.state, receipt.metadata_hold, world.fake.state.assets, self.events(world)), ("prepared", hold, [], []))
                self.tick(world)
                self.assertEqual((self.receipt(world).metadata_hold, world.fake.state.assets, self.events(world), offset_release.held_due(world.opened)), (hold, [], [], []))
                found = self.listed(world)
                self.assertEqual((len(found), "use_google" in found[0]["actions"]), (1, False))
                if hold == "unknown_offset":
                    self.assertEqual(found[0]["reason"], holds.NO_CLOCK_CAUSE)

    def test_a_persons_earlier_choice_is_never_overwritten(self):
        for action, offset in (("offset", -300), ("use_google", None), ("skip", None)):
            with self.subTest(action):
                world, receipt_id = self.held_before()
                hold_resolutions.resolve(world.opened, receipt_id, action, offset, None, None, NOW + 50)
                world.opened.commit()
                self.assertEqual(offset_release.held_due(world.opened), [])
                self.tick(world)
                self.tick(world, NOW + 200)
                receipt = self.receipt(world)
                intended = managed_metadata.intended_of(receipt.expected_metadata)
                self.assertEqual(self.events(world), [])
                if action == "skip":
                    self.assertEqual((receipt.state, receipt.metadata_hold, world.fake.state.assets, intended.taken_from), ("prepared", "unknown_offset", [], None))
                else:
                    self.assertEqual((receipt.state, intended.taken_from, intended.offset), ("committed", "owner", -300 if offset else 0))

    def test_a_photo_that_started_to_send_or_is_leased_is_not_released_with_googles_time(self):
        for change in ({"send_attempts": 1}, {"send_lease_until": NOW + 9999}):
            with self.subTest(change):
                world, receipt_id = self.held_before()
                world.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.id == receipt_id).values(**change))
                world.opened.commit()
                self.assertEqual(offset_release.held_due(world.opened), [])
                self.tick(world)
                self.assertEqual((self.events(world), world.fake.state.assets), ([], []))

    def test_a_live_photo_half_takes_googles_time_and_a_transfer_never_does(self):
        for role, kind in (("live_still", "IMAGE"), ("live_video", "VIDEO")):
            intended = managed_metadata.intend({}, xmp.GoogleMetadata(None, None, GOOGLE_UNDATED, None), kind, role)
            self.assertEqual((intended.hold, intended.taken_from, intended.taken_utc, intended.offset, intended.role), (None, "google", GOOGLE_UNDATED, 0, role))
        carried = managed_metadata.intend({}, xmp.GoogleMetadata(None, None, GOOGLE_UNDATED, None), "IMAGE", google_clock=False)
        self.assertEqual((carried.hold, carried.taken_from), ("unknown_offset", None))

    def test_dropping_an_unwritable_description_keeps_googles_time_automatic(self):
        google = xmp.GoogleMetadata(None, None, GOOGLE_UNDATED, "private\x01description")
        before = managed_metadata.intend({}, google, "IMAGE")
        self.assertEqual((before.hold, before.taken_from, before.offset), ("unwritable", "google", 0))
        row = ManagedHoldResolution(receipt_id=1, hold="unwritable", action="drop_description", state="recorded", decided_at=NOW)
        after = hold_resolutions.plan(row, before, {}, google)
        self.assertEqual((after.hold, after.taken_from, after.offset, after.taken_utc, after.description), (None, "google", 0, GOOGLE_UNDATED, None))

    def test_a_backfilled_copy_with_no_clock_is_sent_with_googles_time_and_never_held(self):
        world = BackfillWorld(self)
        world.run_managed(undated_photo({}), parts=1)
        world.backfill()
        receipt = self.receipt(world)
        self.assertEqual((receipt.metadata_hold, receipt.hold_facts), (None, None))
        self.assertEqual(self.events(world), [(f"receipt {receipt.id}", AUTOMATIC_TEXT)])
        self.assertEqual(self.listed(world), [])
        world.backfill(at=NOW + 200)
        self.assert_sent_with_googles_time(world, self.receipt(world))

    def test_a_kept_pair_with_no_clock_is_sent_with_googles_time_and_never_held(self):
        world = ManagedWorld(self)
        world.run_managed()
        held = world.opened.scalars(select(ReviewItem)).one()
        google = xmp.GoogleMetadata.of(held.sidecar_json).taken_utc

        def read(found):
            return {path: {} for path in found}

        review.resolve(world.opened, world.photos, held.id, "keep_both", NOW + 5, review.FileEffects(), read)
        receipt = world.opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.resource_key == f"review:{held.id}")).one()
        intended = managed_metadata.intended_of(receipt.expected_metadata)
        self.assertEqual((intended.taken_from, intended.offset, intended.taken_utc, intended.hold), ("google", 0, google, None))
        self.assertEqual(self.events(world), [(f"receipt {receipt.id}", AUTOMATIC_TEXT)])

    def test_an_old_hold_whose_description_cannot_be_written_is_read_once_and_moves_to_the_right_reason(self):
        world, receipt_id = self.held_before(description="private\x01description")
        self.assertEqual(offset_release.held_due(world.opened), [receipt_id])
        reads = mock.Mock(side_effect=world.tools.read)
        tools = replace(world.tools, read=reads)
        finish_export.finish_ready(world.opened, world.settings, NOW + 100, tools)
        world.opened.expire_all()
        spent = reads.call_count
        self.assertGreater(spent, 0)
        finish_export.finish_ready(world.opened, world.settings, NOW + 200, tools)
        world.opened.expire_all()
        self.assertEqual(reads.call_count, spent)
        receipt = self.receipt(world)
        self.assertEqual((receipt.state, receipt.metadata_hold, world.fake.state.assets, self.events(world), offset_release.held_due(world.opened)),
                         ("prepared", "unwritable", [], [], []))
        found = self.listed(world)
        self.assertEqual((len(found), found[0]["hold"], found[0]["reason"]), (1, "unwritable", holds.CAUSES["unwritable"]))

    def test_a_photo_that_was_never_held_does_not_open_the_release_pending_alert_when_its_upload_waits(self):
        world = ManagedWorld(self)
        with mock.patch.object(managed_upload, "send", return_value=managed_upload.Report("pending", "retry")):
            world.run_managed(undated_photo({}), parts=1)
        receipt = self.receipt(world)
        self.assertEqual((receipt.state, receipt.metadata_hold, managed_metadata.intended_of(receipt.expected_metadata).taken_from), ("prepared", None, "google"))
        world.opened.execute(update(Export).values(status=offset_release.IMPORTED))
        world.opened.commit()
        self.assertEqual(offset_release.unsent_due(world.opened), [])
        with mock.patch.object(hold_apply, "send", return_value=False) as sending:
            offset_release.apply(world.opened, world.settings, world.photos, NOW + 5 * 86400, world.tools,
                                 lambda stack, receipt, export, person: finish_export.source_for_resolution(world.opened, world.settings, world.photos, stack, receipt, export, person))
        self.assertEqual(sending.call_count, 0)
        self.assertEqual(world.opened.scalars(select(Alert.key).where(Alert.key.startswith(offset_release.PENDING_PREFIX))).all(), [])

    def test_a_released_photo_whose_upload_waits_still_opens_the_release_pending_alert(self):
        world, receipt_id = self.held_before()
        with mock.patch.object(hold_apply, "send", return_value=False):
            self.tick(world)
        self.assertEqual(offset_release.unsent_due(world.opened), [receipt_id])
        with mock.patch.object(hold_apply, "send", return_value=False):
            self.tick(world, NOW + 5 * 86400)
        self.assertEqual(world.opened.scalars(select(Alert.key).where(Alert.key.startswith(offset_release.PENDING_PREFIX))).all(),
                         [f"{offset_release.PENDING_PREFIX}{receipt_id}"])

    def test_a_backfill_item_held_with_no_clock_follows_its_receipt_to_the_unwritable_reason(self):
        world = BackfillWorld(self)
        with LEGACY_HOLD:
            world.run_managed(undated_photo({}, description="private\x01description"), parts=1)
            world.backfill()
        receipt_id = self.receipt(world).id
        self.assertEqual((self.receipt(world).metadata_hold, list(world.report())), ("unknown_offset", ["unknown_offset"]))
        self.assertEqual(offset_release.held_due(world.opened), [receipt_id])
        offset_release.apply(world.opened, world.settings, world.photos, NOW + 300, world.tools,
                             lambda stack, receipt, export, person: finish_export.source_for_resolution(world.opened, world.settings, world.photos, stack, receipt, export, person))
        world.opened.expire_all()
        self.assertEqual((self.receipt(world).metadata_hold, list(world.report())), ("unwritable", ["unwritable"]))


EXAMPLE_NAME = "MK_EXAMPLERIDE_20180907_000000000001.jpg"
EXAMPLE_GOOGLE = datetime(2018, 10, 3, 5, 21, 4, tzinfo=UTC).timestamp()


def example_photos(count):
    def build(builder):
        for number in range(count):
            path = builder.root / "scratch-example.jpg"
            fixtures.make_jpeg(path, size=(32, 24), colour=(40 + number * 70, 9 + number * 50, 9))
            data = path.read_bytes()
            path.unlink()
            builder.photo(EXAMPLE_NAME.replace("000000000001", f"{number + 1:012d}"), data=data, gps=None, taken=int(EXAMPLE_GOOGLE) + 7 * number)
    return build


class ReviewTabEmptiesBeforeAnyUploadTests(unittest.TestCase):
    COUNT = 3

    def held_import(self):
        world = ManagedWorld(self)
        with LEGACY_HOLD:
            world.run_managed(example_photos(self.COUNT), parts=1)
        return world

    def held_backfill(self):
        world = BackfillWorld(self)
        world.run_managed(example_photos(self.COUNT), parts=1)
        with LEGACY_HOLD:
            world.backfill()
        return world

    def receipts(self, world):
        world.opened.expire_all()
        return world.opened.scalars(select(ManagedImportReceipt).order_by(ManagedImportReceipt.id)).all()

    def listed(self, world):
        return holds.listing(world.opened, None, None, None, NOW + 100)[0]

    def sweep(self, world, now):
        finish_export.finish_ready(world.opened, world.settings, now, world.tools)
        world.opened.expire_all()

    def test_every_held_photo_leaves_the_review_tab_before_the_first_upload_starts(self):
        for name, build in (("import", self.held_import), ("backfill", self.held_backfill)):
            with self.subTest(name):
                world = build()
                receipts = self.receipts(world)
                self.assertEqual([row.metadata_hold for row in receipts], ["unknown_offset"] * self.COUNT)
                self.assertEqual(len(self.listed(world)), self.COUNT)
                self.assertTrue(all(holds.no_clock(row.metadata_hold, holds.facts_of(row.hold_facts)) for row in receipts))
                seen = []

                def sending(*args, seen=seen, world=world, **kwargs):
                    seen.append(len(self.listed(world)))
                    return False

                with mock.patch.object(hold_apply, "send", side_effect=sending):
                    self.sweep(world, NOW + 100)
                self.assertEqual(seen, [0] * self.COUNT)
                self.assertEqual([row.metadata_hold for row in self.receipts(world)], [None] * self.COUNT)
                self.assertEqual((self.listed(world), world.fake.state.assets), ([], []))

    def test_photos_released_but_not_yet_uploaded_are_uploaded_by_later_ticks_with_googles_time(self):
        for name, build in (("import", self.held_import), ("backfill", self.held_backfill)):
            with self.subTest(name):
                world = build()
                with mock.patch.object(hold_apply, "send", return_value=False):
                    self.sweep(world, NOW + 100)
                self.assertEqual(offset_release.unsent_due(world.opened), [row.id for row in self.receipts(world)])
                self.sweep(world, NOW + 200)
                rows = self.receipts(world)
                self.assertEqual([(row.state, row.metadata_hold) for row in rows], [("committed", None)] * self.COUNT)
                self.assertEqual(len(world.fake.state.assets), self.COUNT)
                self.assertEqual(offset_release.unsent_due(world.opened), [])
                self.assertEqual(self.listed(world), [])
                for row in rows:
                    intended = managed_metadata.intended_of(row.expected_metadata)
                    self.assertEqual((intended.taken_from, intended.offset), ("google", 0))
                self.assertIn(b'exif:DateTimeOriginal="2018-10-03T05:21:04+00:00"', world.fake.state.assets[0].sidecar)

    def test_a_backfill_photo_with_a_name_date_and_a_later_google_time_is_released_with_googles_time(self):
        world = self.held_backfill()
        facts = holds.facts_of(self.receipts(world)[0].hold_facts)
        self.assertEqual((facts["wall_clock"], facts["file_utc"], facts["google_utc"], facts["place_known"]), (None, None, EXAMPLE_GOOGLE, False))
        self.sweep(world, NOW + 100)
        self.sweep(world, NOW + 200)
        self.assertEqual(self.listed(world), [])
        self.assertEqual({row.metadata_hold for row in self.receipts(world)}, {None})


CARD = "PXL_20221114_150054490.MP4"
CARD_UTC = datetime(2022, 11, 14, 15, 5, 55, tzinfo=UTC).timestamp()
LEGACY_UTC = mock.patch.object(managed_metadata, "file_instant", return_value=None)


def utc_video(name=CARD, clock="2022:11:14 15:05:55", google=None):
    def build(builder):
        path = fixtures.make_video(builder.root / "scratch-utc.mp4", quicktime_utc=clock)
        data = path.read_bytes() + bytes([builder.random.randrange(256)])
        path.unlink()
        builder.photo(name, data=data, gps=None, taken=None if google is None else int(google))
        if google is None:
            builder.items[-1].sidecar_data = None
            builder.items[-1].sidecar_name = None
    return build


class FileUtcInstantTests(unittest.TestCase):
    def receipt(self, world):
        world.opened.expire_all()
        return world.opened.scalars(select(ManagedImportReceipt)).one()

    def released(self, world):
        world.opened.expire_all()
        return [tuple(row) for row in world.opened.execute(select(Event.subject, Event.detail).where(Event.type == offset_release.RELEASED_EVENT)).all()]

    def tick(self, world, now=NOW + 100):
        finish_export.finish_ready(world.opened, world.settings, now, world.tools)
        world.opened.expire_all()

    def assert_sent_at_its_own_instant(self, world, receipt):
        intended = managed_metadata.intended_of(receipt.expected_metadata)
        self.assertEqual((receipt.state, receipt.metadata_hold, receipt.hold_facts), ("committed", None, None))
        self.assertEqual((intended.taken_from, intended.offset, intended.taken_utc, intended.hold), ("file_utc", 0, CARD_UTC, None))
        self.assertEqual(len(world.fake.state.assets), 1)
        asset = world.fake.state.assets[0]
        self.assertIn(b'exif:DateTimeOriginal="2022-11-14T15:05:55+00:00"', asset.sidecar)
        self.assertIn(b'photoshop:DateCreated="2022-11-14T15:05:55+00:00"', asset.sidecar)
        self.assertEqual((asset.exif["dateTimeOriginal"], asset.exif["timeZone"]), ("2022-11-14T15:05:55Z", "UTC+0000"))
        self.assertEqual(holds.listing(world.opened, None, None, None, NOW + 300)[0], [])

    def test_a_video_whose_own_time_is_a_utc_instant_with_no_place_or_google_time_is_sent_at_that_instant_at_once(self):
        world = ManagedWorld(self)
        with no_leaks(self, CARD, KEY, SECRET, world.fake.url):
            world.run_managed(utc_video(), parts=1)
        self.assert_sent_at_its_own_instant(world, self.receipt(world))
        self.assertEqual((offset_release.held_due(world.opened), self.released(world)), ([], []))

    def test_a_backfilled_video_with_its_own_utc_instant_and_no_google_time_is_uploaded_and_never_listed_for_review(self):
        world = BackfillWorld(self)
        world.run_managed(utc_video(), parts=1)
        before = world.files()
        with no_leaks(self, CARD, KEY, SECRET, world.fake.url):
            world.backfill()
        row = world.opened.scalars(select(ManagedBackfillItem)).one()
        self.assertEqual((world.report(), row.outcome), ({}, "mapped"))
        self.assert_sent_at_its_own_instant(world, self.receipt(world))
        self.assertEqual(world.files(), before)

    def test_a_video_held_before_for_want_of_a_zone_is_released_by_the_next_tick_and_sent_at_its_own_instant(self):
        world = ManagedWorld(self)
        with LEGACY_UTC:
            world.run_managed(utc_video(), parts=1)
        held = self.receipt(world)
        facts = holds.facts_of(held.hold_facts)
        self.assertEqual((held.state, held.metadata_hold, world.fake.state.assets), ("prepared", "unknown_offset", []))
        self.assertEqual((facts["wall_clock"], facts["file_utc"], facts["google_utc"], facts["place_known"]), (None, CARD_UTC, None, False))
        self.assertEqual(offset_release.held_due(world.opened, NOW), [held.id])
        before = world.files()
        with no_leaks(self, CARD, KEY, SECRET, world.fake.url):
            self.tick(world)
        self.assert_sent_at_its_own_instant(world, self.receipt(world))
        self.assertEqual(self.released(world), [(f"receipt {held.id}", offset_release.FILE_UTC_TEXT)])
        self.assertEqual(world.files(), before)
        self.tick(world, NOW + 200)
        self.assertEqual((len(world.fake.state.assets), len(self.released(world)), offset_release.held_due(world.opened)), (1, 1, []))

    def test_the_held_backfill_card_is_released_by_the_next_tick_and_uploaded_by_the_next_backfill(self):
        world = BackfillWorld(self)
        world.run_managed(utc_video(), parts=1)
        with LEGACY_UTC:
            world.backfill()
        self.assertEqual((world.report(), world.uploads()), ({"unknown_offset": [CARD]}, []))
        held = self.receipt(world)
        self.assertEqual(offset_release.held_due(world.opened, NOW + 150), [held.id])
        self.tick(world, NOW + 150)
        self.assertEqual(world.report(), {"pending": [CARD]})
        world.backfill(at=NOW + 200)
        self.assertEqual((world.opened.scalars(select(ManagedBackfillItem)).one().outcome, world.report()), ("mapped", {}))
        self.assert_sent_at_its_own_instant(world, self.receipt(world))
        self.assertEqual(self.released(world), [(f"receipt {held.id}", offset_release.FILE_UTC_TEXT)])

    def test_an_owner_resolution_recorded_for_a_held_video_stays_authoritative(self):
        for action, offset in (("skip", None), ("offset", -300)):
            with self.subTest(action):
                world = ManagedWorld(self)
                with LEGACY_UTC:
                    world.run_managed(utc_video(), parts=1)
                held = self.receipt(world)
                hold_resolutions.resolve(world.opened, held.id, action, offset, None, None, NOW + 50)
                world.opened.commit()
                self.assertEqual(offset_release.held_due(world.opened, NOW), [])
                self.tick(world)
                receipt = self.receipt(world)
                intended = managed_metadata.intended_of(receipt.expected_metadata)
                self.assertEqual(self.released(world), [])
                if action == "skip":
                    self.assertEqual((receipt.state, receipt.metadata_hold, world.fake.state.assets), ("prepared", "unknown_offset", []))
                else:
                    self.assertEqual((receipt.state, intended.taken_from, intended.offset, intended.taken_utc), ("committed", "owner", -300, CARD_UTC))

    def test_a_release_whose_upload_did_not_finish_is_resumed_by_a_later_tick(self):
        world = ManagedWorld(self)
        with LEGACY_UTC:
            world.run_managed(utc_video(), parts=1)
        held = self.receipt(world)
        with mock.patch.object(hold_apply, "send", return_value=False):
            self.tick(world)
        self.assertEqual((self.receipt(world).metadata_hold, world.fake.state.assets, offset_release.unsent_due(world.opened)), (None, [], [held.id]))
        self.tick(world, NOW + 200)
        self.assert_sent_at_its_own_instant(world, self.receipt(world))

    def test_a_file_with_no_clock_stays_held_without_a_google_time(self):
        world = ManagedWorld(self)
        world.run_managed(lambda builder: builder.photo(UNDATED, form=None), parts=1)
        self.tick(world)
        self.assertEqual((self.receipt(world).metadata_hold, world.fake.state.assets), ("no_instant", []))


def clock_photo_with_googles_place_only(builder):
    clock_photo(builder, google=0)
    builder.items[-1].sidecar_data = builder.sidecar_json(NAME, 0, (40.7, -74.0), "")


class ClockOnlyTests(unittest.TestCase):
    def receipt(self, world):
        world.opened.expire_all()
        return world.opened.scalars(select(ManagedImportReceipt)).one()

    def released(self, world):
        world.opened.expire_all()
        return [tuple(row) for row in world.opened.execute(select(Event.subject, Event.detail).where(Event.type == offset_release.RELEASED_EVENT)).all()]

    def tick(self, world, now=NOW + 100):
        finish_export.finish_ready(world.opened, world.settings, now, world.tools)
        world.opened.expire_all()

    def assert_sent_with_its_clock(self, world, receipt):
        intended = managed_metadata.intended_of(receipt.expected_metadata)
        self.assertEqual((receipt.state, receipt.metadata_hold, receipt.hold_facts), ("committed", None, None))
        self.assertEqual((intended.taken_from, intended.offset, intended.taken_utc, intended.hold), (managed_metadata.CLOCK, None, CLOCK_AS_READ, None))
        self.assertEqual(len(world.fake.state.assets), 1)
        asset = world.fake.state.assets[0]
        self.assertNotIn(b"DateTimeOriginal", asset.sidecar or b"")
        self.assertNotIn(b"DateCreated", asset.sidecar or b"")
        self.assertEqual((asset.exif["dateTimeOriginal"], asset.exif["timeZone"]), ("2016-04-24T12:01:08Z", None))
        self.assertEqual(asset.json()["localDateTime"], "2016-04-24T12:01:08Z")

    def test_a_held_photo_with_only_a_clock_goes_to_immich_with_that_clock_and_no_zone_on_the_next_tick(self):
        world = ManagedWorld(self)
        world.run_managed(clock_photo_without_google_time, parts=1)
        held = self.receipt(world)
        facts = holds.facts_of(held.hold_facts)
        self.assertEqual((held.state, held.metadata_hold, world.fake.state.assets), ("prepared", "unknown_offset", []))
        self.assertEqual((facts["wall_clock"], facts["file_utc"], facts["google_utc"], facts["place_known"]), ("2016-04-24T12:01:08", None, None, False))
        self.assertEqual(offset_release.held_due(world.opened, NOW), [held.id])
        before = world.files()
        with no_leaks(self, NAME, KEY, SECRET, world.fake.url):
            self.tick(world)
        self.assert_sent_with_its_clock(world, self.receipt(world))
        self.assertEqual(self.released(world), [(f"receipt {held.id}", offset_release.CLOCK_TEXT)])
        self.assertEqual(world.files(), before)
        self.assertEqual(holds.listing(world.opened, None, None, None, NOW + 300)[0], [])
        self.tick(world, NOW + 200)
        self.assertEqual((len(world.fake.state.assets), len(self.released(world)), offset_release.held_due(world.opened)), (1, 1, []))

    def test_a_backfilled_photo_with_only_a_clock_is_released_by_the_tick_and_mapped_by_the_next_backfill(self):
        world = BackfillWorld(self)
        world.run_managed(clock_photo_without_google_time, parts=1)
        world.backfill()
        self.assertEqual((world.report(), world.uploads()), ({"unknown_offset": [NAME]}, []))
        held = self.receipt(world)
        self.assertEqual(offset_release.held_due(world.opened, NOW + 150), [held.id])
        before = world.files()
        with no_leaks(self, NAME, KEY, SECRET, world.fake.url):
            self.tick(world, NOW + 150)
            world.backfill(at=NOW + 200)
        self.assertEqual((world.opened.scalars(select(ManagedBackfillItem)).one().outcome, world.report()), ("mapped", {}))
        self.assert_sent_with_its_clock(world, self.receipt(world))
        self.assertEqual(world.files(), before)

    def test_a_release_whose_upload_did_not_finish_is_resumed_by_a_later_tick(self):
        world = ManagedWorld(self)
        world.run_managed(clock_photo_without_google_time, parts=1)
        held = self.receipt(world)
        with mock.patch.object(hold_apply, "send", return_value=False):
            self.tick(world)
        self.assertEqual((self.receipt(world).metadata_hold, world.fake.state.assets, offset_release.unsent_due(world.opened)), (None, [], [held.id]))
        self.tick(world, NOW + 200)
        self.assert_sent_with_its_clock(world, self.receipt(world))

    def test_a_photo_with_a_place_or_a_google_time_or_an_owners_decision_is_not_sent_with_its_clock(self):
        cases = (("Google's time is decades ahead", lambda builder: clock_photo(builder, google=FAR_FUTURE), None),
                 ("Google gives a place", clock_photo_with_googles_place_only, None),
                 ("the owner skipped it", clock_photo_without_google_time, "skip"))
        for name, build, action in cases:
            with self.subTest(name):
                world = ManagedWorld(self)
                world.run_managed(build, parts=1)
                held = self.receipt(world)
                self.assertEqual((held.state, held.metadata_hold), ("prepared", "unknown_offset"))
                if action is not None:
                    hold_resolutions.resolve(world.opened, held.id, action, None, None, None, NOW + 50)
                    world.opened.commit()
                self.assertEqual(offset_release.held_due(world.opened, NOW), [])
                self.tick(world)
                after = self.receipt(world)
                self.assertEqual((after.state, after.metadata_hold, world.fake.state.assets, self.released(world)), ("prepared", "unknown_offset", [], []))

    def test_a_half_a_video_a_place_or_a_google_time_never_takes_the_clock_alone(self):
        tags = {"ExifIFD:DateTimeOriginal": CLOCK}
        nothing = xmp.GoogleMetadata(None, None, None, None)
        intended = managed_metadata.intend(tags, nothing, "IMAGE")
        self.assertEqual(intended.hold, "unknown_offset")
        found = managed_metadata.clock_only(tags, nothing, intended)
        self.assertEqual((found.taken_from, found.offset, found.taken_utc, found.hold), (managed_metadata.CLOCK, None, CLOCK_AS_READ, None))
        refused = {
            "a Live Photo half": (tags, nothing, replace(intended, role="live_still")),
            "a video": (tags, nothing, replace(intended, kind="VIDEO")),
            "a place": (tags, nothing, replace(intended, latitude=40.7, longitude=-74.0)),
            "a Google time": (tags, xmp.GoogleMetadata(None, None, 0.0, None), intended),
            "another hold": (tags, nothing, replace(intended, hold="no_instant")),
            "a clock with its own offset": (tags | {"ExifIFD:OffsetTimeOriginal": "-05:00"}, nothing, intended),
            "no clock": ({}, nothing, intended),
        }
        for name, (own, google, held) in refused.items():
            with self.subTest(name):
                self.assertIsNone(managed_metadata.clock_only(own, google, held))

    def test_immich_must_show_the_clock_with_no_zone_whatever_its_own_time_zone(self):
        intended = managed_metadata.clock_only({"ExifIFD:DateTimeOriginal": CLOCK}, xmp.GoogleMetadata(None, None, None, None),
                                               managed_metadata.intend({"ExifIFD:DateTimeOriginal": CLOCK}, xmp.GoogleMetadata(None, None, None, None), "IMAGE"))
        cases = (
            ("Immich in UTC", immich.Extracted("2016-04-24T12:01:08.000Z", None, None, None, None, "2016-04-24T12:01:08.000Z"), (True, True)),
            ("Immich in another zone keeps the clock as local time", immich.Extracted("2016-04-24T17:01:08.000Z", None, None, None, None, "2016-04-24T12:01:08.000Z"), (True, True)),
            ("no local time read", immich.Extracted("2016-04-24T12:01:08.000Z", None, None, None, None), (True, True)),
            ("another clock", immich.Extracted("2016-04-24T13:01:08.000Z", None, None, None, None, "2016-04-24T13:01:08.000Z"), (False, True)),
            ("a zone", immich.Extracted("2016-04-24T10:01:08.000Z", "UTC+02:00", None, None, None, "2016-04-24T12:01:08.000Z"), (True, False)),
            ("nothing readable", immich.Extracted("not a time", None, None, None, None, "neither"), (False, True)),
        )
        for name, seen, expected in cases:
            with self.subTest(name):
                self.assertEqual((managed_metadata.same_time(intended, seen), managed_metadata.same_offset(intended, seen)), expected)
                differs = json.loads(managed_metadata.differences(intended, seen))
                self.assertEqual(differs["intended_taken"], "2016-04-24T12:01:08")
                self.assertEqual(("capture_time" in differs["differs"], "offset" in differs["differs"]), (not expected[0], not expected[1]))
        self.assertEqual((managed_metadata.file_time_text(intended), managed_metadata.taken_text(intended)), ("2016-04-24T12:01:08+00:00", "2016-04-24T12:01:08"))

    def test_a_clock_only_snapshot_reads_back_and_a_clock_with_an_offset_or_a_zone_with_none_does_not(self):
        intended = managed_metadata.clock_only({"ExifIFD:DateTimeOriginal": CLOCK}, xmp.GoogleMetadata(None, None, None, None),
                                               managed_metadata.intend({"ExifIFD:DateTimeOriginal": CLOCK}, xmp.GoogleMetadata(None, None, None, None), "IMAGE"))
        self.assertEqual(managed_metadata.intended_of(managed_metadata.snapshot(intended)), intended)
        for name, changed in (("a clock with an offset", replace(intended, offset=0)), ("an instant with no offset", replace(intended, taken_from="media"))):
            with self.subTest(name):
                self.assertIsNone(managed_metadata.intended_of(managed_metadata.snapshot(changed)))
        with self.assertRaises(ValueError):
            managed_metadata.clock_reading(replace(intended, taken_from="media"))

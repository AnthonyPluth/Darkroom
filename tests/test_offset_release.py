import unittest
from datetime import UTC, datetime
from unittest import mock

from sqlalchemy import select, update

from darkroom.domain import hold_resolutions, managed_metadata, managed_upload
from darkroom.domain.ingest import finish_export, offset_release
from darkroom.storage.models import Alert, Event, ManagedBackfillItem, ManagedHoldResolution, ManagedImportReceipt
from tests.fixtures import media as fixtures
from tests.import_world import NOW
from tests.test_backfill import BackfillWorld
from tests.privacy import no_leaks
from tests.test_managed_ingest import KEY, SECRET, ManagedWorld

NAME = "IMG_4101.JPG"
CLOCK = "2016:04:24 12:01:08"
GOOGLE = datetime(2016, 4, 24, 17, 1, 8, tzinfo=UTC).timestamp()
OLD_RULE = mock.patch.object(managed_metadata, "agreed_offset", return_value=None)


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

    def test_a_photo_without_googles_time_stays_held(self):
        world, _, receipt_id = self.held(clock_photo_without_google_time)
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
        receipt = world.opened.scalars(select(ManagedImportReceipt)).one()
        row = world.opened.scalars(select(ManagedBackfillItem)).one()
        self.assertEqual((receipt.state, receipt.metadata_hold, row.outcome, len(world.uploads())), ("committed", None, "mapped", 1))
        self.assertIn(b'exif:DateTimeOriginal="2016-04-24T12:01:08-05:00"', world.fake.state.assets[0].sidecar)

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

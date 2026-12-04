import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest import mock

from sqlalchemy import select, update

from darkroom import dates
from darkroom.domain import hold_resolutions, holds, managed_ingest, managed_metadata, review, xmp
from darkroom.domain.ingest import finish_export, hold_apply, offset_release
from darkroom.domain.managed_metadata import OwnerValues, intend
from darkroom.storage.models import DedupeDecision, Event, ManagedBackfillItem, ManagedHoldResolution, ManagedImportReceipt, ReviewItem
from tests.import_world import NOW
from tests.privacy import no_leaks
from tests.test_backfill import BackfillWorld
from tests.test_managed_ingest import KEY, SECRET, ManagedWorld

PIXEL = "PXL_20240528_162822730.jpg"
PIXEL_UTC = datetime(2024, 5, 28, 16, 28, 22, 730000, tzinfo=UTC).timestamp()
PIXEL_STAMP = b"2024-05-28T16:28:22+00:00"
NOT_PIXEL = "IMG_20240528_162822.jpg"
UNUSABLE_GOOGLE = datetime(2999, 4, 24, 17, 1, 8, tzinfo=UTC).timestamp()
GOOGLE = datetime(2016, 4, 24, 17, 1, 8, tzinfo=UTC).timestamp()
ROME = (45.4340, 12.3388)
NO_GOOGLE = xmp.GoogleMetadata(None, None, None, None)
LEGACY = mock.patch.object(managed_metadata, "name_time", return_value=None)


def google(taken=None, place=None):
    return xmp.GoogleMetadata(*(place or (None, None)), taken, None)


def pixel_name(moment):
    return f"PXL_{moment:%Y%m%d_%H%M%S}{moment.microsecond // 1000:03d}.jpg"


class PixelNameTests(unittest.TestCase):
    def test_every_pixel_camera_name_form_gives_the_names_utc_instant_to_the_millisecond(self):
        now = dates.utc_now().timestamp()
        for name in ("PXL_20240528_162822730.jpg", "PXL_20240528_162822730.MP", "PXL_20240528_162822730.MP.jpg", "PXL_20240528_162822730.mp4",
                     "PXL_20240528_162822730.PORTRAIT.jpg", "PXL_20240528_162822730.NIGHT.jpg", "PXL_20240528_162822730~2.jpg",
                     "PXL_20240528_162822730-edited.jpg", "PXL_20240528_162822730.LS.mp4", "PXL_20240528_162822730.TS.mp4",
                     "PXL_20240528_162822730(1).jpg", "PXL_20240528_162822730.RAW-01.COVER.jpg", "PXL_20240528_162822730.MP~2.jpg",
                     "PXL_20240528_162822730", "Photos from 2024/PXL_20240528_162822730.jpg"):
            with self.subTest(name):
                self.assertEqual(managed_metadata.pixel_name_instant(name, now), PIXEL_UTC)

    def test_a_name_that_is_not_a_real_pixel_time_or_not_a_pixel_name_gives_nothing(self):
        now = dates.utc_now().timestamp()
        later = datetime.fromtimestamp(now, UTC) + timedelta(days=2)
        for name in (None, "", "PXL_20240230_162822730.jpg", "PXL_20241328_162822730.jpg", "PXL_20240528_242822730.jpg", "PXL_20240528_166022730.jpg",
                     "PXL_20240528_162860730.jpg", "PXL_18991231_235959999.jpg", "PXL_19700101_000000000.jpg", pixel_name(later),
                     "PXL_20240528_16282273.jpg", "PXL_20240528_1628227301.jpg", "PXL_20240528_162822730x.jpg", "pxl_20240528_162822730.jpg",
                     "XPXL_20240528_162822730.jpg", "PXL_2024052_8162822730.jpg", NOT_PIXEL, "VID_20240528_162822.mp4", "Screenshot_20240528-162822.png",
                     "IMG-20240528-WA0001.jpg", "IMG_4101.JPG"):
            with self.subTest(name):
                self.assertIsNone(managed_metadata.pixel_name_instant(name, now))

    def test_a_name_up_to_a_day_ahead_is_in_range(self):
        now = dates.utc_now().timestamp()
        soon = datetime.fromtimestamp(now, UTC).replace(microsecond=0) + timedelta(hours=12)
        self.assertEqual(managed_metadata.pixel_name_instant(pixel_name(soon), now), soon.timestamp())


class NameTimeRuleTests(unittest.TestCase):
    def assert_named(self, intended, offset=0):
        self.assertEqual((intended.hold, intended.taken_from, intended.taken_utc, intended.offset), (None, managed_metadata.FILENAME, PIXEL_UTC, offset))
        self.assertEqual(managed_metadata.intended_of(managed_metadata.snapshot(intended)), intended)

    def test_a_file_with_no_clock_and_no_google_time_takes_its_pixel_names_instant_at_utc(self):
        for tags in ({}, {"IFD0:ModifyDate": "2016:04:24 12:01:08"}):
            with self.subTest(tags):
                intended = intend(tags, NO_GOOGLE, "IMAGE", name=PIXEL)
                self.assert_named(intended)
                self.assertEqual(dict(intended.sidecar)[xmp.CREATED], "2024:05:28 16:28:22+00:00")
                self.assertEqual(managed_metadata.taken_text(intended), "2024-05-28T16:28:22.730000+00:00")
                self.assertIsNone(managed_metadata.held_facts(tags, NO_GOOGLE, intended))

    def test_a_google_time_that_is_zero_or_out_of_range_gives_way_to_the_name_and_never_reaches_the_xmp(self):
        for taken in (0.0, UNUSABLE_GOOGLE, datetime(1850, 1, 1, tzinfo=UTC).timestamp()):
            with self.subTest(taken):
                self.assertIn(intend({}, google(taken), "IMAGE").hold, managed_metadata.NAMED_HOLDS)
                intended = intend({}, google(taken), "IMAGE", name=PIXEL)
                self.assert_named(intended)
                self.assertEqual(dict(intended.sidecar)[xmp.CREATED], "2024:05:28 16:28:22+00:00")

    def test_a_known_place_gives_the_offset_there_at_the_names_instant_as_for_googles_time(self):
        for place in (google(None, ROME), None):
            tags = {} if place is not None else {"Composite:GPSLatitude": ROME[0], "Composite:GPSLongitude": ROME[1]}
            with self.subTest(place=place is not None):
                intended = intend(tags, place or NO_GOOGLE, "IMAGE", name=PIXEL)
                self.assert_named(intended, 120)
                self.assertEqual(dict(intended.sidecar)[xmp.CREATED], "2024:05:28 18:28:22+02:00")

    def test_a_live_photo_half_takes_the_names_instant_as_it_takes_googles(self):
        for role, kind in (("live_still", "IMAGE"), ("live_video", "VIDEO")):
            with self.subTest(role):
                intended = intend({}, NO_GOOGLE, kind, role, name=PIXEL)
                self.assertEqual((intended.role, intended.taken_from, intended.taken_utc, intended.offset), (role, managed_metadata.FILENAME, PIXEL_UTC, 0))

    def test_the_files_own_clock_keeps_its_rules_whatever_the_name_says(self):
        cases = (
            ("a wall clock with no zone", {"ExifIFD:DateTimeOriginal": "2016:04:24 12:01:08"}, ("unknown_offset", None)),
            ("a wall clock with its offset", {"ExifIFD:DateTimeOriginal": "2016:04:24 12:01:08", "ExifIFD:OffsetTimeOriginal": "-05:00"}, (None, "media")),
            ("a QuickTime UTC instant", {"QuickTime:CreateDate": "2022:11:14 15:05:55"}, (None, managed_metadata.FILE_UTC)),
        )
        for label, tags, expected in cases:
            with self.subTest(label):
                kind = "VIDEO" if "QuickTime:CreateDate" in tags else "IMAGE"
                named = intend(tags, NO_GOOGLE, kind, name=PIXEL)
                self.assertEqual((named.hold, named.taken_from), expected)
                self.assertEqual(named, intend(tags, NO_GOOGLE, kind))

    def test_a_usable_google_time_keeps_its_precedence_over_the_name(self):
        for tags in ({}, {"ExifIFD:DateTimeOriginal": "2016:04:24 12:01:08"}):
            with self.subTest(tags):
                intended = intend(tags, google(GOOGLE), "IMAGE", name=PIXEL)
                self.assertEqual((intended.hold, intended.taken_utc), (None, GOOGLE))
                self.assertEqual(intended, intend(tags, google(GOOGLE), "IMAGE"))

    def test_an_owners_choice_and_a_transfer_never_take_the_names_time(self):
        owner = intend({}, NO_GOOGLE, "IMAGE", owner=OwnerValues(-300, None, GOOGLE), name=PIXEL)
        self.assertEqual((owner.taken_from, owner.taken_utc, owner.offset), ("owner", GOOGLE, -300))
        self.assertEqual(intend({}, NO_GOOGLE, "IMAGE", google_clock=False).hold, "no_instant")

    def test_a_name_that_is_not_a_pixel_camera_name_or_not_a_real_time_leaves_the_photo_held(self):
        for name in (None, NOT_PIXEL, "PXL_20240230_162822730.jpg", "PXL_18991231_235959999.jpg", "Screenshot_20240528-162822.png"):
            with self.subTest(name):
                self.assertEqual(intend({}, NO_GOOGLE, "IMAGE", name=name).hold, "no_instant")
                self.assertEqual(intend({}, google(UNUSABLE_GOOGLE), "IMAGE", name=name).hold, "unknown_offset")

    def test_dropping_an_unwritable_description_keeps_the_names_time(self):
        described = xmp.GoogleMetadata(None, None, None, "private\x01description")
        before = intend({}, described, "IMAGE", name=PIXEL)
        self.assertEqual((before.hold, before.taken_from, before.offset), ("unwritable", managed_metadata.FILENAME, 0))
        row = ManagedHoldResolution(receipt_id=1, hold="unwritable", action="drop_description", state="recorded", decided_at=NOW)
        after = hold_resolutions.plan(row, before, {}, described, PIXEL)
        self.assertEqual((after.hold, after.taken_from, after.offset, after.taken_utc, after.description), (None, managed_metadata.FILENAME, 0, PIXEL_UTC, None))


def pixel_photo(name=PIXEL, taken=None):
    def build(builder):
        builder.photo(name, gps=None, form=None if taken is None else "json", taken=None if taken is None else int(taken))
    return build


class PixelNameIngestTests(unittest.TestCase):
    def receipt(self, world):
        world.opened.expire_all()
        return world.opened.scalars(select(ManagedImportReceipt)).one()

    def events(self, world):
        world.opened.expire_all()
        return [tuple(row) for row in world.opened.execute(select(Event.subject, Event.detail).where(Event.type == managed_ingest.AUTO_FILENAME_EVENT)).all()]

    def other_events(self, world):
        kinds = (managed_ingest.AUTO_GOOGLE_EVENT, offset_release.RELEASED_EVENT)
        return world.opened.scalars(select(Event).where(Event.type.in_(kinds))).all()

    def listed(self, world):
        return holds.listing(world.opened, None, None, None, NOW)[0]

    def tick(self, world, now=NOW + 100, tools=None):
        finish_export.finish_ready(world.opened, world.settings, now, tools or world.tools)
        world.opened.expire_all()

    def assert_sent_with_the_names_time(self, world, receipt):
        intended = managed_metadata.intended_of(receipt.expected_metadata)
        self.assertEqual((receipt.state, receipt.metadata_hold, receipt.hold_facts), ("committed", None, None))
        self.assertEqual((intended.taken_from, intended.offset, intended.taken_utc, intended.hold), (managed_metadata.FILENAME, 0, PIXEL_UTC, None))
        self.assertEqual(len(world.fake.state.assets), 1)
        asset = world.fake.state.assets[0]
        self.assertIn(b'exif:DateTimeOriginal="' + PIXEL_STAMP + b'"', asset.sidecar)
        self.assertIn(b'photoshop:DateCreated="' + PIXEL_STAMP + b'"', asset.sidecar)
        self.assertEqual((asset.exif["dateTimeOriginal"], asset.exif["timeZone"]), ("2024-05-28T16:28:22Z", "UTC+0000"))
        self.assertIsNotNone(receipt.metadata_verified_at)
        self.assertEqual(self.listed(world), [])

    def held_before(self, taken=None):
        world = ManagedWorld(self)
        with LEGACY:
            world.run_managed(pixel_photo(taken=taken), parts=1)
        receipt = self.receipt(world)
        self.assertEqual((receipt.state, receipt.metadata_hold, world.fake.state.assets), ("prepared", "no_instant" if taken is None else "unknown_offset", []))
        self.assertEqual(self.events(world), [])
        return world, receipt.id

    def test_an_imported_pixel_photo_with_no_time_of_its_own_or_from_google_is_sent_with_its_names_time_at_once(self):
        world = ManagedWorld(self)
        with no_leaks(self, PIXEL, KEY, SECRET, world.fake.url):
            world.run_managed(pixel_photo(), parts=1)
        receipt = self.receipt(world)
        self.assert_sent_with_the_names_time(world, receipt)
        self.assertEqual(self.events(world), [(f"receipt {receipt.id}", managed_ingest.AUTO_FILENAME_TEXT)])
        self.assertEqual((self.other_events(world), offset_release.held_due(world.opened), offset_release.unsent_due(world.opened)), ([], [], []))

    def test_a_backfilled_pixel_photo_is_uploaded_with_its_names_time_and_never_listed_for_review(self):
        world = BackfillWorld(self)
        world.run_managed(pixel_photo(), parts=1)
        before = world.files()
        with no_leaks(self, PIXEL, KEY, SECRET, world.fake.url):
            world.backfill()
        self.assertEqual((world.report(), world.opened.scalars(select(ManagedBackfillItem)).one().outcome), ({}, "mapped"))
        receipt = self.receipt(world)
        self.assert_sent_with_the_names_time(world, receipt)
        self.assertEqual(self.events(world), [(f"receipt {receipt.id}", managed_ingest.AUTO_FILENAME_TEXT)])
        self.assertEqual(world.files(), before)

    def test_a_kept_pair_whose_name_is_a_pixel_name_takes_its_time(self):
        world = ManagedWorld(self)
        world.run_managed()
        held = world.opened.scalars(select(ReviewItem)).one()
        decision = world.opened.get(DedupeDecision, held.decision_id)
        world.opened.execute(update(ReviewItem).where(ReviewItem.id == held.id).values(sidecar_json=None))
        world.opened.execute(update(DedupeDecision).where(DedupeDecision.id == decision.id).values(source_path=f"Photos from 2024/{PIXEL}"))
        world.opened.commit()

        def read(found):
            return {path: {} for path in found}

        review.resolve(world.opened, world.photos, held.id, "keep_both", NOW + 5, review.FileEffects(), read)
        receipt = world.opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.resource_key == f"review:{held.id}")).one()
        intended = managed_metadata.intended_of(receipt.expected_metadata)
        self.assertEqual((intended.taken_from, intended.offset, intended.taken_utc, intended.hold), (managed_metadata.FILENAME, 0, PIXEL_UTC, None))
        self.assertEqual(self.events(world), [(f"receipt {receipt.id}", managed_ingest.AUTO_FILENAME_TEXT)])

    def test_a_pixel_photo_with_a_usable_google_time_takes_googles_time_not_the_names(self):
        world = ManagedWorld(self)
        world.run_managed(pixel_photo(taken=GOOGLE), parts=1)
        intended = managed_metadata.intended_of(self.receipt(world).expected_metadata)
        self.assertEqual((intended.taken_from, intended.taken_utc), ("google", GOOGLE))
        self.assertEqual(self.events(world), [])

    def test_a_photo_already_held_with_no_time_is_released_by_the_next_tick_once_and_its_file_is_untouched(self):
        for taken in (None, UNUSABLE_GOOGLE):
            with self.subTest(taken=taken):
                world, receipt_id = self.held_before(taken)
                self.assertEqual(offset_release.held_due(world.opened, NOW), [receipt_id])
                before = world.files()
                with no_leaks(self, PIXEL, KEY, SECRET, world.fake.url):
                    self.tick(world)
                self.assert_sent_with_the_names_time(world, self.receipt(world))
                self.assertEqual(self.events(world), [(f"receipt {receipt_id}", managed_ingest.RELEASED_FILENAME_TEXT)])
                self.assertEqual(world.files(), before)
                self.tick(world, NOW + 200)
                self.assertEqual((len(world.fake.state.assets), len(self.events(world)), offset_release.held_due(world.opened)), (1, 1, []))
                self.assertEqual(world.fake.requests().count(("POST", "/api/assets")), 1)

    def test_a_backfill_card_held_before_is_released_by_the_next_tick_and_uploaded_by_the_next_backfill(self):
        world = BackfillWorld(self)
        world.run_managed(pixel_photo(), parts=1)
        with LEGACY:
            world.backfill()
        self.assertEqual((world.report(), world.uploads()), ({"no_instant": [PIXEL]}, []))
        held = self.receipt(world)
        self.assertEqual(offset_release.held_due(world.opened, NOW + 150), [held.id])
        self.tick(world, NOW + 150)
        self.assertEqual(world.report(), {"pending": [PIXEL]})
        world.backfill(at=NOW + 200)
        self.assertEqual((world.opened.scalars(select(ManagedBackfillItem)).one().outcome, world.report()), ("mapped", {}))
        self.assert_sent_with_the_names_time(world, self.receipt(world))
        self.assertEqual(self.events(world), [(f"receipt {held.id}", managed_ingest.RELEASED_FILENAME_TEXT)])

    def test_a_release_whose_upload_did_not_finish_is_resumed_by_a_later_tick(self):
        world, receipt_id = self.held_before()
        with mock.patch.object(hold_apply, "send", return_value=False):
            self.tick(world)
        self.assertEqual((self.receipt(world).metadata_hold, world.fake.state.assets, offset_release.unsent_due(world.opened)), (None, [], [receipt_id]))
        self.assertEqual(offset_release.released_at(world.opened, receipt_id), NOW + 100)
        self.tick(world, NOW + 200)
        self.assert_sent_with_the_names_time(world, self.receipt(world))

    def test_an_owners_recorded_decision_stays_authoritative(self):
        for action, offset in (("skip", None), ("offset", -300)):
            with self.subTest(action):
                world, receipt_id = self.held_before(UNUSABLE_GOOGLE)
                hold_resolutions.resolve(world.opened, receipt_id, action, offset, None, None, NOW + 50)
                world.opened.commit()
                self.assertEqual(offset_release.held_due(world.opened, NOW), [])
                self.tick(world)
                self.assertEqual(self.events(world), [])
                receipt = self.receipt(world)
                if action == "skip":
                    self.assertEqual((receipt.state, receipt.metadata_hold, world.fake.state.assets), ("prepared", "unknown_offset", []))

    def test_a_held_photo_whose_name_is_not_a_pixel_name_stays_held_and_is_not_read_again(self):
        for name in (NOT_PIXEL, "PXL_20240230_162822730.jpg"):
            with self.subTest(name):
                world = ManagedWorld(self)
                world.run_managed(pixel_photo(name), parts=1)
                receipt = self.receipt(world)
                self.assertEqual((receipt.state, receipt.metadata_hold, world.fake.state.assets), ("prepared", "no_instant", []))
                self.assertEqual(offset_release.held_due(world.opened, NOW), [])
                reads = mock.Mock(side_effect=world.tools.read)
                self.tick(world, tools=replace(world.tools, read=reads))
                self.assertEqual((reads.call_count, self.receipt(world).metadata_hold, self.events(world), len(self.listed(world))), (0, "no_instant", [], 1))

    def test_a_held_photo_that_started_to_send_or_is_a_live_photo_half_is_not_released(self):
        for change in ({"send_attempts": 1}, {"send_lease_until": NOW + 9999}):
            with self.subTest(change):
                world, receipt_id = self.held_before()
                world.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.id == receipt_id).values(**change))
                world.opened.commit()
                self.assertEqual(offset_release.held_due(world.opened, NOW), [])
        world, receipt_id = self.held_before()
        half = replace(managed_metadata.intended_of(self.receipt(world).expected_metadata), role="live_still")
        world.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.id == receipt_id).values(expected_metadata=managed_metadata.snapshot(half)))
        world.opened.commit()
        self.assertEqual(offset_release.held_due(world.opened, NOW), [])


if __name__ == "__main__":
    unittest.main()

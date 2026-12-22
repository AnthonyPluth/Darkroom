import json
from contextlib import ExitStack
from unittest import mock

from darkroom.domain import exceptions, hold_resolutions, managed_enrich, managed_manifest, managed_metadata
from darkroom.domain.ingest import hold_apply, run
from darkroom.providers import immich
from darkroom.storage import db
from darkroom.storage.models import ManagedImportIntent, ManagedImportReceipt, Person
from darkroom.storage.paths import Photos
from tests.test_managed_enrich_plan import ASSET, CANARY, DATA, EMPTY, KEY, NOW, OWNER, file_dated
from tests.test_managed_enrich_send import FILLED, TAKEN_TEXT, SendWorld

SINGLE = "backfill:media-item:1"


def no_source(_stack: ExitStack, *_):
    raise AssertionError("a photo Immich already has is never opened again")


class DuplicateWorld(SendWorld):
    def setUp(self):
        super().setUp()
        with db.session(self.engine) as opened:
            opened.get(Person, self.person_id).managed_backfill = "on"
            opened.get(ManagedImportIntent, self.intent_id).resource_manifest = managed_manifest.MEDIA_ITEM

    def duplicate(self, intended=None, hold="not_settled", outcome="duplicate"):
        receipt_id = self.receipt(hold, outcome, intended or file_dated(), key=SINGLE)
        with db.session(self.engine) as opened:
            receipt = opened.get(ManagedImportReceipt, receipt_id)
            receipt.expected_bytes = receipt.verified_bytes = len(DATA)
            receipt.hold_facts = json.dumps({"differs": ["capture_time", "offset", "place"], "immich_taken": None, "immich_offset": None})
        return receipt_id

    def settle_holds(self, at):
        with db.session(self.engine) as opened:
            tools = run.Tools(immich=immich.Client.at(self.settings))
            photos = Photos(self.settings.photos_root)
            with mock.patch.object(hold_apply.time, "sleep"):
                return [hold_apply.apply_resolution(opened, self.settings, photos, number, at, tools, no_source, (1, True)) for number in hold_resolutions.due(opened)]

    def stored(self, receipt_id):
        with db.session(self.engine) as opened:
            receipt = opened.get(ManagedImportReceipt, receipt_id)
            return receipt.state, receipt.metadata_hold

    def listed(self):
        with db.session(self.engine) as opened:
            return opened.query(exceptions.everything()).count()


class DuplicateHeldNotSettledTests(DuplicateWorld):
    def test_a_duplicate_whose_file_has_its_own_date_and_place_ends_not_settled_after_a_day_and_is_filled_read_back_and_committed(self):
        self.immich_asset()
        receipt_id = self.duplicate(hold=None)
        intended = file_dated()
        self.assertFalse(managed_metadata.enrichable_duplicate("duplicate", intended))
        with db.session(self.engine) as opened:
            reader = immich.ManagedReader(immich.Client.at(self.settings), KEY, OWNER, access="read")
            managed_metadata.verify_metadata(opened, reader, receipt_id, intended, NOW, self.pauses.append, None, polls=1)
            opened.commit()
        self.assertEqual(self.stored(receipt_id), ("bytes_verified", "mismatch"))
        self.assertEqual((self.send().planned, self.rows()), (0, []))
        with db.session(self.engine) as opened:
            self.assertTrue(hold_apply.managed_ingest.gave_up(opened, opened.get(ManagedImportReceipt, receipt_id), NOW + 1))
            opened.commit()
        self.assertEqual(self.stored(receipt_id), ("bytes_verified", "not_settled"))
        report = self.send(NOW + 300)
        self.assertEqual((report.planned, report.sent, report.verified, report.handed_back), (1, 1, 1, 1))
        self.assertEqual(self.fake.updates(), [(ASSET, FILLED)])
        found = self.row()
        self.assertEqual((found["state"], found["written"], found["before"]["exif"]), ("verified", ["capture_time", "place"], EMPTY))
        self.assertEqual(self.rechecks(), [(receipt_id, "not_settled", "recheck", "recorded", None)])
        self.assertEqual((self.stored(receipt_id), self.listed()), (("bytes_verified", "not_settled"), 1))
        self.assert_allowed_only()
        self.assertEqual(self.settle_holds(NOW + 600), [("verified", "recheck")])
        self.assertEqual((self.stored(receipt_id), self.listed(), len(self.fake.updates())), (("committed", None), 0, 1))
        self.assertEqual(self.send(NOW + 900), managed_enrich.Report())

    def test_a_duplicate_that_still_lacks_a_description_after_its_fill_is_accepted_and_committed(self):
        self.immich_asset()
        receipt_id = self.duplicate(file_dated(description=CANARY, description_from="media"))
        self.assertEqual(self.send().verified, 1)
        self.assertEqual(self.fake.updates(), [(ASSET, FILLED)])
        self.assertEqual(self.settle_holds(NOW + 300), [("verified", "recheck")])
        self.assertEqual(self.stored(receipt_id), ("bytes_verified", "not_settled"))
        self.assertEqual(self.settle_holds(NOW + 600), [("verified", "accept")])
        self.assertEqual((self.stored(receipt_id), len(self.fake.updates())), (("committed", None), 1))

    def test_a_value_immich_shows_on_a_duplicate_is_never_written_over(self):
        asset = self.immich_asset(EMPTY | {"latitude": 1.5, "longitude": 2.5})
        receipt_id = self.duplicate()
        self.assertEqual(self.send().verified, 1)
        self.assertEqual(self.fake.updates(), [(ASSET, {"dateTimeOriginal": TAKEN_TEXT})])
        self.assertEqual((asset.exif["latitude"], asset.exif["longitude"]), (1.5, 2.5))
        self.settle_holds(NOW + 300)
        self.assertEqual((self.stored(receipt_id), self.rechecks()[0][3]), (("bytes_verified", "not_settled"), "superseded"))

    def test_a_duplicate_immich_shows_with_other_values_for_both_is_read_and_left_alone(self):
        shown = {"dateTimeOriginal": "2020-01-01T00:00:00.000Z", "timeZone": "UTC+2", "latitude": 1.5, "longitude": 2.5, "description": None}
        asset = self.immich_asset(shown)
        receipt_id = self.duplicate()
        report = self.send()
        self.assertEqual((report.nothing_to_fill, report.sent, report.handed_back, self.puts()), (1, 0, 0, []))
        self.assertEqual({name: asset.exif[name] for name in shown}, shown)
        self.assertEqual((self.stored(receipt_id), self.rechecks()), (("bytes_verified", "not_settled"), []))

    def test_a_duplicate_that_is_a_live_photo_in_immich_or_not_the_persons_available_original_is_refused_without_a_put(self):
        for changes, reason in (({"live_video_id": "44444444-4444-4444-8444-444444444444"}, "compound"), ({"trashed": True}, "trashed"),
                                ({"library_id": "lib-jo"}, "external"), ({"data": b"other bytes"}, "other_bytes")):
            with self.subTest(changes=changes):
                self.setUp()
                self.immich_asset(**changes)
                self.duplicate()
                report = self.send()
                self.assertEqual((report.refused, report.sent, self.puts(), self.rows()[0][3]), (1, 0, [], {"row": reason}))

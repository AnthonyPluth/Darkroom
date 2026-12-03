import json
import unittest
import uuid
from unittest import mock

from sqlalchemy import select, update

from darkroom.domain import hold_automatic, hold_resolutions, holds, managed_ingest, managed_metadata
from darkroom.domain.ingest import finish_export, hold_readback
from darkroom.storage.models import Event, ManagedHoldResolution, ManagedImportReceipt
from tests.fakes.immich import FakeAsset, extract
from tests.import_world import NOW
from tests.privacy import no_leaks
from tests.test_managed_ingest import KEY, OWNER, SECRET, ManagedWorld, single
from tests.test_offset_release import CLOCK, GOOGLE, NAME, clock_photo

TIME_ONLY = {"differs": ["capture_time", "offset"], "immich_taken": "2016-04-24T12:01:08+00:00", "immich_offset": None,
             "intended_taken": "2016-04-24T12:01:08-05:00", "intended_offset": -300}


class DecisionTests(unittest.TestCase):
    def test_only_a_difference_in_the_capture_time_or_its_offset_is_decided_and_the_known_offset_is_recorded(self):
        for name, facts, expected in (
                ("time and offset", TIME_ONLY, ("record_offset", -300)),
                ("offset only", TIME_ONLY | {"differs": ["offset"]}, ("record_offset", -300)),
                ("an offset of zero", TIME_ONLY | {"differs": ["offset"], "intended_offset": 0}, ("record_offset", 0)),
                ("time only", TIME_ONLY | {"differs": ["capture_time"]}, ("accept", None)),
                ("an offset that is no quarter hour", TIME_ONLY | {"intended_offset": -298}, ("accept", None)),
                ("an offset outside every zone", TIME_ONLY | {"intended_offset": 900}, ("accept", None)),
                ("an offset that is not a whole number", TIME_ONLY | {"intended_offset": -300.0}, ("accept", None)),
                ("an offset that is true", TIME_ONLY | {"intended_offset": True}, ("accept", None)),
                ("no intended offset", TIME_ONLY | {"intended_offset": None}, ("accept", None)),
                ("a place too", TIME_ONLY | {"differs": ["offset", "place"]}, None),
                ("a description too", TIME_ONLY | {"differs": ["capture_time", "offset", "description"]}, None),
                ("a description only", TIME_ONLY | {"differs": ["description"]}, None),
                ("nothing listed", TIME_ONLY | {"differs": []}, None),
                ("differs that is no list", TIME_ONLY | {"differs": "offset"}, None),
                ("no differs", {"intended_offset": -300}, None),
                ("no facts", None, None)):
            with self.subTest(name):
                self.assertEqual(hold_automatic.decision_of(facts), expected)


class AutomaticRecordTests(unittest.TestCase):
    def duplicate(self, build=clock_photo, name=NAME):
        world = ManagedWorld(self)
        export = world.create(build, parts=1)
        data = world.bytes_of(export, name)
        asset = FakeAsset(str(uuid.uuid4()), OWNER, data, name=name, exif=extract(data, None))
        world.fake.add_asset(asset)
        world.ingest_all(export, (1,))
        return world, export, asset

    def finish(self, world, export, automatic=True):
        with mock.patch.object(managed_ingest.time, "sleep"), mock.patch.object(hold_readback.time, "sleep"):
            if automatic:
                world.finish(export)
            else:
                with mock.patch.object(hold_automatic, "record", return_value=0):
                    world.finish(export)
        world.opened.expire_all()
        self.assertEqual(world.status(export), ("imported", "done"))

    def tick(self, world, at=NOW + 120):
        start = len(world.fake.requests())
        with mock.patch.object(hold_readback.time, "sleep"), no_leaks(self, NAME, KEY, SECRET, world.fake.url):
            finish_export.finish_ready(world.opened, world.settings, at, world.tools)
        world.opened.expire_all()
        return world.fake.requests()[start:]

    def receipt(self, world):
        world.opened.expire_all()
        return world.opened.scalars(select(ManagedImportReceipt)).one()

    def rows(self, world):
        world.opened.expire_all()
        return [(row.hold, row.action, row.offset_minutes, row.state, row.result, row.decided_by_person_id)
                for row in world.opened.scalars(select(ManagedHoldResolution).order_by(ManagedHoldResolution.id))]

    def events(self, world, kind=hold_automatic.RECORDED_EVENT):
        return [tuple(row) for row in world.opened.execute(select(Event.subject, Event.detail).where(Event.type == kind)).all()]

    def held(self):
        world, export, asset = self.duplicate()
        self.finish(world, export, automatic=False)
        receipt = self.receipt(world)
        facts = json.loads(receipt.hold_facts)
        self.assertEqual((receipt.state, receipt.metadata_hold, receipt.upload_outcome), ("bytes_verified", "not_enriched", "duplicate"))
        self.assertEqual((sorted(facts["differs"]), facts["intended_offset"]), (["capture_time", "offset"], -300))
        self.assertEqual(len(holds.listing(world.opened, None, None, None, NOW)[0]), 1)
        return world, export, asset, receipt

    def test_a_duplicate_whose_immich_copy_lacks_only_the_offset_never_reaches_review_and_keeps_the_intended_offset_recorded(self):
        world, export, asset = self.duplicate()
        before = world.files()
        with no_leaks(self, NAME, KEY, SECRET, world.fake.url):
            self.finish(world, export)
            requests = self.tick(world)
        receipt = self.receipt(world)
        intended = managed_metadata.intended_of(receipt.expected_metadata)
        self.assertEqual((receipt.state, receipt.metadata_hold, receipt.hold_facts, receipt.asset_id), ("committed", None, None, asset.id))
        self.assertEqual((intended.offset, managed_metadata.taken_text(intended)), (-300, "2016-04-24T12:01:08-05:00"))
        self.assertEqual(self.rows(world), [("not_enriched", "record_offset", -300, "applied", "cleared", None)])
        self.assertEqual(self.events(world), [(f"receipt {receipt.id}", hold_automatic.RECORDED_TEXT)])
        self.assertEqual(self.events(world, hold_resolutions.RESOLVED_EVENT), [(f"receipt {receipt.id}", "not_enriched record_offset")])
        self.assertEqual((holds.listing(world.opened, None, None, None, NOW), world.files()), (([], 0), before))
        self.assertIsNotNone(world.alert(f"managed:held:{export.id}").closed)
        self.assertTrue(all(method == "GET" for method, _ in requests), requests)
        self.assertEqual([method for method, path in world.fake.requests() if method not in ("GET", "POST") or ("/api/assets/" in path and method != "GET")], [])
        self.assertEqual((asset.exif, asset.sidecar), (extract(asset.data, None), None))

    def test_a_photo_already_held_is_recorded_and_committed_by_the_next_tick_once(self):
        world, _, _asset, receipt = self.held()
        self.assertEqual(hold_automatic.due(world.opened), [receipt.id])
        self.tick(world)
        self.tick(world, NOW + 240)
        self.assertEqual((self.receipt(world).state, self.rows(world)), ("committed", [("not_enriched", "record_offset", -300, "applied", "cleared", None)]))
        self.assertEqual((len(self.events(world)), hold_automatic.due(world.opened), holds.listing(world.opened, None, None, None, NOW)[1]), (1, [], 0))

    def test_only_the_capture_time_differing_is_accepted_as_it_is_in_immich(self):
        world, _, _asset, receipt = self.held()
        facts = json.loads(receipt.hold_facts) | {"differs": ["capture_time"]}
        world.opened.execute(update(ManagedImportReceipt).values(hold_facts=json.dumps(facts, sort_keys=True)))
        world.opened.commit()
        self.tick(world)
        self.assertEqual((self.receipt(world).state, self.rows(world)), ("committed", [("not_enriched", "accept", None, "applied", "cleared", None)]))

    def test_a_copy_that_also_lacks_a_place_or_a_description_stays_for_the_owner(self):
        world, export, _asset = self.duplicate(single(NAME))
        self.finish(world, export)
        self.tick(world)
        receipt = self.receipt(world)
        differs = json.loads(receipt.hold_facts)["differs"]
        self.assertTrue({"place", "description"} & set(differs), differs)
        self.assertEqual((receipt.state, receipt.metadata_hold, self.rows(world), self.events(world), hold_automatic.due(world.opened)), ("bytes_verified", "not_enriched", [], [], []))
        self.assertEqual(holds.listing(world.opened, None, None, None, NOW)[0][0]["actions"], [action for action in ("accept", "record_offset", "recheck") if action != "record_offset" or "offset" in differs])

    def test_nothing_is_recorded_over_the_owners_decision_or_after_one_was_taken_back(self):
        for name, action, offset, undo in (("an open accept", "accept", None, False), ("an open offset of the owner's", "record_offset", 60, False),
                                           ("an open recheck", "recheck", None, False), ("an accept taken back", "accept", None, True),
                                           ("an offset taken back", "record_offset", 60, True)):
            with self.subTest(name):
                world, _, _asset, receipt = self.held()
                hold_resolutions.resolve(world.opened, receipt.id, action, offset, None, 1, NOW + 50)
                if undo:
                    hold_resolutions.undo(world.opened, receipt.id, 1, NOW + 60)
                world.opened.commit()
                self.assertEqual((hold_automatic.due(world.opened), hold_automatic.record(world.opened, NOW + 70)), ([], 0))
                self.assertEqual([(row[1], row[2], row[5]) for row in self.rows(world)], [(action, offset, 1)])
                self.assertEqual(self.events(world), [])
                if undo:
                    self.tick(world)
                    self.assertEqual((self.receipt(world).metadata_hold, len(self.rows(world))), ("not_enriched", 1))

    def test_a_recheck_that_still_differs_does_not_keep_the_photo_from_being_recorded(self):
        world, _, _asset, receipt = self.held()
        hold_resolutions.resolve(world.opened, receipt.id, "recheck", None, None, 1, NOW + 50)
        world.opened.commit()
        self.tick(world)
        self.assertEqual([(row[1], row[3], row[4]) for row in self.rows(world)], [("recheck", "superseded", "still_differs")])
        self.tick(world, NOW + 240)
        self.assertEqual((self.receipt(world).state, [(row[1], row[3]) for row in self.rows(world)][1:]), ("committed", [("record_offset", "applied")]))

    def test_every_receipt_that_is_not_a_single_uploaded_not_enriched_photo_is_left_alone(self):
        changes = (("another hold", {"metadata_hold": "not_settled"}), ("no hold", {"metadata_hold": None}), ("a member of a compound", {"compound_key": "live:1"}),
                   ("a transfer", {"resource_key": "transfer:1", "compound_key": "transfer:1"}), ("facts that can't be read", {"hold_facts": "{"}),
                   ("no facts", {"hold_facts": None}), ("a snapshot that can't be read", {"expected_metadata": "{}"}))
        world, _, _asset, receipt = self.held()
        saved = {name: getattr(receipt, name) for _, values in changes for name in values}
        self.assertEqual(hold_automatic.due(world.opened), [receipt.id])
        for name, values in changes:
            with self.subTest(name):
                world.opened.execute(update(ManagedImportReceipt).values(**saved | values))
                world.opened.commit()
                self.assertEqual((hold_automatic.due(world.opened), hold_automatic.record(world.opened, NOW + 70), self.rows(world)), ([], 0, []))
        world.opened.execute(update(ManagedImportReceipt).values(**saved))
        world.opened.commit()
        self.assertEqual(hold_automatic.due(world.opened), [receipt.id])

    def test_a_live_photo_half_is_left_alone(self):
        world, _, _asset, _receipt = self.held()
        half = managed_metadata.snapshot(managed_metadata.intend({"ExifIFD:DateTimeOriginal": CLOCK, "ExifIFD:OffsetTimeOriginal": "-05:00"},
                                                                 managed_metadata.xmp.GoogleMetadata(None, None, GOOGLE, None), "IMAGE", "live_still"))
        world.opened.execute(update(ManagedImportReceipt).values(expected_metadata=half))
        world.opened.commit()
        self.assertEqual((hold_automatic.due(world.opened), hold_automatic.record(world.opened, NOW + 70)), ([], 0))

    def test_a_hold_that_changed_between_the_list_and_the_write_lock_records_nothing(self):
        world, _, _asset, receipt = self.held()
        listed = hold_automatic.due

        def then_resolved(opened, only=None):
            found = listed(opened, only)
            if only is None:
                hold_resolutions.resolve(world.opened, receipt.id, "accept", None, None, 1, NOW + 60)
                world.opened.commit()
            return found

        with mock.patch.object(hold_automatic, "due", then_resolved):
            self.assertEqual(hold_automatic.record(world.opened, NOW + 70), 0)
        self.assertEqual(([row[1] for row in self.rows(world)], self.events(world)), (["accept"], []))

    def test_an_immich_that_is_down_leaves_the_decision_recorded_and_it_commits_once_immich_answers(self):
        world, _, _asset, _receipt = self.held()
        world.fake.state.mode = "down"
        self.tick(world)
        self.tick(world, NOW + 240)
        self.assertEqual((self.receipt(world).state, [(row[1], row[3]) for row in self.rows(world)], len(self.events(world))), ("bytes_verified", [("record_offset", "recorded")], 1))
        world.fake.state.mode = "ok"
        self.tick(world, NOW + 360)
        self.assertEqual((self.receipt(world).state, [(row[1], row[3], row[4]) for row in self.rows(world)]), ("committed", [("record_offset", "applied", "cleared")]))

    def test_a_copy_whose_description_changed_in_immich_after_it_was_held_stays_for_the_owner_with_what_differs_now(self):
        world, _, asset, _receipt = self.held()
        asset.exif = asset.exif | {"description": "written in Immich since"}
        self.tick(world)
        self.tick(world, NOW + 240)
        receipt = self.receipt(world)
        found = holds.listing(world.opened, None, None, None, NOW)[0]
        self.assertEqual((receipt.state, receipt.metadata_hold, [(row[1], row[3], row[4]) for row in self.rows(world)], [row["hold"] for row in found]),
                         ("bytes_verified", "not_enriched", [("record_offset", "superseded", "still_differs")], ["not_enriched"]))
        self.assertIn("description", json.loads(receipt.hold_facts)["differs"])
        self.assertEqual((len(self.events(world)), hold_automatic.due(world.opened)), (1, []))

    def test_an_immich_copy_that_went_to_the_trash_becomes_unusable_and_is_shown_instead_of_recorded_again(self):
        world, _, asset, _receipt = self.held()
        asset.trashed = True
        self.tick(world)
        self.tick(world, NOW + 240)
        found = holds.listing(world.opened, None, None, None, NOW)[0]
        self.assertEqual((self.receipt(world).metadata_hold, [(row[1], row[3], row[4]) for row in self.rows(world)], [row["hold"] for row in found]),
                         ("unusable", [("record_offset", "superseded", "still_unusable")], ["unusable"]))

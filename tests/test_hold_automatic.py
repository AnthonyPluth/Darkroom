import json
import unittest
import uuid
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import select, update

from darkroom.domain import hold_automatic, hold_resolutions, holds, managed_ingest, managed_metadata, managed_upload
from darkroom.domain.ingest import finish_export, hold_readback
from darkroom.storage.models import Event, ManagedEnrichmentGap, ManagedHoldResolution, ManagedImportReceipt
from tests.fakes.immich import FakeAsset, extract
from tests.fixtures import media as fixtures
from tests.import_world import NOW
from tests.privacy import no_leaks
from tests.test_managed_ingest import KEY, OWNER, SECRET, ManagedWorld, single
from tests.test_offset_release import CLOCK, GOOGLE, NAME, clock_photo

DESCRIPTION = "A made-up harbour wall"
TIME_ONLY = {"differs": ["capture_time", "offset"], "immich_taken": "2016-04-24T12:01:08+00:00", "immich_offset": None,
             "intended_taken": "2016-04-24T12:01:08-05:00", "intended_offset": -300}


def described_clock_photo(builder):
    path = builder.root / "scratch-clock.jpg"
    fixtures.make_jpeg(path, size=(32, 24), colour=(builder.random.randrange(256), 9, 9), taken=CLOCK)
    data = path.read_bytes()
    path.unlink()
    builder.photo(NAME, data=data, gps=None, taken=int(GOOGLE), description=DESCRIPTION)


def placed_clock_photo(builder):
    path = builder.root / "scratch-clock.jpg"
    fixtures.make_jpeg(path, size=(32, 24), colour=(builder.random.randrange(256), 9, 9), taken=CLOCK)
    data = path.read_bytes()
    path.unlink()
    builder.photo(NAME, data=data, gps=(41.9, -87.6), taken=int(GOOGLE))


class DecisionTests(unittest.TestCase):
    def test_a_difference_only_in_what_enrichment_fills_is_decided_and_the_known_offset_is_recorded(self):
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
                ("a place too", TIME_ONLY | {"differs": ["offset", "place"]}, ("record_offset", -300)),
                ("a description too", TIME_ONLY | {"differs": ["capture_time", "offset", "description"]}, ("record_offset", -300)),
                ("a description only", TIME_ONLY | {"differs": ["description"]}, ("accept", None)),
                ("a place only", TIME_ONLY | {"differs": ["place"]}, ("accept", None)),
                ("every field", TIME_ONLY | {"differs": ["capture_time", "description", "offset", "place"]}, ("record_offset", -300)),
                ("something enrichment does not fill", TIME_ONLY | {"differs": ["place", "kind"]}, None),
                ("nothing listed", TIME_ONLY | {"differs": []}, None),
                ("differs that is no list", TIME_ONLY | {"differs": "offset"}, None),
                ("no differs", {"intended_offset": -300}, None),
                ("no facts", None, None)):
            with self.subTest(name):
                self.assertEqual(hold_automatic.decision_of(facts), expected)

    def test_a_photo_immich_showed_with_another_time_or_description_for_a_day_is_accepted_only_when_no_place_or_other_field_differs(self):
        for name, facts, expected in (
                ("time and offset", TIME_ONLY, ("accept", None)),
                ("offset only", TIME_ONLY | {"differs": ["offset"]}, ("accept", None)),
                ("time only", TIME_ONLY | {"differs": ["capture_time"]}, ("accept", None)),
                ("a description only", TIME_ONLY | {"differs": ["description"]}, ("accept", None)),
                ("time, offset and description", TIME_ONLY | {"differs": ["capture_time", "offset", "description"]}, ("accept", None)),
                ("a place too", TIME_ONLY | {"differs": ["offset", "place"]}, None),
                ("a place only", TIME_ONLY | {"differs": ["place"]}, None),
                ("a description and a place", TIME_ONLY | {"differs": ["description", "place"]}, None),
                ("every field", TIME_ONLY | {"differs": ["capture_time", "description", "offset", "place"]}, None),
                ("a description and something enrichment does not fill", TIME_ONLY | {"differs": ["description", "kind"]}, None),
                ("something enrichment does not fill", TIME_ONLY | {"differs": ["capture_time", "kind"]}, None),
                ("nothing listed", TIME_ONLY | {"differs": []}, None),
                ("no facts", None, None)):
            with self.subTest(name):
                self.assertEqual(hold_automatic.decision_of(facts, "not_settled"), expected)
        for hold in ("unknown_offset", "no_instant", "unusable", "declined", "mismatch"):
            with self.subTest(hold):
                self.assertIsNone(hold_automatic.decision_of(TIME_ONLY, hold))

    def test_a_place_immich_showed_for_a_day_is_accepted_only_when_darkroom_sent_no_place(self):
        sent_none, sent_place = SimpleNamespace(latitude=None, longitude=None), SimpleNamespace(latitude=45.4, longitude=12.3)
        half = SimpleNamespace(latitude=45.4, longitude=None)
        for name, differs, intended, expected in (
                ("a place only, none sent", ["place"], sent_none, ("accept", None)),
                ("a description and a place, none sent", ["description", "place"], sent_none, ("accept", None)),
                ("every field, no place sent", ["capture_time", "description", "offset", "place"], sent_none, ("accept", None)),
                ("a place sent without a longitude", ["place"], half, ("accept", None)),
                ("a place only, a place sent", ["place"], sent_place, None),
                ("time, offset and place, a place sent", ["capture_time", "offset", "place"], sent_place, None),
                ("a description and a place, a place sent", ["description", "place"], sent_place, None),
                ("a place only, no snapshot", ["place"], None, None),
                ("a place and something enrichment does not fill, none sent", ["place", "kind"], sent_none, None),
                ("time only, a place sent", ["capture_time"], sent_place, ("accept", None))):
            with self.subTest(name):
                self.assertEqual(hold_automatic.decision_of(TIME_ONLY | {"differs": differs}, "not_settled", intended), expected)
        self.assertEqual(hold_automatic.decision_of(TIME_ONLY | {"differs": ["place"]}, "not_enriched", sent_place), ("accept", None))


class Duplicates:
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
                with mock.patch.object(hold_automatic, "record", return_value=0), mock.patch.object(hold_automatic, "on_finding", return_value=0):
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

    def held(self, build=clock_photo):
        world, export, asset = self.duplicate(build)
        self.finish(world, export, automatic=False)
        receipt = self.receipt(world)
        facts = json.loads(receipt.hold_facts)
        self.assertEqual((receipt.state, receipt.metadata_hold, receipt.upload_outcome), ("bytes_verified", "not_enriched", "duplicate"))
        self.assertEqual((sorted(set(facts["differs"]) - {"description", "place"}), facts["intended_offset"]), (["capture_time", "offset"], -300))
        self.assertEqual(len(holds.listing(world.opened, None, None, None, NOW)[0]), 1)
        return world, export, asset, receipt

    def immich_writes(self, world):
        return [(method, path) for method, path in world.fake.requests() if method not in ("GET", "POST") or ("/api/assets/" in path and method != "GET")]


class AutomaticRecordTests(Duplicates, unittest.TestCase):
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

    def settled_late(self, differs=None, build=clock_photo):
        world, export, asset, receipt = self.held(build)
        facts = json.loads(receipt.hold_facts) | ({} if differs is None else {"differs": differs})
        world.opened.execute(update(ManagedImportReceipt).values(metadata_hold="not_settled", upload_outcome="created", hold_facts=json.dumps(facts, sort_keys=True)))
        world.opened.commit()
        return world, export, asset, self.receipt(world), sorted(facts["differs"])

    def test_a_photo_immich_showed_at_another_time_for_a_day_is_accepted_and_googles_time_is_kept_for_enrichment(self):
        world, _export, asset, receipt, differs = self.settled_late()
        before = world.files()
        self.assertEqual(hold_automatic.due(world.opened), [receipt.id])
        requests = self.tick(world)
        self.tick(world, NOW + 240)
        committed = self.receipt(world)
        self.assertEqual((committed.state, committed.metadata_hold, committed.asset_id), ("committed", None, asset.id))
        self.assertEqual(self.rows(world), [("not_settled", "accept", None, "applied", "cleared", None)])
        self.assertEqual(self.events(world), [(f"receipt {receipt.id}", hold_automatic.SETTLED_TEXT)])
        gaps = self.gaps(world)
        self.assertEqual([gap[:4] for gap in gaps], [(receipt.id, world.ids["jo"], asset.id, differs)])
        self.assertEqual((gaps[0][4]["intended_taken"], gaps[0][4]["intended_offset"]), ("2016-04-24T12:01:08-05:00", -300))
        self.assertEqual((holds.listing(world.opened, None, None, None, NOW), world.files()), (([], 0), before))
        self.assertTrue(all(method == "GET" for method, _ in requests), requests)
        self.assertEqual([method for method, path in world.fake.requests() if method not in ("GET", "POST") or ("/api/assets/" in path and method != "GET")], [])
        self.assertEqual((asset.exif, asset.sidecar, asset.trashed), (extract(asset.data, None), None, False))

    def test_a_photo_already_held_because_immich_showed_another_description_for_a_day_is_accepted_and_googles_description_is_kept_for_enrichment(self):
        world, _export, asset, receipt, _ = self.settled_late(["description"], described_clock_photo)
        before = world.files()
        self.assertEqual(hold_automatic.due(world.opened), [receipt.id])
        with no_leaks(self, NAME, KEY, SECRET, world.fake.url, DESCRIPTION):
            self.assertEqual(hold_automatic.record(world.opened, NOW + 100), 1)
            self.assertEqual(self.rows(world), [("not_settled", "accept", None, "recorded", None, None)])
            requests = self.tick(world)
        committed = self.receipt(world)
        self.assertEqual((committed.state, committed.metadata_hold, committed.asset_id), ("committed", None, asset.id))
        self.assertEqual(self.rows(world), [("not_settled", "accept", None, "applied", "cleared", None)])
        self.assertEqual(self.events(world), [(f"receipt {receipt.id}", hold_automatic.SETTLED_TEXT)])
        gaps = self.gaps(world)
        self.assertEqual([gap[:4] for gap in gaps], [(receipt.id, world.ids["jo"], asset.id, ["capture_time", "description", "offset"])])
        self.assertEqual(managed_metadata.intended_of(committed.expected_metadata).description, DESCRIPTION)
        self.assertEqual((holds.listing(world.opened, None, None, None, NOW), world.files()), (([], 0), before))
        self.assertTrue(all(method == "GET" for method, _ in requests), requests)
        self.assertEqual(self.immich_writes(world), [])
        self.assertEqual((asset.exif, asset.sidecar, asset.trashed), (extract(asset.data, None), None, False))

    def test_a_photo_immich_showed_with_another_place_for_a_day_stays_for_the_owner(self):
        for differs in (["capture_time", "place"], ["place"], ["description", "place"], ["capture_time", "offset", "place"]):
            with self.subTest(differs):
                world, _export, asset, receipt, _ = self.settled_late(differs, placed_clock_photo)
                self.assertIsNotNone(managed_metadata.intended_of(receipt.expected_metadata).latitude)
                before = world.files()
                self.assertEqual(hold_automatic.due(world.opened), [])
                self.tick(world)
                self.assertEqual((self.receipt(world).metadata_hold, self.rows(world), self.gaps(world)), ("not_settled", [], []))
                self.assertEqual((world.files(), asset.trashed), (before, False))

    def test_a_photo_immich_showed_with_a_place_darkroom_had_none_to_send_is_accepted_and_googles_values_are_kept_for_enrichment(self):
        for name, differs, build in (("a place only", ["place"], clock_photo), ("a description and a place", ["description", "place"], described_clock_photo)):
            with self.subTest(name):
                world, _export, asset, receipt, _ = self.settled_late(differs, build)
                self.assertIsNone(managed_metadata.intended_of(receipt.expected_metadata).latitude)
                asset.exif = extract(asset.data, None) | {"latitude": 45.4, "longitude": 12.3}
                before = world.files()
                self.assertEqual(hold_automatic.due(world.opened), [receipt.id])
                with no_leaks(self, NAME, KEY, SECRET, world.fake.url, DESCRIPTION):
                    self.assertEqual(hold_automatic.record(world.opened, NOW + 100), 1)
                    requests = self.tick(world)
                committed = self.receipt(world)
                self.assertEqual((committed.state, committed.metadata_hold, committed.asset_id), ("committed", None, asset.id))
                self.assertEqual(self.rows(world), [("not_settled", "accept", None, "applied", "cleared", None)])
                self.assertEqual(self.events(world), [(f"receipt {receipt.id}", hold_automatic.SETTLED_TEXT)])
                gaps = self.gaps(world)
                self.assertEqual(len(gaps), 1)
                self.assertIn("place", gaps[0][3])
                self.assertEqual((holds.listing(world.opened, None, None, None, NOW), world.files()), (([], 0), before))
                self.assertTrue(all(method == "GET" for method, _ in requests), requests)
                self.assertEqual(self.immich_writes(world), [])
                self.assertEqual((asset.sidecar, asset.trashed), (None, False))

    def gaps(self, world):
        world.opened.expire_all()
        return [(row.receipt_id, row.person_id, row.asset_id, json.loads(row.differs), json.loads(row.facts), row.filled_at)
                for row in world.opened.scalars(select(ManagedEnrichmentGap).order_by(ManagedEnrichmentGap.id))]

    def test_a_copy_that_also_lacks_a_place_or_a_description_is_accepted_and_what_it_lacks_is_kept_for_enrichment(self):
        world, export, asset = self.duplicate(single(NAME))
        before = world.files()
        with no_leaks(self, NAME, KEY, SECRET, world.fake.url, "A made-up quay"):
            self.finish(world, export, automatic=False)
            held = self.receipt(world)
            facts = json.loads(held.hold_facts)
            differs = sorted(facts["differs"])
            self.assertTrue({"place", "description"} <= set(differs), differs)
            self.assertEqual(hold_automatic.due(world.opened), [held.id])
            requests = self.tick(world)
        receipt = self.receipt(world)
        action = "record_offset" if "offset" in differs else "accept"
        self.assertEqual((receipt.state, receipt.metadata_hold, receipt.asset_id), ("committed", None, asset.id))
        self.assertEqual([row[1:5] for row in self.rows(world)], [(action, facts["intended_offset"] if action == "record_offset" else None, "applied", "cleared")])
        self.assertEqual(self.events(world), [(f"receipt {receipt.id}", hold_automatic.RECORDED_TEXT)])
        gaps = self.gaps(world)
        self.assertEqual([gap[:4] for gap in gaps], [(receipt.id, world.ids["jo"], asset.id, differs)])
        self.assertEqual(sorted(gaps[0][4]["differs"]), differs)
        self.assertIsNone(gaps[0][5])
        self.assertEqual(self.events(world, hold_readback.GAP_EVENT), [(f"receipt {receipt.id}", f"recorded for enrichment: {', '.join(differs)}")])
        self.assertEqual((holds.listing(world.opened, None, None, None, NOW), world.files()), (([], 0), before))
        self.assertTrue(all(method == "GET" for method, _ in requests), requests)
        self.assertEqual((asset.exif, asset.sidecar, asset.trashed), (extract(asset.data, None), None, False))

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
        self.assertEqual([(row[1], row[3], row[4]) for row in self.rows(world)], [("recheck", "superseded", "still_differs"), ("record_offset", "recorded", None)])
        self.tick(world, NOW + 240)
        self.assertEqual((self.receipt(world).state, [(row[1], row[3]) for row in self.rows(world)][1:]), ("committed", [("record_offset", "applied")]))

    def test_every_receipt_that_is_not_a_single_uploaded_not_enriched_photo_is_left_alone(self):
        changes = (("another hold", {"metadata_hold": "mismatch"}), ("no hold", {"metadata_hold": None}), ("a member of a compound", {"compound_key": "live:1"}),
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

    def test_a_live_photo_role_on_a_receipt_that_is_not_a_half_of_its_compound_is_left_alone(self):
        world, _, _asset, _receipt = self.held()
        half = managed_metadata.snapshot(managed_metadata.intend({"ExifIFD:DateTimeOriginal": CLOCK, "ExifIFD:OffsetTimeOriginal": "-05:00"},
                                                                 managed_metadata.xmp.GoogleMetadata(None, None, GOOGLE, None), "IMAGE", "live_still"))
        world.opened.execute(update(ManagedImportReceipt).values(expected_metadata=half))
        world.opened.commit()
        self.assertEqual((hold_automatic.due(world.opened), hold_automatic.record(world.opened, NOW + 70)), ([], 0))

    def test_a_receipt_declined_by_the_upgrade_closes_its_held_alert_on_the_next_tick_unless_another_hold_remains(self):
        for other in (False, True):
            with self.subTest(other=other):
                world, export, _asset, receipt = self.held()
                key = f"managed:held:{export.id}"
                self.assertIsNone(world.alert(key).closed)
                if other:
                    columns = ("intent_id", "source_sha1", "expected_bytes", "expected_metadata", "updated_at", "asset_id", "upload_outcome")
                    world.opened.add(ManagedImportReceipt(**{name: getattr(receipt, name) for name in columns}, resource_key="takeout-entry:999",
                                                          compound_key="takeout-entry:999", state="returned", metadata_hold="unusable",
                                                          hold_facts='{"kind": "offline"}'))
                world.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.id == receipt.id)
                                     .values(metadata_hold="declined", hold_facts='{"kind": "trashed"}'))
                world.opened.commit()
                before = world.files()
                requests = self.tick(world)
                self.assertEqual(world.alert(key).closed, None if other else NOW + 120)
                self.assertEqual((world.opened.get(ManagedImportReceipt, receipt.id).metadata_hold, self.rows(world), world.files()), ("declined", [], before))
                self.assertTrue(all(method == "GET" for method, _ in requests), requests)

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

    def test_a_copy_whose_description_changed_in_immich_after_it_was_held_is_accepted_with_what_differs_now_as_its_gap(self):
        world, _, asset, _receipt = self.held()
        asset.exif = asset.exif | {"description": "written in Immich since"}
        self.tick(world)
        receipt = self.receipt(world)
        self.assertEqual((receipt.state, receipt.metadata_hold, [(row[1], row[3], row[4]) for row in self.rows(world)]),
                         ("committed", None, [("record_offset", "applied", "cleared")]))
        self.assertEqual(self.gaps(world)[0][3], ["capture_time", "description", "offset"])
        self.assertEqual((len(self.events(world)), hold_automatic.due(world.opened), holds.listing(world.opened, None, None, None, NOW)[1]), (1, [], 0))

    def test_an_owners_accept_of_a_copy_keeps_what_it_lacks_for_enrichment_too(self):
        world, _, asset, receipt = self.held()
        hold_resolutions.resolve(world.opened, receipt.id, "accept", None, None, 1, NOW + 50)
        world.opened.commit()
        self.tick(world)
        self.assertEqual((self.receipt(world).state, [row[1:6] for row in self.rows(world)]), ("committed", [("accept", None, "applied", "cleared", 1)]))
        self.assertEqual([gap[:4] for gap in self.gaps(world)], [(receipt.id, world.ids["jo"], asset.id, ["capture_time", "offset"])])
        self.assertEqual(self.events(world), [])

    def test_a_recheck_that_shows_everything_records_no_gap(self):
        world, _, asset, receipt = self.held()
        asset.exif = extract(asset.data, managed_metadata.sidecar_source(managed_metadata.intended_of(receipt.expected_metadata)).reader.read())
        hold_resolutions.resolve(world.opened, receipt.id, "recheck", None, None, 1, NOW + 50)
        world.opened.commit()
        self.tick(world)
        self.assertEqual((self.receipt(world).state, [row[1:5] for row in self.rows(world)], self.gaps(world)), ("committed", [("recheck", None, "applied", "rechecked")], []))

    def test_a_copy_that_is_no_longer_only_missing_enrichment_stays_for_the_owner_and_records_no_gap(self):
        for name, change, kind in (("other bytes", lambda asset: setattr(asset, "data", asset.data + b"changed in Immich"), "other_bytes"),
                                   ("another kind", lambda asset: setattr(asset, "kind", "VIDEO"), "unavailable"),
                                   ("offline", lambda asset: setattr(asset, "offline", True), "offline"),
                                   ("in an external library", lambda asset: setattr(asset, "library_id", str(uuid.uuid4())), "external")):
            with self.subTest(name):
                world, _, asset, _receipt = self.held()
                before = world.files()
                change(asset)
                self.tick(world)
                self.tick(world, NOW + 240)
                receipt = self.receipt(world)
                found = holds.listing(world.opened, None, None, None, NOW)[0]
                self.assertEqual((receipt.state, receipt.metadata_hold, json.loads(receipt.hold_facts), [row["hold"] for row in found]),
                                 ("bytes_verified", "unusable", {"kind": kind}, ["unusable"]))
                checked = [("recheck", "superseded", "still_unusable")] if kind == "unavailable" else []
                self.assertEqual(([(row[1], row[3], row[4]) for row in self.rows(world)], self.gaps(world), world.files()),
                                 ([("record_offset", "superseded", "still_unusable"), *checked], [], before))
                self.assertIn(asset, world.fake.state.assets)

    def test_an_immich_copy_that_went_to_the_trash_or_that_immich_no_longer_shows_is_declined_neither_shown_nor_recorded_again_and_nothing_is_deleted(self):
        for name, change, kind in (("trashed", lambda asset: setattr(asset, "trashed", True), "trashed"),
                                   ("another person's", lambda asset: setattr(asset, "owner_id", str(uuid.uuid4())), "not_visible")):
            with self.subTest(name):
                self.declined_after(change, kind)

    def declined_after(self, change, kind):
        world, export, asset, _receipt = self.held()
        before = world.files()
        change(asset)
        requests = self.tick(world)
        requests += self.tick(world, NOW + 240)
        receipt = self.receipt(world)
        self.assertEqual((receipt.state, receipt.metadata_hold, json.loads(receipt.hold_facts)), ("bytes_verified", "declined", {"kind": kind}))
        self.assertEqual([(row[1], row[3], row[4]) for row in self.rows(world)], [("record_offset", "superseded", "still_unusable")])
        self.assertEqual((holds.listing(world.opened, None, None, None, NOW), hold_automatic.due(world.opened), self.gaps(world)), (([], 0), [], []))
        self.assertIsNotNone(world.alert(f"managed:held:{export.id}").closed)
        self.assertEqual(len(self.events(world)), 1)
        with self.assertRaises(hold_resolutions.Conflict):
            hold_resolutions.resolve(world.opened, receipt.id, "recheck", None, None, 1, NOW + 300)
        world.opened.rollback()
        self.assertTrue(all(method == "GET" for method, _ in requests), requests)
        self.assertEqual((world.files(), asset in world.fake.state.assets), (before, True))


class AcceptOnFindingTests(Duplicates, unittest.TestCase):
    def test_an_import_that_holds_a_duplicate_lacking_only_enrichment_records_the_automatic_decision_with_the_hold(self):
        world, export, asset = self.duplicate()
        with no_leaks(self, NAME, KEY, SECRET, world.fake.url):
            self.finish(world, export)
        receipt = self.receipt(world)
        self.assertEqual((receipt.state, receipt.metadata_hold, receipt.upload_outcome), ("bytes_verified", "not_enriched", "duplicate"))
        self.assertEqual(self.rows(world), [("not_enriched", "record_offset", -300, "recorded", None, None)])
        resolution = world.opened.scalars(select(ManagedHoldResolution)).one()
        recorded = world.opened.execute(select(Event.time).where(Event.type == hold_automatic.RECORDED_EVENT)).scalar_one()
        self.assertEqual((resolution.decided_at, recorded), (receipt.updated_at, receipt.updated_at))
        self.assertEqual(self.events(world), [(f"receipt {receipt.id}", hold_automatic.RECORDED_TEXT)])
        self.assertTrue(hold_automatic.decided(world.opened, resolution))
        self.assertEqual((hold_automatic.due(world.opened), holds.listing(world.opened, None, None, None, NOW)), ([], ([], 0)))
        self.assertEqual(self.immich_writes(world), [])
        self.assertEqual((asset.exif, asset.sidecar, asset.trashed), (extract(asset.data, None), None, False))

    def test_the_decision_recorded_on_finding_is_committed_by_the_first_tick_with_nothing_written_to_immich(self):
        world, export, asset = self.duplicate()
        self.finish(world, export)
        before = world.files()
        requests = self.tick(world)
        receipt = self.receipt(world)
        self.assertEqual((receipt.state, receipt.metadata_hold, receipt.asset_id), ("committed", None, asset.id))
        self.assertEqual(self.rows(world), [("not_enriched", "record_offset", -300, "applied", "cleared", None)])
        self.assertEqual((len(self.events(world)), world.files()), (1, before))
        self.assertTrue(all(method == "GET" for method, _ in requests), requests)
        self.assertEqual(self.immich_writes(world), [])
        self.assertEqual((asset.exif, asset.sidecar, asset.trashed), (extract(asset.data, None), None, False))

    def test_the_holds_decided_on_finding_are_exactly_those_the_automatic_rules_decide(self):
        self.assertEqual(managed_upload.DECIDED_ON_FINDING, hold_automatic.HOLDS)

    def found_again(self, world, receipt, hold, facts, at=NOW + 80):
        world.opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.id == receipt.id).values(metadata_hold="mismatch", hold_facts=None))
        world.opened.commit()
        row = world.opened.get(ManagedImportReceipt, receipt.id, populate_existing=True)
        return managed_upload.move(world.opened, row, ("bytes_verified",), at, metadata_hold=hold, hold_facts=json.dumps(facts, sort_keys=True))

    def test_a_photo_immich_showed_at_another_time_for_a_day_is_accepted_the_moment_the_wait_ends(self):
        world, _export, asset, receipt = self.held()
        facts = json.loads(receipt.hold_facts)
        world.opened.execute(update(ManagedImportReceipt).values(metadata_hold="mismatch", upload_outcome="created",
                                                                 bytes_verified_at=NOW - managed_ingest.SETTLE_SECONDS))
        world.opened.commit()
        self.assertTrue(managed_ingest.gave_up(world.opened, world.opened.get(ManagedImportReceipt, receipt.id, populate_existing=True), NOW + 10))
        self.assertEqual((self.receipt(world).metadata_hold, json.loads(self.receipt(world).hold_facts)), ("not_settled", facts))
        self.assertEqual(self.rows(world), [("not_settled", "accept", None, "recorded", None, None)])
        self.assertEqual(self.events(world), [(f"receipt {receipt.id}", hold_automatic.SETTLED_TEXT)])
        self.tick(world, NOW + 120)
        self.assertEqual((self.receipt(world).state, self.rows(world)), ("committed", [("not_settled", "accept", None, "applied", "cleared", None)]))
        self.assertEqual(self.immich_writes(world), [])
        self.assertEqual((asset.exif, asset.sidecar, asset.trashed), (extract(asset.data, None), None, False))

    def test_a_hold_the_rules_leave_for_the_owner_is_recorded_as_a_hold_and_nothing_else(self):
        for name, hold, differs in (("a late time that also differs in place", "not_settled", ["capture_time", "place"]),
                                    ("a late place only", "not_settled", ["place"]),
                                    ("a late description and place", "not_settled", ["description", "place"]),
                                    ("something enrichment does not fill", "not_enriched", ["place", "kind"]),
                                    ("nothing listed", "not_enriched", [])):
            with self.subTest(name):
                world, _export, _asset, receipt = self.held(placed_clock_photo)
                facts = json.loads(receipt.hold_facts) | {"differs": differs}
                self.assertTrue(self.found_again(world, receipt, hold, facts))
                self.assertEqual((self.receipt(world).metadata_hold, self.rows(world), self.events(world)), (hold, [], []))
                self.assertEqual([row["hold"] for row in holds.listing(world.opened, None, None, None, NOW)[0]], [hold])

    def test_a_transfer_or_a_compound_member_found_lacking_enrichment_is_left_as_it_was(self):
        for name, values in (("a transfer", {"resource_key": "transfer:1", "compound_key": "transfer:1"}), ("a member of a compound", {"compound_key": "live:1"})):
            with self.subTest(name):
                world, _export, _asset, receipt = self.held()
                world.opened.execute(update(ManagedImportReceipt).values(**values))
                world.opened.commit()
                self.assertTrue(self.found_again(world, receipt, "not_enriched", json.loads(receipt.hold_facts)))
                self.assertEqual((self.receipt(world).metadata_hold, self.rows(world), self.events(world)), ("not_enriched", [], []))

    def test_finding_the_hold_again_never_records_over_the_owners_decision_or_one_they_took_back(self):
        for name, action, offset, undo in (("an open accept", "accept", None, False), ("an open recheck", "recheck", None, False),
                                           ("an accept taken back", "accept", None, True), ("an offset taken back", "record_offset", 60, True)):
            with self.subTest(name):
                world, _export, _asset, receipt = self.held()
                hold_resolutions.resolve(world.opened, receipt.id, action, offset, None, 1, NOW + 50)
                if undo:
                    hold_resolutions.undo(world.opened, receipt.id, 1, NOW + 60)
                world.opened.commit()
                self.assertTrue(self.found_again(world, receipt, "not_enriched", json.loads(receipt.hold_facts)))
                self.assertEqual(([(row[1], row[2], row[5]) for row in self.rows(world)], self.events(world)), ([(action, offset, 1)], []))

    def test_an_automatic_decision_taken_back_by_the_owner_is_never_recorded_again_on_finding(self):
        world, export, _asset = self.duplicate()
        self.finish(world, export)
        receipt = self.receipt(world)
        hold_resolutions.undo(world.opened, receipt.id, 1, NOW + 60)
        world.opened.commit()
        self.assertTrue(self.found_again(world, receipt, "not_enriched", json.loads(receipt.hold_facts)))
        self.assertEqual([(row[1], row[3], row[5]) for row in self.rows(world)], [("record_offset", "undone", None)])
        self.assertEqual(len(self.events(world)), 1)

    def test_a_read_back_that_finds_the_hold_again_records_the_automatic_decision_at_once(self):
        world, _export, _asset, receipt = self.held()
        hold_resolutions.resolve(world.opened, receipt.id, "recheck", None, None, 1, NOW + 50)
        world.opened.commit()
        self.tick(world)
        self.assertEqual([(row[1], row[3], row[4], row[5]) for row in self.rows(world)],
                         [("recheck", "superseded", "still_differs", 1), ("record_offset", "recorded", None, None)])
        self.assertEqual(self.events(world), [(f"receipt {receipt.id}", hold_automatic.RECORDED_TEXT)])
        self.tick(world, NOW + 240)
        self.assertEqual((self.receipt(world).state, len(self.rows(world)), len(self.events(world))), ("committed", 2, 1))
        self.assertEqual(self.immich_writes(world), [])

    def test_a_decision_that_cannot_be_recorded_leaves_the_hold_recorded_for_the_owner(self):
        for error in (hold_resolutions.Refused("no"), hold_resolutions.Conflict("no"), hold_resolutions.NoSuchHold(1)):
            with self.subTest(type(error).__name__):
                world, _export, _asset, receipt = self.held()
                with mock.patch.object(hold_resolutions, "resolve", side_effect=error):
                    self.assertTrue(self.found_again(world, receipt, "not_enriched", json.loads(receipt.hold_facts)))
                self.assertEqual((self.receipt(world).metadata_hold, self.rows(world), self.events(world)), ("not_enriched", [], []))
                self.assertEqual(hold_automatic.due(world.opened), [receipt.id])


class DeclinedImportTests(unittest.TestCase):
    def test_an_import_whose_copy_immich_already_had_in_its_trash_is_declined_without_a_held_alert_and_is_not_sent_again(self):
        for name, change, hold in (("trashed", {"trashed": True}, "declined"), ("offline", {"offline": True}, "unusable")):
            with self.subTest(name):
                world = ManagedWorld(self)
                export = world.create(clock_photo, parts=1)
                data = world.bytes_of(export, NAME)
                asset = FakeAsset(str(uuid.uuid4()), OWNER, data, name=NAME, exif=extract(data, None), **change)
                world.fake.add_asset(asset)
                world.ingest_all(export, (1,))
                with mock.patch.object(managed_ingest.time, "sleep"), mock.patch.object(hold_readback.time, "sleep"):
                    world.finish(export)
                world.opened.expire_all()
                self.assertEqual(world.status(export), ("imported", "done"))
                receipt = world.opened.scalars(select(ManagedImportReceipt)).one()
                self.assertEqual((receipt.state, receipt.metadata_hold, receipt.asset_id, json.loads(receipt.hold_facts)),
                                 ("returned", hold, asset.id, {"kind": name}))
                listed = holds.listing(world.opened, None, None, None, NOW)
                held = world.alert(f"managed:held:{export.id}")
                if name == "trashed":
                    self.assertEqual((listed, held), (([], 0), None))
                else:
                    self.assertEqual([row["hold"] for row in listed[0]], ["unusable"])
                    self.assertIsNotNone(held)
                before, sent = world.files(), len(world.fake.requests())
                with mock.patch.object(hold_readback.time, "sleep"):
                    finish_export.finish_ready(world.opened, world.settings, NOW + 120, world.tools)
                world.opened.expire_all()
                self.assertEqual(world.opened.scalars(select(ManagedImportReceipt.metadata_hold)).one(), hold)
                self.assertEqual([request for request in world.fake.requests()[sent:] if request[0] != "GET"], [])
                self.assertEqual((world.files(), [entry for entry in world.fake.state.assets], asset.trashed), (before, [asset], name == "trashed"))

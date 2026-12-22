import ast
import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

import run
from darkroom import config
from darkroom.domain import enrich_gate, enrichment_command, managed_enrich, managed_metadata, xmp
from darkroom.providers import immich
from darkroom.server import jobs
from darkroom.storage import db, secretbox
from darkroom.storage.models import (Event, ManagedEnrichment, ManagedEnrichmentReceipt, ManagedHoldResolution, ManagedImportIntent, ManagedImportReceipt, Person,
                                     User)
from tests.fakes.immich import FakeAsset, FakeImmich, FakePerson
from tests.privacy import no_leaks
from tests.shared import add_person, migrated_data_dir

OWNER = "11111111-1111-4111-8111-111111111111"
ASSET = "33333333-3333-4333-8333-333333333333"
SECOND = "44444444-4444-4444-8444-444444444444"
KEY = "enrichment-plan-all-key-canary-0123"
SECRET = "k"
EMAIL = "jo@example.test"
NOW = 1_800_000_000.0
DAY = 86_400.0
VENICE = (45.4340123, 12.3388123)
TAKEN = datetime(2021, 3, 4, 4, 6, 7, tzinfo=UTC).timestamp()
CANARY = "an enrichment plan canary description"
DATA = b"generated enrichment plan original bytes"
SHA1 = hashlib.sha1(DATA, usedforsecurity=False).hexdigest()
OTHER_DATA = b"generated second original bytes"
OTHER_SHA1 = hashlib.sha1(OTHER_DATA, usedforsecurity=False).hexdigest()
EMPTY = {"dateTimeOriginal": None, "timeZone": None, "latitude": None, "longitude": None, "description": None}
SIGN_IN = {"OIDC_ISSUER": "https://id.example", "OIDC_CLIENT_ID": "darkroom", "OIDC_ALLOWED_EMAILS": EMAIL}
GOOGLE = xmp.GoogleMetadata(VENICE[0], VENICE[1], TAKEN, CANARY)
WALL_CLOCK = {"ExifIFD:DateTimeOriginal": "2021:03:04 05:06:07"}


def settled(**changes):
    intended = managed_metadata.Intended("single", "IMAGE", TAKEN, 60, "sidecar", VENICE[0], VENICE[1], "sidecar", CANARY, "sidecar", (), None)
    return replace(intended, **changes)


def file_dated(**changes):
    return settled(**({"taken_from": "media", "place_from": "media", "description": None, "description_from": None} | changes))


class FillsTests(unittest.TestCase):
    def test_a_wall_clock_with_no_offset_records_the_offset_fill_that_gaps_cannot_give(self):
        intended = managed_metadata.intend(WALL_CLOCK, GOOGLE, "IMAGE")
        self.assertEqual((intended.taken_from, intended.offset, intended.fills, intended.capture_tag), ("sidecar_offset", 60, ("description", "offset", "place"), True))
        self.assertNotIn(xmp.CREATED, xmp.gaps(WALL_CLOCK, {}, GOOGLE, with_date=True, still=True, corrects=False))

    def test_a_file_with_no_date_fills_the_capture_time_and_says_it_has_no_capture_tag(self):
        intended = managed_metadata.intend({"System:FileModifyDate": "2021:03:04 05:06:07"}, GOOGLE, "IMAGE")
        self.assertEqual((intended.taken_from, intended.fills, intended.capture_tag), ("sidecar", ("capture_time", "description", "place"), False))

    def test_any_date_tag_outside_the_file_system_counts_as_a_capture_tag(self):
        for tags in ({"XMP-photoshop:DateCreated": "2021:03:04"}, {"QuickTime:CreateDate": "2021:03:04 04:06:07"}, {"ICC_Profile:ProfileDateTime": "x"}):
            with self.subTest(tags=tags):
                self.assertTrue(managed_metadata.intend(tags, GOOGLE, "IMAGE").capture_tag)

    def test_a_complete_date_and_a_place_on_the_file_fill_nothing_but_the_description(self):
        tags = {"ExifIFD:DateTimeOriginal": "2021:03:04 05:06:07+01:00", "GPS:GPSLatitude": 1.5, "GPS:GPSLatitudeRef": "N", "GPS:GPSLongitude": 2.5,
                "GPS:GPSLongitudeRef": "E"}
        intended = managed_metadata.intend(tags, GOOGLE, "IMAGE")
        self.assertEqual((intended.taken_from, intended.fills), ("media", ("description",)))

    def test_an_owner_who_drops_the_description_drops_its_fill(self):
        intended = managed_metadata.intend(WALL_CLOCK, GOOGLE, "IMAGE", owner=managed_metadata.OwnerValues(drop_description=True))
        self.assertNotIn("description", intended.fills)

    def test_schema_two_round_trips_and_schema_one_is_still_read_with_no_plan(self):
        intended = managed_metadata.intend(WALL_CLOCK, GOOGLE, "IMAGE")
        raw = managed_metadata.snapshot(intended)
        self.assertEqual(json.loads(raw)["schema"], 2)
        self.assertEqual(managed_metadata.intended_of(raw), intended)
        older = replace(intended, fills=None, capture_tag=None)
        old = managed_metadata.snapshot(older)
        self.assertEqual((json.loads(old)["schema"], set(json.loads(old)) & {"fills", "capture_tag"}), (1, set()))
        self.assertEqual(managed_metadata.intended_of(old), older)

    def test_a_snapshot_whose_fills_cannot_be_read_is_refused(self):
        found = json.loads(managed_metadata.snapshot(managed_metadata.intend(WALL_CLOCK, GOOGLE, "IMAGE")))
        for change in ({"fills": ["place", "description"]}, {"fills": ["rating"]}, {"fills": ["place", "place"]}, {"fills": "place"}, {"capture_tag": 1},
                       {"capture_tag": None}, {"schema": 1}, {"schema": 3}):
            with self.subTest(change=change):
                self.assertIsNone(managed_metadata.intended_of(json.dumps(found | change)))
        del found["fills"]
        self.assertIsNone(managed_metadata.intended_of(json.dumps(found)))


class PlanTests(unittest.TestCase):
    def test_a_duplicate_plans_only_its_fills_and_a_schema_one_duplicate_plans_nothing(self):
        intended = settled(fills=("place",), capture_tag=True)
        self.assertEqual(managed_enrich.plan_of(intended, "not_enriched"), {"place": {"latitude": VENICE[0], "longitude": VENICE[1], "from": "sidecar"}})
        self.assertEqual(managed_enrich.plan_of(settled(), "not_enriched"), {})

    def test_darkrooms_own_upload_plans_its_capture_time_and_place_and_never_its_description(self):
        plan = managed_enrich.plan_of(settled(), "not_settled")
        self.assertEqual(plan, {"capture_time": {"taken": "2021-03-04T05:06:07+01:00", "from": "sidecar", "capture_tag": "unknown"},
                                "place": {"latitude": VENICE[0], "longitude": VENICE[1], "from": "sidecar"}})

    def test_an_offset_nothing_proves_is_never_planned(self):
        unproven = settled(taken_from="google", latitude=None, longitude=None, place_from=None)
        self.assertEqual(managed_enrich.plan_of(unproven, "not_settled"), {})
        self.assertIn("capture_time", managed_enrich.plan_of(settled(taken_from="google"), "not_settled"))
        self.assertNotIn("capture_time", managed_enrich.plan_of(settled(taken_from="google", offset=120), "not_settled"))

    def test_the_offset_fill_carries_the_wall_clock_and_offset_exactly(self):
        intended = managed_metadata.intend(WALL_CLOCK, GOOGLE, "IMAGE")
        plan = managed_enrich.plan_of(intended, "not_enriched")
        self.assertEqual(plan["offset"], {"taken": "2021-03-04T05:06:07+01:00", "from": "sidecar_offset"})
        self.assertEqual(set(plan), {"offset", "place"})

    def test_offsets_at_the_edges_are_planned_with_whole_seconds(self):
        for offset, text in ((-720, "2021-03-03T16:06:07-12:00"), (-30, "2021-03-04T03:36:07-00:30"), (345, "2021-03-04T09:51:07+05:45"),
                             (840, "2021-03-04T18:06:07+14:00"), (0, "2021-03-04T04:06:07+00:00")):
            with self.subTest(offset=offset):
                plan = managed_enrich.plan_of(settled(offset=offset, taken_from="media", taken_utc=TAKEN + 0.75), "not_settled")
                self.assertEqual(plan["capture_time"]["taken"], text)

    def test_a_held_receipt_a_live_photo_half_and_an_unsendable_value_plan_nothing(self):
        self.assertEqual(managed_enrich.plan_of(settled(hold="unknown_offset"), "not_settled"), {})
        self.assertEqual(managed_enrich.plan_of(settled(role="live_still"), "not_settled"), {})
        self.assertEqual(managed_enrich.plan_of(settled(latitude=0.0, longitude=0.0), "not_settled").keys(), {"capture_time"})
        self.assertEqual(managed_enrich.plan_of(settled(description="  ", fills=("description",), capture_tag=True), "not_enriched"), {})
        self.assertEqual(managed_enrich.plan_of(settled(description="a\x01b", fills=("description",), capture_tag=True), "not_enriched"), {})
        self.assertEqual(managed_enrich.plan_of(settled(), "mismatch"), {})

    def test_the_plan_key_follows_the_values(self):
        first = managed_enrich.plan_of(settled(), "not_settled")
        self.assertEqual(managed_enrich.plan_key(first), managed_enrich.plan_key(json.loads(json.dumps(first))))
        self.assertNotEqual(managed_enrich.plan_key(first), managed_enrich.plan_key(managed_enrich.plan_of(settled(latitude=1.0), "not_settled")))


def asset(exif, created="2026-01-01T00:00:00.000Z"):
    info = {"exifInfo": exif} if exif is not None else {}
    return {"fileCreatedAt": created, **info}


class DecideTests(unittest.TestCase):
    PLAN = {"capture_time": {"taken": "2021-03-04T05:06:07+01:00", "from": "sidecar", "capture_tag": "absent"},
            "offset": {"taken": "2021-03-04T05:06:07+01:00", "from": "sidecar_offset"},
            "place": {"latitude": VENICE[0], "longitude": VENICE[1], "from": "sidecar"}, "description": {"text": CANARY, "from": "sidecar"}}

    def codes(self, exif, created="2026-01-01T00:00:00.000Z", plan=None):
        return managed_enrich.decide(plan or self.PLAN, asset(exif, created))

    def test_absent_fields_are_missing(self):
        self.assertEqual(self.codes(EMPTY), {"capture_time": "missing", "offset": "missing", "place": "missing", "description": "missing"})
        self.assertEqual(self.codes(EMPTY | {"latitude": 0, "longitude": 0, "description": " \n"})["place"], "missing")

    def test_a_wall_clock_with_no_zone_is_missing_only_its_offset(self):
        codes = self.codes(EMPTY | {"dateTimeOriginal": "2021-03-04T05:06:07.000Z"})
        self.assertEqual((codes["capture_time"], codes["offset"]), ("missing", "missing"))
        codes = self.codes(EMPTY | {"dateTimeOriginal": "2021-03-04T05:06:08.000Z"})
        self.assertEqual((codes["capture_time"], codes["offset"]), ("ambiguous_date", "ambiguous_date"))

    def test_the_file_time_fallback_is_filled_only_when_the_file_has_no_capture_tag(self):
        fallback = EMPTY | {"dateTimeOriginal": "2021-03-04T04:06:07.500Z"}
        self.assertEqual(self.codes(fallback, "2021-03-04T04:06:07.000Z")["capture_time"], "fallback")
        self.assertEqual(self.codes(fallback, "2021-03-04T04:06:07.000Z")["offset"], "ambiguous_date")
        self.assertEqual(self.codes(fallback, "2021-03-04T04:06:09.000Z")["capture_time"], "ambiguous_date")
        for tag in ("present", "unknown"):
            plan = {"capture_time": self.PLAN["capture_time"] | {"capture_tag": tag}}
            self.assertEqual(self.codes(fallback, "2021-03-04T04:06:07.000Z", plan), {"capture_time": "ambiguous_date"})

    def test_present_values_match_or_differ_and_are_never_missing(self):
        same = {"dateTimeOriginal": "2021-03-04T04:06:07.400Z", "timeZone": "UTC+1", "latitude": VENICE[0] + 5e-6, "longitude": VENICE[1], "description": CANARY + "\r\n"}
        self.assertEqual(set(self.codes(same).values()), {"matches"})
        other = {"dateTimeOriginal": "2021-03-04T04:06:07.000Z", "timeZone": "UTC+2", "latitude": 1.0, "longitude": 2.0, "description": "typed in Immich"}
        self.assertEqual(set(self.codes(other).values()), {"differs"})

    def test_a_field_the_answer_leaves_out_is_not_shown_and_never_missing(self):
        self.assertEqual(set(self.codes({}).values()), {"not_shown"})
        self.assertEqual(set(self.codes(None).values()), {"not_shown"})
        self.assertEqual(self.codes({"dateTimeOriginal": None, "latitude": None})["place"], "not_shown")
        self.assertEqual(self.codes({"dateTimeOriginal": None, "latitude": None})["capture_time"], "not_shown")
        self.assertEqual(self.codes(EMPTY | {"dateTimeOriginal": "yesterday"})["capture_time"], "ambiguous_date")


class World(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        self.fake = FakeImmich([FakePerson("jo", OWNER, "lib-jo", KEY)]).start()
        self.addCleanup(self.fake.stop)
        self.fake.state.admins = ("jo",)
        self.fake.state.key_permissions = {KEY: ("all",)}
        self.values = {"DARKROOM_PHOTOS_ROOT": str(root / "photos"), "DARKROOM_DATA_DIR": str(root / "data"), "DARKROOM_SECRET_KEY": SECRET,
                       "DARKROOM_PUBLIC_URL": "https://d.example", "IMMICH_URL": self.fake.url, "IMMICH_ADMIN_KEY": "admin-key", **SIGN_IN}
        patcher = mock.patch.dict(os.environ, self.values, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        migrated_data_dir(root / "data")
        self.settings = config.load()
        self.engine = db.make_engine(db.database_url(self.settings))
        self.addCleanup(self.engine.dispose)
        with db.session(self.engine) as opened:
            self.person_id = add_person(opened, "jo")
            person = opened.get(Person, self.person_id)
            person.email, person.immich_user_id = EMAIL, OWNER
            opened.add(User(sub="jo-sub", email=EMAIL, email_verified=True, groups="[]", last_seen=NOW))
            opened.flush()
            person.immich_api_key_sealed = secretbox.seal(KEY, SECRET)
            intent = ManagedImportIntent(person_id=self.person_id, kind="backfill", owner_id=OWNER, resource_manifest="{}", created_at=NOW - DAY)
            opened.add(intent)
            opened.flush()
            self.intent_id = intent.id

    def receipt(self, hold="not_settled", outcome="created", intended=None, asset_id=ASSET, sha1=SHA1, key="takeout-entry:1"):
        intended = intended or settled()
        with db.session(self.engine) as opened:
            row = ManagedImportReceipt(intent_id=self.intent_id, resource_key=key, compound_key=key, source_sha1=sha1, expected_bytes=9,
                                       expected_metadata=managed_metadata.snapshot(intended), state="bytes_verified", asset_id=asset_id, upload_outcome=outcome,
                                       verified_sha1=sha1, verified_bytes=9, bytes_verified_at=NOW - DAY, updated_at=NOW - DAY, metadata_hold=hold,
                                       hold_facts=json.dumps({"differs": ["place"]}))
            opened.add(row)
            opened.flush()
            return row.id

    def immich_asset(self, exif=None, asset_id=ASSET, data=DATA, **changes):
        return self.fake.add_asset(FakeAsset(asset_id, OWNER, data, exif=dict(EMPTY if exif is None else exif), **changes))

    def run_once(self, at=NOW, client=True):
        with db.session(self.engine) as opened:
            report = managed_enrich.Report(cancelled=managed_enrich.settle(opened, at))
            if client:
                client = immich.Client.at(self.settings)
                managed_enrich.plan_all(opened, self.settings, managed_enrich.fillable(opened, self.settings, client, at, report), client, at, report)
            return report

    def job(self, at=NOW):
        with db.session(self.engine) as opened:
            return managed_enrich.run(opened, self.settings, at, immich.Client.at(self.settings), pause=lambda _: None)

    def rows(self):
        with db.session(self.engine) as opened:
            return [(row.state, row.receipt_id, json.loads(row.plan), json.loads(row.result or "{}")) for row in
                    opened.execute(select(ManagedEnrichment).order_by(ManagedEnrichment.id)).scalars()]

    def links(self):
        with db.session(self.engine) as opened:
            return [(link.enrichment_id, link.receipt_id) for link in opened.execute(select(ManagedEnrichmentReceipt).order_by(ManagedEnrichmentReceipt.receipt_id)).scalars()]

    def events(self, *kinds):
        with db.session(self.engine) as opened:
            return [(row.type, row.subject, row.detail) for row in opened.query(Event).filter(Event.type.in_(kinds)).order_by(Event.id)]

    def asset_reads(self):
        return [path for method, path in self.fake.requests() if path.startswith("/api/assets/")]

    def assert_only_reads(self):
        self.assertEqual({method for method, _ in self.fake.requests()} - {"GET"}, set())
        self.assertEqual(self.fake.updates(), [])


class PlanningTests(World):
    def test_darkrooms_own_upload_that_immich_shows_without_a_place_or_time_is_planned_by_reading_only(self):
        self.immich_asset()
        receipt_id = self.receipt()
        report = self.run_once()
        self.assertEqual((report.planned, report.reads), (1, 1))
        [(state, linked, plan, result)] = self.rows()
        self.assertEqual((state, linked, set(plan)), ("planned", receipt_id, {"capture_time", "place"}))
        self.assertEqual(result, {"fields": {"capture_time": "missing", "place": "missing"}})
        self.assertEqual(self.links(), [(1, receipt_id)])
        self.assertEqual(self.events(managed_enrich.PLANNED_EVENT), [("enrichment_planned", "enrichment 1", "capture_time,place")])
        self.assert_only_reads()
        with db.session(self.engine) as opened:
            row = opened.get(ManagedEnrichment, 1)
            self.assertEqual((row.asset_id, row.sha1, row.owner_id, row.hold, row.source_key, row.send_attempts), (ASSET, SHA1, OWNER, "not_settled", "takeout-entry:1", 0))
            self.assertIsNone(row.before_snapshot)
            self.assertEqual(json.loads(row.seen_snapshot)["exif"], EMPTY)
            receipt = opened.get(ManagedImportReceipt, receipt_id)
            self.assertEqual((receipt.state, receipt.metadata_hold), ("bytes_verified", "not_settled"))

    def test_a_second_run_plans_nothing_again_and_reads_nothing(self):
        self.immich_asset()
        self.receipt()
        self.run_once()
        reads = len(self.asset_reads())
        report = self.run_once(NOW + 300)
        self.assertEqual((report.planned, report.reads, len(self.rows()), len(self.asset_reads())), (0, 0, 1, reads))

    def test_a_duplicate_plans_its_schema_two_fills(self):
        self.immich_asset()
        receipt_id = self.receipt("not_enriched", "duplicate", managed_metadata.intend(WALL_CLOCK, GOOGLE, "IMAGE"))
        self.run_once()
        [(state, linked, plan, result)] = self.rows()
        self.assertEqual((state, linked, set(plan)), ("planned", receipt_id, {"offset", "place"}))
        self.assertEqual(result["fields"], {"offset": "missing", "place": "missing"})

    def test_a_schema_one_duplicate_and_a_mismatch_are_not_planned_or_read(self):
        self.immich_asset()
        self.receipt("not_enriched", "duplicate")
        self.receipt("mismatch", "created", key="takeout-entry:2")
        self.receipt("mismatch", "duplicate", key="takeout-entry:3")
        self.receipt("not_enriched", "created", settled(fills=("place",), capture_tag=True), key="takeout-entry:4")
        self.assertEqual((self.run_once().reads, self.rows(), self.asset_reads()), (0, [], []))

    def test_a_duplicate_held_not_settled_is_planned_for_its_time_and_place_only_as_an_upload_is(self):
        self.immich_asset()
        receipt_id = self.receipt("not_settled", "duplicate", file_dated())
        report = self.run_once()
        self.assertEqual((report.planned, report.reads), (1, 1))
        [(state, linked, plan, result)] = self.rows()
        self.assertEqual((state, linked, set(plan)), ("planned", receipt_id, {"capture_time", "place"}))
        self.assertEqual(result, {"fields": {"capture_time": "missing", "place": "missing"}})
        self.assert_only_reads()

    def test_a_live_photo_half_that_immich_already_had_is_never_planned_or_read(self):
        self.immich_asset()
        self.receipt("not_settled", "duplicate", file_dated(role="live_still"))
        half = self.receipt("not_settled", "duplicate", file_dated(role="live_video", kind="VIDEO"), key="takeout-entry:2")
        with db.session(self.engine) as opened:
            opened.get(ManagedImportReceipt, half).compound_key = "backfill-live:2"
        self.assertEqual((self.run_once().reads, self.rows(), self.asset_reads()), (0, [], []))

    def test_present_values_end_as_nothing_to_fill(self):
        self.immich_asset({"dateTimeOriginal": "2021-03-04T04:06:07.000Z", "timeZone": "UTC+1", "latitude": 1.0, "longitude": 2.0, "description": None})
        self.receipt()
        report = self.run_once()
        self.assertEqual((report.nothing_to_fill, report.planned), (1, 0))
        self.assertEqual(self.rows()[0][0], "nothing_to_fill")
        self.assertEqual(self.rows()[0][3], {"fields": {"capture_time": "matches", "place": "differs"}})
        self.assertEqual(self.events(managed_enrich.PLANNED_EVENT), [])

    def test_an_asset_that_is_not_the_persons_available_single_photo_is_refused(self):
        cases = ({"trashed": True}, {"offline": True}, {"library_id": "lib-jo"}, {"live_video_id": SECOND}, {"visibility": "archive"}, {"kind": "VIDEO"})
        for number, changes in enumerate(cases):
            with self.subTest(changes=changes):
                asset_id = f"{number + 5:x}{ASSET[1:]}"
                self.immich_asset(asset_id=asset_id, **changes)
                self.receipt(asset_id=asset_id, key=f"takeout-entry:{number + 10}")
        self.immich_asset(asset_id=SECOND, data=b"other bytes")
        self.receipt(asset_id=SECOND, key="takeout-entry:99")
        self.receipt(asset_id="not-an-asset-id", key="takeout-entry:98")
        self.run_once()
        found = sorted(result["row"] for state, _, _, result in self.rows() if state == "refused")
        self.assertEqual(found, sorted(["trashed", "offline", "external", "compound", "compound", "unusable", "other_bytes", "unusable"]))
        self.assertEqual(len(self.events(managed_enrich.REFUSED_EVENT)), 8)
        self.assert_only_reads()

    def test_a_receipt_being_decided_or_not_held_is_left_alone(self):
        self.immich_asset()
        receipt_id = self.receipt()
        with db.session(self.engine) as opened:
            opened.add(ManagedHoldResolution(receipt_id=receipt_id, hold="not_settled", action="accept", state="recorded", decided_at=NOW))
        self.assertEqual((self.run_once().reads, self.rows()), (0, []))

    def test_two_receipts_with_the_same_plan_share_one_row_and_one_read(self):
        self.immich_asset()
        first = self.receipt()
        second = self.receipt(key="takeout-entry:2")
        report = self.run_once()
        self.assertEqual((report.planned, report.linked, report.reads), (1, 1, 1))
        self.assertEqual(self.links(), [(1, first), (1, second)])

    def test_a_person_turned_off_or_paused_or_without_a_key_is_never_read(self):
        self.immich_asset()
        self.receipt()
        with db.session(self.engine) as opened:
            opened.get(Person, self.person_id).managed_enrichment = "paused"
        self.assertEqual((self.job().reads, self.fake.requests()), (0, []))
        with db.session(self.engine) as opened:
            opened.get(Person, self.person_id).managed_enrichment = None
            opened.get(Person, self.person_id).immich_api_key_sealed = None
        self.assertEqual((self.job().reads, self.fake.requests()), (0, []))
        with db.session(self.engine) as opened:
            opened.get(Person, self.person_id).immich_api_key_sealed = secretbox.seal(KEY, SECRET)
            enrich_gate.turn_off(opened, opened.get(Person, self.person_id), NOW, "test")
        self.assertEqual((self.job().reads, self.fake.requests(), self.rows()), (0, [], []))

    def test_no_immich_address_settles_but_plans_nothing(self):
        self.receipt()
        self.assertEqual(self.run_once(client=False).reads, 0)
        self.assertEqual(self.rows(), [])

    def test_an_immich_that_fails_stops_the_persons_planning_and_keeps_nothing(self):
        self.receipt()
        self.fake.stop()
        report = self.run_once()
        self.assertEqual((report.unreachable, self.rows()), (1, []))

    def test_no_value_reaches_the_events_the_logs_or_the_status(self):
        self.immich_asset()
        self.receipt("not_enriched", "duplicate", managed_metadata.intend(WALL_CLOCK, GOOGLE, "IMAGE"))
        with no_leaks(self, CANARY, KEY, "45.4340123", "2021-03-04T05:06:07"):
            jobs.plan_enrichment(self.settings, self.engine, NOW)
            with db.session(self.engine) as opened:
                print("\n".join(enrichment_command.status_lines(opened)))
                print(self.events(managed_enrich.PLANNED_EVENT))


class SettleTests(World):
    def planned(self):
        self.immich_asset()
        receipt_id = self.receipt()
        self.run_once()
        self.assertEqual(self.rows()[0][0], "planned")
        return receipt_id

    def test_turning_off_cancels_planned_rows_in_the_same_transaction_and_turning_on_plans_again(self):
        receipt_id = self.planned()
        with db.session(self.engine) as opened:
            enrich_gate.turn_off(opened, opened.get(Person, self.person_id), NOW, "test")
        self.assertEqual([(state, result) for state, _, _, result in self.rows()], [("cancelled", {"row": "turned_off"})])
        with db.session(self.engine) as opened:
            enrich_gate.turn_on(opened, opened.get(Person, self.person_id), NOW + 1, "test")
        self.run_once(NOW + 2)
        self.assertEqual([(state, linked) for state, linked, _, _ in self.rows()], [("cancelled", receipt_id), ("planned", receipt_id)])

    def test_a_planned_row_whose_receipt_was_accepted_or_changed_is_cancelled_by_the_settle(self):
        receipt_id = self.planned()
        with db.session(self.engine) as opened:
            opened.get(ManagedImportReceipt, receipt_id).metadata_hold = None
        self.assertEqual(self.run_once(NOW + 300).cancelled, 1)
        self.assertEqual(self.rows()[0][3], {"row": "receipt_changed"})

    def test_a_planned_row_stays_while_one_linked_receipt_is_still_held_and_while_the_person_is_paused(self):
        first = self.planned()
        self.receipt(key="takeout-entry:2")
        self.run_once(NOW + 1)
        with db.session(self.engine) as opened:
            opened.get(ManagedImportReceipt, first).metadata_hold = None
            opened.get(Person, self.person_id).managed_enrichment = "paused"
        self.assertEqual(self.run_once(NOW + 300).cancelled, 0)
        self.assertEqual(self.rows()[0][0], "planned")

    def test_a_person_whose_immich_user_changed_has_their_planned_rows_cancelled(self):
        self.planned()
        with db.session(self.engine) as opened:
            row = opened.get(ManagedEnrichment, 1)
            row.owner_id = "55555555-5555-4555-8555-555555555555"
        self.assertEqual(self.run_once(NOW + 300).cancelled, 1)
        self.assertEqual(self.rows()[0][3], {"row": "not_authorized"})


class JournalTests(World):
    def row(self, receipt_id, state="planned", key="a" * 64, **values):
        return ManagedEnrichment(person_id=self.person_id, owner_id=OWNER, asset_id=ASSET, sha1=SHA1, source_kind="receipt", receipt_id=receipt_id,
                                 source_key="takeout-entry:1", hold="not_settled", plan="{\"place\": {}}", plan_key=key, state=state, planned_at=NOW, updated_at=NOW,
                                 **values)

    def refused(self, *rows):
        with self.assertRaises(IntegrityError), db.session(self.engine) as opened:
            for row in rows:
                opened.add(row)
                opened.flush()

    def test_one_open_row_per_asset_version_and_one_kept_row_per_plan(self):
        receipt_id = self.receipt()
        self.refused(self.row(receipt_id), self.row(receipt_id, key="b" * 64))
        self.refused(self.row(receipt_id, "nothing_to_fill"), self.row(receipt_id, "refused"))
        with db.session(self.engine) as opened:
            for row in (self.row(receipt_id, "cancelled"), self.row(receipt_id, "cancelled"), self.row(receipt_id), self.row(receipt_id, "nothing_to_fill", "b" * 64)):
                opened.add(row)
                opened.flush()

    def test_no_row_is_ever_sent_without_its_baseline_and_states_are_fixed(self):
        receipt_id = self.receipt()
        for state in ("outcome_unknown", "written", "verified", "mismatch", "conflict"):
            with self.subTest(state=state):
                self.refused(self.row(receipt_id, state))
                self.refused(self.row(receipt_id, state, before_snapshot="{}", written_fields="[]"))
        self.refused(self.row(receipt_id, "maybe"))
        self.refused(self.row(receipt_id, send_attempts=4))
        with db.session(self.engine) as opened:
            opened.add(self.row(receipt_id, "outcome_unknown", before_snapshot="{}", written_fields="[\"place\"]", send_attempts=1))


class StatusTests(World):
    def test_status_counts_plans_and_fields_only(self):
        self.immich_asset()
        self.receipt()
        self.run_once()
        code, out = self.call("status")
        self.assertEqual(code, 0)
        self.assertIn("Enrichment plans: planned 1, outcome_unknown 0", out)
        self.assertIn("Fields planned to fill: capture_time 1, offset 0, place 1", out)
        self.assertIn("Enrichment fills: planned 1, sent 0, verified 0, refused 0, failed 0, waiting for a read 0", out)
        self.assertIn(managed_enrich.WHAT_IT_SENDS, out)

    def call(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = run.main(["enrichment", *args])
        return code, out.getvalue()


class JobTests(World):
    def test_the_scheduled_job_plans_and_is_never_offered_to_an_assistant(self):
        scheduler = jobs.build(self.settings, self.engine, NOW)
        self.assertIn(jobs.ENRICH_JOB, scheduler.jobs)
        self.immich_asset()
        self.receipt()
        with contextlib.redirect_stderr(io.StringIO()):
            report = jobs.plan_enrichment(self.settings, self.engine, NOW)
        self.assertEqual((report.planned, report.sent, report.verified), (1, 1, 1))
        self.assertEqual([asset_id for asset_id, _ in self.fake.updates()], [ASSET])


PLANNING = ("plan_all", "plan_person", "look", "record", "link_to_kept", "candidates_of", "blocked", "settle", "decide", "code_of", "date_code", "plan_of",
            "entry_of", "reader_of", "planned_for", "has_work", "fillable", "key_may_fill")
SEND_PATH = ("send_one", "read_back", "recover", "claim", "hand_back", "finish_all", "send_all", "key_of", "still_linked", "receipts_of", "enricher_of", "owner_changed")
WRITES = frozenset({"EnrichReader", "fill", "update_asset", "upload", "transfer_trash", "trash_asset", "open", "call", "enriching"})
ALLOWED_WRITES = {"enricher_of": frozenset({"EnrichReader"}), "send_one": frozenset({"fill", "EnrichReader"})}


class ReadsOnlyTests(unittest.TestCase):
    def test_the_planner_builds_no_enrich_reader_and_calls_nothing_that_writes_to_immich(self):
        tree = ast.parse(Path(managed_enrich.__file__).read_text())
        functions = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
        self.assertEqual(set(PLANNING + SEND_PATH) - functions, set())
        self.assertEqual(set(ALLOWED_WRITES) & set(PLANNING), set())
        for node in tree.body:
            name = getattr(node, "name", None)
            names = {found.attr if isinstance(found, ast.Attribute) else found.id for found in ast.walk(node) if isinstance(found, ast.Attribute | ast.Name)}
            with self.subTest(name=name):
                self.assertEqual(names & WRITES - ALLOWED_WRITES.get(name or "", frozenset()), set())
        readers = [node for node in ast.walk(tree) if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "ManagedReader"]
        self.assertEqual(len(readers), 1)
        self.assertEqual({(word.arg, ast.literal_eval(word.value)) for word in readers[0].keywords}, {("access", "read_or_import")})

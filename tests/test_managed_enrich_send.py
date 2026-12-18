import ast
import base64
import contextlib
import dataclasses
import hashlib
import io
import json
from pathlib import Path
from unittest import mock

from sqlalchemy import select

import run
from darkroom.domain import alerts, enrich_gate, enrichment_command, hold_automatic, hold_resolutions, managed_enrich, managed_metadata
from darkroom.domain.ingest import hold_readback
from darkroom.server import jobs
from darkroom.providers import immich
from darkroom.storage import db
from darkroom.storage.models import Alert, ManagedEnrichment, ManagedEnrichmentReceipt, ManagedHoldResolution, ManagedImportReceipt, Person, RunRequest, User
from tests.privacy import no_leaks
from tests.test_managed_enrich_plan import ASSET, CANARY, DATA, DAY, EMPTY, KEY, NOW, OTHER_DATA, OTHER_SHA1, OWNER, SECOND, SHA1, TAKEN, VENICE, World, settled

TAKEN_TEXT = "2021-03-04T05:06:07+01:00"
FILLED = {"dateTimeOriginal": TAKEN_TEXT, "latitude": VENICE[0], "longitude": VENICE[1]}
THIRD = "66666666-6666-4666-8666-666666666666"
EDGE_OFFSETS = ((-720, "2021-03-03T16:06:07-12:00"), (-30, "2021-03-04T03:36:07-00:30"), (345, "2021-03-04T09:51:07+05:45"),
                (840, "2021-03-04T18:06:07+14:00"), (0, "2021-03-04T04:06:07+00:00"))
ALLOWED = {("GET", "/api/users/me"), ("GET", "/api/api-keys/me"), ("GET", f"/api/assets/{ASSET}"), ("GET", f"/api/assets/{SECOND}"),
           ("GET", f"/api/assets/{THIRD}"), ("PUT", f"/api/assets/{ASSET}"), ("PUT", f"/api/assets/{SECOND}"), ("PUT", f"/api/assets/{THIRD}")}


class Crash(BaseException):
    pass


class Ticks:
    def __init__(self, *values):
        self.values = list(values)

    def __call__(self):
        return self.values.pop(0) if len(self.values) > 1 else self.values[0]


class SendWorld(World):
    def setUp(self):
        super().setUp()
        self.fake.state.key_permissions = {KEY: ("all",)}
        self.pauses = []

    def send(self, at=NOW, clock=None):
        with db.session(self.engine) as opened:
            return managed_enrich.run(opened, self.settings, at, immich.Client.at(self.settings), pause=self.pauses.append,
                                      **({} if clock is None else {"clock": clock}))

    def row(self, row_id=1):
        with db.session(self.engine) as opened:
            row = opened.get(ManagedEnrichment, row_id)
            return {"state": row.state, "attempts": row.send_attempts, "written": json.loads(row.written_fields or "null"),
                    "before": json.loads(row.before_snapshot or "null"), "after": json.loads(row.after_snapshot or "null"),
                    "result": json.loads(row.result or "null"), "retry_after": row.retry_after, "lease": row.send_lease_until}

    def rechecks(self):
        with db.session(self.engine) as opened:
            return [(row.receipt_id, row.hold, row.action, row.state, row.decided_by_person_id) for row in
                    opened.execute(select(ManagedHoldResolution).order_by(ManagedHoldResolution.id)).scalars()]

    def handed(self):
        with db.session(self.engine) as opened:
            return [(link.receipt_id, link.handed_back_at) for link in opened.execute(select(ManagedEnrichmentReceipt).order_by(ManagedEnrichmentReceipt.receipt_id)).scalars()]

    def enrichment_state(self):
        with db.session(self.engine) as opened:
            return opened.get(Person, self.person_id).managed_enrichment

    def open_alerts(self):
        with db.session(self.engine) as opened:
            return [row.key for row in opened.execute(select(Alert).where(Alert.closed.is_(None)).order_by(Alert.id)).scalars()]

    def puts(self):
        return [path for method, path in self.fake.requests() if method != "GET"]

    def assert_allowed_only(self):
        self.assertEqual(set(self.fake.requests()) - ALLOWED, set())

    def end_sign_in(self, how):
        with db.session(self.engine) as opened:
            user = opened.execute(select(User)).scalar_one()
            if how == "ended":
                user.access_ended_at = NOW + 100
            elif how == "refused":
                user.access_refused_at = NOW + 100
            else:
                opened.delete(user)


class FillTests(SendWorld):
    def test_darkrooms_own_upload_gets_one_put_with_only_its_missing_time_and_place_read_back_and_handed_back(self):
        self.immich_asset()
        receipt_id = self.receipt()
        report = self.send()
        self.assertEqual((report.planned, report.sent, report.verified, report.handed_back), (1, 1, 1, 1))
        self.assertEqual(self.fake.updates(), [(ASSET, FILLED)])
        found = self.row()
        self.assertEqual((found["state"], found["attempts"], found["written"]), ("verified", 1, ["capture_time", "place"]))
        self.assertEqual(found["before"]["exif"], EMPTY)
        self.assertEqual((found["after"]["exif"]["latitude"], found["after"]["exif"]["timeZone"]), (VENICE[0], "UTC+01:00"))
        self.assertEqual(found["result"], {"row": "verified", "fields": {"capture_time": "matches", "place": "matches"}})
        self.assertEqual(self.rechecks(), [(receipt_id, "not_settled", "recheck", "recorded", None)])
        self.assertEqual(self.handed(), [(receipt_id, NOW)])
        with db.session(self.engine) as opened:
            self.assertEqual(hold_resolutions.due(opened), [1])
            self.assertEqual(opened.execute(select(RunRequest.kind, RunRequest.item_id)).all(), [("hold", receipt_id)])
            receipt = opened.get(ManagedImportReceipt, receipt_id)
            self.assertEqual((receipt.state, receipt.metadata_hold), ("bytes_verified", "not_settled"))
        self.assertEqual([kind for kind, _, _ in self.events(managed_enrich.WRITTEN_EVENT, managed_enrich.VERIFIED_EVENT, managed_enrich.HANDED_BACK_EVENT)],
                         ["enrichment_written", "enrichment_verified", "enrichment_handed_back"])
        self.assert_allowed_only()

    def test_running_again_sends_nothing_and_hands_back_nothing_again(self):
        self.immich_asset()
        self.receipt()
        self.send()
        requests = len(self.fake.requests())
        report = self.send(NOW + 300)
        self.assertEqual((report.sent, report.handed_back, report.reads), (0, 0, 0))
        self.assertEqual((len(self.fake.updates()), len(self.rechecks()), len(self.fake.requests())), (1, 1, requests))

    def test_a_field_filled_in_immich_after_planning_is_left_and_only_the_missing_one_is_sent(self):
        asset = self.immich_asset()
        self.receipt()
        self.run_once()
        asset.exif = EMPTY | {"latitude": 1.5, "longitude": 2.5}
        self.send(NOW + 300)
        self.assertEqual(self.fake.updates(), [(ASSET, {"dateTimeOriginal": TAKEN_TEXT})])
        self.assertEqual((self.row()["state"], self.row()["written"]), ("verified", ["capture_time"]))
        self.assertEqual((asset.exif["latitude"], asset.exif["longitude"]), (1.5, 2.5))

    def test_every_planned_field_present_by_the_send_puts_nothing(self):
        asset = self.immich_asset()
        receipt_id = self.receipt()
        self.run_once()
        asset.exif = {"dateTimeOriginal": "2021-03-04T04:06:07.000Z", "timeZone": "UTC+1", "latitude": VENICE[0], "longitude": VENICE[1], "description": None}
        self.send(NOW + 300)
        self.assertEqual((self.puts(), self.row()["state"]), ([], "nothing_to_fill"))
        self.assertEqual(self.rechecks(), [(receipt_id, "not_settled", "recheck", "recorded", None)])

    def test_a_value_entered_in_immich_between_the_fresh_read_and_the_put_is_never_overwritten(self):
        asset = self.immich_asset()
        self.receipt()
        self.run_once()
        calls = []

        def entered(*_):
            calls.append(1)
            if len(calls) == 2:
                asset.exif = EMPTY | {"latitude": 1.5, "longitude": 2.5}

        with mock.patch.object(immich.EnrichReader, "check_access", side_effect=entered, autospec=True):
            self.send(NOW + 300)
        self.assertEqual(self.puts(), [])
        self.assertEqual((self.row()["state"], self.row()["attempts"], self.row()["before"]), ("planned", 0, None))
        self.assertEqual((asset.exif["latitude"], asset.exif["longitude"]), (1.5, 2.5))

    def test_a_description_is_never_planned_or_sent(self):
        self.immich_asset()
        self.receipt("not_enriched", "duplicate", settled(fills=("description",), capture_tag=True))
        self.send()
        self.assertEqual((self.rows(), self.puts()), ([], []))

    def test_an_older_plan_that_holds_only_a_description_is_refused_without_a_put(self):
        self.immich_asset()
        receipt_id = self.receipt("not_enriched", "duplicate", settled(fills=("description",), capture_tag=True))
        plan = {"description": {"text": CANARY, "from": "sidecar"}}
        with db.session(self.engine) as opened:
            row = ManagedEnrichment(person_id=self.person_id, owner_id=OWNER, asset_id=ASSET, sha1=SHA1, source_kind="receipt", receipt_id=receipt_id,
                                    source_key="takeout-entry:1", hold="not_enriched", plan=json.dumps(plan), plan_key=managed_enrich.plan_key(plan),
                                    state="planned", result=json.dumps({"fields": {"description": "missing"}}), planned_at=NOW, updated_at=NOW)
            opened.add(row)
            opened.flush()
            opened.add(ManagedEnrichmentReceipt(enrichment_id=row.id, receipt_id=receipt_id, linked_at=NOW))
        self.send()
        self.assertEqual((self.row()["state"], self.row()["result"], self.puts()), ("refused", {"row": "not_sent_field"}, []))

    def test_the_file_time_fallback_is_filled_only_because_the_planner_says_the_file_has_no_capture_tag(self):
        self.immich_asset(EMPTY | {"dateTimeOriginal": "2021-03-04T04:06:07.000Z"}, file_created_at="2021-03-04T04:06:07.400Z")
        self.receipt(intended=settled(capture_tag=False, latitude=None, longitude=None, place_from=None, offset=0, taken_from="sidecar"))
        self.send()
        self.assertEqual(self.fake.updates(), [(ASSET, {"dateTimeOriginal": "2021-03-04T04:06:07+00:00"})])
        self.assertEqual(self.row()["state"], "verified")

    def test_a_person_paused_or_not_opted_in_gets_no_put(self):
        self.immich_asset()
        self.receipt()
        self.run_once()
        with db.session(self.engine) as opened:
            opened.get(Person, self.person_id).managed_enrichment = "paused"
        self.send(NOW + 300)
        self.assertEqual((self.puts(), self.row()["state"]), ([], "planned"))
        with db.session(self.engine) as opened:
            enrich_gate.opt_out(opened, self.settings, opened.get(Person, self.person_id), NOW + 400, "test")
        self.send(NOW + 600)
        self.assertEqual((self.puts(), self.row()["state"]), ([], "cancelled"))

    def test_a_person_whose_sign_in_ended_gets_no_put_and_no_read_before_the_sweep_erases_their_key(self):
        for how in ("ended", "refused", "removed"):
            with self.subTest(how=how):
                self.setUp()
                self.immich_asset()
                self.receipt()
                self.run_once()
                self.end_sign_in(how)
                seen = len(self.fake.requests())
                report = self.send(NOW + 300)
                self.assertEqual((self.fake.requests()[seen:], report.sent, report.reads, report.unreachable), ([], 0, 0, 0))
                self.assertEqual((self.puts(), self.row()["state"], self.row()["attempts"], self.enrichment_state()), ([], "planned", 0, "on"))
                with db.session(self.engine) as opened:
                    self.assertEqual(enrich_gate.sweep_keys(opened, self.settings, NOW + 400), 1)
                self.assertEqual((self.row()["state"], self.row()["result"]), ("cancelled", {"row": "sign_in_ended"}))

    def test_a_sign_in_ended_with_a_send_left_unsettled_reads_nothing_with_the_key(self):
        for left, crashing in (("outcome_unknown", (immich.Client, "update_asset")), ("written", (managed_enrich, "read_back"))):
            with self.subTest(left=left):
                self.setUp()
                self.immich_asset()
                self.receipt()
                with mock.patch.object(*crashing, side_effect=Crash), self.assertRaises(Crash):
                    self.send()
                self.end_sign_in("ended")
                seen, updates = len(self.fake.requests()), len(self.fake.updates())
                report = self.send(NOW + 1000)
                self.assertEqual((self.fake.requests()[seen:], len(self.fake.updates()), report.recovered, report.verified), ([], updates, 0, 0))
                self.assertEqual((self.row()["state"], self.rechecks()), (left, []))

    def test_a_sign_in_that_ends_just_before_the_claim_sends_nothing(self):
        self.immich_asset()
        self.receipt()
        self.run_once()
        real = immich.EnrichReader.check_access
        calls = []

        def ending(reader):
            calls.append(1)
            if len(calls) == 2:
                self.end_sign_in("ended")
            return real(reader)

        with mock.patch.object(immich.EnrichReader, "check_access", ending):
            self.send(NOW + 300)
        self.assertEqual(len(calls), 2)
        self.assertEqual((self.puts(), self.row()["state"], self.row()["attempts"], self.row()["before"]), ([], "planned", 0, None))

    def test_every_edge_offset_is_sent_and_read_back_with_its_instant_and_offset(self):
        for offset, text in EDGE_OFFSETS:
            for shown in ("nothing", "its_wall_clock"):
                with self.subTest(offset=offset, shown=shown):
                    self.setUp()
                    self.immich_asset(EMPTY | ({"dateTimeOriginal": text[:19] + ".000Z"} if shown == "its_wall_clock" else {}))
                    self.receipt(intended=settled(offset=offset, taken_from="media"))
                    report = self.send()
                    self.assertEqual(self.fake.updates(), [(ASSET, FILLED | {"dateTimeOriginal": text})])
                    found = self.row()
                    self.assertEqual((report.verified, found["state"], found["result"]["fields"]["capture_time"]), (1, "verified", "matches"))
                    self.assertEqual(found["after"]["exif"]["timeZone"], f"UTC{text[19:]}")
                    self.assertEqual(managed_enrich.shown_instant(found["after"]["exif"]["dateTimeOriginal"]).timestamp(), TAKEN)

    def test_one_photo_at_a_time_and_no_more_than_the_run_allows(self):
        for number, (asset_id, data) in enumerate(((ASSET, DATA), (SECOND, OTHER_DATA))):
            self.immich_asset(asset_id=asset_id, data=data)
            self.receipt(asset_id=asset_id, sha1=SHA1 if number == 0 else OTHER_SHA1, key=f"takeout-entry:{number + 1}")
        self.run_once()
        with db.session(self.engine) as opened:
            report = managed_enrich.Report()
            managed_enrich.send_all(opened, self.settings, immich.Client.at(self.settings), NOW + 300, report, self.pauses.append, lambda: 0.0, budget=1)
        self.assertEqual([asset_id for asset_id, _ in self.fake.updates()], [ASSET])
        self.assertEqual(self.send(NOW + 600).sent, 1)
        puts = [index for index, (method, _) in enumerate(self.fake.requests()) if method == "PUT"]
        reads_between = [path for method, path in self.fake.requests()[puts[0] + 1:puts[1]] if path == f"/api/assets/{ASSET}"]
        self.assertTrue(reads_between)


class ReadBackTests(SendWorld):
    def test_a_read_back_with_another_zone_keeps_the_hold_and_opens_the_breaker(self):
        self.fake.state.wrong_zone = True
        self.immich_asset()
        receipt_id = self.receipt()
        self.immich_asset(asset_id=SECOND, data=OTHER_DATA)
        self.receipt(asset_id=SECOND, sha1=OTHER_SHA1, key="takeout-entry:2")
        report = self.send()
        self.assertEqual((report.sent, report.verified, report.failed, report.paused), (1, 0, 1, 1))
        self.assertEqual(self.row()["state"], "mismatch")
        self.assertEqual(self.row()["result"]["fields"]["capture_time"], "differs")
        self.assertEqual(len(self.pauses), managed_enrich.READ_BACK_POLLS - 1)
        self.assertEqual((self.rechecks(), self.handed()[0]), ([], (receipt_id, None)))
        self.assertEqual(self.enrichment_state(), "paused")
        self.assertIn(f"enrich:paused:{self.person_id}", self.open_alerts())
        self.assertEqual(self.row(2)["state"], "planned")
        self.send(NOW + 300)
        self.assertEqual(len(self.fake.updates()), 1)

    def test_an_ignored_write_is_a_mismatch(self):
        self.fake.state.ignore_updates = True
        self.immich_asset()
        self.receipt()
        self.send()
        self.assertEqual((self.row()["state"], self.rechecks(), self.enrichment_state()), ("mismatch", [], "paused"))

    def test_a_field_not_sent_that_changed_is_collateral_and_never_verified(self):
        asset = self.immich_asset()
        self.receipt()

        def change_after_the_put(method, path, slug):
            if method == "GET" and self.fake.updates():
                asset.exif = dict(asset.exif) | {"description": "changed by someone"}
            return None

        self.fake.state.intercept = change_after_the_put
        self.send()
        found = self.row()
        self.assertEqual((found["state"], found["result"]["row"], found["result"]["changed"]), ("conflict", "collateral", ["description"]))
        self.assertEqual((self.rechecks(), self.enrichment_state()), ([], "paused"))

    def test_a_read_back_that_cannot_be_made_keeps_the_row_written_pauses_and_is_finished_on_a_later_run(self):
        self.immich_asset()
        receipt_id = self.receipt()
        self.fake.state.intercept = lambda method, path, slug: 500 if method == "GET" and path.startswith("/api/assets/") and self.fake.updates() else None
        self.send()
        self.assertEqual((self.row()["state"], self.rechecks(), self.enrichment_state()), ("written", [], "paused"))
        self.fake.state.intercept = None
        report = self.send(NOW + 300)
        self.assertEqual((report.verified, self.row()["state"], len(self.fake.updates())), (1, "verified", 1))
        self.assertEqual(self.rechecks(), [(receipt_id, "not_settled", "recheck", "recorded", None)])

    def test_resume_lets_the_next_photo_go(self):
        self.fake.state.ignore_updates = True
        self.immich_asset()
        self.receipt()
        self.immich_asset(asset_id=SECOND, data=OTHER_DATA)
        self.receipt(asset_id=SECOND, sha1=OTHER_SHA1, key="takeout-entry:2")
        self.send()
        self.fake.state.ignore_updates = False
        code, out = StatusCall.call(self, "resume", "--person", "jo")
        self.assertEqual(code, 0)
        self.assertIn("enrichment resumed", out)
        self.assertEqual((self.enrichment_state(), self.open_alerts()), ("on", []))
        self.assertEqual(self.send(NOW + 300).verified, 1)
        self.assertEqual(StatusCall.call(self, "resume", "--person", "jo")[1].strip(), "Enrichment was not paused for this person; nothing was changed.")


class RefusalTests(SendWorld):
    def test_a_key_that_may_not_update_is_refused_once_and_pauses(self):
        self.fake.state.key_permissions = {KEY: ("asset.read",)}
        self.immich_asset()
        self.receipt()
        self.send()
        self.assertEqual((self.row()["state"], self.row()["result"], self.enrichment_state()), ("refused", {"row": "refused:403"}, "paused"))
        self.assertEqual(self.fake.updates(), [])

    def test_three_refused_puts_in_a_row_pause_the_person(self):
        for number, asset_id in enumerate((ASSET, SECOND, THIRD)):
            data = bytes([number]) + DATA
            self.immich_asset(asset_id=asset_id, data=data)
            self.receipt(asset_id=asset_id, sha1=hashlib.sha1(data, usedforsecurity=False).hexdigest(), key=f"takeout-entry:{number + 1}")
        self.fake.state.intercept = lambda method, path, slug: 400 if method == "PUT" else None
        report = self.send()
        self.assertEqual([self.row(number)["state"] for number in (1, 2, 3)], ["refused", "refused", "refused"])
        self.assertEqual((report.failed, self.enrichment_state()), (3, "paused"))
        self.assertEqual(self.events(managed_enrich.PAUSED_EVENT), [("enrichment_paused", "jo", "repeated_failures")])

    def test_a_trashed_asset_is_refused_without_a_put(self):
        asset = self.immich_asset()
        self.receipt()
        self.run_once()
        asset.trashed = True
        self.send(NOW + 300)
        self.assertEqual((self.row()["state"], self.row()["result"], self.puts()), ("refused", {"row": "trashed"}, []))


class CrashTests(SendWorld):
    def test_a_crash_after_the_claim_and_before_the_put_is_found_unapplied_and_sent_once(self):
        self.immich_asset()
        self.receipt()
        with mock.patch.object(immich.Client, "update_asset", side_effect=Crash), self.assertRaises(Crash):
            self.send()
        found = self.row()
        self.assertEqual((found["state"], found["attempts"], found["written"], found["lease"]), ("outcome_unknown", 1, ["capture_time", "place"], NOW + 600))
        self.assertEqual(found["before"]["exif"], EMPTY)
        self.assertEqual((self.send(NOW + 300).sent, self.puts()), (0, []))
        report = self.send(NOW + 700)
        self.assertEqual((report.recovered, report.sent, report.verified), (1, 1, 1))
        self.assertEqual((self.row()["state"], self.row()["attempts"], len(self.fake.updates())), ("verified", 2, 1))

    def test_a_put_whose_answer_was_lost_is_found_applied_and_never_sent_again(self):
        self.fake.state.lose_updates = 1
        self.immich_asset()
        receipt_id = self.receipt()
        report = self.send()
        self.assertEqual((report.unknown, self.row()["state"], len(self.fake.updates())), (1, "outcome_unknown", 1))
        report = self.send(NOW + 700)
        self.assertEqual((report.recovered, report.verified, report.sent), (1, 1, 0))
        self.assertEqual((self.row()["state"], len(self.fake.updates())), ("verified", 1))
        self.assertEqual(self.rechecks(), [(receipt_id, "not_settled", "recheck", "recorded", None)])

    def test_a_crash_after_written_is_read_back_on_the_next_run(self):
        self.immich_asset()
        self.receipt()
        with mock.patch.object(managed_enrich, "read_back", side_effect=Crash), self.assertRaises(Crash):
            self.send()
        self.assertEqual(self.row()["state"], "written")
        self.assertEqual(self.send(NOW + 300).verified, 1)
        self.assertEqual((self.row()["state"], len(self.fake.updates()), len(self.rechecks())), ("verified", 1, 1))

    def test_a_crash_after_verified_hands_back_exactly_once_later(self):
        self.immich_asset()
        self.receipt()
        with mock.patch.object(managed_enrich, "hand_back", side_effect=Crash), self.assertRaises(Crash):
            self.send()
        self.assertEqual((self.row()["state"], self.rechecks()), ("verified", []))
        self.assertEqual(self.send(NOW + 300).handed_back, 1)
        self.assertEqual(self.send(NOW + 600).handed_back, 0)
        self.assertEqual((len(self.rechecks()), len(self.fake.updates())), (1, 1))

    def test_a_value_entered_after_a_lost_answer_is_a_conflict_and_nothing_is_sent_again(self):
        asset = self.immich_asset()
        self.receipt()
        with mock.patch.object(immich.Client, "update_asset", side_effect=Crash), self.assertRaises(Crash):
            self.send()
        asset.exif = EMPTY | {"latitude": 1.5, "longitude": 2.5}
        report = self.send(NOW + 700)
        self.assertEqual((report.failed, self.row()["state"], self.puts()), (1, "conflict", []))
        self.assertEqual(self.rechecks(), [])

    def test_an_unapplied_send_of_a_person_who_opted_out_is_cancelled_by_a_read(self):
        self.immich_asset()
        self.receipt()
        with mock.patch.object(immich.Client, "update_asset", side_effect=Crash), self.assertRaises(Crash):
            self.send()
        with db.session(self.engine) as opened:
            person = opened.get(Person, self.person_id)
            person.managed_enrichment = None
            person.immich_key_form = None
        self.send(NOW + 700)
        self.assertEqual((self.row()["state"], self.row()["result"], self.puts()), ("cancelled", {"row": "not_authorized"}, []))

    def test_a_slow_baseline_abandons_the_send_without_counting_it(self):
        self.immich_asset()
        self.receipt()
        report = self.send(clock=Ticks(0.0, managed_enrich.BASELINE_FRESH_SECONDS + 1))
        found = self.row()
        self.assertEqual((report.abandoned, found["state"], found["attempts"], found["retry_after"], self.puts()), (1, "planned", 0, NOW + 300, []))
        self.assertEqual(self.send(NOW + 100).sent, 0)
        self.assertEqual(self.send(NOW + 300).sent, 1)

    def test_a_claim_that_became_slow_is_put_back_without_counting_it(self):
        self.immich_asset()
        self.receipt()
        report = self.send(clock=Ticks(0.0, 0.5, managed_enrich.BASELINE_FRESH_SECONDS + 1))
        found = self.row()
        self.assertEqual((report.abandoned, found["state"], found["attempts"], found["before"], self.puts()), (1, "planned", 0, None, []))


class HoldTests(SendWorld):
    def test_a_hold_with_a_fill_planned_waits_for_it_and_goes_to_the_owner_when_the_fill_ends(self):
        self.immich_asset()
        receipt_id = self.receipt()
        with db.session(self.engine) as opened:
            opened.get(ManagedImportReceipt, receipt_id).hold_facts = json.dumps({"differs": ["capture_time"]})
        with db.session(self.engine) as opened:
            self.assertEqual(hold_automatic.due(opened), [receipt_id])
        self.run_once()
        with db.session(self.engine) as opened:
            self.assertEqual(hold_automatic.due(opened), [])
            opened.get(Person, self.person_id).managed_enrichment = "paused"
        with db.session(self.engine) as opened:
            self.assertEqual(hold_automatic.due(opened), [])
            opened.get(Person, self.person_id).managed_enrichment = "on"
            opened.get(ManagedEnrichment, 1).state = "refused"
        with db.session(self.engine) as opened:
            self.assertEqual(hold_automatic.due(opened), [receipt_id])

    def test_a_pause_keeps_the_hold_from_the_automatic_decision_so_a_resume_still_fills_it(self):
        self.immich_asset()
        receipt_id = self.receipt()
        with db.session(self.engine) as opened:
            opened.get(ManagedImportReceipt, receipt_id).hold_facts = json.dumps({"differs": ["capture_time"]})
        self.run_once()
        with db.session(self.engine) as opened:
            opened.get(Person, self.person_id).managed_enrichment = "paused"
        with db.session(self.engine) as opened:
            self.assertEqual((hold_automatic.due(opened), hold_automatic.record(opened, NOW + 100)), ([], 0))
        self.assertEqual((self.send(NOW + 200).sent, self.rechecks()), (0, []))
        self.assertEqual(StatusCall.call(self, "resume", "--person", "jo")[0], 0)
        report = self.send(NOW + 300)
        self.assertEqual((report.sent, report.verified, self.fake.updates()), (1, 1, [(ASSET, FILLED)]))
        self.assertEqual(self.rechecks(), [(receipt_id, "not_settled", "recheck", "recorded", None)])

    def test_an_unusable_duplicate_that_lacks_only_its_offset_is_held_again_for_enrichment(self):
        self.immich_asset({"dateTimeOriginal": "2021-03-04T05:06:07.000Z", "timeZone": None, "latitude": VENICE[0], "longitude": VENICE[1], "description": CANARY})
        for number, (taken_from, outcome, hold) in enumerate((("sidecar_offset", "duplicate", "not_enriched"), ("media", "duplicate", "not_settled"),
                                                              ("sidecar_offset", "created", "not_settled"))):
            with self.subTest(taken_from=taken_from, outcome=outcome):
                intended = settled(taken_from=taken_from)
                receipt_id = self.receipt("unusable", outcome, intended, key=f"takeout-entry:{number + 1}")
                with db.session(self.engine) as opened:
                    receipt = opened.get(ManagedImportReceipt, receipt_id)
                    receipt.expected_bytes = receipt.verified_bytes = len(DATA)
                    reader = immich.ManagedReader(immich.Client.at(self.settings), KEY, OWNER, access="read")
                    result = hold_readback.inspect(reader, receipt, intended, "recheck", self.pauses.append, polls=1)
                self.assertEqual((result.code, result.hold), ("still_differs", hold))
                self.assertEqual(managed_metadata.enrichable_duplicate(outcome, intended), hold == "not_enriched")

    def test_a_duplicate_that_lacks_only_its_offset_is_held_for_enrichment(self):
        self.immich_asset({"dateTimeOriginal": "2021-03-04T05:06:07.000Z", "timeZone": None, "latitude": VENICE[0], "longitude": VENICE[1], "description": CANARY})
        for number, taken_from in enumerate(("sidecar_offset", "media")):
            intended = settled(taken_from=taken_from)
            receipt_id = self.receipt("not_settled", "duplicate", intended, key=f"takeout-entry:{number + 1}")
            with db.session(self.engine) as opened:
                receipt = opened.get(ManagedImportReceipt, receipt_id)
                receipt.metadata_hold, receipt.hold_facts, receipt.source_sha1 = None, None, SHA1
            with db.session(self.engine) as opened:
                reader = immich.ManagedReader(immich.Client.at(self.settings), KEY, OWNER, access="read")
                managed_metadata.verify_metadata(opened, reader, receipt_id, intended, NOW, self.pauses.append, None, polls=1)
                opened.commit()
            with db.session(self.engine) as opened:
                self.assertEqual(opened.get(ManagedImportReceipt, receipt_id).metadata_hold, "not_enriched" if number == 0 else "mismatch")


class BudgetTests(SendWorld):
    def test_receipts_held_back_by_an_open_row_do_not_spend_the_reads_of_a_later_plannable_one(self):
        self.immich_asset()
        self.immich_asset(asset_id=SECOND, data=OTHER_DATA)
        self.receipt()
        self.run_once()
        for number in range(managed_enrich.READS_PER_RUN + 2):
            self.receipt(intended=settled(latitude=10.0 + number), key=f"takeout-entry:{number + 10}")
        self.receipt(asset_id=SECOND, sha1=OTHER_SHA1, key="takeout-entry:99")
        reads = len(self.asset_reads())
        report = self.run_once(NOW + 300)
        self.assertEqual((report.planned, report.reads, len(self.asset_reads()) - reads), (1, 1, 1))
        self.assertEqual([state for state, _, _, _ in self.rows()], ["planned", "planned"])


class StatusCall:
    @staticmethod
    def call(test, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = run.main(["enrichment", *args])
        return code, out.getvalue()


class StatusTests(SendWorld):
    def test_status_counts_planned_sent_verified_and_refused_with_no_id_name_or_value(self):
        self.immich_asset()
        self.receipt()
        self.immich_asset(asset_id=SECOND, data=OTHER_DATA, trashed=True)
        self.receipt(asset_id=SECOND, sha1=OTHER_SHA1, key="takeout-entry:2")
        with no_leaks(self, KEY, CANARY, ASSET, SECOND, OWNER, "45.4340123", "2021-03-04T05:06:07", SHA1):
            jobs.plan_enrichment(self.settings, self.engine, NOW)
            with db.session(self.engine) as opened:
                lines = enrichment_command.status_lines(opened)
                print("\n".join(lines))
            events = self.events(managed_enrich.WRITTEN_EVENT, managed_enrich.VERIFIED_EVENT, managed_enrich.HANDED_BACK_EVENT, managed_enrich.REFUSED_EVENT,
                                 managed_enrich.PLANNED_EVENT)
            print(events)
        self.assertIn("Enrichment fills: planned 0, sent 1, verified 1, refused 1, failed 0, waiting for a read 0", lines)
        self.assertEqual(len(events), 5)


class PausedAlertTests(SendWorld):
    def test_turning_enrichment_off_closes_the_paused_alert(self):
        self.fake.state.ignore_updates = True
        self.immich_asset()
        self.receipt()
        self.send()
        self.assertIn(f"enrich:paused:{self.person_id}", self.open_alerts())
        with db.session(self.engine) as opened:
            enrich_gate.opt_out(opened, self.settings, opened.get(Person, self.person_id), NOW + 1, "test")
        self.assertEqual(self.open_alerts(), [f"enrich:key:{self.person_id}"])
        self.assertEqual(alerts.TITLES[managed_enrich.PAUSED_KIND], "Filling Immich photos paused")


class SendPathTests(SendWorld):
    def test_a_receipt_of_another_day_is_never_sent_after_its_hold_was_accepted(self):
        self.immich_asset()
        receipt_id = self.receipt()
        self.run_once()
        with db.session(self.engine) as opened:
            opened.get(ManagedImportReceipt, receipt_id).metadata_hold = None
            opened.get(ManagedImportReceipt, receipt_id).updated_at = NOW + DAY
        self.send(NOW + 300)
        self.assertEqual((self.puts(), self.row()["state"]), ([], "cancelled"))


class AssetReads:
    def __init__(self, test, act):
        self.test, self.act, self.count = test, act, 0

    def __call__(self, method, path, slug):
        if method != "GET" or path != f"/api/assets/{ASSET}":
            return None
        self.count += 1
        return self.act(self.count)


class EdgeTests(SendWorld):
    def planned(self):
        asset = self.immich_asset()
        receipt_id = self.receipt()
        self.run_once()
        return asset, receipt_id

    def test_an_asset_gone_from_immich_before_the_send_is_refused_without_a_put(self):
        self.planned()
        self.fake.state.intercept = AssetReads(self, lambda count: 404)
        self.send(NOW + 300)
        self.assertEqual((self.row()["state"], self.row()["result"], self.puts()), ("refused", {"row": "unavailable"}, []))

    def test_immich_unreachable_at_the_fresh_read_leaves_the_row_planned(self):
        self.planned()
        self.fake.state.intercept = AssetReads(self, lambda count: 500)
        report = self.send(NOW + 300)
        self.assertEqual((report.unreachable, self.row()["state"], self.row()["attempts"], self.puts()), (1, "planned", 0, []))

    def test_other_bytes_at_the_fresh_read_are_refused_without_a_put(self):
        asset, _ = self.planned()
        asset.checksum = base64.b64encode(bytes.fromhex(OTHER_SHA1)).decode()
        self.send(NOW + 300)
        self.assertEqual((self.row()["state"], self.row()["result"], self.puts()), ("refused", {"row": "other_bytes"}, []))

    def test_a_plan_whose_receipt_no_longer_reads_is_refused_without_a_put(self):
        _, receipt_id = self.planned()
        with db.session(self.engine) as opened:
            opened.get(ManagedImportReceipt, receipt_id).expected_metadata = "{}"
        self.send(NOW + 300)
        self.assertEqual((self.row()["state"], self.row()["result"], self.puts()), ("refused", {"row": "unusable"}, []))

    def test_immich_unreachable_at_the_writers_own_read_sends_nothing_and_keeps_the_row(self):
        self.planned()
        self.fake.state.intercept = AssetReads(self, lambda count: 500 if count == 2 else None)
        report = self.send(NOW + 300)
        self.assertEqual((report.unreachable, self.row()["state"], self.row()["attempts"], self.puts()), (1, "planned", 0, []))

    def test_an_asset_trashed_between_the_reads_is_refused_before_the_claim(self):
        asset, _ = self.planned()

        def trash_on_the_second(count):
            if count == 2:
                asset.trashed = True
            return None

        self.fake.state.intercept = AssetReads(self, trash_on_the_second)
        self.send(NOW + 300)
        self.assertEqual((self.row()["state"], self.row()["result"], self.row()["attempts"], self.puts()), ("refused", {"row": "trashed"}, 0, []))

    def test_a_claim_refused_at_the_lock_sends_nothing(self):
        self.planned()
        with mock.patch.object(managed_enrich, "claim", return_value=False):
            report = self.send(NOW + 300)
        self.assertEqual((report.abandoned, self.row()["state"], self.puts()), (0, "planned", []))

    def test_a_writer_that_cannot_check_its_key_skips_the_person(self):
        self.planned()
        with mock.patch.object(immich.EnrichReader, "check_access", side_effect=immich.ImmichFailed("down")):
            report = self.send(NOW + 300)
        self.assertEqual((report.unreachable, self.row()["state"], self.puts()), (1, "planned", []))

    def test_a_read_back_of_an_asset_gone_or_trashed_is_collateral_and_pauses(self):
        for answer, changed in ((404, "unavailable"), ("trash", "trashed")):
            with self.subTest(changed=changed):
                self.setUp()
                asset, _ = self.planned()

                def after_the_put(count, answer=answer, asset=asset):
                    if not self.fake.updates():
                        return None
                    if answer == "trash":
                        asset.trashed = True
                        return None
                    return answer

                self.fake.state.intercept = AssetReads(self, after_the_put)
                self.send(NOW + 300)
                found = self.row()
                self.assertEqual((found["state"], found["result"]["changed"], self.rechecks(), self.enrichment_state()), ("conflict", [changed], [], "paused"))

    def test_a_read_back_showing_other_bytes_is_collateral(self):
        asset, _ = self.planned()

        def after_the_put(count):
            if self.fake.updates():
                asset.checksum = base64.b64encode(bytes.fromhex(OTHER_SHA1)).decode()
            return None

        self.fake.state.intercept = AssetReads(self, after_the_put)
        self.send(NOW + 300)
        self.assertIn("checksum", self.row()["result"]["changed"])
        self.assertEqual((self.row()["state"], self.rechecks()), ("conflict", []))

    def crashed(self):
        asset, receipt_id = self.planned()
        with mock.patch.object(immich.Client, "update_asset", side_effect=Crash), self.assertRaises(Crash):
            self.send(NOW + 300)
        return asset, receipt_id

    def test_recovery_of_an_asset_gone_or_trashed_is_a_conflict(self):
        for answer, changed in ((404, "unavailable"), ("trash", "trashed")):
            with self.subTest(changed=changed):
                self.setUp()
                asset, _ = self.crashed()
                if answer == "trash":
                    asset.trashed = True
                else:
                    self.fake.state.intercept = AssetReads(self, lambda count: 404)
                report = self.send(NOW + 1000)
                found = self.row()
                self.assertEqual((report.failed, found["state"], found["result"]["changed"], self.puts()), (1, "conflict", [changed], []))

    def test_recovery_waits_while_immich_is_unreachable(self):
        self.crashed()
        self.fake.state.intercept = AssetReads(self, lambda count: 500)
        self.send(NOW + 1000)
        self.assertEqual((self.row()["state"], self.puts()), ("outcome_unknown", []))

    def test_an_unapplied_send_after_the_last_allowed_try_is_refused(self):
        self.crashed()
        with db.session(self.engine) as opened:
            opened.get(ManagedEnrichment, 1).send_attempts = managed_enrich.MAX_SENDS
        report = self.send(NOW + 1000)
        self.assertEqual((report.recovered, self.row()["state"], self.row()["result"], self.puts()), (1, "refused", {"row": "too_many_sends"}, []))

    def test_a_hold_the_owner_already_decided_is_marked_handed_back_without_a_recheck(self):
        self.planned()
        with mock.patch.object(hold_resolutions, "chosen_without_a_person", side_effect=hold_resolutions.Conflict("decided")):
            report = self.send(NOW + 300)
        self.assertEqual((report.verified, report.handed_back, self.rechecks()), (1, 0, []))
        self.assertIsNotNone(self.handed()[0][1])

    def test_the_breaker_and_the_hand_back_leave_a_row_or_person_they_do_not_apply_to(self):
        self.planned()
        report = managed_enrich.Report()
        with db.session(self.engine) as opened:
            self.assertEqual(managed_enrich.hand_back(opened, 1, NOW, report), 0)
            opened.get(Person, self.person_id).managed_enrichment = "paused"
            opened.commit()
            self.assertFalse(managed_enrich.open_breaker(opened, self.settings, self.person_id, managed_enrich.MISMATCH, NOW, report))
        self.assertEqual((report.paused, self.open_alerts()), (0, []))


SENDING_FUNCTIONS = {"send_one"}
SNAPSHOTS = {"before_snapshot", "seen_snapshot", "after_snapshot", "before", "after", "found"}


class SendInvariantTests(SendWorld):
    def test_only_send_one_fills_only_enricher_of_builds_the_writer_and_no_snapshot_reaches_the_body(self):
        tree = ast.parse(Path(managed_enrich.__file__).read_text())
        functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
        fills = {name for name, node in functions.items() for call in ast.walk(node) if isinstance(call, ast.Call) and getattr(call.func, "attr", None) == "fill"}
        builders = {name for name, node in functions.items() for call in ast.walk(node)
                    if isinstance(call, ast.Call) and getattr(call.func, "attr", None) == "EnrichReader"}
        self.assertEqual((fills, builders), (SENDING_FUNCTIONS, {"enricher_of"}))
        for call in ast.walk(functions["send_one"]):
            if isinstance(call, ast.Call) and getattr(call.func, "attr", None) == "fill":
                body = call.args[1]
                self.assertIsInstance(body, ast.Call)
                self.assertEqual(getattr(body.func, "id", None), "body_of")
                names = {node.attr if isinstance(node, ast.Attribute) else node.id for node in ast.walk(body) if isinstance(node, ast.Attribute | ast.Name)}
                self.assertEqual(names & SNAPSHOTS, set())
        self.assertEqual(managed_enrich.SEND_FIELDS, {"capture_time", "offset", "place"})
        self.assertEqual(managed_enrich.body_of(["place", "capture_time"], managed_enrich.plan_of(settled(), "not_settled")), FILLED)
        with self.assertRaises(ValueError):
            managed_enrich.body_of(["description"], {"description": {"text": CANARY}})

    def test_the_provider_fills_the_fallback_only_when_told_the_file_has_no_capture_tag(self):
        self.immich_asset(EMPTY | {"dateTimeOriginal": "2021-03-04T04:06:07.000Z"}, file_created_at="2021-03-04T04:06:07.400Z")
        reader = immich.EnrichReader(immich.Client.at(self.settings), KEY, OWNER)
        body = {"dateTimeOriginal": "2021-03-04T05:06:07+01:00"}
        with self.assertRaises(immich.NotMissing):
            reader.fill(ASSET, body, lambda: None)
        for stated in (1, "yes", None):
            with self.subTest(stated=stated), self.assertRaises(immich.ImmichFailed):
                reader.fill(ASSET, body, lambda: None, no_capture_tag=stated)
        self.assertEqual(self.fake.updates(), [])
        reader.fill(ASSET, body, lambda: None, no_capture_tag=True)
        self.assertEqual(self.fake.updates(), [(ASSET, body)])

    def test_the_provider_never_fills_a_date_a_second_or_more_from_the_file_time(self):
        info = {"exifInfo": EMPTY | {"dateTimeOriginal": "2021-03-04T04:06:08.000Z"}}
        sent = {"dateTimeOriginal": "2021-03-04T05:06:07+01:00"}
        immich.require_missing(info, sent, immich.instant_shown("2021-03-04T04:06:07.100Z"))
        for created in ("2021-03-04T04:06:07.000Z", "2021-03-04T04:06:09.000Z", "not a time"):
            with self.subTest(created=created), self.assertRaises(immich.NotMissing):
                immich.require_missing(info, sent, immich.instant_shown(created))
        with self.assertRaises(immich.NotMissing):
            immich.require_missing(info, sent)


class KeyRefusedTests(SendWorld):
    def refusing(self, status, path="/api/users/me"):
        self.fake.state.intercept = lambda method, asked, slug: status if method == "GET" and asked == path else None

    def planned(self):
        self.immich_asset()
        receipt_id = self.receipt()
        with db.session(self.engine) as opened:
            opened.get(ManagedImportReceipt, receipt_id).hold_facts = json.dumps({"differs": ["capture_time"]})
        self.run_once()
        with db.session(self.engine) as opened:
            self.assertEqual(hold_automatic.due(opened), [])
        return receipt_id

    def paused_alerts(self):
        with db.session(self.engine) as opened:
            return [(row.key, row.closed) for row in opened.execute(select(Alert).where(Alert.key == managed_enrich.paused_alert(self.person_id))).scalars()]

    def assert_paused_once(self, *reports):
        self.assertEqual([report.paused for report in reports], [1] + [0] * (len(reports) - 1))
        self.assertEqual(self.enrichment_state(), "paused")
        self.assertEqual(self.events(managed_enrich.PAUSED_EVENT), [("enrichment_paused", "jo", "key_refused")])
        self.assertEqual(self.paused_alerts(), [(managed_enrich.paused_alert(self.person_id), None)])
        self.assertEqual((self.puts(), self.fake.updates()), ([], []))

    def test_a_key_revoked_before_any_send_pauses_once_and_frees_the_hold(self):
        for status in (401, 403):
            with self.subTest(status=status):
                self.setUp()
                receipt_id = self.planned()
                self.refusing(status)
                reports = [self.send(NOW + 300), self.send(NOW + 600)]
                self.assert_paused_once(*reports)
                self.assertEqual([report.unreachable for report in reports], [0, 0])
                self.assertEqual((self.row()["state"], self.row()["attempts"]), ("planned", 0))
                with db.session(self.engine) as opened:
                    self.assertEqual(hold_automatic.due(opened), [])
                    enrich_gate.opt_out(opened, self.settings, opened.get(Person, self.person_id), NOW + 650, "test")
                with db.session(self.engine) as opened:
                    self.assertEqual(hold_automatic.due(opened), [receipt_id])
                    self.assertEqual(hold_automatic.record(opened, NOW + 700), 1)
                self.assertEqual([(receipt, action) for receipt, _, action, _, _ in self.rechecks()], [(receipt_id, "accept")])
                self.send(NOW + 900)
                self.assertEqual((self.row()["state"], self.puts()), ("cancelled", []))

    def test_a_key_revoked_before_the_first_plan_pauses_at_the_planners_read(self):
        for status in (401, 403):
            with self.subTest(status=status):
                self.setUp()
                self.immich_asset()
                self.receipt()
                self.refusing(status)
                report = self.send()
                self.assert_paused_once(report)
                self.assertEqual((report.unreachable, report.planned, self.rows()), (0, 0, []))

    def test_a_key_refused_at_the_fresh_read_or_the_writers_own_read_pauses_without_a_claim(self):
        for refused_at in (1, 2):
            for status in (401, 403):
                with self.subTest(read=refused_at, status=status):
                    self.setUp()
                    self.planned()
                    self.fake.state.intercept = AssetReads(self, lambda count, at=refused_at, status=status: status if count == at else None)
                    report = self.send(NOW + 300)
                    self.assert_paused_once(report)
                    self.assertEqual((report.unreachable, self.row()["state"], self.row()["attempts"]), (0, "planned", 0))

    def test_a_key_refused_at_the_read_back_pauses_for_the_key_and_keeps_the_row_written(self):
        self.planned()
        self.fake.state.intercept = AssetReads(self, lambda count: 401 if self.fake.updates() else None)
        report = self.send(NOW + 300)
        self.assertEqual((report.paused, self.row()["state"], self.enrichment_state(), self.rechecks()), (1, "written", "paused", []))
        self.assertEqual(self.events(managed_enrich.PAUSED_EVENT), [("enrichment_paused", "jo", "key_refused")])

    def test_a_key_refused_while_settling_a_lost_answer_pauses_and_sends_nothing(self):
        self.planned()
        with mock.patch.object(immich.Client, "update_asset", side_effect=Crash), self.assertRaises(Crash):
            self.send(NOW + 300)
        self.refusing(401)
        report = self.send(NOW + 1000)
        self.assert_paused_once(report)
        self.assertEqual(self.row()["state"], "outcome_unknown")

    def test_a_key_immich_no_longer_accepts_for_its_person_pauses_once(self):
        for change in ("narrowed", "another_user"):
            with self.subTest(change=change):
                self.setUp()
                self.planned()
                if change == "narrowed":
                    self.fake.state.admins = ()
                    self.fake.state.key_permissions = {KEY: ("asset.read", "asset.update")}
                else:
                    self.fake.state.people[0] = dataclasses.replace(self.fake.state.people[0], user_id=THIRD)
                reports = [self.send(NOW + 300), self.send(NOW + 600)]
                self.assert_paused_once(*reports)
                self.assertEqual(([report.unreachable for report in reports], self.row()["state"], self.row()["attempts"]), ([0, 0], "planned", 0))

    def test_immich_unavailable_at_the_key_check_retries_without_pausing(self):
        self.planned()
        self.refusing(503)
        reports = [self.send(NOW + 300), self.send(NOW + 600)]
        self.assertEqual([(report.paused, report.unreachable) for report in reports], [(0, 1), (0, 1)])
        self.assertEqual((self.enrichment_state(), self.paused_alerts(), self.events(managed_enrich.PAUSED_EVENT)), ("on", [], []))
        self.assertEqual((self.row()["state"], self.puts()), ("planned", []))
        with db.session(self.engine) as opened:
            self.assertEqual(hold_automatic.due(opened), [])
        self.fake.state.intercept = None
        self.send(NOW + 900)
        self.assertEqual((self.row()["state"], self.fake.updates()), ("verified", [(ASSET, FILLED)]))

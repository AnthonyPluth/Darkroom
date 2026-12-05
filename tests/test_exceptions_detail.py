import json
from unittest import mock

from sqlalchemy import event
from sqlalchemy.orm import Session

from darkroom.domain import exceptions, hold_automatic, holds
from darkroom.server import routes
from darkroom.domain.ingest import hold_apply, offset_release, same_shot_apply
from darkroom.storage.models import Event, ManagedEnrichmentGap, ManagedHoldResolution, ManagedImportIntent, TickAttempt
from tests.privacy import no_leaks
from tests.shared import on_postgres
from tests.test_managed_holds import ASSET, CLOCK, COORDINATE, DESCRIPTION, OWNER, HoldsWorld

NO_STEP = {"last_step": None, "outcome": None, "tries": None, "last_try_at": None, "next_try_at": None, "tick_started_at": None, "step_started_at": None}
RECEIPT_ONE = {"id": 1, "state": "prepared", "upload_outcome": None, "send_attempts": 0, "send_lease_until": None, "bytes_verified_at": None, "metadata_verified_at": None,
               "committed_at": None, "updated_at": 1.0}


class ExceptionDetailTests(HoldsWorld):
    def detail(self, kind, number, expected=200):
        status, body = self.call("GET", f"/api/exceptions/{kind}/{number}")
        self.assertEqual(status, expected, body)
        return body

    def add(self, *rows):
        with Session(self.engine) as opened:
            opened.add_all(rows)
            opened.commit()

    def test_the_route_needs_a_signed_in_session(self):
        found = routes.find("GET", "/api/exceptions/hold/1")
        self.assertIsNotNone(found)
        self.assertEqual(found.auth, "session")

    def test_a_hold_that_needs_the_owner_shows_its_facts_receipt_actions_and_an_empty_step_memory(self):
        self.assertEqual(self.detail("hold", 1), {
            "kind": "hold", "id": 1, "type": "unknown_offset", "state": "needs_you", "person_id": 1, "source": "import", "export_id": 1,
            "name": "generated-hold-name-canary-one.jpg", "since": 1.0, "wrong": holds.CAUSES["unknown_offset"], "next": None, "retried": False,
            "actions": ["offset", "skip"], "last_run": None, "runs": [],
            "hold": {"hold": "unknown_offset", "facts": CLOCK, "receipt": RECEIPT_ONE, "decisions": [], "enrichment_gap": None, "reads": None},
            "step": NO_STEP, "events": []})
        backfill = self.detail("hold", 4)
        self.assertEqual((backfill["source"], backfill["export_id"], backfill["name"], backfill["actions"], backfill["hold"]["receipt"]["bytes_verified_at"]),
                         ("backfill", None, "generated-hold-name-canary-three.jpg", ["recheck", "accept"], 3.0))

    def test_a_decision_saved_through_the_api_puts_the_photo_in_progress_with_who_made_it_and_its_event(self):
        status, body = self.call("POST", "/api/holds/1/resolve", {"action": "offset", "offset_minutes": 60})
        self.assertEqual(status, 200, body)
        found = self.detail("hold", 1)
        self.assertEqual((found["state"], found["type"], found["retried"], found["actions"], found["next"]),
                         ("on_it", "decision", True, ["undo"], {"step": "apply", "sentence": exceptions.STEPS["apply"], "due_at": None}))
        self.assertEqual(found["wrong"], exceptions.DECISION_CAUSE)
        self.assertEqual(found["since"], found["hold"]["decisions"][0]["decided_at"])
        self.assertEqual([(row["action"], row["offset_minutes"], row["state"], row["made_by"]) for row in found["hold"]["decisions"]], [("offset", 60, "recorded", "unknown")])
        self.assertEqual([(entry["type"], entry["detail"]) for entry in found["events"]], [("managed_hold_resolved", "unknown_offset offset")])

    def test_every_past_decision_is_listed_with_its_result_and_whether_darkroom_or_a_person_made_it(self):
        self.add(ManagedHoldResolution(id=1, receipt_id=2, hold="not_enriched", action="recheck", state="superseded", result="still_differs", decided_by_person_id=1,
                                       decided_at=5.0, applied_at=6.0),
                 ManagedHoldResolution(id=2, receipt_id=2, hold="not_enriched", action="accept", state="undone", decided_at=7.0, undone_at=8.0),
                 ManagedHoldResolution(id=3, receipt_id=2, hold="not_enriched", action="accept", state="recorded", decided_at=9.0),
                 Event(time=9.0, type=hold_automatic.RECORDED_EVENT, subject="receipt 2", detail=hold_automatic.RECORDED_TEXT),
                 Event(time=9.0, type=hold_automatic.RECORDED_EVENT, subject="receipt 12", detail="another photo"),
                 Event(time=7.0, type=hold_automatic.RECORDED_EVENT, subject="receipt 22", detail="another photo"))
        found = self.detail("hold", 2)
        self.assertEqual([(row["id"], row["action"], row["state"], row["result"], row["made_by"]) for row in found["hold"]["decisions"]],
                         [(1, "recheck", "superseded", "still_differs", "person"), (2, "accept", "undone", None, "unknown"), (3, "accept", "recorded", None, "darkroom")])
        self.assertEqual((found["state"], found["type"], found["since"], found["wrong"], found["next"]["step"], found["actions"]),
                         ("on_it", "readback", 9.0, exceptions.READ_BACK_CAUSE, "read_back", ["undo"]))
        self.assertEqual([(entry["time"], entry["detail"]) for entry in found["events"]], [(9.0, hold_automatic.RECORDED_TEXT)])

    def test_an_applied_decision_waiting_to_be_sent_can_be_undone_and_is_still_in_progress(self):
        status, body = self.call("POST", "/api/holds/1/resolve", {"action": "offset", "offset_minutes": 60})
        self.assertEqual(status, 200, body)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE managed_hold_resolutions SET state = 'applied', result = 'cleared', applied_at = 4.0")
            connection.exec_driver_sql("UPDATE managed_import_receipts SET metadata_hold = NULL WHERE id = 1")
        found = self.detail("hold", 1)
        self.assertEqual((found["state"], found["type"], found["actions"], found["next"]["step"], found["hold"]["hold"]), ("on_it", "decision", ["undo"], "send", "unknown_offset"))

    def test_a_finished_photo_keeps_its_detail_with_its_outcome_and_one_never_held_has_none(self):
        status, body = self.call("POST", "/api/holds/3/resolve", {"action": "skip"})
        self.assertEqual(status, 200, body)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE managed_hold_resolutions SET state = 'applied', result = 'cleared', applied_at = 4.0 WHERE receipt_id = 3")
            connection.exec_driver_sql("UPDATE managed_import_receipts SET state = 'committed', committed_at = 4.0, metadata_evidence = '{}', metadata_verified_at = 4.0, "
                                       "verified_sha1 = source_sha1, verified_bytes = 5, bytes_verified_at = 4.0, metadata_hold = NULL WHERE id = 3")
            connection.exec_driver_sql("UPDATE managed_import_receipts SET metadata_hold = 'declined' WHERE id = 7")
        skipped = self.detail("hold", 3)
        self.assertEqual((skipped["state"], skipped["type"], skipped["next"], skipped["retried"], skipped["actions"], skipped["hold"]["hold"], skipped["hold"]["receipt"]["state"]),
                         ("finished", "unusable", None, False, [], "unusable", "committed"))
        self.assertEqual([row["action"] for row in skipped["hold"]["decisions"]], ["skip"])
        declined = self.detail("hold", 7)
        self.assertEqual((declined["state"], declined["type"], declined["wrong"], declined["hold"]["decisions"]), ("finished", "declined", exceptions.DECLINED_CAUSE, []))

    def test_what_is_not_a_hold_answers_404_without_naming_any_photo(self):
        with self.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE managed_import_receipts SET metadata_hold = NULL WHERE id = 7")
        self.add(ManagedImportIntent(id=9, person_id=1, export_id=None, kind="transfer", owner_id=OWNER, resource_manifest="{}", created_at=1.0))
        with Session(self.engine) as opened:
            self.receipt(opened, 8, 9, "takeout-entry:1", "unusable", {"kind": "trashed"}, "returned")
            self.receipt(opened, 9, 1, "part/other", "unusable", {"kind": "trashed"}, "returned")
            opened.commit()
        replies = []
        with no_leaks(self, "generated-hold-name-canary", replies=replies):
            for path in ("hold/6", "hold/7", "hold/8", "hold/9", "hold/999", "hold/x", "hold/1234567890123", "review/1", "backfill/1", "settled/1"):
                with self.subTest(path=path):
                    status, body = self.call("GET", f"/api/exceptions/{path}")
                    replies.append(json.dumps(body).encode())
                    self.assertEqual((status, body), (404, {"error": "no such exception"}))
        self.assertNotIn("settled", exceptions.KINDS)

    def attempt(self, kind, number, step, outcome, tries, last, following, tick, started):
        return TickAttempt(kind=kind, number=number, step=step, outcome=outcome, signature="a" * 64 if tries else None, tries=tries, last_try_at=last,
                           waited_from=last if tries else None, next_try_at=following, tick_started_at=tick, step_started_at=started)

    def test_the_step_memory_is_the_photos_latest_attempt_with_when_its_step_and_tick_started(self):
        self.add(ManagedHoldResolution(id=1, receipt_id=1, hold="unknown_offset", action="offset", offset_minutes=60, state="recorded", decided_at=5.0),
                 ManagedHoldResolution(id=2, receipt_id=2, hold="not_enriched", action="accept", state="recorded", decided_at=5.0))
        self.add(self.attempt(offset_release.HELD_REST, 1, "offset releases", "unchanged", 2, 10.0, 250.0, 9.0, 40.0),
                 self.attempt(hold_apply.REST, 1, "hold resolutions", "not_reached", 1, 8.0, 128.0, 20.0, 260.0),
                 self.attempt(hold_apply.REST, 2, "hold resolutions", "failed", 3, 30.0, 990.0, 20.0, 300.0),
                 self.attempt(offset_release.HELD_REST, 2, "offset releases", "done", 0, 31.0, None, 20.0, 301.0),
                 self.attempt("exports", 1, "finish exports", "done", 0, 31.0, None, 20.0, 400.0))
        self.assertEqual(self.detail("hold", 1)["step"], {"last_step": "hold resolutions", "outcome": "not_reached", "tries": 1, "last_try_at": 8.0,
                                                          "next_try_at": 128.0, "tick_started_at": 20.0, "step_started_at": 260.0})
        self.add(self.attempt(same_shot_apply.REST, 1, "same-shot uploads", "unchanged", 4, 270.0, 1230.0, 20.0, 270.0))
        self.assertEqual(self.detail("hold", 1)["step"]["last_step"], "same-shot uploads")
        self.assertEqual(self.detail("hold", 3)["step"], NO_STEP)

    def test_a_decision_read_back_from_immich_says_how_many_of_its_reads_are_done_and_others_say_nothing(self):
        self.add(ManagedHoldResolution(id=1, receipt_id=1, hold="unknown_offset", action="offset", offset_minutes=60, state="recorded", decided_at=5.0),
                 ManagedHoldResolution(id=2, receipt_id=2, hold="not_enriched", action="recheck", state="recorded", decided_at=5.0))
        self.assertEqual(self.detail("hold", 2)["hold"]["reads"], {"done": 0, "of": 5})
        self.add(self.attempt(hold_apply.REST, 2, "hold resolutions", "unchanged", 3, 30.0, 990.0, 20.0, 300.0),
                 self.attempt(offset_release.HELD_REST, 2, "offset releases", "unchanged", 4, 31.0, 990.0, 20.0, 301.0))
        self.assertEqual(self.detail("hold", 2)["hold"]["reads"], {"done": 3, "of": 5})
        self.assertIsNone(self.detail("hold", 1)["hold"]["reads"])
        self.assertIsNone(self.detail("hold", 4)["hold"]["reads"])

    def test_a_decision_that_keeps_waiting_on_immich_has_no_reads_left_to_count(self):
        self.add(ManagedHoldResolution(id=1, receipt_id=2, hold="not_enriched", action="accept", state="recorded", decided_at=5.0),
                 self.attempt(hold_apply.REST, 1, "hold resolutions", "unchanged", 7, 30.0, 990.0, 20.0, 300.0))
        self.assertIsNone(self.detail("hold", 2)["hold"]["reads"])

    def test_the_timeline_is_this_photos_events_oldest_first_and_only_the_newest_ones(self):
        self.add(*(Event(time=float(10 + number), type=f"step_{number}", subject="receipt 1", detail=None) for number in range(4)),
                 Event(time=11.5, type="other", subject="receipt 11", detail=None), Event(time=11.5, type="other", subject="review 1", detail=None))
        self.assertEqual([entry["type"] for entry in self.detail("hold", 1)["events"]], ["step_0", "step_1", "step_2", "step_3"])
        with mock.patch.object(exceptions, "EVENT_LIMIT", 2):
            self.assertEqual([entry["type"] for entry in self.detail("hold", 1)["events"]], ["step_2", "step_3"])

    def test_the_timeline_and_who_decided_are_read_through_the_subject_index(self):
        statements = []

        def seen(connection, cursor, statement, parameters, *rest):
            if "FROM events" in statement:
                statements.append((statement, parameters))

        event.listen(self.engine, "before_cursor_execute", seen)
        try:
            self.detail("hold", 2)
        finally:
            event.remove(self.engine, "before_cursor_execute", seen)
        self.assertEqual(len(statements), 2)
        explain = "EXPLAIN QUERY PLAN"
        with self.engine.begin() as connection:
            if on_postgres():
                for off in ("seqscan", "bitmapscan", "sort"):
                    connection.exec_driver_sql(f"SET LOCAL enable_{off} = off")
                explain = "EXPLAIN"
            for statement, parameters in statements:
                plan = " ".join(str(row[-1]) for row in connection.exec_driver_sql(f"{explain} {statement}", parameters))
                self.assertRegex(plan, r"\bix_events_subject\b(?!_)" if "ORDER BY" in statement else r"\bix_events_subject")

    def test_the_enrichment_gap_shows_only_which_fields_and_nothing_private_leaves(self):
        self.add(ManagedHoldResolution(id=1, receipt_id=2, hold="not_enriched", action="accept", state="applied", result="cleared", decided_at=5.0, applied_at=6.0))
        self.add(ManagedEnrichmentGap(receipt_id=2, resolution_id=1, person_id=1, asset_id=ASSET, differs=json.dumps(["place", "description", "invented"]),
                                      facts=json.dumps({"latitude": float(COORDINATE), "description": DESCRIPTION}), recorded_at=6.0))
        with self.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE managed_import_receipts SET hold_facts = '{\"differs\": [\"place\"], \"latitude\": 45.4340123, "
                                       "\"description\": \"a made-up description canary for a held photo\"}' WHERE id = 2")
        self.replies.clear()
        with no_leaks(self, COORDINATE, DESCRIPTION, ASSET, replies=self.replies):
            found = self.detail("hold", 2)
        self.assertEqual(found["hold"]["enrichment_gap"], {"differs": ["place", "description"], "recorded_at": 6.0, "filled_at": None})
        self.assertEqual(found["hold"]["facts"], {"differs": ["place"]})
        with self.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE managed_enrichment_gaps SET differs = 'not json'")
        self.assertEqual(self.detail("hold", 2)["hold"]["enrichment_gap"]["differs"], [])

    def test_a_held_photo_whose_clock_is_missing_says_so_and_offers_googles_time(self):
        none = {"wall_clock": None, "file_utc": None, "google_utc": 1614834367.0, "place_known": False}
        with self.engine.begin() as connection:
            connection.exec_driver_sql(f"UPDATE managed_import_receipts SET hold_facts = '{json.dumps(none)}' WHERE id = 1")
        found = self.detail("hold", 1)
        self.assertEqual((found["wrong"], found["actions"]), (holds.NO_CLOCK_CAUSE, ["offset", "use_google", "skip"]))
        self.assertEqual(exceptions.cause_of("something new", None), holds.CAUSES["unusable"])

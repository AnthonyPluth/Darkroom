from sqlalchemy import select
from sqlalchemy.orm import Session

from darkroom.domain import backfill, backfill_decisions, exceptions, run_requests
from darkroom.server import routes
from darkroom.storage.models import Event, ManagedBackfillDecision, ManagedBackfillItem, ManagedImportReceipt, RunRequest
from tests.privacy import no_leaks
from tests.test_exceptions_list import ROW_KEYS, ExceptionsOfEveryKindWorld, capital
from tests.test_managed_holds import COORDINATE, DESCRIPTION, OWNER, SHA1

DETAIL_KEYS = ROW_KEYS - {"count", "ids"} | {"runs", "backfill", "step", "events"}
MISSING = 3


class BackfillActionsApiTests(ExceptionsOfEveryKindWorld):
    def rows(self, query):
        return {(row["kind"], row["id"]): row for row in self.listed(f"{query}&grouped=0")["rows"]}

    def item(self, row_id):
        with Session(self.engine) as opened:
            row = opened.get(ManagedBackfillItem, row_id)
            return row.outcome, row.reason, row.since, row.checked_at, row.receipt_id, row.version_id

    def test_both_routes_need_a_signed_in_session(self):
        for path in ("/api/exceptions/backfill/1/leave-out", "/api/exceptions/backfill/1/undo"):
            with self.subTest(path=path):
                found = routes.find("POST", path)
                self.assertIsNotNone(found)
                self.assertEqual((found.auth, found.handler.__module__), ("session", "darkroom.server.api.exceptions"))

    def test_needs_you_offers_check_again_and_leave_out_only_on_the_reasons_the_design_lists(self):
        needs_you = self.rows("?state=needs_you&source=backfill")
        self.assertEqual({key: row["actions"] for key, row in needs_you.items() if key[0] == "backfill"},
                         {("backfill", 2): [], ("backfill", 3): ["check_again", "leave_out"], ("backfill", 6): []})
        self.assertTrue(all(row["actions"] == [] for row in self.rows("?state=on_it&source=backfill").values()))
        offered = {reason: exceptions.backfill_actions(reason, "needs_you") for reason in backfill.REASONS}
        self.assertEqual({reason for reason, actions in offered.items() if "check_again" in actions},
                         {"missing", "changed", "unreadable", "live_ambiguous", "live_partial", "compound_conflict", "unusable", "not_in_immich"})
        self.assertEqual({reason for reason, actions in offered.items() if "leave_out" in actions},
                         {"missing", "changed", "unreadable", "name_refused", "live_partial", "unusable"})
        self.assertEqual({reason: exceptions.backfill_actions(reason, "on_it") for reason in backfill.REASONS}, {key: [] for key in backfill.REASONS})

    def test_check_again_is_a_one_item_run_queued_for_a_photo_that_needs_you(self):
        status, body = self.call("POST", f"/api/exceptions/backfill/{MISSING}/run")
        self.assertEqual((status, body["run"]["kind"], body["run"]["item_id"], body["run"]["state"]), (202, "backfill", MISSING, "queued"))
        self.assertEqual(self.item(MISSING)[:2], ("exception", "missing"))
        detail = self.call("GET", f"/api/exceptions/backfill/{MISSING}")[1]
        self.assertEqual(([run["id"] for run in detail["runs"]], detail["last_run"]["id"]), ([body["run"]["id"]], body["run"]["id"]))

    def test_a_backfill_detail_says_what_its_row_says_with_its_outcome_and_decisions(self):
        for state in exceptions.STATES:
            for (kind, number), row in self.rows(f"?state={state}&source=backfill").items():
                if kind != "backfill":
                    continue
                with self.subTest(row=number):
                    status, found = self.call("GET", f"/api/exceptions/backfill/{number}")
                    self.assertEqual(status, 200, found)
                    self.assertEqual(set(found), DETAIL_KEYS)
                    self.assertEqual({key: found[key] for key in ROW_KEYS - {"count", "ids"}}, {key: row[key] for key in ROW_KEYS - {"count", "ids"}})
                    self.assertEqual((found["backfill"]["listed"], found["backfill"]["decisions"], found["events"]), (True, [], []))
        held = self.call("GET", "/api/exceptions/backfill/4")[1]
        self.assertEqual((held["state"], held["actions"], held["backfill"]["listed"], held["backfill"]["reason"]), ("needs_you", [], False, "unusable"))
        self.assertEqual(self.call("GET", "/api/exceptions/backfill/999"), (404, {"error": "no such exception"}))

    def test_leave_out_takes_the_photo_off_both_tabs_and_its_detail_shows_it_with_undo(self):
        before = self.listed("?source=backfill")["counts"]["state"]
        with no_leaks(self, COORDINATE, DESCRIPTION, OWNER, replies=self.replies):
            status, body = self.call("POST", f"/api/exceptions/backfill/{MISSING}/leave-out")
        self.assertEqual(status, 200, body)
        left = body["exception"]
        self.assertEqual(set(left), DETAIL_KEYS)
        self.assertEqual((left["state"], left["type"], left["actions"], left["next"], left["retried"], left["wrong"]),
                         ("finished", "backfill_owner_declined", ["undo"], None, False, exceptions.BACKFILL_FINISHED[backfill.OWNER_DECLINED]))
        self.assertEqual((left["backfill"]["outcome"], left["backfill"]["reason"], left["backfill"]["listed"]), (backfill.OWNER_DECLINED, None, False))
        self.assertEqual([(decision["action"], decision["prior_reason"], decision["undone_at"]) for decision in left["backfill"]["decisions"]],
                         [("leave_out", "missing", None)])
        self.assertEqual([event["type"] for event in left["events"]], [backfill_decisions.LEFT_OUT_EVENT])
        for state in exceptions.STATES:
            self.assertNotIn(("backfill", MISSING), self.rows(f"?state={state}"))
        self.assertEqual(self.listed("?source=backfill")["counts"]["state"], before | {"needs_you": before["needs_you"] - 1})
        self.assertEqual(self.call("GET", f"/api/exceptions/backfill/{MISSING}")[1]["state"], "finished")
        self.assertEqual(self.call("POST", f"/api/exceptions/backfill/{MISSING}/run"), (404, {"error": "no such exception"}))
        self.assertEqual(self.call("POST", f"/api/exceptions/backfill/{MISSING}/leave-out"), (404, {"error": "no such exception"}))

    def test_undo_puts_the_photo_back_exactly_as_it_was(self):
        before = self.item(MISSING)
        listed = self.rows("?state=needs_you&source=backfill")[("backfill", MISSING)]
        self.assertEqual(self.call("POST", f"/api/exceptions/backfill/{MISSING}/leave-out")[0], 200)
        status, body = self.call("POST", f"/api/exceptions/backfill/{MISSING}/undo")
        self.assertEqual(status, 200, body)
        self.assertEqual(self.item(MISSING), before)
        self.assertEqual({key: body["exception"][key] for key in ROW_KEYS - {"count", "ids"}}, {key: listed[key] for key in ROW_KEYS - {"count", "ids"}})
        self.assertEqual(self.rows("?state=needs_you&source=backfill")[("backfill", MISSING)], listed)
        self.assertEqual([event["type"] for event in body["exception"]["events"]], [backfill_decisions.LEFT_OUT_EVENT, backfill_decisions.UNDONE_EVENT])
        self.assertIsNotNone(body["exception"]["backfill"]["decisions"][0]["undone_at"])
        self.assertEqual(self.call("POST", f"/api/exceptions/backfill/{MISSING}/undo"), (409, {"error": backfill_decisions.NOT_LEFT_OUT}))
        self.assertEqual(self.call("POST", f"/api/exceptions/backfill/{MISSING}/leave-out")[0], 200)

    def test_what_the_design_does_not_offer_or_may_already_be_in_immich_is_refused_and_changes_nothing(self):
        for number, expected in ((1, (409, {"error": backfill_decisions.NOT_OFFERED})), (2, (409, {"error": backfill_decisions.NOT_OFFERED})),
                                 (4, (404, {"error": "no such exception"})), (999, (404, {"error": "no such exception"}))):
            with self.subTest(row=number):
                self.assertEqual(self.call("POST", f"/api/exceptions/backfill/{number}/leave-out"), expected)
        self.assertEqual(self.call("POST", "/api/exceptions/backfill/999/undo"), (404, {"error": "no such exception"}))
        self.assertEqual(self.call("POST", "/api/exceptions/hold/1/leave-out")[0], 404)
        made = self.call("POST", f"/api/exceptions/backfill/{MISSING}/run")[1]["run"]
        self.assertEqual(self.call("POST", f"/api/exceptions/backfill/{MISSING}/leave-out"), (409, {"error": backfill_decisions.RUNNING}))
        with Session(self.engine) as opened:
            run_requests.start(opened, made["id"], 10.0)
            run_requests.finish(opened, made["id"], "done", "backfill", "unchanged", "Backfill: tried again; it still needs a look.", 11.0)
            opened.add(ManagedImportReceipt(intent_id=2, resource_key=f"{backfill.KEY}4", compound_key=f"{backfill.KEY}4", source_sha1=SHA1, expected_bytes=5,
                                            expected_metadata="{}", updated_at=1.0))
            opened.commit()
        self.assertEqual(self.call("POST", f"/api/exceptions/backfill/{MISSING}/leave-out"), (409, {"error": backfill_decisions.MAY_BE_SENT}))
        self.assertEqual(self.item(MISSING)[:2], ("exception", "missing"))
        with Session(self.engine) as opened:
            self.assertEqual(opened.scalars(select(ManagedBackfillDecision)).all(), [])
            self.assertEqual(opened.scalars(select(Event).where(Event.type == backfill_decisions.LEFT_OUT_EVENT)).all(), [])
            self.assertEqual(len(opened.scalars(select(RunRequest)).all()), 1)

    def test_a_listed_photo_that_may_already_be_in_immich_offers_check_again_but_not_leave_out(self):
        with Session(self.engine) as opened:
            item_id = opened.get(ManagedBackfillItem, MISSING).item_id
            opened.add(ManagedImportReceipt(intent_id=2, resource_key=f"{backfill.KEY}{item_id}", compound_key=f"{backfill.KEY}{item_id}", source_sha1=SHA1,
                                            expected_bytes=5, expected_metadata="{}", updated_at=1.0))
            opened.commit()
            self.assertTrue(backfill.copied(opened, item_id))
        self.assertEqual(self.rows("?state=needs_you&source=backfill")[("backfill", MISSING)]["actions"], ["check_again"])
        self.assertEqual(self.call("GET", f"/api/exceptions/backfill/{MISSING}")[1]["actions"], ["check_again"])
        self.assertEqual(self.call("POST", f"/api/exceptions/backfill/{MISSING}/leave-out"), (409, {"error": backfill_decisions.MAY_BE_SENT}))

    def test_a_run_of_a_left_out_photo_stays_readable_from_its_detail(self):
        made = self.call("POST", f"/api/exceptions/backfill/{MISSING}/run")[1]["run"]
        with Session(self.engine) as opened:
            run_requests.start(opened, made["id"], 10.0)
            run_requests.finish(opened, made["id"], "done", "backfill", "unchanged", "Backfill: tried again; it still needs a look.", 11.0)
        self.assertEqual(self.call("POST", f"/api/exceptions/backfill/{MISSING}/leave-out")[0], 200)
        status, body = self.call("GET", f"/api/exceptions/runs/{made['id']}")
        self.assertEqual((status, body["run"]["outcome"]), (200, "unchanged"))
        self.assertEqual(capital("missing"), exceptions.wrong_for("backfill_missing"))

import unittest

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from darkroom.domain import backfill, backfill_decisions, demo, exceptions, run_requests
from darkroom.server import routes
from darkroom.storage.models import DuplicateRemoval, Event, ManagedBackfillDecision, ManagedBackfillItem, ManagedImportReceipt, MediaItem, RunRequest
from tests.privacy import no_leaks
from tests.test_exceptions_list import ROW_KEYS, ExceptionsOfEveryKindWorld, capital
from tests.test_managed_holds import COORDINATE, DESCRIPTION, OWNER, SHA1
from tests import test_transfer_start

DETAIL_KEYS = ROW_KEYS - {"count", "ids"} | {"runs", "backfill", "step", "events"}
MISSING = 3
RECEIPT = 90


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
                         {("backfill", 2): ["send_alone"], ("backfill", 3): ["check_again", "leave_out"], ("backfill", 6): []})
        self.assertTrue(all(row["actions"] == [] for row in self.rows("?state=on_it&source=backfill").values()))
        offered = {reason: exceptions.backfill_actions(reason, "needs_you") for reason in backfill.REASONS}
        self.assertEqual({reason for reason, actions in offered.items() if "check_again" in actions},
                         {"missing", "changed", "unreadable", "live_ambiguous", "live_partial", "compound_conflict", "unusable", "not_in_immich", "unknown_offset", "no_instant",
                          "unwritable", "not_enriched", "not_settled", "not_linked"})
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
            opened.add(ManagedImportReceipt(id=RECEIPT, intent_id=2, resource_key=f"{backfill.KEY}4", compound_key=f"{backfill.KEY}4", source_sha1=SHA1, expected_bytes=5,
                                            expected_metadata="{}", updated_at=1.0))
            opened.commit()
        self.assertEqual(self.call("POST", f"/api/exceptions/backfill/{MISSING}/leave-out"), (409, {"error": backfill_decisions.MAY_BE_SENT}))
        self.assertEqual(self.item(MISSING)[:2], ("exception", "missing"))
        with Session(self.engine) as opened:
            self.assertEqual(opened.scalars(select(ManagedBackfillDecision)).all(), [])
            self.assertEqual(opened.scalars(select(Event).where(Event.type == backfill_decisions.LEFT_OUT_EVENT)).all(), [])
            self.assertEqual(len(opened.scalars(select(RunRequest)).all()), 1)

    def needing(self, reason, source="takeout", motion=None, path=None):
        with Session(self.engine) as opened:
            item = opened.get(MediaItem, 4)
            item.source, item.path = source, path or item.path
            row = opened.get(ManagedBackfillItem, MISSING)
            row.reason, row.motion = reason, motion
            opened.commit()
            found = self.photos / item.path
        found.parent.mkdir(parents=True, exist_ok=True)
        return found

    def sends(self, action, body=None):
        return self.call("POST", f"/api/exceptions/backfill/{MISSING}/{action}", body)

    def recorded(self):
        with Session(self.engine) as opened:
            return (len(opened.scalars(select(ManagedBackfillDecision)).all()), len(opened.scalars(select(RunRequest)).all()),
                    opened.get(MediaItem, 4).sha1)

    def earlier(self, reason, actions, looked):
        with Session(self.engine) as opened:
            opened.execute(delete(ManagedBackfillDecision))
            opened.execute(delete(RunRequest))
            opened.execute(update(MediaItem).where(MediaItem.id == 4).values(sha1=SHA1))
            opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.id == MISSING).values(checked_at=150.0 if looked else 50.0))
            for action in actions:
                values = {"send_as_is": {"prior_sha1": "0" * 40, "prior_bytes": 5, "sha1": SHA1, "bytes": 5},
                          "capture_time": {"offset_minutes": 120, "taken_local": "2019-09-04T08:30:15"}, "safe_name": {"upload_name": "generated_backfill-canary-4.jpg"},
                          "leave_out": {"undone_at": 90.0}}[action]
                opened.add(ManagedBackfillDecision(backfill_item_id=MISSING, action=action, prior_reason=reason, prior_since=1.0, decided_at=80.0 if action == "leave_out" else 100.0,
                                                   **values))
            opened.commit()

    def test_where_a_send_is_offered_after_earlier_decisions_list_detail_and_route_agree(self):
        bodies = {"send_as_is": None, "capture_time": {"offset_minutes": 120, "taken_local": "2019-09-04T08:30:15"}, "safe_name": None}
        histories = ((), ("send_as_is",), ("capture_time",), ("safe_name",), ("leave_out",), ("safe_name", "send_as_is"), ("safe_name", "capture_time"),
                     ("send_as_is", "capture_time"), ("leave_out", "safe_name", "send_as_is", "capture_time"))
        for reason, asked in (("changed", "send_as_is"), ("unreadable", "capture_time"), ("name_refused", "safe_name")):
            for history in histories:
                for looked in (False, True):
                    with self.subTest(reason=reason, history=history, looked=looked):
                        self.needing(reason, path="jo/google-only/generated\\backfill-canary-4.jpg").write_bytes(b"generated-file-canary-now")
                        self.earlier(reason, history, looked)
                        pending = (reason == "name_refused" and "safe_name" in history) or (reason == "changed" and "send_as_is" in history and not looked)
                        expected = ([] if pending else [asked]) + (["check_again"] if reason in backfill.CHECK_AGAIN or pending else []) + ["leave_out"]
                        self.assertEqual(self.rows("?state=needs_you&source=backfill")[("backfill", MISSING)]["actions"], expected)
                        self.assertEqual(self.call("GET", f"/api/exceptions/backfill/{MISSING}")[1]["actions"], expected)
                        for other in set(bodies) - {asked}:
                            self.assertEqual(self.sends(other.replace("_", "-"), bodies[other]), (409, {"error": backfill_decisions.NOT_SENDABLE}))
                        status, body = self.sends(asked.replace("_", "-"), bodies[asked])
                        self.assertEqual((status, body) if pending else (status, body["exception"]["backfill"]["decisions"][-1]["action"]),
                                         (409, {"error": backfill_decisions.CHOSEN}) if pending else (202, asked))
                        self.assertEqual(self.sends(asked.replace("_", "-"), bodies[asked]), (409, {"error": backfill_decisions.CHOSEN if pending else backfill_decisions.RUNNING}))
                        self.assertEqual(self.recorded()[:2], (len(history) + (0 if pending else 1), 0 if pending else 1))

    def test_a_refused_removal_of_the_copy_lets_it_be_sent_and_a_pending_one_withholds_the_send(self):
        self.needing("changed").write_bytes(b"generated-file-canary-now")
        with Session(self.engine) as opened:
            item = opened.get(MediaItem, 4)
            removal = DuplicateRemoval(person_id=item.person_id, kept_item_id=None, removed_item_id=4, kept_path="jo/originals/immich/kept.jpg", kept_sha1="1" * 40,
                                       removed_path=item.path, removed_sha1=SHA1, removed_source="takeout", rule="phone_better", tier=2, state="pending", created_at=1.0)
            opened.add(removal)
            opened.commit()
            removal_id = removal.id
        self.assertEqual(self.rows("?state=needs_you&source=backfill")[("backfill", MISSING)]["actions"], ["check_again", "leave_out"])
        self.assertEqual(self.call("GET", f"/api/exceptions/backfill/{MISSING}")[1]["actions"], ["check_again", "leave_out"])
        self.assertEqual(self.sends("send-as-is"), (409, {"error": backfill_decisions.REMOVING}))
        self.assertEqual(self.recorded(), (0, 0, SHA1))
        with Session(self.engine) as opened:
            opened.execute(update(DuplicateRemoval).where(DuplicateRemoval.id == removal_id).values(state="refused", reason="the records changed"))
            opened.commit()
        self.assertEqual(self.rows("?state=needs_you&source=backfill")[("backfill", MISSING)]["actions"], ["send_as_is", "check_again", "leave_out"])
        self.assertEqual(self.call("GET", f"/api/exceptions/backfill/{MISSING}")[1]["actions"], ["send_as_is", "check_again", "leave_out"])
        self.assertEqual(self.sends("send-as-is")[0], 202)
        self.assertEqual(self.recorded()[:2], (1, 1))

    def test_a_takeout_copy_outside_the_persons_google_only_folder_is_offered_no_send_and_the_route_refuses_one(self):
        bodies = {"send_as_is": None, "capture_time": {"offset_minutes": 120, "taken_local": "2019-09-04T08:30:15"}, "safe_name": None}
        for reason, asked in (("changed", "send_as_is"), ("unreadable", "capture_time"), ("name_refused", "safe_name")):
            for path in ("jo/originals/immich/generated\\backfill-canary-4.jpg", "kim/google-only/generated\\backfill-canary-4.jpg"):
                with self.subTest(reason=reason, path=path):
                    self.needing(reason, path=path).write_bytes(b"generated-file-canary-now")
                    self.assertNotIn(asked, self.rows("?state=needs_you&source=backfill")[("backfill", MISSING)]["actions"])
                    self.assertNotIn(asked, self.call("GET", f"/api/exceptions/backfill/{MISSING}")[1]["actions"])
                    self.assertEqual(self.sends(asked.replace("_", "-"), bodies[asked]), (409, {"error": backfill_decisions.NOT_SENDABLE}))
                    self.assertEqual(self.recorded()[:2], (0, 0))

    def test_the_new_routes_need_a_signed_in_session(self):
        for path in ("send-as-is", "capture-time", "safe-name"):
            with self.subTest(path=path):
                found = routes.find("POST", f"/api/exceptions/backfill/1/{path}")
                self.assertIsNotNone(found)
                self.assertEqual((found.auth, found.handler.__module__), ("session", "darkroom.server.api.exceptions"))

    def test_each_reason_offers_its_send_first_only_for_a_single_takeout_photo(self):
        for reason, action in (("changed", "send_as_is"), ("unreadable", "capture_time"), ("name_refused", "safe_name")):
            with self.subTest(reason=reason):
                self.needing(reason, path="jo/google-only/generated\\backfill-canary-4.jpg")
                self.assertEqual(self.rows("?state=needs_you&source=backfill")[("backfill", MISSING)]["actions"],
                                 [action, *exceptions.backfill_actions(reason, "needs_you")])
                self.assertEqual(self.call("GET", f"/api/exceptions/backfill/{MISSING}")[1]["actions"][0], action)
                self.needing(reason, source="phone")
                self.assertNotIn(action, self.rows("?state=needs_you&source=backfill")[("backfill", MISSING)]["actions"])
                self.needing(reason, motion="covered")
                self.assertNotIn(action, self.call("GET", f"/api/exceptions/backfill/{MISSING}")[1]["actions"])
        self.needing("name_refused", path="jo/google-only/generated-backfill-canary-4")
        self.assertEqual(self.call("GET", f"/api/exceptions/backfill/{MISSING}")[1]["actions"], ["leave_out"])

    def test_send_as_it_is_now_records_the_new_checksum_and_queues_its_run(self):
        self.needing("changed").write_bytes(b"generated-file-canary-now")
        with no_leaks(self, "generated-backfill-canary-4", COORDINATE, DESCRIPTION, OWNER, replies=[]):
            status, body = self.sends("send-as-is")
        self.assertEqual(status, 202, body)
        self.assertEqual(set(body), {"exception", "run"})
        self.assertEqual((body["run"]["kind"], body["run"]["item_id"], body["run"]["state"]), ("backfill", MISSING, "queued"))
        decision = body["exception"]["backfill"]["decisions"][0]
        self.assertEqual((decision["action"], decision["prior_reason"], decision["prior_sha1"], decision["undone_at"]), ("send_as_is", "changed", SHA1, None))
        self.assertEqual(self.recorded()[2], decision["sha1"])
        self.assertEqual([event["type"] for event in body["exception"]["events"]], [backfill_decisions.SENT_EVENT])
        self.assertEqual((body["exception"]["state"], body["exception"]["last_run"]["id"]), ("needs_you", body["run"]["id"]))
        self.assertEqual(self.sends("send-as-is"), (409, {"error": backfill_decisions.RUNNING}))
        self.assertEqual(self.recorded()[:2], (1, 1))

    def test_send_as_it_is_now_is_refused_without_a_new_file_and_changes_nothing(self):
        path = self.needing("changed")
        self.assertEqual(self.sends("send-as-is"), (409, {"error": backfill_decisions.GONE}))
        path.write_bytes(b"")
        self.assertEqual(self.sends("send-as-is"), (409, {"error": backfill_decisions.EMPTY}))
        self.needing("unreadable")
        path.write_bytes(b"generated-file-canary-now")
        self.assertEqual(self.sends("send-as-is"), (409, {"error": backfill_decisions.NOT_SENDABLE}))
        self.assertEqual(self.recorded(), (0, 0, SHA1))
        self.assertEqual(self.call("POST", "/api/exceptions/backfill/4/send-as-is"), (404, {"error": "no such exception"}))
        self.assertEqual(self.call("POST", "/api/exceptions/backfill/999/send-as-is"), (404, {"error": "no such exception"}))

    def test_supply_the_capture_time_records_it_and_queues_its_run(self):
        self.needing("unreadable")
        status, body = self.sends("capture-time", {"offset_minutes": 120, "taken_local": "2019-09-04T08:30:15"})
        self.assertEqual(status, 202, body)
        decision = body["exception"]["backfill"]["decisions"][0]
        self.assertEqual((decision["action"], decision["offset_minutes"], decision["taken_local"]), ("capture_time", 120, "2019-09-04T08:30:15"))
        self.assertEqual([event["type"] for event in body["exception"]["events"]], [backfill_decisions.TIME_EVENT])
        self.assertEqual(self.sends("capture-time", {"offset_minutes": 120, "taken_local": "2019-09-04T08:30:15"}), (409, {"error": backfill_decisions.RUNNING}))
        self.assertEqual(self.recorded()[:2], (1, 1))

    def test_a_capture_time_that_is_not_one_is_refused(self):
        self.needing("unreadable")
        for body, expected in (({"offset_minutes": 7, "taken_local": "2019-09-04T08:30:15"}, 422), ({"taken_local": "2019-09-04T08:30:15"}, 422),
                               ({"offset_minutes": 120, "taken_local": "yesterday"}, 422), ({"offset_minutes": 120, "taken_local": "2019-09-04T08:30:15", "x": 1}, 422)):
            with self.subTest(body=body):
                self.assertEqual(self.sends("capture-time", body)[0], expected)
        self.assertEqual(self.call("POST", f"/api/exceptions/backfill/{MISSING}/capture-time", raw=b"[")[0], 400)
        self.needing("changed")
        self.assertEqual(self.sends("capture-time", {"offset_minutes": 120, "taken_local": "2019-09-04T08:30:15"}), (409, {"error": backfill_decisions.NOT_SENDABLE}))
        self.assertEqual(self.recorded(), (0, 0, SHA1))

    def test_send_under_a_safe_name_records_the_name_and_queues_its_run(self):
        self.needing("name_refused", path="jo/google-only/generated\\backfill-canary-4.jpg")
        status, body = self.sends("safe-name")
        self.assertEqual(status, 202, body)
        decision = body["exception"]["backfill"]["decisions"][0]
        self.assertEqual((decision["action"], decision["upload_name"]), ("safe_name", "generated_backfill-canary-4.jpg"))
        self.assertEqual([event["type"] for event in body["exception"]["events"]], [backfill_decisions.NAME_EVENT])
        self.assertEqual(self.sends("safe-name"), (409, {"error": backfill_decisions.RUNNING}))
        self.needing("missing")
        self.assertEqual(self.sends("leave-out"), (409, {"error": backfill_decisions.RUNNING}))
        self.assertEqual(self.recorded()[:2], (1, 1))

    def test_a_send_is_never_undone_and_leaves_leave_out_open(self):
        self.needing("name_refused", path="jo/google-only/generated\\backfill-canary-4.jpg")
        self.assertEqual(self.sends("safe-name")[0], 202)
        self.assertEqual(self.sends("undo"), (409, {"error": backfill_decisions.NOT_LEFT_OUT}))
        with Session(self.engine) as opened:
            made = opened.scalars(select(RunRequest)).one()
            run_requests.start(opened, made.id, 10.0)
            run_requests.finish(opened, made.id, "done", "backfill", "unchanged", "Backfill: tried again; it still needs a look.", 11.0)
        self.assertEqual(self.call("GET", f"/api/exceptions/backfill/{MISSING}")[1]["actions"], ["check_again", "leave_out"])
        self.assertEqual(self.rows("?state=needs_you&source=backfill")[("backfill", MISSING)]["actions"], ["check_again", "leave_out"])
        self.assertEqual(self.sends("safe-name"), (409, {"error": backfill_decisions.CHOSEN}))
        status, body = self.call("POST", f"/api/exceptions/backfill/{MISSING}/run")
        self.assertEqual((status, body["run"]["state"]), (202, "queued"), body)
        with Session(self.engine) as opened:
            run_requests.start(opened, body["run"]["id"], 12.0)
            run_requests.finish(opened, body["run"]["id"], "done", "backfill", "unchanged", "Backfill: the share check failed, so nothing was tried.", 13.0)
        status, body = self.sends("leave-out")
        self.assertEqual(status, 200, body)
        self.assertEqual([decision["action"] for decision in body["exception"]["backfill"]["decisions"]], ["safe_name", "leave_out"])

    def test_a_listed_photo_that_may_already_be_in_immich_offers_check_again_but_not_leave_out(self):
        with Session(self.engine) as opened:
            item_id = opened.get(ManagedBackfillItem, MISSING).item_id
            opened.add(ManagedImportReceipt(id=RECEIPT, intent_id=2, resource_key=f"{backfill.KEY}{item_id}", compound_key=f"{backfill.KEY}{item_id}", source_sha1=SHA1,
                                            expected_bytes=5, expected_metadata="{}", updated_at=1.0))
            opened.commit()
            self.assertTrue(backfill.copied(opened, item_id))
        self.assertEqual(self.rows("?state=needs_you&source=backfill")[("backfill", MISSING)]["actions"], ["check_again"])
        self.assertEqual(self.call("GET", f"/api/exceptions/backfill/{MISSING}")[1]["actions"], ["check_again"])
        self.assertEqual(self.call("POST", f"/api/exceptions/backfill/{MISSING}/leave-out"), (409, {"error": backfill_decisions.MAY_BE_SENT}))

    def test_a_listed_photo_that_may_already_be_in_immich_is_offered_no_send(self):
        for reason, path in (("changed", "send-as-is"), ("unreadable", "capture-time"), ("name_refused", "safe-name")):
            with self.subTest(reason=reason):
                self.needing(reason, path="jo/google-only/generated\\backfill-canary-4.jpg").write_bytes(b"generated-file-canary-now")
                with Session(self.engine) as opened:
                    item_id = opened.get(ManagedBackfillItem, MISSING).item_id
                    if not backfill.copied(opened, item_id):
                        opened.add(ManagedImportReceipt(id=RECEIPT, intent_id=2, resource_key=f"{backfill.KEY}{item_id}", compound_key=f"{backfill.KEY}{item_id}", source_sha1=SHA1,
                                                        expected_bytes=5, expected_metadata="{}", updated_at=1.0))
                        opened.commit()
                expected = [action for action in ("check_again",) if reason in backfill.CHECK_AGAIN]
                self.assertEqual(self.rows("?state=needs_you&source=backfill")[("backfill", MISSING)]["actions"], expected)
                self.assertEqual(self.call("GET", f"/api/exceptions/backfill/{MISSING}")[1]["actions"], expected)
                self.assertEqual(self.sends(path, {"offset_minutes": 120, "taken_local": "2019-09-04T08:30:15"} if path == "capture-time" else None),
                                 (409, {"error": backfill_decisions.MAY_BE_SENT}))
        self.assertEqual(self.recorded()[:2], (0, 0))

    def test_a_run_of_a_left_out_photo_stays_readable_from_its_detail(self):
        made = self.call("POST", f"/api/exceptions/backfill/{MISSING}/run")[1]["run"]
        with Session(self.engine) as opened:
            run_requests.start(opened, made["id"], 10.0)
            run_requests.finish(opened, made["id"], "done", "backfill", "unchanged", "Backfill: tried again; it still needs a look.", 11.0)
        self.assertEqual(self.call("POST", f"/api/exceptions/backfill/{MISSING}/leave-out")[0], 200)
        status, body = self.call("GET", f"/api/exceptions/runs/{made['id']}")
        self.assertEqual((status, body["run"]["outcome"]), (200, "unchanged"))
        self.assertEqual(capital("missing"), exceptions.wrong_for("backfill_missing"))

    def test_the_demo_reset_is_not_there_outside_a_demo(self):
        self.assertEqual(self.call("POST", "/api/demo/backfill", {"state": "changed"}), (404, {"error": "not found"}))


class DemoChangedOnDiskTests(unittest.TestCase):
    setUp = test_transfer_start.DemoServerTests.setUp
    call = test_transfer_start.DemoServerTests.call

    def changed(self):
        rows = self.call("GET", "/api/exceptions?state=needs_you&source=backfill&grouped=0")[1]["rows"]
        return next(row for row in rows if row["name"] == demo.CHANGED_ON_DISK)

    def test_the_demo_photo_changed_on_disk_is_sent_as_it_is_now_and_the_reset_puts_it_back(self):
        row = self.changed()
        self.assertEqual((row["type"], row["actions"]), ("backfill_changed", ["send_as_is", "check_again", "leave_out"]))
        before = self.call("GET", f"/api/exceptions/backfill/{row['id']}")[1]
        status, body = self.call("POST", f"/api/exceptions/backfill/{row['id']}/send-as-is")
        self.assertEqual((status, body["run"]["state"], body["exception"]["backfill"]["decisions"][0]["prior_sha1"]), (202, "queued", demo.CHANGED_SHA1))
        self.assertEqual(body["exception"]["actions"], ["check_again", "leave_out"])
        self.assertEqual(self.call("POST", f"/api/exceptions/backfill/{row['id']}/send-as-is"), (409, {"error": backfill_decisions.RUNNING}))
        self.assertEqual(self.call("POST", "/api/demo/backfill", {"state": "changed"}), (200, {"ok": True}))
        after = self.call("GET", f"/api/exceptions/backfill/{row['id']}")[1]
        self.assertEqual((after["backfill"]["decisions"], after["runs"], after["events"], after["actions"]), ([], [], [], before["actions"]))
        self.assertEqual(self.call("POST", f"/api/exceptions/backfill/{row['id']}/send-as-is")[0], 202)
        for body in ({}, {"state": "sideways"}):
            self.assertEqual(self.call("POST", "/api/demo/backfill", body)[0], 400)

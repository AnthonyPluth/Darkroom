import unittest

from sqlalchemy import select
from sqlalchemy.orm import Session

from darkroom.domain import backfill, backfill_decisions, demo, exceptions
from darkroom.server import routes
from darkroom.storage.models import Event, ManagedBackfillDecision, ManagedBackfillItem, ManagedImportReceipt, RunRequest
from tests.privacy import no_leaks
from tests import test_exceptions_backfill_actions as actions, test_transfer_start
from tests.test_exceptions_list import ExceptionsOfEveryKindWorld
from tests.test_managed_holds import COORDINATE, DESCRIPTION, OWNER, SHA1

LIVE_PATHS = ("companion", "split", "half-alone", "accept-parts", "new-live-photo")


class BackfillLiveChoicesApiTests(ExceptionsOfEveryKindWorld):
    rows = actions.BackfillActionsApiTests.rows
    needing = actions.BackfillActionsApiTests.needing
    sends = actions.BackfillActionsApiTests.sends

    def decided(self):
        with Session(self.engine) as opened:
            return ([(decision.action, decision.companion_id) for decision in opened.scalars(select(ManagedBackfillDecision))],
                    len(opened.scalars(select(RunRequest)).all()))

    def held_with_its_receipt(self):
        with Session(self.engine) as opened:
            row = opened.get(ManagedBackfillItem, actions.MISSING)
            if opened.get(ManagedImportReceipt, actions.RECEIPT) is None:
                opened.add(ManagedImportReceipt(id=actions.RECEIPT, intent_id=2, resource_key=f"{backfill.KEY}{row.item_id}", compound_key=f"{backfill.KEY}{row.item_id}",
                                                source_sha1=SHA1, expected_bytes=5, expected_metadata="{}", updated_at=1.0))
                opened.flush()
            row.receipt_id = actions.RECEIPT
            opened.commit()

    def test_the_live_photo_routes_need_a_signed_in_session(self):
        for path in LIVE_PATHS:
            with self.subTest(path=path):
                found = routes.find("POST", f"/api/exceptions/backfill/1/{path}")
                self.assertIsNotNone(found)
                self.assertEqual((found.auth, found.handler.__module__), ("session", "darkroom.server.api.exceptions"))

    def test_each_live_reason_offers_only_the_choices_that_can_be_made_before_check_again(self):
        for reason, offered in (("live_partial", ["half_alone"]), ("live_ambiguous", ["split"]), ("compound_conflict", ["accept_parts"])):
            with self.subTest(reason=reason):
                self.needing(reason)
                if reason == "compound_conflict":
                    self.held_with_its_receipt()
                self.assertEqual(self.rows("?state=needs_you&source=backfill")[("backfill", actions.MISSING)]["actions"],
                                 [*offered, *exceptions.backfill_actions(reason, "needs_you")])
                detail = self.call("GET", f"/api/exceptions/backfill/{actions.MISSING}")[1]
                self.assertEqual((detail["actions"][:len(offered)], detail["backfill"]["companions"]), (offered, []))
                self.needing(reason, source="phone")
                self.assertFalse(set(self.call("GET", f"/api/exceptions/backfill/{actions.MISSING}")[1]["actions"]) & set(backfill_decisions.LIVE_FOR))

    def test_send_the_half_alone_records_the_choice_once_and_queues_its_run(self):
        self.needing("live_partial")
        with no_leaks(self, "generated-backfill-canary-4", COORDINATE, DESCRIPTION, OWNER, replies=[]):
            status, body = self.sends("half-alone")
        self.assertEqual(status, 202, body)
        self.assertEqual(set(body), {"exception", "run"})
        self.assertEqual((body["run"]["kind"], body["run"]["item_id"], body["run"]["state"]), ("backfill", actions.MISSING, "queued"))
        decision = body["exception"]["backfill"]["decisions"][0]
        self.assertEqual((decision["action"], decision["prior_reason"], decision["companion_id"], decision["companion"]), ("half_alone", "live_partial", None, None))
        self.assertEqual([event["type"] for event in body["exception"]["events"]], [backfill_decisions.LIVE_EVENTS["half_alone"][0]])
        self.assertEqual(body["exception"]["actions"], ["check_again", "leave_out"])
        self.assertEqual(self.sends("half-alone"), (409, {"error": backfill_decisions.RUNNING}))
        with Session(self.engine) as opened:
            opened.query(RunRequest).delete()
            opened.commit()
        self.assertEqual(self.sends("half-alone"), (409, {"error": backfill_decisions.LIVE_CHOSEN}))
        self.assertEqual(self.decided(), ([("half_alone", None)], 0))
        with Session(self.engine) as opened:
            detail = opened.scalars(select(Event.detail).where(Event.type == backfill_decisions.LIVE_EVENTS["half_alone"][0])).one()
        self.assertEqual(detail, backfill_decisions.LIVE_EVENTS["half_alone"][1])

    def test_accept_parts_records_the_choice_for_the_photo_and_queues_its_run(self):
        self.needing("compound_conflict")
        status, body = self.sends("accept-parts")
        self.assertEqual(status, 202, body)
        self.assertEqual([decision["action"] for decision in body["exception"]["backfill"]["decisions"]], ["accept_parts"])
        self.assertEqual([event["type"] for event in body["exception"]["events"]], [backfill_decisions.LIVE_EVENTS["accept_parts"][0]])
        self.assertEqual(self.decided(), ([("accept_parts", None)], 1))

    def test_a_choice_for_another_reason_or_with_nothing_to_choose_is_refused_and_changes_nothing(self):
        self.needing("live_partial")
        for path, expected in (("split", backfill_decisions.NOT_LIVE), ("accept-parts", backfill_decisions.NOT_LIVE),
                               ("new-live-photo", backfill_decisions.NOT_LIVE)):
            with self.subTest(path=path):
                self.assertEqual(self.sends(path), (409, {"error": expected}))
        self.assertEqual(self.sends("companion", {"companion_id": 1}), (409, {"error": backfill_decisions.NOT_LIVE}))
        self.needing("live_ambiguous")
        self.assertEqual(self.sends("companion", {"companion_id": 1}), (409, {"error": backfill_decisions.NOT_A_CANDIDATE}))
        self.assertEqual(self.sends("companion", {"companion_id": actions.MISSING}), (409, {"error": backfill_decisions.NOT_A_CANDIDATE}))
        self.needing("compound_conflict")
        self.assertEqual(self.sends("new-live-photo"), (409, {"error": backfill_decisions.NO_PAIR_HELD}))
        self.needing("missing")
        self.assertEqual(self.sends("half-alone"), (409, {"error": backfill_decisions.NOT_LIVE}))
        for path in LIVE_PATHS:
            with self.subTest(path=path):
                self.assertEqual(self.call("POST", f"/api/exceptions/backfill/999/{path}", {"companion_id": 1} if path == "companion" else None),
                                 (404, {"error": "no such exception"}))
        self.assertEqual(self.decided(), ([], 0))

    def test_a_companion_body_that_is_not_one_is_refused(self):
        self.needing("live_ambiguous")
        for body in ({}, {"companion_id": 0}, {"companion_id": "2"}, {"companion_id": 2, "x": 1}):
            with self.subTest(body=body):
                self.assertEqual(self.sends("companion", body)[0], 400)
        self.assertEqual(self.call("POST", f"/api/exceptions/backfill/{actions.MISSING}/companion", raw=b"[")[0], 400)
        self.assertEqual(self.decided(), ([], 0))

    def test_a_listed_photo_that_may_already_be_in_immich_is_offered_only_the_choice_about_what_immich_holds(self):
        with Session(self.engine) as opened:
            item_id = opened.get(ManagedBackfillItem, actions.MISSING).item_id
            opened.add(ManagedImportReceipt(id=actions.RECEIPT, intent_id=2, resource_key=f"{backfill.KEY}{item_id}", compound_key=f"{backfill.KEY}{item_id}", source_sha1=SHA1,
                                            expected_bytes=5, expected_metadata="{}", updated_at=1.0))
            opened.commit()
        for reason, offered, refused in (("live_partial", ["check_again"], "half-alone"), ("live_ambiguous", ["check_again"], "split"),
                                         ("compound_conflict", ["accept_parts", "check_again"], None)):
            with self.subTest(reason=reason):
                self.needing(reason)
                if reason == "compound_conflict":
                    self.held_with_its_receipt()
                self.assertEqual(self.rows("?state=needs_you&source=backfill")[("backfill", actions.MISSING)]["actions"], offered)
                self.assertEqual(self.call("GET", f"/api/exceptions/backfill/{actions.MISSING}")[1]["actions"], offered)
                if refused is not None:
                    self.assertEqual(self.sends(refused), (409, {"error": backfill_decisions.MAY_BE_SENT}))
        self.assertEqual(self.decided(), ([], 0))
        self.assertEqual(self.sends("accept-parts")[0], 202)

class DemoLiveUnclearTests(unittest.TestCase):
    setUp = test_transfer_start.DemoServerTests.setUp
    call = test_transfer_start.DemoServerTests.call

    def unclear(self):
        rows = self.call("GET", "/api/exceptions?state=needs_you&source=backfill&grouped=0")[1]["rows"]
        return {row["name"]: row for row in rows if row["name"] in demo.LIVE_UNCLEAR}

    def test_the_demo_live_photo_pairs_with_its_companion_and_the_reset_puts_both_back(self):
        rows = self.unclear()
        still, video = (rows[name] for name in demo.LIVE_UNCLEAR)
        self.assertEqual({(row["type"], tuple(row["actions"])) for row in rows.values()}, {("backfill_live_ambiguous", ("companion", "split", "check_again"))})
        before = self.call("GET", f"/api/exceptions/backfill/{still['id']}")[1]
        self.assertEqual(before["backfill"]["companions"], [{"id": video["id"], "name": demo.LIVE_UNCLEAR[1]}])
        status, body = self.call("POST", f"/api/exceptions/backfill/{still['id']}/companion", {"companion_id": video["id"]})
        self.assertEqual((status, body["run"]["state"]), (202, "queued"), body)
        self.assertEqual([(decision["action"], decision["companion"]) for decision in body["exception"]["backfill"]["decisions"]], [("companion", demo.LIVE_UNCLEAR[1])])
        self.assertEqual(self.call("GET", f"/api/exceptions/backfill/{video['id']}")[1]["backfill"]["decisions"][0]["companion"], demo.LIVE_UNCLEAR[0])
        self.assertEqual(self.call("POST", "/api/demo/backfill", {"state": "live"}), (200, {"ok": True}))
        for row in (still, video):
            after = self.call("GET", f"/api/exceptions/backfill/{row['id']}")[1]
            self.assertEqual((after["backfill"]["decisions"], after["runs"], after["events"]), ([], [], []))
        self.assertEqual(self.call("GET", f"/api/exceptions/backfill/{still['id']}")[1]["actions"], before["actions"])

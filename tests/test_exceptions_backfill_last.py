import unittest

from sqlalchemy import select
from sqlalchemy.orm import Session

from darkroom.domain import backfill_decisions, demo, exceptions
from darkroom.server import routes
from darkroom.storage.models import Event, Export, GoogleAccount, ManagedAssetVersion, ManagedBackfillDecision, ManagedBackfillItem, RunRequest
from tests import test_exceptions_backfill_actions as actions, test_transfer_start
from tests.privacy import no_leaks
from tests.test_exceptions_list import ExceptionsOfEveryKindWorld
from tests.test_managed_holds import ASSET, COORDINATE, DESCRIPTION, OWNER, SHA1

MORE_PATHS = ("new-copy", "send-to-immich", "source-account", "off-pixels", "retry-pixels", "send-alone")
EXPIRED_ROW = 2
PHONE_PATH = "jo/originals/immich/2024/generated-backfill-canary-4.jpg"
CANARIES = ("generated-backfill-canary-3", "generated-backfill-canary-4", COORDINATE, DESCRIPTION, OWNER)


class BackfillLastActionsApiTests(ExceptionsOfEveryKindWorld):
    rows = actions.BackfillActionsApiTests.rows
    needing = actions.BackfillActionsApiTests.needing
    sends = actions.BackfillActionsApiTests.sends

    def mapped(self, reason):
        self.needing(reason)
        with Session(self.engine) as opened:
            if opened.get(ManagedAssetVersion, 1) is None:
                opened.add(ManagedAssetVersion(id=1, person_id=1, owner_id=OWNER, asset_id=ASSET, sha1=SHA1, bytes=5, kind="IMAGE", metadata_snapshot="{}", seen_at=1.0))
                opened.flush()
            row = opened.get(ManagedBackfillItem, actions.MISSING)
            row.outcome, row.version_id = "mapped", 1
            opened.commit()

    def decided(self):
        with Session(self.engine) as opened:
            return ([(decision.backfill_item_id, decision.action, decision.account_id) for decision in opened.scalars(select(ManagedBackfillDecision))],
                    len(opened.scalars(select(RunRequest)).all()))

    def offered(self, row_id=actions.MISSING):
        return self.rows("?state=needs_you&source=backfill")[("backfill", row_id)]["actions"]

    def test_the_new_routes_need_a_signed_in_session(self):
        for path in MORE_PATHS:
            with self.subTest(path=path):
                found = routes.find("POST", f"/api/exceptions/backfill/1/{path}")
                self.assertIsNotNone(found)
                self.assertEqual((found.auth, found.handler.__module__), ("session", "darkroom.server.api.exceptions"))

    def test_each_reason_offers_what_the_design_lists(self):
        self.needing("unusable")
        self.assertEqual(self.offered(), ["send_new", "check_again", "leave_out"])
        self.needing("not_in_immich", source="phone", path=PHONE_PATH)
        self.assertEqual(self.offered(), ["send_to_immich", "check_again"])
        self.mapped("no_source_account")
        self.assertEqual(self.offered(), ["source_account", "off_pixels"])
        detail = self.call("GET", f"/api/exceptions/backfill/{actions.MISSING}")[1]
        with Session(self.engine) as opened:
            email = opened.get(GoogleAccount, 1).email
        self.assertEqual(detail["backfill"]["accounts"], [{"id": 1, "email": email}])
        self.mapped("pixel_refused")
        self.assertEqual(self.offered(), ["retry_pixels", "check_again"])
        self.assertEqual(self.call("GET", f"/api/exceptions/backfill/{actions.MISSING}")[1]["backfill"]["accounts"], [])
        self.assertEqual(self.offered(EXPIRED_ROW), ["send_alone"])
        with Session(self.engine) as opened:
            opened.get(Export, 2).status = "failed"
            opened.commit()
        self.assertEqual(self.offered(EXPIRED_ROW), ["retry_import"])

    def test_a_photo_that_is_not_a_single_file_is_offered_no_send(self):
        self.needing("unusable", motion="covered")
        self.assertEqual(self.offered(), ["check_again", "leave_out"])
        self.assertEqual(self.sends("new-copy"), (409, {"error": backfill_decisions.NOT_SINGLE}))
        self.needing("not_in_immich", source="phone", path="jo/originals/elsewhere/generated-backfill-canary-4.jpg")
        self.assertEqual(self.offered(), ["check_again"])
        self.assertEqual(self.sends("send-to-immich"), (409, {"error": backfill_decisions.NOT_SINGLE}))
        self.assertEqual(self.decided(), ([], 0))

    def test_each_send_records_the_choice_once_and_queues_its_run(self):
        for path, action, reason in (("new-copy", "send_new", "unusable"), ("send-to-immich", "send_to_immich", "not_in_immich")):
            with self.subTest(path=path):
                with Session(self.engine) as opened:
                    opened.query(ManagedBackfillDecision).delete()
                    opened.query(RunRequest).delete()
                    opened.query(Event).delete()
                    opened.commit()
                if reason == "not_in_immich":
                    self.needing(reason, source="phone", path=PHONE_PATH)
                else:
                    self.needing(reason)
                with no_leaks(self, *CANARIES, replies=[]):
                    status, body = self.sends(path)
                self.assertEqual(status, 202, body)
                self.assertEqual((body["run"]["kind"], body["run"]["item_id"], body["run"]["state"]), ("backfill", actions.MISSING, "queued"))
                decision = body["exception"]["backfill"]["decisions"][0]
                self.assertEqual((decision["action"], decision["prior_reason"], decision["account_id"]), (action, reason, None))
                self.assertEqual([event["type"] for event in body["exception"]["events"]], [backfill_decisions.MORE_EVENTS[action][0]])
                self.assertEqual(self.sends(path), (409, {"error": backfill_decisions.RUNNING}))
                with Session(self.engine) as opened:
                    opened.query(RunRequest).delete()
                    opened.commit()
                self.assertEqual(self.sends(path), (409, {"error": backfill_decisions.CHOSEN}))
                self.assertEqual(self.decided(), ([(actions.MISSING, action, None)], 0))
                with Session(self.engine) as opened:
                    detail = opened.scalars(select(Event.detail).where(Event.type == backfill_decisions.MORE_EVENTS[action][0])).one()
                self.assertEqual(detail, backfill_decisions.MORE_EVENTS[action][1])

    def test_sending_a_photo_of_an_expired_export_alone_queues_its_run_and_then_offers_check_again(self):
        with no_leaks(self, *CANARIES, replies=[]):
            status, body = self.call("POST", f"/api/exceptions/backfill/{EXPIRED_ROW}/send-alone")
        self.assertEqual(status, 202, body)
        self.assertEqual((body["run"]["item_id"], body["exception"]["backfill"]["decisions"][0]["action"]), (EXPIRED_ROW, "send_alone"))
        with Session(self.engine) as opened:
            opened.query(RunRequest).delete()
            opened.commit()
        self.assertEqual(self.offered(EXPIRED_ROW), ["check_again"])
        self.assertEqual(self.call("POST", f"/api/exceptions/backfill/{EXPIRED_ROW}/send-alone"), (409, {"error": backfill_decisions.CHOSEN}))
        with Session(self.engine) as opened:
            opened.get(Export, 2).status = "failed"
            opened.commit()
        self.assertEqual(self.call("POST", f"/api/exceptions/backfill/{EXPIRED_ROW}/send-alone"), (409, {"error": backfill_decisions.NOT_EXPIRED}))

    def test_choosing_the_account_records_it_and_queues_the_run_that_moves_the_copies(self):
        self.mapped("no_source_account")
        with no_leaks(self, *CANARIES, replies=[]):
            status, body = self.sends("source-account", {"account_id": 1})
        self.assertEqual(status, 202, body)
        decision = body["exception"]["backfill"]["decisions"][0]
        with Session(self.engine) as opened:
            email = opened.get(GoogleAccount, 1).email
        self.assertEqual((decision["action"], decision["account_id"], decision["account"]), ("source_account", 1, email))
        self.assertEqual(self.decided(), ([(actions.MISSING, "source_account", 1)], 1))

    def test_an_account_that_does_not_serve_the_person_or_a_body_that_is_not_one_is_refused(self):
        self.mapped("no_source_account")
        with Session(self.engine) as opened:
            opened.add(GoogleAccount(id=7, email="other@x.test", default_person_id=2, created=1.0))
            opened.commit()
        for account in (7, 999):
            with self.subTest(account=account):
                self.assertEqual(self.sends("source-account", {"account_id": account}), (409, {"error": backfill_decisions.NO_ACCOUNT}))
        for body in ({}, {"account_id": 0}, {"account_id": "1"}, {"account_id": 1, "x": 1}):
            with self.subTest(body=body):
                self.assertEqual(self.sends("source-account", body)[0], 400)
        self.assertEqual(self.call("POST", f"/api/exceptions/backfill/{actions.MISSING}/source-account", raw=b"[")[0], 400)
        self.assertEqual(self.decided(), ([], 0))

    def test_leaving_it_off_the_pixels_finishes_it_at_once(self):
        self.mapped("no_source_account")
        with no_leaks(self, *CANARIES, replies=[]):
            status, body = self.sends("off-pixels")
        self.assertEqual(status, 200, body)
        self.assertEqual(set(body), {"exception"})
        found = body["exception"]
        self.assertEqual((found["state"], found["wrong"], found["actions"]), ("finished", backfill_decisions.OFF_TEXT, []))
        self.assertEqual([event["type"] for event in found["events"]], ["backfill_off_pixels"])
        self.assertEqual(self.decided(), ([(actions.MISSING, "off_pixels", None)], 0))
        self.assertEqual(self.sends("off-pixels"), (404, {"error": "no such exception"}))
        self.assertEqual(self.sends("source-account", {"account_id": 1}), (404, {"error": "no such exception"}))
        self.assertEqual(self.decided(), ([(actions.MISSING, "off_pixels", None)], 0))

    def test_retrying_the_pixel_copies_queues_a_run_each_time(self):
        self.mapped("pixel_refused")
        status, body = self.sends("retry-pixels")
        self.assertEqual((status, body["exception"]["backfill"]["decisions"][0]["action"]), (202, "retry_pixels"))
        self.assertEqual(self.sends("retry-pixels"), (409, {"error": backfill_decisions.RUNNING}))
        with Session(self.engine) as opened:
            opened.query(RunRequest).delete()
            opened.commit()
        self.assertEqual(self.sends("retry-pixels")[0], 202)

    def test_a_choice_for_another_reason_or_an_unknown_photo_is_refused_and_changes_nothing(self):
        self.needing("missing")
        for path in MORE_PATHS:
            with self.subTest(path=path):
                body = {"account_id": 1} if path == "source-account" else None
                self.assertEqual(self.sends(path, body), (409, {"error": backfill_decisions.NOT_MORE}))
                self.assertEqual(self.call("POST", f"/api/exceptions/backfill/999/{path}", body), (404, {"error": "no such exception"}))
        self.assertEqual(self.decided(), ([], 0))
        self.assertEqual(exceptions.backfill_actions("unusable", "on_it", more=["send_new"]), [])


class DemoNoAccountTests(unittest.TestCase):
    setUp = test_transfer_start.DemoServerTests.setUp
    call = test_transfer_start.DemoServerTests.call

    def unknown(self):
        rows = self.call("GET", "/api/exceptions?state=needs_you&source=backfill&grouped=0")[1]["rows"]
        return next(row for row in rows if row["name"] == demo.NO_ACCOUNT)

    def test_the_demo_photo_takes_its_google_account_and_the_reset_puts_it_back(self):
        row = self.unknown()
        self.assertEqual((row["type"], row["actions"]), ("backfill_no_source_account", ["source_account", "off_pixels"]))
        before = self.call("GET", f"/api/exceptions/backfill/{row['id']}")[1]
        self.assertEqual([account["email"] for account in before["backfill"]["accounts"]], ["avery.photos@example.com"])
        status, body = self.call("POST", f"/api/exceptions/backfill/{row['id']}/source-account", {"account_id": before["backfill"]["accounts"][0]["id"]})
        self.assertEqual((status, body["run"]["state"]), (202, "queued"), body)
        self.assertEqual(body["exception"]["backfill"]["decisions"][0]["account"], "avery.photos@example.com")
        self.assertEqual(self.call("POST", "/api/demo/backfill", {"state": "account"}), (200, {"ok": True}))
        after = self.call("GET", f"/api/exceptions/backfill/{row['id']}")[1]
        self.assertEqual((after["backfill"]["decisions"], after["runs"], after["events"], after["actions"]), ([], [], [], before["actions"]))
        status, body = self.call("POST", f"/api/exceptions/backfill/{row['id']}/off-pixels")
        self.assertEqual((status, body["exception"]["state"]), (200, "finished"), body)
        self.assertEqual(self.call("POST", "/api/demo/backfill", {"state": "account"}), (200, {"ok": True}))
        self.assertEqual(self.unknown()["actions"], ["source_account", "off_pixels"])

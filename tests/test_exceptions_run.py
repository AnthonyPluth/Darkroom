from unittest import mock

from sqlalchemy import select
from sqlalchemy.orm import Session

from darkroom.domain import run_requests
from darkroom.server import handler, jobs, routes
from darkroom.storage.models import ManagedBackfillItem, ManagedHoldResolution, ManagedImportIntent, ManagedImportReceipt, MediaItem, RunRequest, TickAttempt
from tests.privacy import no_leaks
from tests.test_managed_holds import COORDINATE, DESCRIPTION, ENTRY_NAME, OWNER, SHA1, HoldsWorld

RUN_KEYS = {"id", "kind", "item_id", "state", "asked_by", "asked_at", "started_at", "finished_at", "step", "outcome", "result"}


class ExceptionRunTests(HoldsWorld):
    def setUp(self):
        super().setUp()
        self.woken = []
        self.batches = []
        for name, hook in (("wake", lambda name: self.woken.append(name)), ("backfill", lambda people, requests: self.batches.append((set(people), set(requests))))):
            patcher = mock.patch.object(handler.Handler, name, staticmethod(hook))
            patcher.start()
            self.addCleanup(patcher.stop)

    def add(self, *rows):
        with Session(self.engine) as opened:
            opened.add_all(rows)
            opened.commit()

    def requests(self):
        with Session(self.engine) as opened:
            return [(row.kind, row.item_id, row.state) for row in opened.scalars(select(RunRequest).order_by(RunRequest.id))]

    def test_every_run_route_needs_a_signed_in_session(self):
        for method, path in (("POST", "/api/exceptions/hold/1/run"), ("POST", "/api/exceptions/run-all"), ("GET", "/api/exceptions/runs/1")):
            with self.subTest(path=path):
                found = routes.find(method, path)
                self.assertIsNotNone(found)
                self.assertEqual(found.auth, "session")
                self.assertEqual(found.handler.__module__, "darkroom.server.api.exceptions")

    def test_asking_answers_202_with_the_queued_request_and_runs_nothing(self):
        with no_leaks(self, ENTRY_NAME, COORDINATE, DESCRIPTION, OWNER, replies=self.replies):
            status, body = self.call("POST", "/api/exceptions/hold/1/run")
        self.assertEqual(status, 202, body)
        self.assertEqual(set(body["run"]), RUN_KEYS)
        self.assertEqual((body["run"]["kind"], body["run"]["item_id"], body["run"]["state"], body["run"]["result"]), ("hold", 1, "queued", None))
        self.assertEqual(self.woken, [jobs.RUN_NOW_JOB])
        with Session(self.engine) as opened:
            receipt = opened.get(ManagedImportReceipt, 1)
            self.assertEqual((receipt.state, receipt.metadata_hold), ("prepared", "unknown_offset"))

    def test_a_second_ask_for_the_same_photo_answers_its_open_request(self):
        first = self.call("POST", "/api/exceptions/hold/1/run")[1]["run"]
        status, again = self.call("POST", "/api/exceptions/hold/1/run")
        self.assertEqual((status, again["run"]["id"]), (202, first["id"]))
        self.assertEqual(self.requests(), [("hold", 1, "queued")])

    def test_a_photo_the_list_does_not_show_cannot_be_run_or_read(self):
        with Session(self.engine) as opened:
            opened.add(ManagedImportIntent(id=9, person_id=1, export_id=None, kind="transfer", owner_id=OWNER, resource_manifest="{}", created_at=1.0))
            opened.flush()
            self.receipt(opened, 8, 9, "takeout-entry:1", "unusable", {"kind": "trashed"}, "returned")
            opened.commit()
        for path in ("/api/exceptions/hold/7/run", "/api/exceptions/hold/8/run", "/api/exceptions/hold/99/run", "/api/exceptions/nothing/1/run",
                     "/api/exceptions/backfill/99/run"):
            with self.subTest(path=path):
                status, body = self.call("POST", path)
                self.assertEqual((status, body), (404, {"error": "no such exception"}))
        self.assertEqual(self.requests(), [])
        self.add(RunRequest(id=50, kind="hold", item_id=8, asked_at=1.0), RunRequest(id=51, kind="hold", item_id=99, asked_at=1.0))
        for number in (50, 51, 52):
            with self.subTest(run=number):
                self.assertEqual(self.call("GET", f"/api/exceptions/runs/{number}"), (404, {"error": "no such run"}))

    def test_a_kind_without_a_step_to_run_answers_409(self):
        status, body = self.call("POST", "/api/exceptions/review/1/run")
        self.assertEqual((status, body), (409, {"error": "Darkroom has no step to run now for this kind of photo."}))
        self.assertEqual(self.requests(), [])

    def test_a_request_is_read_back_by_its_id_with_its_plain_result(self):
        made = self.call("POST", "/api/exceptions/hold/1/run")[1]["run"]
        with Session(self.engine) as opened:
            run_requests.start(opened, made["id"], 10.0)
            run_requests.finish(opened, made["id"], "done", "hold resolutions", "unchanged", "Hold resolution: nothing changed.", 11.0)
        status, body = self.call("GET", f"/api/exceptions/runs/{made['id']}")
        self.assertEqual(status, 200, body)
        self.assertEqual({key: body["run"][key] for key in ("state", "step", "outcome", "result", "started_at", "finished_at")},
                         {"state": "done", "step": "hold resolutions", "outcome": "unchanged", "result": "Hold resolution: nothing changed.", "started_at": 10.0,
                          "finished_at": 11.0})

    def test_the_detail_lists_the_photos_requests_and_the_list_shows_its_last_one(self):
        first = self.call("POST", "/api/exceptions/hold/1/run")[1]["run"]
        with Session(self.engine) as opened:
            run_requests.start(opened, first["id"], 10.0)
            run_requests.finish(opened, first["id"], "done", None, "nothing", "Nothing to run now.", 11.0)
        second = self.call("POST", "/api/exceptions/hold/1/run")[1]["run"]
        detail = self.call("GET", "/api/exceptions/hold/1")[1]
        self.assertEqual([run["id"] for run in detail["runs"]], [first["id"], second["id"]])
        self.assertEqual(detail["last_run"]["id"], second["id"])
        rows = self.call("GET", "/api/exceptions?grouped=0")[1]["rows"]
        self.assertEqual({row["id"]: (row["last_run"] or {}).get("id") for row in rows if row["kind"] == "hold"}, {number: second["id"] if number == 1 else None for number in (1, 2, 3, 4, 5)})
        other = self.call("GET", "/api/exceptions/hold/4")[1]
        self.assertEqual((other["runs"], other["last_run"]), ([], None))

    def test_run_all_queues_every_photo_darkroom_is_on_in_the_ticks_order(self):
        with Session(self.engine) as opened:
            opened.add(MediaItem(id=2, person_id=1, source="takeout", path="jo/google-only/generated-backfill-canary-two.jpg", sha1=SHA1, bytes=5, indexed_at=1.0))
            opened.flush()
            opened.add_all([ManagedHoldResolution(id=1, receipt_id=6, hold="not_enriched", action="accept", state="recorded", decided_at=5.0),
                            ManagedHoldResolution(id=2, receipt_id=2, hold="not_enriched", action="accept", state="recorded", decided_at=6.0),
                            ManagedHoldResolution(id=3, receipt_id=1, hold="unknown_offset", action="offset", offset_minutes=60, state="recorded", decided_at=7.0),
                            ManagedBackfillItem(id=4, person_id=1, item_id=2, outcome="exception", reason="pending", checked_at=8.0, since=8.0),
                            TickAttempt(kind="resolution", number=1, step="hold resolutions", outcome="unchanged", signature="a" * 64, tries=1, last_try_at=9.0,
                                        waited_from=9.0, next_try_at=69.0)])
            opened.commit()
        on_it = {(row["kind"], row["id"]) for row in self.call("GET", "/api/exceptions?state=on_it&grouped=0")[1]["rows"]}
        self.assertEqual(on_it, {("hold", 1), ("hold", 2), ("hold", 6), ("backfill", 4)})
        status, body = self.call("POST", "/api/exceptions/run-all")
        self.assertEqual(status, 202, body)
        self.assertEqual(self.requests(), [("hold", 2, "queued"), ("hold", 1, "queued"), ("hold", 6, "queued"), ("backfill", 4, "queued")])
        self.assertEqual(len(body["ids"]), 4)
        self.assertEqual(self.woken, [jobs.RUN_NOW_JOB])
        again = self.call("POST", "/api/exceptions/run-all")[1]
        self.assertEqual((again["ids"], len(self.requests())), (body["ids"], 4))

    def test_run_all_wakes_the_backfill_batch_of_each_person_with_a_photo_on_it_and_processes_nothing_itself(self):
        with Session(self.engine) as opened:
            opened.add_all([MediaItem(id=2, person_id=1, source="takeout", path="jo/google-only/generated-backfill-canary-two.jpg", sha1=SHA1, bytes=5, indexed_at=1.0),
                            MediaItem(id=3, person_id=2, source="takeout", path="sam/google-only/generated-backfill-canary-three.jpg", sha1=SHA1, bytes=5, indexed_at=1.0)])
            opened.flush()
            opened.add_all([ManagedBackfillItem(id=4, person_id=1, item_id=2, outcome="exception", reason="pending", checked_at=8.0, since=8.0),
                            ManagedBackfillItem(id=5, person_id=2, item_id=3, outcome="exception", reason="missing", checked_at=8.0, since=8.0)])
            opened.commit()
            before = [(row.id, row.state, row.metadata_hold, row.updated_at) for row in opened.scalars(select(ManagedImportReceipt).order_by(ManagedImportReceipt.id))]
        with no_leaks(self, ENTRY_NAME, COORDINATE, DESCRIPTION, OWNER, "generated-backfill-canary", replies=self.replies):
            status, body = self.call("POST", "/api/exceptions/run-all")
        self.assertEqual(status, 202, body)
        with Session(self.engine) as opened:
            handed = set(opened.scalars(select(RunRequest.id).where(RunRequest.kind == "backfill", RunRequest.item_id == 4)))
        self.assertEqual(len(handed), 1)
        self.assertEqual(self.batches, [({1}, handed)])
        self.assertEqual(self.woken, [jobs.RUN_NOW_JOB])
        self.assertIn(("backfill", 4, "queued"), self.requests())
        self.assertNotIn(5, [item_id for kind, item_id, _ in self.requests() if kind == "backfill"])
        with Session(self.engine) as opened:
            after = [(row.id, row.state, row.metadata_hold, row.updated_at) for row in opened.scalars(select(ManagedImportReceipt).order_by(ManagedImportReceipt.id))]
            self.assertEqual(after, before)
            self.assertEqual(opened.get(ManagedBackfillItem, 4).checked_at, 8.0)

    def test_run_all_with_no_backfill_photo_on_it_wakes_no_batch(self):
        status, body = self.call("POST", "/api/exceptions/run-all")
        self.assertEqual(status, 202, body)
        self.assertEqual((self.batches, self.woken), ([], [jobs.RUN_NOW_JOB]))

    def test_one_photos_run_now_wakes_no_batch(self):
        with Session(self.engine) as opened:
            opened.add(MediaItem(id=2, person_id=1, source="takeout", path="jo/google-only/generated-backfill-canary-two.jpg", sha1=SHA1, bytes=5, indexed_at=1.0))
            opened.flush()
            opened.add(ManagedBackfillItem(id=4, person_id=1, item_id=2, outcome="exception", reason="pending", checked_at=8.0, since=8.0))
            opened.commit()
        self.assertEqual(self.call("POST", "/api/exceptions/backfill/4/run")[0], 202)
        self.assertEqual((self.batches, self.woken), ([], [jobs.RUN_NOW_JOB]))

    def test_a_runs_reply_carries_no_name_place_description_or_asset(self):
        made = self.call("POST", "/api/exceptions/hold/1/run")[1]["run"]
        with no_leaks(self, ENTRY_NAME, "generated-hold-name-canary-one.jpg", COORDINATE, DESCRIPTION, OWNER, replies=self.replies):
            self.call("GET", f"/api/exceptions/runs/{made['id']}")

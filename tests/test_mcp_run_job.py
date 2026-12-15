import json
import re
import unittest
from pathlib import Path
from unittest import mock

from darkroom import monitoring
from darkroom.server import jobs, mcp, routes
from darkroom.server.common import Principal, Request, StartRefused
from darkroom.storage import db, kept_log
from darkroom.storage.models import BrowserJob, GoogleAccount, User
from tests.privacy import no_leaks
from tests.test_mcp_tools import ToolCase

ROOT = Path(__file__).resolve().parent.parent
JO_EMAIL = "jo-canary@example.test"
JOBS_AN_ASSISTANT_MAY_START = ["run_all_now", "check_exports_now", "immich.check"]
SCHEDULED_JOBS_NOT_OFFERED = {"immich.reconcile", "pixels.tend", "alerts.tick", "index", "alerts.push", "sessions.recheck", "browser.leases", "imports", "exceptions.run_now", "imports.watch",
                              "exports.check", "exports.expiry", "schedules.watch", "cleanup", "third_copies", "transfers.tick", "transfers.camera_moves"}
JOBS_THAT_DELETE_BY_PURPOSE = {"cleanup", "third_copies", "immich.reconcile", "pixels.tend"}


class Started:
    def __init__(self, known=("immich.check", "immich.reconcile", "pixels.tend")):
        self.known, self.names, self.woken, self.backfilled = set(known), [], 0, []

    def start(self, name):
        self.names.append(name)
        return name in self.known

    def wake(self):
        self.woken += 1

    def backfill(self, people, requests):
        self.backfilled.append((set(people), set(requests)))


class RunJobCase(ToolCase):
    def setUp(self):
        super().setUp()
        monitoring.keep_in(self.data, "web")
        self.addCleanup(monitoring.stop_keeping)
        self.started = Started()
        self.user = Principal("assistant", "sub-jo", JO_EMAIL, None, (), grant=7)

    def tool(self, name, arguments=None):
        request = Request("POST", "/mcp", {}, {}, b"", self.settings, self.engine, user=self.user, jobs=self.jobs, wake=self.started.wake,
                          backfill=self.started.backfill, start_job=self.started.start)
        reply = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}, request)
        text = reply["result"]["content"][0]["text"]
        self.replies.append(text.encode())
        return reply["result"], text

    def refused(self, arguments):
        result, text = self.tool("run_job", arguments)
        self.assertTrue(result.get("isError"), text)
        return text

    def switch(self, on):
        status, reply = self.call("POST", "/api/settings", {"assistants_act": on})
        self.assertEqual((status, reply["assistants_act"]["on"]), (200, on))

    def jo(self):
        person = self.person("Jo Example", email=JO_EMAIL)
        with db.session(self.engine, writing=True) as opened:
            opened.add(User(sub="sub-jo", email=JO_EMAIL, email_verified=True, last_seen=1.0))
        return person

    def logged(self):
        return [line for line in kept_log.recent(self.data, matching="assistant started a job", before=None, limit=50).lines]


class SwitchTests(RunJobCase):
    def test_with_the_switch_off_every_job_answers_where_to_turn_it_on_and_nothing_starts(self):
        self.jo()
        for arguments in [*({"job": name} for name in JOBS_AN_ASSISTANT_MAY_START), {"job": "cleanup"}, {}]:
            with self.subTest(arguments=arguments):
                text = self.refused(arguments)
                self.assertEqual(text, mcp.SWITCH_OFF)
                self.assertIn("Let assistants run jobs", text)
                self.assertIn("Settings, Assistants", text)
        self.assertEqual((self.started.names, self.started.woken, self.started.backfilled), ([], 0, []))
        self.assertEqual(self.logged(), [])

    def test_the_switch_is_off_by_default_and_turning_it_off_stops_the_next_call(self):
        self.jo()
        self.refused({"job": "immich.check"})
        self.switch(True)
        self.assertEqual(self.found("run_job", {"job": "immich.check"})["started"], "immich.check")
        self.switch(False)
        self.assertEqual(self.refused({"job": "immich.check"}), mcp.SWITCH_OFF)
        self.assertEqual(self.started.names, ["immich.check"])

    def test_a_connection_that_matches_no_person_cannot_start_a_job_and_is_told_why(self):
        self.switch(True)
        for user in (Principal("assistant", "local", None, None, (), grant=1), Principal("assistant", "sub-jo", JO_EMAIL, None, (), grant=7), None):
            with self.subTest(user=user):
                self.user = user
                self.assertEqual(self.refused({"job": "immich.check"}), mcp.NO_PERSON)
        self.person("Jo Example", email=JO_EMAIL)
        with db.session(self.engine, writing=True) as opened:
            opened.add(User(sub="sub-jo", email=JO_EMAIL, email_verified=False, last_seen=1.0))
        self.user = Principal("assistant", "sub-jo", JO_EMAIL, None, (), grant=7)
        self.assertEqual(self.refused({"job": "immich.check"}), mcp.NO_PERSON)
        self.assertEqual(self.started.names, [])

    def test_the_read_tools_work_with_the_switch_off(self):
        self.assertIn("jobs", self.found("jobs"))


class StartTests(RunJobCase):
    def setUp(self):
        super().setUp()
        self.person_id = self.jo()["id"]
        self.switch(True)

    def test_each_scheduled_job_is_started_through_the_scheduler_and_kept_in_the_log(self):
        found = self.found("run_job", {"job": "immich.check"})
        self.assertEqual(found["started"], "immich.check")
        self.assertEqual(self.started.names, ["immich.check"])
        self.assertEqual([line.fields for line in self.logged()], [{"job": "immich.check", "connection": 7, "person": "jo-example"}])

    def test_the_jobs_that_remove_files_are_refused(self):
        for name in ("immich.reconcile", "pixels.tend"):
            with self.subTest(job=name):
                self.assertIn("job is one of run_all_now, check_exports_now, immich.check", self.refused({"job": name}))
        self.assertEqual(self.started.names, [])

    def test_run_all_now_queues_what_the_button_queues_wakes_the_runner_and_names_the_person(self):
        status, button = self.call("POST", "/api/exceptions/run-all")
        self.assertEqual(status, 202)
        found = self.found("run_job", {"job": "run_all_now"})
        self.assertEqual((found["started"], found["ids"], found["runs_queued"]), ("run_all_now", button["ids"], len(button["ids"])))
        self.assertEqual(self.started.woken, 1)
        self.assertEqual(self.logged()[0].fields, {"job": "run_all_now", "connection": 7, "person": "jo-example"})

    def test_run_all_now_hands_each_persons_backfill_to_the_batch_as_the_button_does(self):
        with mock.patch.object(mcp.exceptions, "ask_all", return_value=([11, 12], {self.person_id}, {12})) as asked:
            found = self.found("run_job", {"job": "run_all_now"})
        self.assertEqual(asked.call_args.args[1], self.person_id)
        self.assertEqual((found["ids"], self.started.backfilled, self.started.woken), ([11, 12], [({self.person_id}, {12})], 1))

    def test_check_exports_now_queues_a_status_check_for_each_connected_account_once(self):
        account = self.account(self.person_id)
        with db.session(self.engine, writing=True) as opened:
            opened.get(GoogleAccount, account["id"]).session_state = "ok"
        first = self.found("run_job", {"job": "check_exports_now"})
        again = self.found("run_job", {"job": "check_exports_now"})
        with db.session(self.engine) as opened:
            queued = opened.query(BrowserJob).filter(BrowserJob.account_id == account["id"]).count()
        self.assertEqual((len(first["checks_queued"]), first["already_waiting"]), (queued, 0))
        self.assertEqual((again["checks_queued"], again["already_waiting"]), ([], queued))

    def test_an_unknown_job_and_a_deleting_job_are_refused(self):
        for arguments in ({"job": "cleanup"}, {"job": "third_copies"}, {"job": "exports.check"}, {"job": 3}, {}):
            with self.subTest(arguments=arguments):
                self.assertIn("job is one of run_all_now, check_exports_now", self.refused(arguments))
        self.assertEqual(self.started.names, [])

    def test_a_job_this_darkroom_does_not_run_says_so(self):
        self.started.known.discard("immich.check")
        self.assertEqual(self.refused({"job": "immich.check"}), mcp.NOT_HERE.format(job="immich.check"))
        self.assertEqual(self.logged(), [])

    def test_without_the_scheduler_it_says_so(self):
        self.started.start = None
        request = Request("POST", "/mcp", {}, {}, b"", self.settings, self.engine, user=self.user)
        with self.assertRaises(mcp.ToolError) as caught:
            mcp.run_job(request, {"job": "immich.check"})
        self.assertEqual(str(caught.exception), mcp.NO_SCHEDULER)

    def test_replies_and_log_lines_carry_no_email(self):
        self.replies.clear()
        with no_leaks(self, JO_EMAIL, replies=self.replies):
            for name in JOBS_AN_ASSISTANT_MAY_START:
                self.tool("run_job", {"job": name})
            self.tool("run_job", {"job": "nope"})
        self.assertNotIn(JO_EMAIL, json.dumps([line.fields for line in self.logged()]))


class TheListTests(unittest.TestCase):
    def test_the_jobs_are_exactly_these_and_never_cleanup_or_third_copies(self):
        self.assertEqual(list(mcp.JOBS), JOBS_AN_ASSISTANT_MAY_START)
        self.assertEqual(set(mcp.NEVER), JOBS_THAT_DELETE_BY_PURPOSE)
        self.assertEqual(set(mcp.JOBS) & JOBS_THAT_DELETE_BY_PURPOSE, set())
        self.assertNotIn("delete", " ".join(mcp.JOBS))


class EveryScheduledJobTests(ToolCase):
    def test_every_scheduled_job_is_either_offered_or_named_as_not_offered(self):
        built = set(jobs.build(self.settings, self.engine, 1.0).jobs)
        self.assertEqual(built - set(mcp.SCHEDULED), SCHEDULED_JOBS_NOT_OFFERED,
                         "a scheduled job was added or removed: decide whether an assistant may start it (never one that deletes by purpose) and list it here")
        self.assertTrue(set(mcp.SCHEDULED) <= built)
        self.assertTrue(JOBS_THAT_DELETE_BY_PURPOSE <= SCHEDULED_JOBS_NOT_OFFERED)

    def test_the_two_button_jobs_are_the_apps_own_routes(self):
        found = {f"{route.method} {route.path}": route.handler.__name__ for route in routes.ROUTES}
        self.assertEqual((found["POST /api/exceptions/run-all"], found["POST /api/exports/check-now"]), ("run_all", "check_now"))
        source = (ROOT / "darkroom/server/mcp.py").read_text()
        self.assertIn("exceptions.ask_all(", source)
        self.assertIn("exports.check_now(", source)
        self.assertIsNone(re.search(r"\b(cleanup|third_copies|remove_\w+|claim_third_copy|drop_third_copy)\(", source))

    def test_run_job_is_listed_as_acting_but_not_destructive_and_the_rest_as_read_only(self):
        listed = {tool["name"]: tool for tool in mcp.listed_tools()}
        self.assertEqual(listed["run_job"]["annotations"], {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False})
        self.assertEqual(listed["run_job"]["inputSchema"]["properties"]["job"]["enum"], JOBS_AN_ASSISTANT_MAY_START)
        self.assertEqual(listed["run_job"]["inputSchema"]["required"], ["job"])
        for name, tool in listed.items():
            if name != "run_job":
                self.assertEqual(tool["annotations"], {"readOnlyHint": True, "openWorldHint": False})


class StartNowTests(unittest.TestCase):
    def test_start_now_runs_an_interval_job_at_the_next_poll_without_moving_its_schedule(self):
        ran = []
        scheduler = jobs.Scheduler()
        scheduler.every("a.tick", 3600.0, ran.append, now=100.0, first_after=3600.0)
        self.assertEqual(scheduler.run_due(200.0), [])
        self.assertTrue(scheduler.start_now("a.tick", 200.0))
        self.assertTrue(scheduler.waking.is_set())
        self.assertEqual(scheduler.jobs["a.tick"].next_due, 3700.0)
        self.assertEqual(scheduler.run_due(201.0), ["a.tick"])
        scheduler.wait()
        self.assertEqual(ran, [201.0])
        self.assertEqual(scheduler.jobs["a.tick"].next_due, 3700.0)

    def test_start_now_of_an_unknown_job_is_false(self):
        self.assertFalse(jobs.Scheduler().start_now("pixels.tend", 1.0))

    def test_a_job_already_waiting_to_start_or_started_a_moment_ago_is_not_started_again(self):
        ran = []
        scheduler = jobs.Scheduler()
        scheduler.every("a.tick", 3600.0, ran.append, now=100.0, first_after=3600.0)
        self.assertTrue(scheduler.start_now("a.tick", 200.0))
        with self.assertRaises(StartRefused):
            scheduler.start_now("a.tick", 201.0)
        scheduler.run_due(202.0)
        scheduler.wait()
        with self.assertRaises(StartRefused):
            scheduler.start_now("a.tick", 200.0 + jobs.RESTART_SECONDS - 1)
        self.assertTrue(scheduler.start_now("a.tick", 200.0 + jobs.RESTART_SECONDS))

    def test_scheduled_runs_do_not_restart_the_wait_between_starts_from_here(self):
        ran = []
        scheduler = jobs.Scheduler()
        scheduler.every("a.tick", 60.0, ran.append, now=0.0, first_after=60.0)
        scheduler.start_now("a.tick", 10.0)
        for at in (60.0, 120.0, 180.0, 240.0, 300.0, 360.0):
            scheduler.run_due(at)
            scheduler.wait()
        self.assertTrue(scheduler.start_now("a.tick", 10.0 + jobs.RESTART_SECONDS))

    def test_a_refused_start_reaches_the_assistant_as_nothing_started(self):
        refusal = StartRefused("a.tick started 5 seconds ago")
        request = mock.Mock(start_job=mock.Mock(side_effect=refusal))
        with self.assertRaises(mcp.ToolError) as caught:
            mcp.start_scheduled(request, "a.tick")
        self.assertEqual(str(caught.exception), "Nothing was started: a.tick started 5 seconds ago")


if __name__ == "__main__":
    unittest.main()

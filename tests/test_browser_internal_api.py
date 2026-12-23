import io
import json
import os
import socket
import stat
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from typing import get_args
from unittest import mock

from sqlalchemy import select

from darkroom import config
from darkroom.domain import alerts, browser_jobs, renewal
import run
from darkroom.server import auth, handler, routes
from darkroom.server.api import browser_internal
from darkroom.storage import db
from darkroom.storage.models import Alert, BrowserJob, GoogleAccount
from darkroom.storage.paths import Photos
from darkroom_browser.context import LeftBecause
from darkroom_browser.launch import LAUNCH_FAILURES
from tests.privacy import no_leaks
from tests.shared import VIEWER_SECRET, fetch, own_database, plenty_of_space, private_socket_folder, serve_in_thread, settings_from, start_server, worker_fetch
from tests.test_browser_jobs import add_account

TOKEN = "worker-token-canary-0123456789abcdef0123456789"
WORKER_ROUTES = ("/internal/browser/jobs/claim", "/internal/browser/jobs/{id}/heartbeat", "/internal/browser/jobs/{id}/progress",
                 "/internal/browser/jobs/{id}/waiting", "/internal/browser/jobs/{id}/done", "/internal/browser/jobs/{id}/failed",
                 "/internal/browser/jobs/{id}/download", "/internal/browser/jobs/{id}/parts/{number}", "/internal/browser/jobs/{id}/on-screen",
                 "/internal/browser/jobs/{id}/opened", "/internal/browser/started", "/internal/browser/jobs/{id}/password",
                 "/internal/browser/jobs/{id}/password-outcome")
SESSION_ROUTES = ("/api/status", "/api/browser/jobs", "/api/browser/failures/{id}/screenshot.png", "/api/browser/failures/{id}/page.html")


class WorkerApiServer(unittest.TestCase):
    token = TOKEN
    extra_env = {}

    def setUp(self):
        plenty_of_space(self)
        self.engine = own_database(self)
        photos = tempfile.TemporaryDirectory()
        self.addCleanup(photos.cleanup)
        self.photos = Path(photos.name)
        env = {"browser_token": self.token, "DARKROOM_ALLOW_NO_AUTH": "1", "DARKROOM_PHOTOS_ROOT": photos.name,
               "DARKROOM_PUBLIC_URL": "http://127.0.0.1", "viewer_secret": VIEWER_SECRET, **self.extra_env}
        self.base, self.settings = start_server(self, settings_from(**env), self.engine)
        self.replies = []
        with db.session(self.engine) as opened:
            self.account = add_account(opened)

    def worker(self, method, path, body=None, token=None):
        headers = {"Authorization": f"Bearer {token or self.token}", "Content-Type": "application/json"}
        status, _, reply = worker_fetch(self.base, method, path, headers, json.dumps(body if body is not None else {}).encode())
        self.replies.append(reply)
        return status, json.loads(reply) if reply else None

    def owner(self, method, path, body=None):
        headers = {"Content-Type": "application/json", "Origin": self.base} if method != "GET" else {}
        status, reply_headers, reply = fetch(self.base, method, path, headers, json.dumps(body).encode() if body is not None else None)
        self.replies.append(reply)
        return status, reply_headers, reply

    def enqueue(self):
        with db.session(self.engine) as opened:
            return browser_jobs.enqueue(opened, self.account, "noop", {"n": 1}, 1.0).id

    def claim(self):
        status, reply = self.worker("POST", "/internal/browser/jobs/claim")
        self.assertEqual(status, 200)
        return reply["job"]


class WorkerRoundTripTests(WorkerApiServer):
    def test_claim_heartbeat_progress_done(self):
        with no_leaks(self, TOKEN, database=self.engine, replies=self.replies):
            self.assertEqual(self.worker("POST", "/internal/browser/jobs/claim"), (200, {"job": None}))
            job_id = self.enqueue()
            job = self.claim()
            self.assertEqual(job, {"id": job_id, "kind": "noop", "account": str(self.account), "payload": {"n": 1}})
            self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/heartbeat")[0], 200)
            self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/progress", {"message": "on the downloads page"})[0], 200)
            self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/done", {"result": {"ok": True}})[0], 200)
            self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/heartbeat"), (409, {"error": "this job is no longer running"}))
            status, _, body = self.owner("GET", "/api/browser/jobs")
            self.assertEqual(status, 200)
            (listed,) = json.loads(body)["jobs"]
            self.assertEqual((listed["id"], listed["status"], listed["message"], listed["has_capture"]), (job_id, "done", "on the downloads page", False))
            status, _, body = self.owner("GET", "/api/status")
            self.assertEqual(status, 200)
            self.assertIsInstance(json.loads(body)["worker_last_seen"], float)

    def test_the_claim_body_names_a_lane_and_the_interactive_lane_takes_no_download(self):
        with db.session(self.engine) as opened:
            download = browser_jobs.queue(opened, self.account, "download", {}, 1.0).id
        claim = "/internal/browser/jobs/claim"
        with no_leaks(self, TOKEN, database=self.engine, replies=self.replies):
            self.assertEqual(self.worker("POST", claim, {"worker": "w", "lane": "interactive"}), (200, {"job": None}))
            self.assertEqual(self.worker("POST", claim, {"worker": "w", "lane": "any"})[1]["job"]["id"], download)

    def test_the_worker_reports_the_job_on_screen_and_a_finished_job_cannot_be(self):
        job_id = self.enqueue()
        self.claim()
        with no_leaks(self, TOKEN, database=self.engine, replies=self.replies):
            self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/on-screen")[0], 200)
        with db.session(self.engine) as opened:
            browser_jobs.waiting(opened, self.settings, job_id, "sign_in", 2.0)
            self.assertEqual(browser_jobs.job_on_screen(opened), job_id)
        self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/done", {"result": {}})[0], 200)
        self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/on-screen"), (409, {"error": "this job is no longer running"}))
        self.assertEqual(self.worker("POST", "/internal/browser/jobs/999/on-screen"), (404, {"error": "no such job"}))
        with db.session(self.engine) as opened:
            self.assertIsNone(browser_jobs.job_on_screen(opened))

    def test_an_unknown_or_malformed_lane_answers_400_and_claims_nothing(self):
        job_id = self.enqueue()
        claim = "/internal/browser/jobs/claim"
        self.assertEqual(self.worker("POST", claim, {"lane": "downloads"}), (400, {"error": "'downloads' is not a claim lane"}))
        self.assertEqual(self.worker("POST", claim, {"lane": 1}), (400, {"error": "lane must be text"}))
        self.assertEqual(self.worker("POST", claim, {"worker": "w"})[1]["job"]["id"], job_id)

    def test_a_renewal_done_over_the_worker_api_records_the_new_end_and_confirms_it(self):
        with db.session(self.engine) as opened:
            opened.get(GoogleAccount, self.account).schedule_end = 1_000_000.0
            job_id = browser_jobs.queue(opened, self.account, browser_jobs.RENEW_KIND, {"ending": 1_000_000.0}, 1.0).id
            alerts.open_alert(opened, self.settings, renewal.ending_key(self.account), "schedule_ending", "jo", alerts.schedule_ending("jo", "x"), None, 1.0, about=alerts.account(self.account))
        self.assertEqual(self.claim()["kind"], "renew")
        bad = {"result": {"schedule_created": 900_000.0, "schedule_end": 1_000_000.0}}
        self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/done", bad), (400, {"error": "a renewal must end after the schedule it renews"}))
        good = {"result": {"schedule_created": 990_000.0, "schedule_end": 990_000.0 + 365 * 86400}}
        self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/done", good)[0], 200)
        with db.session(self.engine) as opened:
            self.assertEqual(opened.get(GoogleAccount, self.account).schedule_end, 990_000.0 + 365 * 86400)
            kinds = {alert.kind: alert.closed is not None for alert in opened.execute(select(Alert)).scalars()}
        self.assertEqual(kinds, {"schedule_ending": True, "schedule_renewed": True})

    def test_a_renewal_failed_over_the_worker_api_replaces_the_ending_alert_with_the_failed_one(self):
        with db.session(self.engine) as opened:
            opened.get(GoogleAccount, self.account).schedule_end = 1_000_000.0
            job_id = browser_jobs.queue(opened, self.account, browser_jobs.RENEW_KIND, {"ending": 1_000_000.0}, 1.0).id
            alerts.open_alert(opened, self.settings, renewal.ending_key(self.account), "schedule_ending", "jo", alerts.schedule_ending("jo", "x"), None, 1.0, about=alerts.account(self.account))
        self.assertEqual(self.claim()["kind"], "renew")
        self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/failed", {"message": "UnexpectedPage"})[0], 200)
        with db.session(self.engine) as opened:
            kinds = {alert.kind: alert.closed is not None for alert in opened.execute(select(Alert)).scalars()}
            self.assertEqual(opened.get(GoogleAccount, self.account).schedule_end, 1_000_000.0)
        self.assertEqual(kinds, {"schedule_ending": True, "schedule_renewal_failed": False, "failure": True})

    def test_waiting_opens_the_sign_in_alert(self):
        job_id = self.enqueue()
        self.claim()
        self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/waiting", {"reason": "nap"})[0], 400)
        self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/waiting", {"reason": "sign_in"})[0], 200)
        with db.session(self.engine) as opened:
            self.assertEqual(opened.get(BrowserJob, job_id).status, "waiting_for_user")
            alert = opened.execute(select(Alert)).scalar_one()
            self.assertEqual((alert.kind, alert.link), ("sign_in_needed", f"http://127.0.0.1/browser?sign_in={self.account}"))

    def test_failed_with_a_capture_serves_the_files_to_the_owner_only(self):
        job_id = self.enqueue()
        self.claim()
        folder = Photos(self.photos).failures(str(self.account), str(job_id))
        folder.mkdir(parents=True)
        (folder / "screenshot.png").write_bytes(b"\x89PNG not really")
        (folder / "page.html").write_text("<html><body>snapshot</body></html>")
        folder_name = f"_browser/{self.account}/failures/{job_id}"
        self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/failed", {"message": "TimeoutError", "failure_dir": "/etc", "files": ["page.html"]})[0], 400)
        self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/failed", {"message": "TimeoutError", "failure_dir": folder_name, "files": ["../x"]})[0], 400)
        self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/failed", {"message": "TimeoutError", "failure_dir": folder_name, "files": "page.html"})[0], 400)
        self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/failed", {"message": "TimeoutError", "failure_dir": folder_name, "files": ["a", "b", "c"]})[0], 400)
        status, _ = self.worker("POST", f"/internal/browser/jobs/{job_id}/failed", {"message": "TimeoutError", "failure_dir": folder_name, "files": ["screenshot.png", "page.html"]})
        self.assertEqual(status, 200)
        status, headers, body = self.owner("GET", f"/api/browser/failures/{job_id}/screenshot.png")
        self.assertEqual((status, headers["Content-Type"], body), (200, "image/png", b"\x89PNG not really"))
        status, headers, body = self.owner("GET", f"/api/browser/failures/{job_id}/page.html")
        self.assertEqual((status, headers["Content-Type"]), (200, "text/html; charset=utf-8"))
        self.assertEqual(headers["Content-Security-Policy"], "default-src 'none'; sandbox")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertIn(b"snapshot", body)
        for path in (f"/api/browser/failures/{job_id + 1}/page.html", "/api/browser/failures/x/page.html", "/api/browser/failures/../page.html",
                     f"/api/browser/failures/{'9' * 40}/page.html"):
            with self.subTest(path=path):
                self.assertEqual(self.owner("GET", path)[0], 404)
        status, _, body = fetch(self.base, "GET", f"/api/browser/failures/{job_id}/page.html", {"Authorization": f"Bearer {TOKEN}"}, None)
        self.assertEqual(status, 200, "no-auth mode lets the owner in; the token itself is not what let this through")
        with db.session(self.engine) as opened:
            alert = opened.execute(select(Alert)).scalar_one()
            self.assertEqual(alert.link, f"http://127.0.0.1/api/browser/failures/{job_id}/screenshot.png")

    def test_a_page_only_capture_links_to_the_page_and_a_missing_folder_is_404(self):
        job_id = self.enqueue()
        self.claim()
        folder = Photos(self.photos).failures(str(self.account), str(job_id))
        folder.mkdir(parents=True)
        (folder / "page.html").write_text("<html><body>snapshot</body></html>")
        self.worker("POST", f"/internal/browser/jobs/{job_id}/failed", {"message": "Crashed", "failure_dir": f"_browser/{self.account}/failures/{job_id}", "files": ["page.html"]})
        self.assertEqual(self.owner("GET", f"/api/browser/failures/{job_id}/screenshot.png")[0], 404)
        self.assertEqual(self.owner("GET", f"/api/browser/failures/{job_id}/page.html")[0], 200)
        with db.session(self.engine) as opened:
            self.assertEqual(opened.execute(select(Alert)).scalar_one().link, f"http://127.0.0.1/api/browser/failures/{job_id}/page.html")
        other = self.enqueue()
        self.claim()
        self.worker("POST", f"/internal/browser/jobs/{other}/failed", {"message": "Crashed", "failure_dir": f"_browser/{self.account}/failures/{other}", "files": ["screenshot.png"]})
        self.assertEqual(self.owner("GET", f"/api/browser/failures/{other}/screenshot.png")[0], 404)
        with db.session(self.engine) as opened:
            self.assertIsNone(opened.get(BrowserJob, other).failure_dir)
        self.worker("POST", f"/internal/browser/jobs/{self.enqueue()}/failed", {"message": "Crashed"})

    def test_the_owner_queues_jobs(self):
        status, _, body = self.owner("POST", "/api/browser/jobs", {"account_id": self.account, "kind": "noop"})
        self.assertEqual(status, 201)
        job = json.loads(body)["job"]
        self.assertEqual((job["status"], job["kind"], job["account_id"]), ("queued", "noop", self.account))
        self.assertEqual(self.owner("POST", "/api/browser/jobs", {"account_id": self.account, "kind": "download"})[0], 400)
        self.assertEqual(self.owner("POST", "/api/browser/jobs", {"account_id": self.account + 9, "kind": "noop"})[0], 404)
        self.assertEqual(self.owner("POST", "/api/browser/jobs", {"account_id": "1", "kind": "noop"})[0], 400)
        self.assertEqual(self.owner("GET", f"/api/browser/jobs?account={self.account}")[0], 200)
        self.assertEqual(json.loads(self.owner("GET", f"/api/browser/jobs?account={self.account + 1}")[2]), {"jobs": []})
        self.assertEqual(self.owner("GET", "/api/browser/jobs?account=jo")[0], 400)
        self.assertEqual(self.claim()["id"], job["id"])

    def test_bad_bodies_and_ids_are_refused(self):
        job_id = self.enqueue()
        self.claim()
        status, _, _ = worker_fetch(self.base, "POST", f"/internal/browser/jobs/{job_id}/progress", {"Authorization": f"Bearer {TOKEN}"}, b"not json")
        self.assertEqual(status, 400)
        self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/progress", {"message": "x" * 501})[0], 400)
        self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/progress", {})[0], 400)
        self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/done", {"result": [1]})[0], 400)
        self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/done", {"result": {"blob": "x" * 40_000}})[0], 400)
        self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/heartbeat", {"pad": "x" * 70_000})[0], 400)
        self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id + 1}/heartbeat")[0], 404)
        self.assertEqual(self.worker("POST", "/internal/browser/jobs/abc/heartbeat")[0], 404)
        self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{'1' * 30}/heartbeat")[0], 404)
        self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/heartbeat")[0], 200)


class OpeningTimesTests(WorkerApiServer):
    def setUp(self):
        super().setUp()
        self.clock = 1_000.0
        patcher = mock.patch.object(browser_internal, "now", lambda: self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def at(self, moment, job_id, action, body=None):
        self.clock = moment
        logged = io.StringIO()
        with redirect_stderr(logged):
            status, _ = self.worker("POST", "/internal/browser/jobs/claim" if action == "claim" else f"/internal/browser/jobs/{job_id}/{action}", body)
        self.assertEqual(status, 200)
        return [line for line in map(json.loads, logged.getvalue().splitlines()) if line["event"].startswith("browser ")]

    def sign_in(self):
        with db.session(self.engine) as opened:
            opened.get(GoogleAccount, self.account).session_state = "needs_sign_in"
            return browser_jobs.start_sign_in(opened, self.account, 1_000.0)[0].id

    def listed(self):
        return json.loads(self.owner("GET", "/api/browser/jobs")[2])["jobs"][0]

    def test_the_kept_log_says_how_long_each_step_of_a_sign_in_took_and_names_nobody(self):
        job_id = self.sign_in()
        self.assertEqual(self.at(1_000.5, job_id, "claim"), [{"event": "browser job claimed", "kind": "connect", "queued_seconds": 0.5}])
        self.assertIsNone(self.listed()["browser_opened"])
        self.assertEqual(self.at(1_003.0, job_id, "opened", {"folders_ms": 400, "start_ms": 2_000}),
                         [{"event": "browser opened", "kind": "connect", "since_claim_seconds": 2.5, "folders_seconds": 0.4, "start_seconds": 2.0}])
        self.assertEqual(self.listed()["browser_opened"], 1_003.0)
        self.assertEqual(self.at(1_004.0, job_id, "opened", {"folders_ms": 400, "start_ms": 2_000}), [], "a second telling changes nothing")
        self.assertEqual(self.listed()["browser_opened"], 1_003.0)
        self.assertEqual(self.at(1_005.0, job_id, "waiting", {"reason": "sign_in"}),
                         [{"event": "browser job waiting for a person", "kind": "connect", "reason": "sign_in", "since_open_seconds": 2.0}])
        self.assertEqual(self.at(1_100.0, job_id, "waiting", {"reason": "wrong_account"}), [{"event": "browser job waiting for a person", "kind": "connect", "reason": "wrong_account"}])
        self.assertEqual(self.at(1_200.0, job_id, "done", {"result": {}}), [{"event": "browser job done", "kind": "connect"}])

    def test_a_job_that_never_waited_logs_the_time_from_open_to_done(self):
        job_id = self.enqueue()
        self.at(1_001.0, job_id, "claim")
        self.at(1_002.0, job_id, "opened", {"folders_ms": 0, "start_ms": 900})
        self.assertEqual(self.at(1_009.0, job_id, "done", {"result": {}}), [{"event": "browser job done", "kind": "noop", "since_open_seconds": 7.0}])

    def test_a_browser_that_did_not_start_is_logged_with_its_fixed_reason_and_the_time_since_the_claim(self):
        for reason, logged in (("launch_timeout", "launch_timeout"), ("canary /photos/jo", "other")):
            with self.subTest(reason=reason):
                job_id = self.enqueue()
                self.at(1_001.0, job_id, "claim")
                self.assertEqual(self.at(1_121.0, job_id, "failed", {"message": "BrowserLaunchFailed: x", "reason": reason}),
                                 [{"event": "browser job failed", "kind": "noop", "captured": False, "since_claim_seconds": 120.0, "reason": logged}])
        job_id = self.enqueue()
        self.at(1_001.0, job_id, "claim")
        self.at(1_002.0, job_id, "opened", {"folders_ms": 0, "start_ms": 900})
        self.assertEqual(self.at(1_005.0, job_id, "failed", {"message": "UnexpectedPage: x"}),
                         [{"event": "browser job failed", "kind": "noop", "captured": False, "since_claim_seconds": 4.0, "since_open_seconds": 3.0}])

    def test_the_reasons_darkroom_keeps_are_the_workers(self):
        self.assertEqual(set(browser_jobs.LAUNCH_REASONS), set(LAUNCH_FAILURES))
        self.assertEqual({*browser_jobs.PROMPT_LEFT_REASONS, ""}, set(get_args(LeftBecause)))

    def test_why_a_prompt_was_left_to_the_person_is_logged_as_a_fixed_word_only(self):
        for sent, logged in (({"left_because": "other_account"}, {"left_because": "other_account"}), ({"left_because": "jo@example.test"}, {"left_because": "other"}), ({"left_because": ""}, {}), ({}, {})):
            with self.subTest(sent=sent):
                job_id = self.enqueue()
                self.at(1_001.0, job_id, "claim")
                self.assertEqual(self.at(1_005.0, job_id, "waiting", {"reason": "verify", **sent}), [{"event": "browser job waiting for a person", "kind": "noop", "reason": "verify", **logged}])
                self.at(1_006.0, job_id, "done", {"result": {}})
        job_id = self.enqueue()
        self.at(1_001.0, job_id, "claim")
        for wrong in (5, "x" * 41):
            self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/waiting", {"reason": "verify", "left_because": wrong})[0], 400)

    def test_an_opening_needs_its_times_and_a_running_job(self):
        job_id = self.enqueue()
        self.claim()
        for body in ({}, {"folders_ms": 1}, {"folders_ms": -1, "start_ms": 1}, {"folders_ms": 1, "start_ms": "2"}, {"folders_ms": 1, "start_ms": 10**9}):
            with self.subTest(body=body):
                self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/opened", body)[0], 400)
        self.assertIsNone(self.listed()["browser_opened"])
        self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/done", {"result": {}})[0], 200)
        self.assertEqual(self.worker("POST", f"/internal/browser/jobs/{job_id}/opened", {"folders_ms": 1, "start_ms": 1}), (409, {"error": "this job is no longer running"}))


class WorkerTokenTests(WorkerApiServer):
    def test_wrong_short_or_missing_tokens_are_401_and_never_logged(self):
        with no_leaks(self, TOKEN, replies=self.replies):
            for token in ("", TOKEN[:-1], TOKEN + "x", TOKEN.upper(), "x" * 32):
                with self.subTest(token=token):
                    status, reply = self.worker("POST", "/internal/browser/jobs/claim", token=token or "-")
                    self.assertEqual((status, reply), (401, {"error": "sign in required"}))
            for header in ({"Authorization": TOKEN}, {"Authorization": f"Basic {TOKEN}"}, {"Authorization": f"Bearer {TOKEN} extra"}, {"Authorization": "Bearer " + "x" * 2000},
                           {"Cookie": f"{auth.SESSION_COOKIE}={TOKEN}"}, {"X-Worker-Token": TOKEN}):
                with self.subTest(header=header):
                    status, _, _ = worker_fetch(self.base, "POST", "/internal/browser/jobs/claim", header, b"{}")
                    self.assertEqual(status, 401)
            self.assertEqual(self.worker("POST", "/internal/browser/jobs/claim")[0], 200)

    def test_the_worker_token_is_not_a_session_and_cross_site_rules_do_not_apply_to_it(self):
        status, _, _ = worker_fetch(self.base, "POST", "/internal/browser/jobs/claim", {"Authorization": f"Bearer {TOKEN}", "Origin": "https://evil.example"}, b"{}")
        self.assertEqual(status, 200)

    def test_every_worker_and_session_route_is_in_the_table(self):
        paths = {route.path for route in routes.ROUTES}
        for path in WORKER_ROUTES:
            self.assertIn(path, paths)
            self.assertEqual(routes.find("POST", path).auth, "worker")
        for path in SESSION_ROUTES:
            self.assertIn(path, paths)
            self.assertEqual(routes.find("GET", path).auth, "session")


class ShortTokenTests(WorkerApiServer):
    token = "short-token"

    def test_a_token_under_32_characters_is_never_accepted(self):
        self.assertEqual(self.worker("POST", "/internal/browser/jobs/claim")[0], 401)


class NoTokenTests(WorkerApiServer):
    token = ""

    def test_an_unset_token_refuses_every_worker_request(self):
        for header in ({}, {"Authorization": "Bearer "}, {"Authorization": "Bearer x"}):
            with self.subTest(header=header):
                status, _, _ = worker_fetch(self.base, "POST", "/internal/browser/jobs/claim", header, b"{}")
                self.assertEqual(status, 401)


class WorkerSocketTests(unittest.TestCase):
    def setUp(self):
        self.folder = private_socket_folder(self)
        self.socket_path = self.folder / config.WORKER_SOCKET.name
        self.engine = own_database(self)
        self.settings = settings_from(browser_token=TOKEN, DARKROOM_ONE_CONTAINER="1", DARKROOM_ALLOW_NO_AUTH="1", DARKROOM_PUBLIC_URL="http://127.0.0.1")

    def claim_over(self, socket_path, token=TOKEN):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
            stream.settimeout(10)
            stream.connect(str(socket_path))
            stream.sendall(f"POST /internal/browser/jobs/claim HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {token}\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{{}}".encode())
            return b"".join(iter(lambda: stream.recv(65536), b"")).split(b"\r\n", 1)[0]

    def test_the_worker_api_listens_only_on_a_0600_socket_in_the_private_folder_and_clears_a_stale_one(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
            stale.bind(str(self.socket_path))
        server = handler.make_worker_server(self.settings, self.socket_path, self.engine)
        serve_in_thread(self, server)
        self.assertEqual(stat.S_IMODE(os.lstat(self.socket_path).st_mode), handler.SOCKET_MODE)
        with no_leaks(self, TOKEN, database=self.engine):
            self.assertEqual(self.claim_over(self.socket_path), b"HTTP/1.0 200 OK")
            self.assertEqual(self.claim_over(self.socket_path, "x" * 40), b"HTTP/1.0 401 Unauthorized")

    def test_the_worker_api_refuses_a_folder_others_can_enter_a_socket_elsewhere_and_a_file_in_its_place(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        for socket_path in (Path(outside.name) / config.WORKER_SOCKET.name, self.folder / "inner" / config.WORKER_SOCKET.name, Path("worker-api.sock")):
            with self.subTest(socket_path=str(socket_path)), self.assertRaises(handler.SocketRefused):
                handler.make_worker_server(self.settings, socket_path, self.engine)
        self.socket_path.write_text("not a socket")
        with self.assertRaisesRegex(handler.SocketRefused, "something other than a socket"):
            handler.make_worker_server(self.settings, self.socket_path, self.engine)
        self.assertEqual(self.socket_path.read_text(), "not a socket")
        self.socket_path.unlink()
        self.folder.chmod(0o750)
        self.addCleanup(self.folder.chmod, 0o700)
        with self.assertRaisesRegex(handler.SocketRefused, "not private"):
            handler.make_worker_server(self.settings, self.socket_path, self.engine)
        self.assertFalse(self.socket_path.exists())

    def test_serve_starts_the_worker_api_only_in_the_one_container_and_carries_on_without_it_when_refused(self):
        with mock.patch.object(config, "WORKER_SOCKET", self.socket_path):
            self.assertIsNone(run.serve_worker_api(settings_from(browser_token=TOKEN), self.engine))
            self.assertFalse(self.socket_path.exists())
            served = run.serve_worker_api(self.settings, self.engine)
            self.assertIsNotNone(served)
            self.addCleanup(served.server_close)
            self.addCleanup(served.shutdown)
            self.assertEqual(self.claim_over(self.socket_path), b"HTTP/1.0 200 OK")
        logged = io.StringIO()
        for broken in (handler.SocketRefused("the internal socket folder is not private to this user"), PermissionError("denied")):
            with self.subTest(broken=type(broken).__name__), mock.patch.object(handler, "make_worker_server", side_effect=broken), redirect_stderr(logged):
                self.assertIsNone(run.serve_worker_api(self.settings, self.engine))
        self.assertIn("the internal socket folder is not private to this user", logged.getvalue())
        self.assertIn("PermissionError", logged.getvalue())
        self.assertNotIn("denied", logged.getvalue())


class TokenConfigTests(unittest.TestCase):
    def test_the_token_comes_only_from_the_pipe_and_its_usable_shape_is_checked(self):
        self.assertEqual(settings_from(DARKROOM_BROWSER_TOKEN=TOKEN).browser_token, "")
        self.assertFalse(any("DARKROOM_BROWSER_TOKEN" in line for line in config.problems(settings_from(DARKROOM_BROWSER_TOKEN="too-short"))))
        self.assertFalse(config.browser_token_usable("a" * 31 + " "))
        self.assertFalse(config.browser_token_usable("é" * 40))
        self.assertTrue(config.browser_token_usable("a" * 32))
        self.assertEqual(os.environ.get("DARKROOM_BROWSER_TOKEN"), None)


if __name__ == "__main__":
    unittest.main()

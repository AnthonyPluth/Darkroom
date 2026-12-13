import json
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from darkroom import monitoring
from darkroom.server import routes
from darkroom.server.api import logs
from darkroom.storage import kept_log
from tests.api_world import ApiCase
from tests.privacy import no_leaks
from tests.shared import fetch, settings_from, start_server

KEY_CANARY = "immich-key-canary-0123456789abcdef"
TOKEN_CANARY = "session-token-canary-0123456789"
PASSWORD_CANARY = "db-password-canary-0123"
QUERY_CANARY = "oauth-code-canary-0123456789"


class LogsApiTests(ApiCase):
    def setUp(self):
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        self.data = Path(data.name)
        self.extra_env = {"DARKROOM_DATA_DIR": data.name}
        super().setUp()
        self.app = kept_log.Keeper(self.data, "app")
        self.jobs = kept_log.Keeper(self.data, "jobs")

    def test_the_route_is_a_session_route_like_the_settings_page(self):
        found = {f"{route.method} {route.path}": route.auth for route in routes.ROUTES}
        self.assertEqual(found["GET /api/logs"], found["GET /api/settings"])
        self.assertEqual(found["GET /api/logs"], "session")

    def test_with_nothing_kept_it_is_empty(self):
        self.assertEqual(self.call("GET", "/api/logs"), (200, {"lines": [], "older": None}))

    def test_lines_come_newest_first_with_time_process_event_and_fields(self):
        self.app.keep(100.5, "pixel folders tended", {"placed": 2, "deferred": 0})
        self.jobs.keep(200.25, "pixel backlog swept", {"person": 1, "queued": 3, "skipped": False})
        status, reply = self.call("GET", "/api/logs")
        self.assertEqual(status, 200)
        self.assertEqual(reply, {"lines": [
            {"time": 200.25, "process": "jobs", "event": "pixel backlog swept", "fields": {"person": 1, "queued": 3, "skipped": False}},
            {"time": 100.5, "process": "app", "event": "pixel folders tended", "fields": {"placed": 2, "deferred": 0}},
        ], "older": None})

    def test_the_filter_narrows_and_paging_goes_older(self):
        for index in range(5):
            self.app.keep(float(index + 1), "pixel folders tended", {"n": index})
            self.app.keep(index + 1.5, "syncthing reconciled", {"n": index})
        status, reply = self.call("GET", "/api/logs?q=Syncthing&limit=2")
        self.assertEqual((status, [line["time"] for line in reply["lines"]], reply["older"]), (200, [5.5, 4.5], 4.5))
        status, reply = self.call("GET", f"/api/logs?q=syncthing&limit=2&before={reply['older']}")
        self.assertEqual([line["time"] for line in reply["lines"]], [3.5, 2.5])
        status, reply = self.call("GET", f"/api/logs?q=syncthing&limit=2&before={reply['older']}")
        self.assertEqual(([line["time"] for line in reply["lines"]], reply["older"]), ([1.5], None))
        self.assertEqual(len(self.call("GET", "/api/logs?q=")[1]["lines"]), 10)

    def test_a_logs_folder_that_cannot_be_read_is_an_error_that_says_so(self):
        (self.data / kept_log.FOLDER).write_text("a file where the folder goes")
        self.assertEqual(self.call("GET", "/api/logs"), (500, {"error": logs.UNREADABLE}))
        self.assertNotIn(str(self.data), self.replies[-1].decode())

    def test_a_log_file_that_cannot_be_read_is_the_same_error_not_a_partial_page(self):
        self.app.keep(1.0, "readable", {})
        self.jobs.keep(2.0, "unreadable", {})
        real = kept_log.read_tail

        def refusing(folder, name):
            if name == "jobs.jsonl":
                raise PermissionError("denied")
            return real(folder, name)

        with mock.patch.object(kept_log, "read_tail", side_effect=refusing):
            self.assertEqual(self.call("GET", "/api/logs"), (500, {"error": logs.UNREADABLE}))

    def test_bad_parameters_are_a_400(self):
        for query, message in (
            ("limit=0", "limit must be a whole number from 1 to 500"), ("limit=501", "limit must be a whole number from 1 to 500"), ("limit=abc", "limit must be a whole number from 1 to 500"),
            ("before=-1", "before must be a time in seconds, as the last page's older gave it"), ("before=nan", "before must be a time in seconds, as the last page's older gave it"),
            ("before=1e9", "before must be a time in seconds, as the last page's older gave it"), ("q=" + "x" * 201, "the filter is at most 200 characters"),
        ):
            with self.subTest(query=query):
                self.assertEqual(self.call("GET", f"/api/logs?{query}"), (400, {"error": message}))

    def test_private_values_never_come_back_through_the_api(self):
        self.addCleanup(monitoring.stop_keeping)
        with no_leaks(self, KEY_CANARY, TOKEN_CANARY, PASSWORD_CANARY, QUERY_CANARY, replies=self.replies):
            monitoring.keep_in(self.data, "app")
            monitoring.log(f"immich refused x-api-key: {KEY_CANARY}", url=f"https://immich.example/api?key={QUERY_CANARY}", cookie=f"session={TOKEN_CANARY}")
            monitoring.log("database unreachable", where=f"postgresql://darkroom:{PASSWORD_CANARY}@db/darkroom")
            try:
                raise RuntimeError(f"Authorization: Bearer {TOKEN_CANARY}")
            except RuntimeError as error:
                monitoring.report(error)
            monitoring.stop_keeping()
            with (self.data / kept_log.FOLDER / "app.jsonl").open("a") as kept:
                kept.write(json.dumps({"time": 9.0, "process": "app", "event": f"token={TOKEN_CANARY}", "fields": {"key": f"x-api-key {KEY_CANARY}"}}) + "\n")
            status, reply = self.call("GET", "/api/logs")
            self.call("GET", "/api/logs?q=immich")
            self.call("GET", "/api/logs?q=traceback")
        self.assertEqual(status, 200)
        self.assertEqual(len(reply["lines"]), 4)
        self.assertIn("traceback", [line["event"] for line in reply["lines"]])


class LogsNeedSignInTests(unittest.TestCase):
    def test_without_a_session_it_is_401(self):
        base, _ = start_server(self, settings_from(OIDC_ISSUER="https://id.example", OIDC_CLIENT_ID="darkroom", DARKROOM_PUBLIC_URL="https://darkroom.example"))
        status, _, body = fetch(base, "GET", "/api/logs")
        self.assertEqual((status, json.loads(body)), (401, {"error": "sign in required"}))

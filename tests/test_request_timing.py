import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sqlalchemy import create_engine

from darkroom import monitoring
from darkroom.server import handler
from darkroom.server.common import Request, Response
from darkroom.storage import db, kept_log
from tests.privacy import no_leaks
from tests.shared import own_database, settings_from

CANARY_ID = "canary-export-0123456789"


def request(method, path, engine=None):
    return Request(method, path, {}, {}, b"", settings_from(), engine)


def clock_reading(*times):
    return mock.patch.object(handler, "clock", side_effect=list(times))


class SlowRequestTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name)
        monitoring.keep_in(self.data, "app")
        self.addCleanup(monitoring.stop_keeping)

    def kept(self, event):
        return [line for line in kept_log.recent(self.data).lines if line.event == event]

    def test_a_request_over_a_second_is_kept_with_its_method_route_template_status_and_seconds(self):
        with no_leaks(self, CANARY_ID), clock_reading(50.0, 51.25):
            response = handler.safe_dispatch(request("GET", f"/api/exports/{CANARY_ID}"))
        self.assertEqual(response.status, 401)
        found = self.kept("slow request")
        self.assertEqual([dict(line.fields) for line in found], [{"method": "GET", "route": "/api/exports/{id}", "status": 401, "seconds": 1.25}])
        self.assertNotIn(CANARY_ID, (self.data / kept_log.FOLDER / "app.jsonl").read_text())

    def test_a_request_of_a_second_or_less_is_not_logged(self):
        for seconds in (0.0, 0.4, 1.0):
            with self.subTest(seconds=seconds), contextlib.redirect_stderr(io.StringIO()) as err, clock_reading(7.0, 7.0 + seconds):
                handler.safe_dispatch(request("GET", "/api/exports/1"))
            self.assertNotIn("slow request", err.getvalue())
        self.assertEqual(self.kept("slow request"), [])

    def test_a_static_page_and_an_unknown_api_path_are_named_without_their_path(self):
        for method, path in (("GET", f"/people/{CANARY_ID}"), ("POST", f"/api/nothing/{CANARY_ID}")):
            with self.subTest(path=path), no_leaks(self, CANARY_ID), clock_reading(0.0, 3.0), \
                    mock.patch.object(handler.static, "serve", return_value=Response(200, b"page", "text/html")):
                handler.safe_dispatch(request(method, path))
        self.assertEqual([(line.fields["method"], line.fields["route"]) for line in reversed(self.kept("slow request"))],
                         [("GET", handler.STATIC_ROUTE), ("POST", handler.NO_ROUTE)])

    def test_a_failed_request_is_timed_with_the_status_it_answered(self):
        with clock_reading(0.0, 2.0), mock.patch.object(handler, "dispatch", side_effect=RuntimeError("boom")), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(handler.safe_dispatch(request("GET", "/api/exports/1")).status, 500)
        self.assertEqual(self.kept("slow request")[0].fields["status"], 500)

    def test_the_route_names_who_holds_the_write_lock_while_the_request_runs(self):
        seen = []

        def note(found):
            seen.append(db.holder())
            return Response(200, b"{}")

        with mock.patch.object(handler, "dispatch", side_effect=note):
            handler.safe_dispatch(request("GET", "/api/exports/7"))
        self.assertEqual(seen, ["GET /api/exports/{id}"])
        self.assertNotEqual(db.holder(), "GET /api/exports/{id}")


class PoolTimeoutTests(unittest.TestCase):
    def test_a_request_that_finds_no_free_connection_answers_busy_with_503(self):
        engine = own_database(self)
        starved = create_engine(engine.url, pool_size=1, max_overflow=0, pool_timeout=0.1)
        self.addCleanup(starved.dispose)
        with starved.connect(), contextlib.redirect_stderr(io.StringIO()) as err:
            response = handler.safe_dispatch(request("GET", "/api/people", starved))
        self.assertEqual((response.status, json.loads(response.body)), (503, {"error": handler.BUSY_MESSAGE}))
        logged = [json.loads(line) for line in err.getvalue().splitlines() if line.startswith("{")]
        self.assertIn({"event": "request postponed: no database connection was free", "method": "GET", "route": "/api/people"}, logged)
        self.assertNotIn("Traceback", err.getvalue())

    def test_once_a_connection_is_free_the_same_request_is_answered(self):
        engine = own_database(self)
        starved = create_engine(engine.url, pool_size=1, max_overflow=0, pool_timeout=0.1)
        self.addCleanup(starved.dispose)
        self.assertEqual(handler.safe_dispatch(request("GET", "/api/people", starved)).status, 401)


if __name__ == "__main__":
    unittest.main()

import json
import unittest
from unittest import mock

from darkroom.server import handler, routes
from tests.shared import fetch, own_database, settings_from, start_server


class ImportTickRouteTests(unittest.TestCase):
    def serve(self):
        settings = settings_from(DARKROOM_ALLOW_NO_AUTH="1", DARKROOM_PUBLIC_URL="http://127.0.0.1")
        base, _ = start_server(self, settings)
        return base

    def read(self, base):
        status, _, body = fetch(base, "GET", "/api/imports/tick")
        return status, json.loads(body)

    def test_the_route_needs_a_signed_in_session_and_is_not_an_import_id(self):
        found = routes.find("GET", "/api/imports/tick")
        self.assertEqual((found.auth, found.handler.__module__, found.handler.__name__), ("session", "darkroom.server.api.imports", "tick"))

    def test_it_answers_what_the_scheduler_says_of_the_import_tick(self):
        with mock.patch.object(handler.Handler, "tick", staticmethod(lambda: {"running": True, "finished_at": 1_781_524_000.5})):
            base = self.serve()
            self.assertEqual(self.read(base), (200, {"running": True, "finished_at": 1_781_524_000.5}))

    def test_without_a_scheduler_it_says_no_tick_is_running_or_has_finished(self):
        self.assertEqual(self.read(self.serve()), (200, {"running": False, "finished_at": None}))

    def test_a_server_made_with_the_schedulers_tick_answers_it(self):
        settings = settings_from(DARKROOM_ALLOW_NO_AUTH="1", DARKROOM_PUBLIC_URL="http://127.0.0.1")
        server = handler.make_server(settings, host="127.0.0.1", port=0, engine=own_database(self), tick=lambda: {"running": False, "finished_at": 5.0})
        self.addCleanup(server.server_close)
        self.assertEqual(server.RequestHandlerClass.tick(), {"running": False, "finished_at": 5.0})


if __name__ == "__main__":
    unittest.main()

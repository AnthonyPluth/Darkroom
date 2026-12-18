import dataclasses
import json
import unittest
from unittest import mock

from darkroom.server import auth, routes
from tests.shared import fetch, own_database, settings_from, start_server, worker_fetch

PUBLIC = {"GET /healthz", "GET /auth/login", "GET /auth/callback", "GET /auth/signed-out",
          "GET /.well-known/oauth-protected-resource", "GET /.well-known/oauth-protected-resource/mcp", "GET /.well-known/oauth-authorization-server",
          "POST /oauth/register", "POST /oauth/token", "POST /oauth/revoke"}
BEARER_KINDS = {"worker"}
WORKER_TOKEN = "every-route-worker-token-canary-0123456789abcdef"
DEVICE_TOKEN = "every-route-device-token-canary-0123456789abcdef"
PEOPLE_AND_STATUS_ROUTES = {
    "GET /api/people", "POST /api/people", "PATCH /api/people/{id}", "DELETE /api/people/{id}",
    "GET /api/accounts", "POST /api/accounts", "PATCH /api/accounts/{id}", "DELETE /api/accounts/{id}",
    "POST /api/accounts/{id}/connect", "POST /api/accounts/{id}/schedule", "POST /api/accounts/{id}/schedule/checked", "POST /api/accounts/{id}/schedule/renew", "GET /api/browser/view",
    "GET /api/pixels", "POST /api/pixels", "PATCH /api/pixels/{id}", "DELETE /api/pixels/{id}", "GET /api/status", "GET /api/version", "GET /api/retention", "GET /api/events", "POST /api/demo/syncthing", "POST /api/demo/immich", "POST /api/demo/transfers", "POST /api/demo/parity", "POST /api/demo/backfill", "GET /api/parity",
    "POST /api/pixels/{id}/pair", "POST /api/pixels/{id}/release-folder", "GET /api/pairing/device", "GET /api/pairing/waiting",
    "GET /api/immich/people", "POST /api/people/{id}/managed-backfill", "GET /api/settings", "POST /api/settings", "GET /api/logs",
}
REVIEW_AND_IMPORT_ROUTES = {
    "GET /api/holds", "POST /api/holds/{id}/resolve", "POST /api/holds/{id}/undo", "GET /api/exceptions", "GET /api/exceptions/{kind}/{id}", "GET /api/exceptions/{kind}/{id}/thumb", "POST /api/exceptions/{kind}/{id}/run", "POST /api/exceptions/backfill/{id}/leave-out", "POST /api/exceptions/backfill/{id}/undo", "POST /api/exceptions/backfill/{id}/send-as-is", "POST /api/exceptions/backfill/{id}/capture-time", "POST /api/exceptions/backfill/{id}/safe-name", "POST /api/exceptions/backfill/{id}/companion", "POST /api/exceptions/backfill/{id}/split", "POST /api/exceptions/backfill/{id}/half-alone", "POST /api/exceptions/backfill/{id}/accept-parts", "POST /api/exceptions/backfill/{id}/new-live-photo", "POST /api/exceptions/backfill/{id}/new-copy", "POST /api/exceptions/backfill/{id}/send-to-immich", "POST /api/exceptions/backfill/{id}/source-account", "POST /api/exceptions/backfill/{id}/off-pixels", "POST /api/exceptions/backfill/{id}/retry-pixels", "POST /api/exceptions/backfill/{id}/send-alone", "POST /api/exceptions/run-all", "GET /api/exceptions/runs/{id}", "GET /api/imports", "GET /api/imports/tick", "GET /api/imports/{id}", "POST /api/exports/{id}/import", "POST /api/exports/{id}/retry-download", "GET /api/review", "GET /api/review/{id}",
    "GET /api/review/{id}/thumb/{side}", "POST /api/review/{id}/resolve", "POST /api/review/{id}/undo", "GET /api/decisions",
    "POST /api/decisions/{id}/reverse", "GET /api/media", "POST /api/media/{id}/reassign",
}
TRANSFER_ROUTES = {"GET /api/transfer/cameras", "GET /api/transfer/cameras/{camera}/photos", "GET /api/transfer/photos/{asset}/thumb",
                   "POST /api/transfer/cameras/{camera}/hide", "POST /api/transfer/cameras/{camera}/show", "POST /api/transfer/cameras/{camera}/move",
                   "GET /api/transfer/moves/{move}", "GET /api/transfer/moves",
                   "GET /api/transfer/transfers", "POST /api/transfer/transfers", "GET /api/transfer/transfers/{transfer}"}
VIEWER_ROUTES = {"GET /viewer/{path*}"}
UPGRADE = {"Upgrade": "websocket", "Connection": "Upgrade", "Sec-WebSocket-Key": "ZXZlcnktcm91dGUta2V5MQ==", "Sec-WebSocket-Version": "13"}
SETUP_ROUTES = {
    "GET /api/setup": "setup", "POST /api/setup/claim": "setup-claim", "POST /api/setup/address": "setup", "POST /api/setup/immich": "setup",
    "POST /api/setup/alerts": "setup", "POST /api/setup/sign-in": "setup", "POST /api/setup/sign-in/test": "setup", "POST /api/setup/finish": "setup",
}
BROWSER_KINDS = {"session", "setup", "setup-claim"}
PAGE_KINDS = {"session-page"}
ASSISTANT_ROUTES = {"POST /mcp", "GET /mcp"}
PAGE_ROUTES = {"GET /oauth/authorize", "POST /oauth/authorize"}
CROSS_SITE_HEADERS = ({"Origin": "https://evil.example"}, {"Sec-Fetch-Site": "cross-site"}, {"Origin": "null"}, {"Sec-Fetch-Site": "same-site"})


def never_runs(request):
    raise AssertionError("the handler ran on a request the guard should have refused")


class EveryRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.settings = settings_from(OIDC_ISSUER="https://id.example", OIDC_CLIENT_ID="darkroom", DARKROOM_PUBLIC_URL="https://darkroom.example",
                                     browser_token=WORKER_TOKEN, DARKROOM_WIZARD="1")

    def setUp(self):
        guarded = tuple(dataclasses.replace(route, handler=never_runs) for route in routes.ROUTES)
        patch = mock.patch.object(routes, "ROUTES", guarded)
        patch.start()
        self.addCleanup(patch.stop)
        self.engine = own_database(self)
        self.base, _ = start_server(self, self.settings, self.engine)

    def test_a_websocket_upgrade_on_a_session_route_needs_the_apps_own_origin(self):
        found = [route for route in routes.ROUTES if route.auth in BROWSER_KINDS | PAGE_KINDS and route.method == "GET"]
        self.assertTrue(found)
        for route in found:
            for headers in (*CROSS_SITE_HEADERS, {}):
                with self.subTest(route=route.path, headers=headers):
                    sent = {**UPGRADE, "Cookie": "darkroom_session=some-session-token", **headers}
                    if "Sec-Fetch-Site" in headers:
                        sent["Origin"] = "https://darkroom.example"
                    status, _, body = fetch(self.base, "GET", route.path, sent)
                    self.assertEqual((status, json.loads(body)), (403, {"error": "cross-site requests are refused"}))

    def test_session_routes_answer_401_without_a_cookie(self):
        found = [route for route in routes.ROUTES if route.auth in BROWSER_KINDS]
        self.assertTrue(found)
        for route in found:
            with self.subTest(route=f"{route.method} {route.path}"):
                headers = {"Origin": "https://darkroom.example"} if route.method != "GET" else {}
                status, _, body = fetch(self.base, route.method, route.path, headers, None if route.method == "GET" else b"{}")
                self.assertEqual(status, 401)
                self.assertEqual(json.loads(body), {"error": "sign in required"})

    def test_a_stale_session_cookie_is_401(self):
        for route in (route for route in routes.ROUTES if route.auth in BROWSER_KINDS and route.method == "GET"):
            with self.subTest(route=route.path):
                status, _, _ = fetch(self.base, "GET", route.path, {"Cookie": "darkroom_session=not-a-real-token"})
                self.assertEqual(status, 401)

    def test_state_changing_session_routes_refuse_cross_site_requests(self):
        found = [route for route in routes.ROUTES if route.auth in BROWSER_KINDS | PAGE_KINDS and route.method != "GET"]
        self.assertTrue(found)
        for route in found:
            for headers in CROSS_SITE_HEADERS:
                with self.subTest(route=f"{route.method} {route.path}", headers=headers):
                    status, _, body = fetch(self.base, route.method, route.path, {"Content-Type": "application/json", **headers}, b"{}")
                    self.assertEqual(status, 403)
                    self.assertEqual(json.loads(body), {"error": "cross-site requests are refused"})

    def test_bearer_routes_answer_401_without_a_token(self):
        for route in (route for route in routes.ROUTES if route.auth in BEARER_KINDS):
            with self.subTest(route=f"{route.method} {route.path}"):
                status, _, _ = worker_fetch(self.base, route.method, route.path, {}, None if route.method == "GET" else b"{}")
                self.assertEqual(status, 401)

    def test_the_worker_socket_answers_404_to_every_other_route_and_page(self):
        found = [route for route in routes.ROUTES if route.auth != "worker"]
        self.assertTrue(found)
        sent = {"Authorization": f"Bearer {WORKER_TOKEN}", "Cookie": "darkroom_session=some-session-token", "Origin": "https://darkroom.example"}
        for method, path in (*((route.method, route.path) for route in found), ("GET", "/"), ("GET", "/assets/app.js"), ("GET", "/internal/browser/jobs/claim")):
            with self.subTest(route=f"{method} {path}"):
                status, _, body = worker_fetch(self.base, method, path, sent, None if method == "GET" else b"{}")
                self.assertEqual((status, json.loads(body)), (404, {"error": "not found"}))

    def test_worker_routes_answer_404_on_the_tcp_listener_even_with_the_token(self):
        found = [route for route in routes.ROUTES if route.auth == "worker"]
        self.assertTrue(found)
        for route in found:
            with self.subTest(route=f"{route.method} {route.path}"):
                status, _, body = fetch(self.base, route.method, route.path, {"Authorization": f"Bearer {WORKER_TOKEN}", "Content-Type": "application/json"}, b"{}")
                self.assertEqual((status, json.loads(body)), (404, {"error": "not found"}))

    def test_the_worker_token_is_never_accepted_on_session_routes(self):
        found = [route for route in routes.ROUTES if route.auth in BROWSER_KINDS]
        self.assertTrue(found)
        for route in found:
            for headers in ({"Authorization": f"Bearer {WORKER_TOKEN}"}, {"Cookie": f"darkroom_session={WORKER_TOKEN}"}):
                with self.subTest(route=f"{route.method} {route.path}", headers=headers):
                    sent = {**headers, "Origin": "https://darkroom.example"} if route.method != "GET" else headers
                    status, _, body = fetch(self.base, route.method, route.path, sent, None if route.method == "GET" else b"{}")
                    self.assertEqual(status, 401)
                    self.assertEqual(json.loads(body), {"error": "sign in required"})

    def test_a_session_cookie_is_never_accepted_on_worker_routes(self):
        found = [route for route in routes.ROUTES if route.auth == "worker"]
        self.assertTrue(found)
        for route in found:
            for headers in ({"Cookie": "darkroom_session=some-session-token"}, {"Cookie": f"darkroom_session={WORKER_TOKEN}"},
                            {"Authorization": f"Bearer {WORKER_TOKEN[:-1]}"}, {"Authorization": WORKER_TOKEN}, {"X-Worker-Token": WORKER_TOKEN}):
                with self.subTest(route=f"{route.method} {route.path}", headers=headers):
                    status, _, body = worker_fetch(self.base, route.method, route.path, headers, None if route.method == "GET" else b"{}")
                    self.assertEqual(status, 401)
                    self.assertEqual(json.loads(body), {"error": "sign in required"})

    def test_assistant_routes_answer_the_oauth_challenge_to_anything_but_an_assistant_token(self):
        found = [route for route in routes.ROUTES if route.auth == "assistant"]
        self.assertTrue(found)
        for route in found:
            for headers in ({}, {"Cookie": "darkroom_session=some-session-token"}, {"Authorization": f"Bearer {WORKER_TOKEN}"},
                            {"Authorization": "Bearer dra_not-a-real-token"}, {"Authorization": "Bearer drr_a-refresh-token-is-not-access"}):
                with self.subTest(route=f"{route.method} {route.path}", headers=headers):
                    status, got, _ = fetch(self.base, route.method, route.path, headers, None if route.method == "GET" else b"{}")
                    self.assertEqual(status, 401)
                    self.assertIn("resource_metadata=", got["WWW-Authenticate"])

    def test_the_approval_page_sends_a_signed_out_browser_to_sign_in(self):
        for route in (route for route in routes.ROUTES if route.auth in PAGE_KINDS):
            for headers in ({}, {"Cookie": "darkroom_session=not-a-real-token"}, {"Authorization": f"Bearer {WORKER_TOKEN}"}):
                with self.subTest(route=f"{route.method} {route.path}", headers=headers):
                    sent = {**headers, "Origin": "https://darkroom.example"} if route.method != "GET" else headers
                    status, got, _ = fetch(self.base, route.method, route.path, sent, None if route.method == "GET" else b"")
                    if route.method == "GET":
                        self.assertEqual((status, got["Location"]), (303, "/auth/login?next=%2Foauth%2Fauthorize"))
                    else:
                        self.assertEqual(status, 401)

    def test_the_retired_device_kind_opens_nothing(self):
        self.assertNotIn("device", routes.AUTH_KINDS)
        retired = (*routes.ROUTES, routes.Route("GET", "/api/retired-device", never_runs, "device"))
        with mock.patch.object(routes, "ROUTES", retired):
            self.assertFalse(all(route.auth in routes.AUTH_KINDS for route in routes.ROUTES))
            for headers in ({}, {"Authorization": f"Bearer {DEVICE_TOKEN}"}):
                with self.subTest(headers=headers):
                    status, _, body = fetch(self.base, "GET", "/api/retired-device", headers)
                    self.assertEqual((status, json.loads(body)), (401, {"error": "sign in required"}))

    def test_a_new_unguarded_route_fails_this_test(self):
        extra = (*routes.ROUTES, routes.Route("GET", "/api/open", never_runs, "public"))
        with mock.patch.object(routes, "ROUTES", extra):
            public = {f"{route.method} {route.path}" for route in routes.ROUTES if route.auth == "public"}
            self.assertNotEqual(public, PUBLIC)
        unknown = (*routes.ROUTES, routes.Route("GET", "/api/odd", never_runs, "anyone"))
        with mock.patch.object(routes, "ROUTES", unknown):
            self.assertFalse(all(route.auth in routes.AUTH_KINDS for route in routes.ROUTES))
            status, _, _ = fetch(self.base, "GET", "/api/odd")
        self.assertEqual(status, 401)
        self.assertNotIn("mcp", routes.AUTH_KINDS)
        retired = (*routes.ROUTES, routes.Route("GET", "/api/retired", never_runs, "mcp"))
        with mock.patch.object(routes, "ROUTES", retired):
            self.assertFalse(all(route.auth in routes.AUTH_KINDS for route in routes.ROUTES))
            status, _, _ = fetch(self.base, "GET", "/api/retired")
        self.assertEqual(status, 401)


class RouteTableTests(unittest.TestCase):
    def test_every_route_declares_a_known_auth_kind(self):
        self.assertTrue(routes.ROUTES)
        for route in routes.ROUTES:
            self.assertIn(route.auth, routes.AUTH_KINDS, f"{route.method} {route.path}")

    def test_the_public_routes_are_exactly_these(self):
        public = {f"{route.method} {route.path}" for route in routes.ROUTES if route.auth == "public"}
        self.assertEqual(public, PUBLIC, "a public route must be listed here, with a reason in the pull request")

    def test_the_people_accounts_pixels_and_status_routes_are_session_routes(self):
        found = {f"{route.method} {route.path}": route.auth for route in routes.ROUTES}
        for key in PEOPLE_AND_STATUS_ROUTES:
            with self.subTest(route=key):
                self.assertEqual(found.get(key), "session")

    def test_the_review_imports_decisions_and_media_routes_are_session_routes(self):
        found = {f"{route.method} {route.path}": route.auth for route in routes.ROUTES}
        for key in REVIEW_AND_IMPORT_ROUTES:
            with self.subTest(route=key):
                self.assertEqual(found.get(key), "session")

    def test_there_is_no_same_shot_route_any_more(self):
        self.assertEqual([route.path for route in routes.ROUTES if "same-shot" in route.path], [])

    def test_the_transfer_routes_are_session_routes_that_only_read(self):
        found = {f"{route.method} {route.path}": route.auth for route in routes.ROUTES}
        for key in TRANSFER_ROUTES:
            with self.subTest(route=key):
                self.assertEqual(found.get(key), "session")
        self.assertEqual({key for key in found if "/api/transfer/" in key}, TRANSFER_ROUTES)

    def test_the_remote_browser_view_is_a_session_route(self):
        found = {f"{route.method} {route.path}": route.auth for route in routes.ROUTES}
        for key in VIEWER_ROUTES:
            with self.subTest(route=key):
                self.assertEqual(found.get(key), "session")

    def test_the_setup_routes_are_exactly_these_and_only_they_use_the_setup_kinds(self):
        found = {f"{route.method} {route.path}": route.auth for route in routes.ROUTES if route.auth in routes.SETUP_KINDS}
        self.assertEqual(found, SETUP_ROUTES)

    def test_every_kind_but_public_has_its_own_authenticator(self):
        from darkroom.server import handler

        self.assertEqual(set(handler.AUTHENTICATORS), {"session", "session-page", "assistant", "worker", "setup", "setup-claim"})
        self.assertIs(handler.AUTHENTICATORS["session-page"], handler.AUTHENTICATORS["session"])

    def test_the_assistant_and_approval_routes_are_exactly_these(self):
        found = {f"{route.method} {route.path}": route.auth for route in routes.ROUTES}
        self.assertEqual({key for key, kind in found.items() if kind == "assistant"}, ASSISTANT_ROUTES)
        self.assertEqual({key for key, kind in found.items() if kind == "session-page"}, PAGE_ROUTES)


class NoAuthModeTests(unittest.TestCase):
    def setUp(self):
        guarded = tuple(dataclasses.replace(route, handler=never_runs) for route in routes.ROUTES)
        patch = mock.patch.object(routes, "ROUTES", guarded)
        patch.start()
        self.addCleanup(patch.stop)
        self.base, _ = start_server(self, settings_from(DARKROOM_ALLOW_NO_AUTH="1", browser_token=WORKER_TOKEN))

    def test_every_session_route_refuses_a_host_name_it_does_not_answer_on(self):
        found = [route for route in routes.ROUTES if route.auth in BROWSER_KINDS | PAGE_KINDS]
        self.assertTrue(found)
        for route in found:
            for headers in ({"Host": "rebound.example"}, {"Host": "rebound.example:8000", "Origin": "http://rebound.example:8000"}):
                with self.subTest(route=f"{route.method} {route.path}", headers=headers):
                    status, _, body = fetch(self.base, route.method, route.path, headers, None if route.method == "GET" else b"{}")
                    self.assertEqual((status, json.loads(body)), (403, {"error": auth.HOST_REFUSED}))

    def test_every_state_changing_session_route_refuses_an_origin_it_does_not_answer_on(self):
        found = [route for route in routes.ROUTES if route.auth in BROWSER_KINDS | PAGE_KINDS and route.method != "GET"]
        self.assertTrue(found)
        for route in found:
            with self.subTest(route=f"{route.method} {route.path}"):
                status, _, body = fetch(self.base, route.method, route.path, {"Origin": "http://rebound.example"}, b"{}")
                self.assertEqual((status, json.loads(body)), (403, {"error": auth.HOST_REFUSED}))

    def test_the_host_check_leaves_worker_routes_to_their_token(self):
        for route in (route for route in routes.ROUTES if route.auth == "worker"):
            with self.subTest(route=f"{route.method} {route.path}"):
                status, _, _ = worker_fetch(self.base, route.method, route.path, {"Host": "rebound.example"}, b"{}")
                self.assertEqual(status, 401)

    def test_the_local_owner_shortcut_never_opens_worker_or_device_routes(self):
        for route in (route for route in routes.ROUTES if route.auth == "worker"):
            with self.subTest(route=f"{route.method} {route.path}"):
                status, _, _ = worker_fetch(self.base, route.method, route.path, {"Cookie": "darkroom_session=anything"}, b"{}")
                self.assertEqual(status, 401)

    def test_the_local_owner_shortcut_never_opens_assistant_routes(self):
        for route in (route for route in routes.ROUTES if route.auth == "assistant"):
            with self.subTest(route=f"{route.method} {route.path}"):
                status, _, _ = fetch(self.base, route.method, route.path, {"Cookie": "darkroom_session=anything"}, None if route.method == "GET" else b"{}")
                self.assertEqual(status, 401)


if __name__ == "__main__":
    unittest.main()

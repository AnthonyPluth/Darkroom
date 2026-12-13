import base64
import dataclasses
import hashlib
import json
import re
import tempfile
import unittest
import urllib.parse
from unittest import mock

from sqlalchemy import select

from darkroom.server import assistant_http, assistant_oauth, auth, routes
from darkroom.storage import db
from darkroom.storage.models import OAuthGrant, User
from tests.api_world import ApiCase
from tests.privacy import no_leaks
from tests.shared import fetch, own_database, settings_from, start_server

REDIRECT = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "verifier-canary-" + "v" * 40
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
STATE = "state-canary-0123456789"


class Assistant:
    iss = "http://127.0.0.1"
    resource = "http://127.0.0.1/mcp"

    def form(self, path, fields, headers=None):
        sent = {"Content-Type": "application/x-www-form-urlencoded", **(headers or {})}
        status, got, body = fetch(self.base, "POST", path, sent, urllib.parse.urlencode(fields).encode())
        self.replies.append(body)
        return status, got, body

    def register(self, name="Claude", redirect=REDIRECT):
        status, _, body = fetch(self.base, "POST", "/oauth/register", {"Content-Type": "application/json"},
                                json.dumps({"client_name": name, "redirect_uris": [redirect]}).encode())
        self.assertEqual(status, 201, body)
        return json.loads(body)["client_id"]

    def authorize_query(self, client_id, **extra):
        return urllib.parse.urlencode({"response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT, "code_challenge": CHALLENGE,
                                       "code_challenge_method": "S256", "state": STATE, "resource": self.resource, **extra})

    def consent(self, client_id, **extra):
        status, headers, body = fetch(self.base, "GET", "/oauth/authorize?" + self.authorize_query(client_id, **extra))
        self.assertEqual(status, 200, body)
        token = re.search(rb'name="consent" value="([^"]+)"', body).group(1).decode()
        return token, headers, body

    def answer(self, token, decision="allow", cookie=None):
        sent = {"Content-Type": "application/x-www-form-urlencoded", "Origin": self.base,
                "Cookie": f"{assistant_http.CONSENT_COOKIE}={token if cookie is None else cookie}"}
        return fetch(self.base, "POST", "/oauth/authorize", sent, urllib.parse.urlencode({"consent": token, "decision": decision}).encode())

    def code_for(self, client_id):
        token, _, _ = self.consent(client_id)
        status, headers, _ = self.answer(token)
        self.assertEqual(status, 303)
        back = urllib.parse.urlsplit(headers["Location"])
        query = urllib.parse.parse_qs(back.query)
        self.assertEqual((f"{back.scheme}://{back.netloc}{back.path}", query["state"], query["iss"]), (REDIRECT, [STATE], [self.iss]))
        return query["code"][0]

    def tokens(self, client_id=None):
        client_id = client_id or self.register()
        code = self.code_for(client_id)
        status, _, body = self.form("/oauth/token", {"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                                                     "code_verifier": VERIFIER, "client_id": client_id, "resource": self.resource})
        self.assertEqual(status, 200, body)
        return client_id, json.loads(body)

    def rpc(self, access, message, headers=None):
        sent = {"Content-Type": "application/json", "Authorization": f"Bearer {access}", **(headers or {})}
        status, got, body = fetch(self.base, "POST", "/mcp", sent, json.dumps(message).encode())
        self.replies.append(body)
        return status, got, (json.loads(body) if body else None)

    def call_tool(self, access, name, arguments=None):
        status, _, reply = self.rpc(access, {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}})
        self.assertEqual(status, 200, reply)
        return reply["result"]


class ConnectorCase(Assistant, ApiCase):
    def setUp(self):
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        self.extra_env = {"DARKROOM_DATA_DIR": data.name}
        super().setUp()


class MetadataTests(ConnectorCase):
    def test_the_metadata_names_the_mcp_resource_and_this_server(self):
        for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
            status, _, body = fetch(self.base, "GET", path)
            self.assertEqual(status, 200)
            found = json.loads(body)
            self.assertEqual((found["resource"], found["authorization_servers"]), (self.resource, [self.iss]))
        status, _, body = fetch(self.base, "GET", "/.well-known/oauth-authorization-server")
        found = json.loads(body)
        self.assertEqual(found["issuer"], self.iss)
        self.assertEqual(found["code_challenge_methods_supported"], ["S256"])
        self.assertEqual(found["token_endpoint"], self.iss + "/oauth/token")

    def test_mcp_without_a_token_answers_the_oauth_challenge(self):
        status, headers, _body = fetch(self.base, "POST", "/mcp", {"Content-Type": "application/json"}, b"{}")
        self.assertEqual(status, 401)
        self.assertIn(f'resource_metadata="{self.iss}/.well-known/oauth-protected-resource/mcp"', headers["WWW-Authenticate"])
        self.assertNotIn("invalid_token", headers["WWW-Authenticate"])
        status, headers, _ = fetch(self.base, "POST", "/mcp", {"Content-Type": "application/json", "Authorization": "Bearer dra_not-a-token"}, b"{}")
        self.assertEqual(status, 401)
        self.assertIn('error="invalid_token"', headers["WWW-Authenticate"])

    def test_the_local_approver_is_the_no_sign_in_owner(self):
        self.assertEqual(assistant_oauth.LOCAL_SUB, auth.LOCAL_OWNER.sub)


class FlowTests(ConnectorCase):
    def test_an_approved_assistant_reads_diagnostics_and_nothing_else(self):
        _, issued = self.tokens()
        self.assertEqual((issued["token_type"], issued["scope"], issued["expires_in"]), ("Bearer", "read", 3600))
        status, _, reply = self.rpc(issued["access_token"], {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        self.assertEqual(status, 200)
        self.assertEqual(reply["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("read-only", reply["result"]["instructions"])
        status, _, reply = self.rpc(issued["access_token"], {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = reply["result"]["tools"]
        self.assertEqual([tool["name"] for tool in tools], ["jobs", "logs", "pixels", "syncthing", "immich", "exceptions", "settings"])
        self.assertTrue(all(tool["annotations"]["readOnlyHint"] for tool in tools))
        for tool in tools:
            with self.subTest(tool=tool["name"]):
                result = self.call_tool(issued["access_token"], tool["name"])
                self.assertNotIn("isError", result)
                json.loads(result["content"][0]["text"])

    def test_a_notification_is_accepted_without_a_reply_and_get_is_not_allowed(self):
        _, issued = self.tokens()
        status, _, reply = self.rpc(issued["access_token"], {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual((status, reply), (202, None))
        status, headers, _ = fetch(self.base, "GET", "/mcp", {"Authorization": f"Bearer {issued['access_token']}"})
        self.assertEqual((status, headers["Allow"]), (405, "POST"))

    def test_a_browser_page_on_another_origin_cannot_use_a_token(self):
        _, issued = self.tokens()
        status, _, _ = self.rpc(issued["access_token"], {"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"Origin": "https://evil.example"})
        self.assertEqual(status, 403)

    def test_the_refresh_token_rotates_and_a_reused_one_ends_the_connection(self):
        client_id, issued = self.tokens()
        refresh = {"grant_type": "refresh_token", "refresh_token": issued["refresh_token"], "client_id": client_id}
        status, _, body = self.form("/oauth/token", refresh)
        self.assertEqual(status, 200, body)
        renewed = json.loads(body)
        self.assertNotEqual(renewed["refresh_token"], issued["refresh_token"])
        self.assertEqual(self.rpc(renewed["access_token"], {"jsonrpc": "2.0", "id": 1, "method": "ping"})[0], 200)
        status, _, body = self.form("/oauth/token", refresh)
        self.assertEqual((status, json.loads(body)["error"]), (400, "invalid_grant"))
        self.assertEqual(self.rpc(renewed["access_token"], {"jsonrpc": "2.0", "id": 1, "method": "ping"})[0], 401)
        with db.session(self.engine) as opened:
            self.assertEqual(opened.scalars(select(OAuthGrant.revoked_reason)).all(), ["refresh_reuse"])

    def test_a_code_works_once_and_only_with_its_verifier(self):
        client_id = self.register()
        code = self.code_for(client_id)
        wrong = {"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT, "code_verifier": "x" * 43, "client_id": client_id}
        status, _, body = self.form("/oauth/token", wrong)
        self.assertEqual((status, json.loads(body)["error"]), (400, "invalid_grant"))
        status, _, body = self.form("/oauth/token", {**wrong, "code_verifier": VERIFIER})
        self.assertEqual((status, json.loads(body)["error"]), (400, "invalid_grant"))

    def test_a_token_for_another_resource_is_refused(self):
        client_id = self.register()
        code = self.code_for(client_id)
        status, _, body = self.form("/oauth/token", {"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT, "code_verifier": VERIFIER,
                                                     "client_id": client_id, "resource": "https://elsewhere.example/mcp"})
        self.assertEqual((status, json.loads(body)["error"]), (400, "invalid_target"))

    def test_revoking_ends_the_connection(self):
        client_id, issued = self.tokens()
        status, _, _ = self.form("/oauth/revoke", {"token": issued["refresh_token"], "client_id": client_id})
        self.assertEqual(status, 200)
        self.assertEqual(self.rpc(issued["access_token"], {"jsonrpc": "2.0", "id": 1, "method": "ping"})[0], 401)

    def test_deny_sends_the_assistant_back_with_access_denied(self):
        token, _, _ = self.consent(self.register())
        status, headers, _ = self.answer(token, "deny")
        self.assertEqual(status, 303)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(headers["Location"]).query)
        self.assertEqual((query["error"], query["state"]), (["access_denied"], [STATE]))
        with db.session(self.engine) as opened:
            self.assertEqual(opened.scalars(select(OAuthGrant)).all(), [])

    def test_the_answer_must_come_from_the_browser_that_saw_the_page(self):
        token, _, _ = self.consent(self.register())
        status, _, body = self.answer(token, cookie="another-consent-token-0123456789")
        self.assertEqual(status, 403)
        self.assertIn(b"didn&#x27;t come from this browser", body)
        status, _, _ = self.answer(token)
        self.assertEqual(status, 303)
        status, _, _ = self.answer(token)
        self.assertEqual(status, 403)

    def test_a_cross_site_answer_is_refused(self):
        token, _, _ = self.consent(self.register())
        sent = {"Content-Type": "application/x-www-form-urlencoded", "Origin": "https://evil.example", "Cookie": f"{assistant_http.CONSENT_COOKIE}={token}"}
        status, _, _ = fetch(self.base, "POST", "/oauth/authorize", sent, urllib.parse.urlencode({"consent": token, "decision": "allow"}).encode())
        self.assertEqual(status, 403)

    def test_an_unregistered_return_address_never_gets_a_redirect(self):
        client_id = self.register()
        status, headers, body = fetch(self.base, "GET", "/oauth/authorize?" + self.authorize_query(client_id, redirect_uri="https://evil.example/cb"))
        self.assertEqual(status, 400)
        self.assertNotIn("Location", headers)
        self.assertIn(b"didn&#x27;t register", body)
        status, _, _ = fetch(self.base, "GET", "/oauth/authorize?" + self.authorize_query("drk_unknown"))
        self.assertEqual(status, 400)

    def test_without_pkce_the_assistant_is_sent_back_with_an_error(self):
        client_id = self.register()
        status, headers, _ = fetch(self.base, "GET", "/oauth/authorize?" + self.authorize_query(client_id, code_challenge_method="plain"))
        self.assertEqual(status, 303)
        self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlsplit(headers["Location"]).query)["error"], ["invalid_request"])

    def test_the_consent_page_says_what_it_can_and_cannot_read(self):
        _, headers, body = self.consent(self.register(name="Claude <b>"))
        text = body.decode()
        self.assertIn("Connect Claude &lt;b&gt;?", text)
        self.assertIn("runs without sign-in", text)
        for line in (*assistant_http.CAN_READ, *assistant_http.CANNOT):
            self.assertIn(line.replace("'", "&#x27;"), text)
        self.assertIn("form-action 'self' https://claude.ai", headers["Content-Security-Policy"])
        self.assertIn("Path=/oauth", headers["Set-Cookie"])


class SettingsSectionTests(ConnectorCase):
    def test_settings_lists_the_connection_and_disconnecting_ends_it(self):
        _, issued = self.tokens()
        status, found = self.call("GET", "/api/assistants")
        self.assertEqual(status, 200)
        self.assertEqual((found["url"], found["reason"]), (self.resource, None))
        self.assertEqual([(item["client"], item["who"]) for item in found["connections"]], [("Claude", "Darkroom without sign-in")])
        status, reply = self.call("DELETE", f"/api/assistants/{found['connections'][0]['id']}")
        self.assertEqual((status, reply), (200, {"ok": True}))
        self.assertEqual(self.call("GET", "/api/assistants")[1]["connections"], [])
        self.assertEqual(self.rpc(issued["access_token"], {"jsonrpc": "2.0", "id": 1, "method": "ping"})[0], 401)
        self.assertEqual(self.call("DELETE", f"/api/assistants/{found['connections'][0]['id']}")[0], 404)

    def test_an_assistant_token_never_opens_a_session_route(self):
        _, issued = self.tokens()
        status, _, _ = fetch(self.base, "GET", "/api/assistants", {"Authorization": f"Bearer {issued['access_token']}", "Host": "rebound.example"})
        self.assertEqual(status, 403)


class ApproverTests(Assistant, unittest.TestCase):
    def setUp(self):
        self.replies = []
        self.engine = own_database(self)
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        self.data = data.name

    def start(self, **env):
        self.base, settings = start_server(self, settings_from(DARKROOM_DATA_DIR=self.data, DARKROOM_PUBLIC_URL="http://127.0.0.1", **env), self.engine)
        return self.base, settings

    def issued_as(self, principal):
        with mock.patch.object(auth, "LOCAL_OWNER", principal):
            return self.tokens()[1]

    def ping(self, base, access):
        status, _, _ = fetch(base, "POST", "/mcp", {"Content-Type": "application/json", "Authorization": f"Bearer {access}"},
                             json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode())
        return status

    def test_a_connection_approved_without_sign_in_ends_when_sign_in_is_set_up(self):
        base, _ = self.start(DARKROOM_ALLOW_NO_AUTH="1")
        issued = self.issued_as(auth.LOCAL_OWNER)
        self.assertEqual(self.ping(base, issued["access_token"]), 200)
        later, _ = self.start(OIDC_ISSUER="https://id.example", OIDC_CLIENT_ID="darkroom")
        self.assertEqual(self.ping(later, issued["access_token"]), 401)
        with db.session(self.engine) as opened:
            self.assertEqual(opened.scalars(select(OAuthGrant.revoked_reason)).all(), ["sign_in_changed"])

    def test_a_connection_ends_when_its_approver_can_no_longer_sign_in(self):
        settings = settings_from(OIDC_ISSUER="https://id.example", OIDC_CLIENT_ID="darkroom", OIDC_ALLOWED_EMAILS="jo@example.test",
                                 DARKROOM_PUBLIC_URL="https://darkroom.example")
        with db.session(self.engine, writing=True) as opened:
            opened.add(User(sub="sub-jo", email="jo@example.test", email_verified=True, last_seen=1.0))
            client = assistant_oauth.register(opened, {"client_name": "Claude", "redirect_uris": [REDIRECT]}, 1.0)
            params = {"client_id": client["client_id"], "redirect_uri": REDIRECT, "code_challenge": CHALLENGE, "resource": "https://darkroom.example/mcp"}
            assistant_oauth.approve(opened, params, frozenset({"read"}), "sub-jo", "jo@example.test", 1.0)
        with db.session(self.engine, writing=True) as opened:
            self.assertIsNone(assistant_oauth.approver_gone(opened, settings, "sub-jo", "jo@example.test", 2.0))
            self.assertEqual(assistant_oauth.approver_gone(opened, settings, "sub-gone", None, 2.0), "user_removed")
            self.assertEqual(assistant_oauth.approver_gone(opened, settings_from(DARKROOM_ALLOW_NO_AUTH="1"), "sub-jo", "jo@example.test", 2.0),
                             "sign_in_changed")
            self.assertEqual(assistant_oauth.cut_off_gone(opened, settings, 2.0), 0)
            moved = dataclasses.replace(settings, oidc_allowed_emails=("sam@example.test",))
            self.assertEqual(assistant_oauth.cut_off_gone(opened, moved, 1e10), 1)
        with db.session(self.engine) as opened:
            self.assertEqual(opened.scalars(select(OAuthGrant.revoked_reason)).all(), ["user_removed"])


class SignInFirstTests(unittest.TestCase):
    def test_the_approval_page_sends_a_signed_out_browser_to_sign_in_and_back(self):
        base, _ = start_server(self, settings_from(OIDC_ISSUER="https://id.example", OIDC_CLIENT_ID="darkroom", DARKROOM_PUBLIC_URL="https://darkroom.example"))
        status, headers, _ = fetch(base, "GET", "/oauth/authorize?client_id=drk_x&state=s")
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/auth/login?next=" + urllib.parse.quote("/oauth/authorize?client_id=drk_x&state=s", safe=""))
        status, headers, _body = fetch(base, "POST", "/oauth/authorize", {"Origin": "https://darkroom.example", "Content-Type": "application/x-www-form-urlencoded"},
                                      b"consent=x&decision=allow")
        self.assertEqual(status, 401)
        self.assertTrue(headers["Content-Type"].startswith("text/html"))

    def test_without_a_usable_public_address_the_connector_says_why(self):
        base, _ = start_server(self, settings_from(OIDC_ISSUER="https://id.example", OIDC_CLIENT_ID="darkroom", DARKROOM_PUBLIC_URL="http://darkroom.example"))
        status, _, body = fetch(base, "GET", "/.well-known/oauth-authorization-server")
        self.assertEqual((status, json.loads(body)["error"]), (404, assistant_oauth.BAD_ADDRESS))
        status, _, body = fetch(base, "POST", "/mcp", {"Content-Type": "application/json"}, b"{}")
        self.assertEqual((status, json.loads(body)["error"]), (401, assistant_oauth.BAD_ADDRESS))


class SecretsTests(ConnectorCase):
    def test_tokens_codes_and_secrets_are_kept_only_as_hashes_and_never_logged(self):
        with no_leaks(self, VERIFIER, STATE, database=self.engine) as watched:
            client_id = self.register()
            code = self.code_for(client_id)
            watched.add(code)
            status, _, body = self.form("/oauth/token", {"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                                                         "code_verifier": VERIFIER, "client_id": client_id})
            issued = json.loads(body)
            watched.update({issued["access_token"], issued["refresh_token"]})
            self.call_tool(issued["access_token"], "settings")
            self.call_tool(issued["access_token"], "logs")
            self.form("/oauth/token", {"grant_type": "refresh_token", "refresh_token": issued["refresh_token"], "client_id": client_id})
            self.form("/oauth/token", {"grant_type": "refresh_token", "refresh_token": issued["refresh_token"], "client_id": client_id})
        self.assertEqual(status, 200)

    def test_every_connector_route_is_in_the_table_with_its_kind(self):
        found = {f"{route.method} {route.path}": route.auth for route in routes.ROUTES if route.path.startswith(("/oauth", "/.well-known", "/mcp", "/api/assistants"))}
        self.assertEqual(found, {
            "GET /.well-known/oauth-protected-resource": "public", "GET /.well-known/oauth-protected-resource/mcp": "public",
            "GET /.well-known/oauth-authorization-server": "public", "POST /oauth/register": "public", "POST /oauth/token": "public",
            "POST /oauth/revoke": "public", "GET /oauth/authorize": "session-page", "POST /oauth/authorize": "session-page",
            "POST /mcp": "assistant", "GET /mcp": "assistant", "GET /api/assistants": "session", "DELETE /api/assistants/{id}": "session"})


if __name__ == "__main__":
    unittest.main()

import base64
import dataclasses
import hashlib
import json
import re
import tempfile
import unittest
import urllib.parse
from unittest import mock

from sqlalchemy import select, update

from darkroom import oidc
from darkroom.server import assistant_http, assistant_oauth, auth, mcp, routes
from darkroom.server import common
from darkroom.server.api import assistants as assistants_api
from darkroom.server.common import Principal
from darkroom.storage import db
from darkroom.storage.models import AuthSession, OAuthCode, OAuthGrant, OAuthToken, User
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
    def test_an_approved_assistant_reads_diagnostics_and_starts_nothing_while_the_switch_is_off(self):
        _, issued = self.tokens()
        self.assertEqual((issued["token_type"], issued["scope"], issued["expires_in"]), ("Bearer", "assistant", 3600))
        status, _, reply = self.rpc(issued["access_token"], {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        self.assertEqual(status, 200)
        self.assertEqual(reply["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("never leave a photo out of Immich, delete anything or change a setting", reply["result"]["instructions"])
        status, _, reply = self.rpc(issued["access_token"], {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = reply["result"]["tools"]
        self.assertEqual([tool["name"] for tool in tools], ["jobs", "logs", "pixels", "syncthing", "immich", "exceptions", "settings", "run_job"])
        self.assertTrue(all(tool["annotations"]["readOnlyHint"] for tool in tools[:-1]))
        result = self.call_tool(issued["access_token"], "run_job", {"job": "pixels.tend"})
        self.assertEqual((result["isError"], result["content"][0]["text"]), (True, mcp.SWITCH_OFF))
        for tool in tools[:-1]:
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

    def test_a_refresh_token_replayed_after_housekeeping_still_ends_the_connection(self):
        client_id, issued = self.tokens()
        refresh = {"grant_type": "refresh_token", "refresh_token": issued["refresh_token"], "client_id": client_id}
        status, _, body = self.form("/oauth/token", refresh)
        renewed = json.loads(body)
        later = assistant_oauth.KEEP + 86_400
        with db.session(self.engine, writing=True) as opened:
            opened.execute(update(OAuthToken).values(created=OAuthToken.created - later, expires=OAuthToken.expires - later,
                                                     consumed=OAuthToken.consumed - later))
            opened.execute(update(OAuthGrant).values(created=OAuthGrant.created - later))
            assistant_oauth.housekeeping(opened, auth.now())
        status, _, body = self.form("/oauth/token", refresh)
        self.assertEqual((status, json.loads(body)["error"]), (400, "invalid_grant"))
        with db.session(self.engine) as opened:
            self.assertEqual(opened.scalars(select(OAuthGrant.revoked_reason)).all(), ["refresh_reuse"])
        status, _, _ = self.form("/oauth/token", {**refresh, "refresh_token": renewed["refresh_token"]})
        self.assertEqual(status, 400)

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

    def test_a_bad_request_shows_an_error_page_and_never_redirects_to_the_registered_address(self):
        client_id = self.register(redirect="https://evil.example/landing")
        for extra in ({"code_challenge_method": "plain"}, {"response_type": "token"}, {"code_challenge": "short"}, {"scope": "write"},
                      {"resource": "https://elsewhere.example/mcp"}):
            with self.subTest(extra=extra):
                query = self.authorize_query(client_id, redirect_uri="https://evil.example/landing", **extra)
                status, headers, body = fetch(self.base, "GET", "/oauth/authorize?" + query)
                self.assertEqual(status, 400, body)
                self.assertNotIn("Location", headers)
                self.assertIn(b"Try connecting again from the assistant", body)

    def test_the_consent_page_says_what_it_can_and_cannot_read(self):
        _, headers, body = self.consent(self.register(name="Claude <b>"))
        text = body.decode()
        self.assertIn("Connect Claude &lt;b&gt;?", text)
        self.assertIn("runs without sign-in", text)
        self.assertIn("can't start jobs here", text)
        for line in (*assistant_http.CAN_READ, *assistant_http.CANNOT):
            self.assertIn(line.replace("'", "&#x27;"), text)
        self.assertIn("Leave a photo out of Immich, delete anything or change a setting", text)
        for line in assistant_http.CAN_START:
            self.assertNotIn(line, text)
        self.assertIn("form-action 'self' https://claude.ai", headers["Content-Security-Policy"])
        self.assertIn("Path=/oauth", headers["Set-Cookie"])


class ConsentAsAPersonTests(ConnectorCase):
    def consent_as(self, email, person=True, verified=True):
        if person:
            self.person("Jo Example", email="jo@example.test")
        with db.session(self.engine, writing=True) as opened:
            opened.add(User(sub="sub-jo", email=email, email_verified=verified, last_seen=1.0))
        with mock.patch.object(auth, "LOCAL_OWNER", Principal("session", "sub-jo", email, None, ())):
            return self.consent(self.register())[2].decode()

    def test_a_person_is_told_what_it_can_start_once_the_switch_is_on_and_whether_it_is(self):
        text = self.consent_as("jo@example.test")
        self.assertIn("and to start jobs once Let assistants run jobs is on", text)
        self.assertIn("With Let assistants run jobs on under Settings, Assistants (it&#x27;s off now), it can also start", text)
        for line in assistant_http.CAN_START:
            self.assertIn(line, text)
        self.call("POST", "/api/settings", {"assistants_act": True})
        with mock.patch.object(auth, "LOCAL_OWNER", Principal("session", "sub-jo", "jo@example.test", None, ())):
            text = self.consent(self.register())[2].decode()
        self.assertIn("(it&#x27;s on now)", text)

    def assert_reads_only(self, text):
        self.assertIn("No person in People has your email, so it can't start jobs.", text)
        self.assertNotIn("it can also start", text)

    def test_a_member_whose_email_is_no_persons_is_told_it_cannot_start_jobs(self):
        self.assert_reads_only(self.consent_as("sam@example.test"))

    def test_a_member_whose_email_is_not_verified_is_told_it_cannot_start_jobs(self):
        self.assert_reads_only(self.consent_as("jo@example.test", verified=False))

    def test_a_member_when_no_person_exists_is_told_it_cannot_start_jobs(self):
        self.assert_reads_only(self.consent_as("jo@example.test", person=False))


class ScopeTests(ConnectorCase):
    def test_the_scope_is_assistant_and_the_old_read_scope_is_still_accepted(self):
        self.assertEqual(assistant_oauth.SCOPES, ("assistant",))
        for asked in ("read", "assistant", "read assistant", ""):
            with self.subTest(asked=asked):
                self.assertEqual(assistant_oauth.parse_scope(asked), frozenset({"assistant"}))
        with self.assertRaises(assistant_oauth.OAuthError):
            assistant_oauth.parse_scope("write")
        client_id = self.register()
        token, _, _ = self.consent(client_id, scope="read")
        self.assertEqual(self.answer(token)[0], 303)

    def test_a_connection_approved_with_the_old_scope_refreshes_as_assistant_without_a_second_approval(self):
        client_id, issued = self.tokens()
        with db.session(self.engine, writing=True) as opened:
            opened.execute(update(OAuthGrant).values(scope="read"))
        status, _, body = self.form("/oauth/token", {"grant_type": "refresh_token", "refresh_token": issued["refresh_token"], "client_id": client_id,
                                                     "scope": "read"})
        self.assertEqual(status, 200, body)
        fresh = json.loads(body)
        self.assertEqual(fresh["scope"], "assistant")
        self.assertNotIn("isError", self.call_tool(fresh["access_token"], "jobs"))


class EscapingTests(ConnectorCase):
    HOSTILE_NAME = """Claude <script>alert("n")</script> & 'q'"""
    HOSTILE_EMAIL = """jo"><script>alert('e')</script>&@example.test"""
    HOSTILE_PATH = """/cb"><script>alert('r')</script>&x='y'"""

    def test_markup_escapes_every_value_but_markup_it_made(self):
        inner = common.markup("<b>{x}</b>", x="<i>&\"'")
        self.assertEqual(inner, "<b>&lt;i&gt;&amp;&quot;&#x27;</b>")
        self.assertEqual(common.markup("<p>{a}{b}</p>", a=inner, b="<script>"), "<p><b>&lt;i&gt;&amp;&quot;&#x27;</b>&lt;script&gt;</p>")
        self.assertEqual(common.markup("{a}", a=str(inner)), "&lt;b&gt;&amp;lt;i&amp;gt;&amp;amp;&amp;quot;&amp;#x27;&lt;/b&gt;")

    def test_every_value_on_the_approval_page_is_escaped(self):
        redirect = "https://claude.ai" + self.HOSTILE_PATH
        client_id = self.register(name=self.HOSTILE_NAME, redirect=redirect)
        with mock.patch.object(auth, "LOCAL_OWNER", Principal("session", "sub-x", self.HOSTILE_EMAIL, None, ())):
            status, headers, body = fetch(self.base, "GET", "/oauth/authorize?" + self.authorize_query(client_id, redirect_uri=redirect))
        self.assertEqual(status, 200, body)
        text = body.decode()
        self.assertNotIn("<script", text)
        self.assertIn("Connect Claude &lt;script&gt;alert(&quot;n&quot;)&lt;/script&gt; &amp; &#x27;q&#x27;?", text)
        self.assertIn("<b>jo&quot;&gt;&lt;script&gt;alert(&#x27;e&#x27;)&lt;/script&gt;&amp;@example.test</b>", text)
        self.assertIn("<b>claude.ai</b>", text)
        self.assertTrue(headers["Content-Security-Policy"].endswith("form-action 'self' https://claude.ai"))
        self.assertEqual(text.count("<form "), 1)

    def test_the_approval_page_cannot_be_framed_cached_or_leak_its_query(self):
        _, headers, _ = self.consent(self.register())
        csp = headers["Content-Security-Policy"]
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("base-uri 'none'", csp)
        self.assertIn("default-src 'self'", csp)
        self.assertEqual((headers["X-Frame-Options"], headers["Cache-Control"], headers["Referrer-Policy"], headers["X-Content-Type-Options"]),
                         ("DENY", "no-store", "no-referrer", "nosniff"))

    def test_error_pages_escape_and_never_echo_what_the_assistant_sent(self):
        client_id = self.register(name=self.HOSTILE_NAME)
        for query in (self.authorize_query(client_id, redirect_uri="https://evil.example/<script>"), self.authorize_query("drk_<script>"),
                      self.authorize_query(client_id) + "&state=again"):
            with self.subTest(query=query):
                status, headers, body = fetch(self.base, "GET", "/oauth/authorize?" + query)
                self.assertEqual(status, 400)
                self.assertNotIn(b"<script", body)
                self.assertNotIn(b"Claude", body)
                self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        token, _, _ = self.consent(client_id)
        for cookie, decision in (("<script>", "allow"), (token, "<script>")):
            with self.subTest(decision=decision):
                status, _, body = self.answer(token, decision, cookie=cookie)
                self.assertIn(status, (400, 403))
                self.assertNotIn(b"<script", body)

    def test_a_hostile_return_address_never_reaches_a_page_or_a_header_unencoded(self):
        client_id = self.register(redirect="https://claude.ai" + self.HOSTILE_PATH)
        token, _, _ = self.consent(client_id, redirect_uri="https://claude.ai" + self.HOSTILE_PATH)
        status, headers, _ = self.answer(token)
        self.assertEqual(status, 303)
        self.assertTrue(headers["Location"].startswith("https://claude.ai/cb"))
        self.assertNotIn("\n", headers["Location"])
        for bad in ("https://claude.ai/cb\r\nSet-Cookie: x=1", "javascript:alert(1)", "https://claude.ai/cb#<script>", "https://user@claude.ai/cb"):
            with self.subTest(redirect=bad):
                status, _, _ = fetch(self.base, "POST", "/oauth/register", {"Content-Type": "application/json"}, json.dumps({"redirect_uris": [bad]}).encode())
                self.assertEqual(status, 400)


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

    def test_mcp_refuses_a_body_that_is_not_one_json_object(self):
        _, issued = self.tokens()
        for raw in (b"[]", b"not json", b'{"id": NaN}', b"[" * 50_000, b"[" * assistant_http.MAX_RPC, b"[" * 30_000 + b"]" * 30_000, b'{"x": "' + b"a" * 70_000 + b'"}'):
            with self.subTest(raw=raw[:20]):
                status, _, body = fetch(self.base, "POST", "/mcp", {"Content-Type": "application/json", "Authorization": f"Bearer {issued['access_token']}"}, raw)
                self.assertEqual(status, 400)
                self.assertEqual(json.loads(body)["error"]["code"], -32700)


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

    def approved_by_jo(self, last_seen):
        with db.session(self.engine, writing=True) as opened:
            opened.add(User(sub="sub-jo", email="jo@example.test", email_verified=True, last_seen=last_seen))
            client = assistant_oauth.register(opened, {"client_name": "Claude", "redirect_uris": [REDIRECT]}, last_seen)
            params = {"client_id": client["client_id"], "redirect_uri": REDIRECT, "code_challenge": CHALLENGE, "resource": "https://darkroom.example/mcp"}
            assistant_oauth.approve(opened, params, frozenset({"read"}), "sub-jo", "jo@example.test", last_seen)
            opened.add(AuthSession(token_hash="session-hash-jo", sub="sub-jo", created=last_seen, refresh_token_sealed="sealed"))

    def test_a_provider_that_refuses_the_approver_ends_their_assistant_connections(self):
        settings = settings_from(OIDC_ISSUER="https://id.example", OIDC_CLIENT_ID="darkroom", OIDC_ALLOWED_EMAILS="jo@example.test",
                                 DARKROOM_PUBLIC_URL="https://darkroom.example")
        self.approved_by_jo(1_000.0)
        with db.session(self.engine, writing=True) as opened:
            found = opened.get(AuthSession, "session-hash-jo")
            self.assertEqual(oidc.apply_answer(opened, settings, found, oidc.Asked("refused"), 2_000.0), "ended")
        with db.session(self.engine) as opened:
            self.assertEqual(opened.scalars(select(OAuthGrant.revoked_reason)).all(), ["provider_refused"])
            self.assertEqual(opened.scalars(select(OAuthCode)).all(), [])
            self.assertIsNotNone(opened.get(User, "sub-jo"))

    def test_an_approver_removed_by_the_provider_ends_their_assistant_connections(self):
        settings = settings_from(OIDC_ISSUER="https://id.example", OIDC_CLIENT_ID="darkroom", OIDC_ALLOWED_EMAILS="jo@example.test",
                                 DARKROOM_PUBLIC_URL="https://darkroom.example")
        self.approved_by_jo(1_000.0)
        with db.session(self.engine, writing=True) as opened:
            found = opened.get(AuthSession, "session-hash-jo")
            self.assertEqual(oidc.apply_answer(opened, settings, found, oidc.Asked("not_allowed"), 2_000.0), "ended")
        with db.session(self.engine) as opened:
            self.assertEqual(opened.scalars(select(OAuthGrant.revoked_reason)).all(), ["user_removed"])

    def test_a_connection_lapses_when_its_approver_has_not_signed_in_or_been_rechecked_for_30_days(self):
        settings = settings_from(OIDC_ISSUER="https://id.example", OIDC_CLIENT_ID="darkroom", OIDC_ALLOWED_EMAILS="jo@example.test",
                                 DARKROOM_PUBLIC_URL="https://darkroom.example")
        seen = 1_000.0
        self.approved_by_jo(seen)
        limit = seen + assistant_oauth.APPROVER_SEEN_DAYS * 86_400
        with db.session(self.engine, writing=True) as opened:
            self.assertIsNone(assistant_oauth.approver_gone(opened, settings, "sub-jo", "jo@example.test", limit))
            self.assertEqual(assistant_oauth.approver_gone(opened, settings, "sub-jo", "jo@example.test", limit + 1), "approver_not_seen")
            self.assertEqual(assistant_oauth.cut_off_gone(opened, settings, limit), 0)
            self.assertEqual(assistant_oauth.cut_off_gone(opened, settings, limit + 1), 1)
        with db.session(self.engine) as opened:
            self.assertEqual(opened.scalars(select(OAuthGrant.revoked_reason)).all(), ["approver_not_seen"])


class LifetimeTests(ConnectorCase):
    def setUp(self):
        super().setUp()
        self.clock = [1_000_000.0]
        for module in (assistant_http, assistants_api):
            patch = mock.patch.object(module, "now", lambda: self.clock[0])
            patch.start()
            self.addCleanup(patch.stop)

    def ping(self, access):
        return self.rpc(access, {"jsonrpc": "2.0", "id": 1, "method": "ping"})[0]

    def test_an_access_token_works_until_its_hour_is_up_and_not_after(self):
        _, issued = self.tokens()
        self.clock[0] += assistant_oauth.ACCESS_TTL - 1
        self.assertEqual(self.ping(issued["access_token"]), 200)
        self.clock[0] += 1
        self.assertEqual(self.ping(issued["access_token"]), 401)

    def test_a_refresh_token_works_until_its_90_days_are_up_and_not_after(self):
        client_id, issued = self.tokens()
        refresh = {"grant_type": "refresh_token", "client_id": client_id}
        self.clock[0] += assistant_oauth.REFRESH_TTL - 1
        status, _, body = self.form("/oauth/token", {**refresh, "refresh_token": issued["refresh_token"]})
        self.assertEqual(status, 200, body)
        renewed = json.loads(body)
        self.clock[0] += assistant_oauth.REFRESH_TTL
        status, _, body = self.form("/oauth/token", {**refresh, "refresh_token": renewed["refresh_token"]})
        self.assertEqual((status, json.loads(body)["error"]), (400, "invalid_grant"))

    def exchange(self, client_id, code):
        return self.form("/oauth/token", {"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT, "code_verifier": VERIFIER, "client_id": client_id})

    def test_a_code_works_for_ten_minutes_and_only_once(self):
        client_id = self.register()
        code = self.code_for(client_id)
        self.clock[0] += assistant_oauth.CODE_TTL
        status, _, body = self.exchange(client_id, code)
        self.assertEqual(status, 200, body)
        status, _, body = self.exchange(client_id, code)
        self.assertEqual((status, json.loads(body)["error"]), (400, "invalid_grant"))
        with db.session(self.engine) as opened:
            self.assertEqual(opened.scalars(select(OAuthGrant.revoked_reason)).all(), ["code_reuse"])
        late = self.code_for(self.register())
        self.clock[0] += assistant_oauth.CODE_TTL + 1
        status, _, body = self.exchange(self.register(), late)
        self.assertEqual(status, 400)

    def test_an_expired_code_is_refused(self):
        client_id = self.register()
        code = self.code_for(client_id)
        self.clock[0] += assistant_oauth.CODE_TTL + 1
        status, _, body = self.exchange(client_id, code)
        self.assertEqual((status, json.loads(body)["error"]), (400, "invalid_grant"))

    def test_an_approval_page_can_be_answered_for_ten_minutes_and_not_after(self):
        client_id = self.register()
        token, _, _ = self.consent(client_id)
        self.clock[0] += assistant_oauth.CONSENT_TTL
        self.assertEqual(self.answer(token)[0], 303)
        token, _, _ = self.consent(client_id)
        self.clock[0] += assistant_oauth.CONSENT_TTL + 1
        status, _, body = self.answer(token)
        self.assertEqual(status, 403)
        self.assertIn(b"expired", body)


class TokenOnSessionRoutesTests(Assistant, unittest.TestCase):
    def test_a_valid_assistant_token_never_opens_a_session_route(self):
        self.replies, engine = [], own_database(self)
        settings = settings_from(OIDC_ISSUER="https://id.example", OIDC_CLIENT_ID="darkroom", DARKROOM_PUBLIC_URL="https://darkroom.example")
        self.base, _ = start_server(self, settings, engine)
        with db.session(engine, writing=True) as opened:
            opened.add(User(sub="sub-jo", email="jo@example.test", email_verified=True, last_seen=auth.now()))
            client = assistant_oauth.register(opened, {"client_name": "Claude", "redirect_uris": [REDIRECT]}, auth.now())
            opened.flush()
            grant = OAuthGrant(client_id=client["client_id"], sub="sub-jo", email="jo@example.test", scope="read", resource="https://darkroom.example/mcp",
                               created=auth.now())
            opened.add(grant)
            opened.flush()
            issued, _ = assistant_oauth.issue(opened, grant, auth.now())
        bearer = {"Authorization": f"Bearer {issued['access_token']}", "Host": "darkroom.example"}
        with mock.patch.object(assistant_oauth.oidc, "access_lapsed", lambda *_: None):
            status, _, _ = fetch(self.base, "POST", "/mcp", {**bearer, "Content-Type": "application/json"}, b'{"jsonrpc": "2.0", "id": 1, "method": "ping"}')
            self.assertEqual(status, 200)
            for method, path in (("GET", "/api/assistants"), ("GET", "/api/settings"), ("GET", "/api/logs"), ("GET", "/api/me"), ("DELETE", "/api/assistants/1")):
                with self.subTest(route=f"{method} {path}"):
                    sent = {**bearer, "Origin": "https://darkroom.example"} if method != "GET" else bearer
                    status, _, body = fetch(self.base, method, path, sent, None if method == "GET" else b"{}")
                    self.assertEqual((status, json.loads(body)), (401, {"error": "sign in required"}))


class IssuerTests(unittest.TestCase):
    def test_without_a_public_address_the_host_header_never_makes_an_issuer_outside_demo(self):
        for env in ({"DARKROOM_ALLOW_NO_AUTH": "1"}, {"OIDC_ISSUER": "https://id.example", "OIDC_CLIENT_ID": "darkroom"}):
            with self.subTest(env=env):
                settings = settings_from(**env)
                for host in ("127.0.0.1:8000", "localhost", "darkroom.local", "evil.example"):
                    self.assertIsNone(assistant_oauth.issuer(settings, host))
        self.assertEqual(assistant_oauth.issuer(settings_from(DARKROOM_PUBLIC_URL="https://darkroom.example", DARKROOM_ALLOW_NO_AUTH="1"), "evil.example"),
                         "https://darkroom.example")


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

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import urllib.parse
from darkroom import monitoring, validate
from darkroom.server import assistant_oauth as oauth
from darkroom.domain import review
from darkroom.server import mcp
from darkroom.server.auth import bearer_of, cleared, cookie, cookies_of, now
from darkroom.server.common import CSP, PAGE_STYLE, Html, Principal, Request, Response, engine_of, header, joined, json_response, markup, page, redirect
from darkroom.storage import db

CONSENT_COOKIE = "darkroom_consent"
MAX_RPC = 64 * 1024
CONSENT_PATH = "/oauth"
AGAIN = "Start connecting again from the assistant."
NOT_AVAILABLE = "Assistants can't connect yet"
CANT_CONNECT = "Can't connect this assistant"
CONNECT = "Connect with OAuth: add this address to your assistant as a custom connector and approve it in Darkroom."


def answer(status: int, body: dict[str, object] | oauth.OAuthError, www: str | None = None) -> Response:
    if isinstance(body, oauth.OAuthError):
        status, body = body.status, dict(body.body())
    headers = {"Pragma": "no-cache", **({"WWW-Authenticate": www} if status == 401 and www else {})}
    return Response(status, json.dumps(body).encode(), headers=headers)


def issuer_of(request: Request) -> str | None:
    return oauth.issuer(request.settings, header(request, "Host"))


def unavailable(request: Request) -> Response:
    return json_response({"error": oauth.unavailable_reason(request.settings)}, 404)


def protected_resource(request: Request) -> Response:
    iss = issuer_of(request)
    return unavailable(request) if iss is None else json_response(oauth.protected_resource_metadata(iss))


def protected_resource_of_mcp(request: Request) -> Response:
    return protected_resource(request)


def authorization_server(request: Request) -> Response:
    iss = issuer_of(request)
    return unavailable(request) if iss is None else json_response(oauth.authorization_server_metadata(iss))


def form_of(request: Request) -> dict[str, str] | None:
    if (header(request, "Content-Type") or "").split(";")[0].strip().lower() != "application/x-www-form-urlencoded":
        return None
    try:
        pairs = urllib.parse.parse_qsl(request.body.decode(), keep_blank_values=True, strict_parsing=bool(request.body), max_num_fields=50)
    except (UnicodeDecodeError, ValueError):
        return None
    form = dict(pairs)
    return form if len(form) == len(pairs) else None


def too_large(request: Request) -> Response | None:
    return json_response({"error": "request too large"}, 413) if len(request.body) > oauth.MAX_BODY else None


def register(request: Request) -> Response:
    iss = issuer_of(request)
    if iss is None:
        return unavailable(request)
    refused = too_large(request)
    if refused is not None:
        return refused
    if (header(request, "Content-Type") or "").split(";")[0].strip().lower() != "application/json":
        return answer(400, oauth.OAuthError("invalid_client_metadata", "Send the client metadata as JSON."))
    try:
        meta = validate.json_object(request.body, limit=oauth.MAX_BODY)
    except validate.Invalid:
        return answer(400, oauth.OAuthError("invalid_client_metadata", "Send the client metadata as a JSON object."))
    with db.session(engine_of(request), writing=True) as opened:
        try:
            result: dict[str, object] | oauth.OAuthError = oauth.register(opened, meta, now())
        except oauth.OAuthError as error:
            result = error
    if not isinstance(result, oauth.OAuthError):
        monitoring.log("assistant registered")
    return answer(201, result)


def client_call(request: Request, revoking: bool) -> Response:
    iss = issuer_of(request)
    if iss is None:
        return unavailable(request)
    refused = too_large(request)
    if refused is not None:
        return refused
    form = form_of(request)
    if form is None:
        return answer(400, oauth.OAuthError("invalid_request", "Send the parameters as application/x-www-form-urlencoded, each once."))
    authorization = header(request, "Authorization")
    www = 'Basic realm="Darkroom"' if authorization else None
    with db.session(engine_of(request), writing=True) as opened:
        try:
            client = oauth.authenticate_client(opened, form, authorization)
            if revoking:
                oauth.revoke(opened, client, form.get("token"), now())
                result: dict[str, object] | oauth.OAuthError = {}
            else:
                result = oauth.token(opened, request.settings, client, form, iss, now())
        except oauth.OAuthError as error:
            result = error
    if isinstance(result, oauth.OAuthError):
        monitoring.log("assistant token refused" if not revoking else "assistant revoke refused", error=result.error)
    return answer(200, result, www)


def token(request: Request) -> Response:
    return client_call(request, revoking=False)


def revoke(request: Request) -> Response:
    return client_call(request, revoking=True)


CONSENT_EXTRA = """
.lead{color:#b3ab9d}
.box{border:1px solid #3a352c;border-radius:8px;padding:14px 16px;display:flex;flex-direction:column;gap:8px}
.box ul{margin:0;padding-left:20px;display:flex;flex-direction:column;gap:4px}
form{margin:0}
.actions{display:flex;flex-wrap:wrap;gap:12px}
button{min-height:48px;padding:0 20px;border-radius:8px;font:inherit;font-weight:600;cursor:pointer}
button.primary{border:1px solid #e2693f;background:#e2693f;color:#1a0e08}
button.quiet{border:1px solid #3a352c;background:transparent;color:#f1ece2}
button:focus-visible{outline:3px solid #f1ece2;outline-offset:2px}
"""
CONSENT_STYLE = PAGE_STYLE + CONSENT_EXTRA
CONSENT_STYLE_HASH = base64.b64encode(hashlib.sha256(CONSENT_STYLE.encode()).digest()).decode()

CONSENT_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Connect an assistant · Darkroom</title>
<style>{style}</style>
</head>
<body>
<div class="wrap">
<div class="side">
<div class="brand"><span class="dot"></span>Darkroom</div>
<div class="pitch"><strong>Photos leave a phone only once a safe copy is stored.</strong><span>Darkroom syncs the family's iPhones to the Pixels, imports Google Takeout, and keeps one copy of everything.</span></div>
</div>
<main><div class="card">
<h1>Connect {name}?</h1>
{body}
</div></main>
</div>
</body>
</html>
"""

CAN_READ = ("Darkroom's own logs, as the Logs page shows them",
            "When each scheduled job last ran, how long it took and whether it finished",
            "Each Pixel's queue, its Syncthing connection and the last tending",
            "Each person's last Immich reconcile and backfill progress",
            "How many exceptions there are of each kind",
            "The settings, with every key and password shown only as set or not set")
CAN_START = ("Run all now and Check exports now, as their buttons in Darkroom do",
             "The Immich check, the Immich reconcile and the Pixel tend, as their hourly runs do")
CANNOT = ("See any photo, thumbnail, file name, caption, face or place",
          "See API keys, tokens, passwords or sign-in sessions",
          "Leave a photo out of Immich, delete anything or change a setting")


def who_of(user: Principal) -> str:
    if user.sub == oauth.LOCAL_SUB and user.email is None:
        return ""
    return user.email or user.name or user.sub


ASKS_AS = ("{name} asks to use Darkroom as you, <b>{who}</b>: to read its diagnostics so it can work out what's wrong without you passing it logs, "
           "and to start jobs once Let assistants run jobs is on.")
ASKS_AS_NO_PERSON = ("{name} asks to read Darkroom's diagnostics as you, <b>{who}</b>, so it can work out what's wrong without you passing it logs. "
                     "No person in People has your email, so it can't start jobs.")
ASKS_WITHOUT_SIGN_IN = ("{name} asks to read Darkroom's diagnostics. This Darkroom runs without sign-in, so anyone who can open it can approve assistants, "
                        "and an assistant can't start jobs here.")
SWITCH_STATE = {True: "it's on now", False: "it's off now"}
START_BOX = """<div class="box"><b>With Let assistants run jobs on under Settings, Assistants ({state}), it can also start</b><ul>{start}</ul></div>
"""
CONSENT_BODY = """<p class="lead">{asker}</p>
<div class="box"><b>It can read</b><ul>{can}</ul></div>
{start}<div class="box"><b>It can't</b><ul>{cannot}</ul></div>
<p class="muted">It stops working when you can no longer sign in to Darkroom, after 30 days in which you haven't been signed in, or when it's disconnected under Settings, Assistants. Approving sends you back to <b>{where}</b>{local}.</p>
<form method="post" action="/oauth/authorize">
<input type="hidden" name="consent" value="{token}">
<div class="actions"><button class="primary" type="submit" name="decision" value="allow">Allow</button>
<button class="quiet" type="submit" name="decision" value="deny">Deny</button></div>
</form>"""


def items(lines: tuple[str, ...]) -> Html:
    return joined([markup("<li>{line}</li>", line=line) for line in lines])


def asker_of(name: str, who: str, can_act: bool) -> Html:
    if not who:
        return markup(ASKS_WITHOUT_SIGN_IN, name=name)
    return markup(ASKS_AS if can_act else ASKS_AS_NO_PERSON, name=name, who=who)


def consent_body(name: str, target: urllib.parse.SplitResult, token: str, who: str, can_act: bool = False, switched_on: bool = False) -> Html:
    asker = asker_of(name, who, can_act)
    start = markup(START_BOX, state=SWITCH_STATE[switched_on], start=items(CAN_START)) if who and can_act else Html("")
    return markup(CONSENT_BODY, asker=asker, can=items(CAN_READ), start=start, cannot=items(CANNOT), where=target.netloc,
                  local=" (this computer)" if target.scheme == "http" else "", token=token)


def consent_page(name: str, target: urllib.parse.SplitResult, token: str, who: str, can_act: bool = False, switched_on: bool = False) -> bytes:
    return markup(CONSENT_PAGE, style=Html(CONSENT_STYLE), name=name, body=consent_body(name, target, token, who, can_act, switched_on)).encode()


def back_to(target: urllib.parse.SplitResult) -> str:
    if target.scheme == "https":
        return f"https://{target.netloc}"
    return f"http://{target.hostname}:*" if target.hostname != "::1" else "http:"


def consent_csp(target: urllib.parse.SplitResult) -> str:
    return f"{CSP}; style-src 'sha256-{CONSENT_STYLE_HASH}'; form-action 'self' {back_to(target)}"


def authorize_page(request: Request) -> Response:
    iss = issuer_of(request)
    if iss is None:
        return page(404, NOT_AVAILABLE, oauth.unavailable_reason(request.settings))
    user = request.user
    assert user is not None
    with db.session(engine_of(request), writing=True) as opened:
        moment = now()
        oauth.housekeeping(opened, moment)
        try:
            asked = oauth.check_authorize(opened, {name: list(values) for name, values in request.query.items()}, iss)
        except oauth.PageError as error:
            return page(400, CANT_CONNECT, str(error))
        except oauth.RedirectError as error:
            return page(400, CANT_CONNECT, f"{error.description} Try connecting again from the assistant.")
        consent = oauth.start_consent(opened, {**asked.params(), "sub": user.sub}, moment)
        switched_on = mcp.switched_on(opened)
        can_act = review.person_of_session(opened, user.sub, user.email) is not None
    target = urllib.parse.urlsplit(asked.redirect_uri)
    body = consent_page(asked.client_name or "this assistant", target, consent, who_of(user), can_act, switched_on)
    headers = {"Content-Security-Policy": consent_csp(target), "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer"}
    return Response(200, body, "text/html; charset=utf-8", headers, (cookie(request.settings, CONSENT_COOKIE, consent, int(oauth.CONSENT_TTL), CONSENT_PATH),))


def authorize_answer(request: Request) -> Response:
    iss = issuer_of(request)
    clear = (cleared(request.settings, CONSENT_COOKIE, CONSENT_PATH),)
    if iss is None:
        return page(404, NOT_AVAILABLE, oauth.unavailable_reason(request.settings), cookies=clear)
    user = request.user
    assert user is not None
    if len(request.body) > oauth.MAX_BODY:
        return page(413, CANT_CONNECT, "That answer was too large. " + AGAIN, cookies=clear)
    form = form_of(request) or {}
    sent, kept = form.get("consent") or "", cookies_of(request).get(CONSENT_COOKIE) or ""
    if not sent or not kept or not secrets.compare_digest(sent.encode(), kept.encode()):
        return page(403, CANT_CONNECT, "The approval didn't come from this browser. " + AGAIN, cookies=clear)
    decision = form.get("decision")
    with db.session(engine_of(request), writing=True) as opened:
        moment = now()
        params = oauth.take_consent(opened, sent, moment)
        if params is None or params.get("sub") != user.sub:
            return page(403, CANT_CONNECT, "That approval page has expired or was already answered. " + AGAIN, cookies=clear)
        client = oauth.get_client(opened, params.get("client_id"))
        if client is None or not oauth.redirect_matches(json.loads(client.redirect_uris), params.get("redirect_uri")):
            return page(400, CANT_CONNECT, oauth.UNKNOWN_APP, cookies=clear)
        if decision == "allow":
            code = oauth.approve(opened, params, frozenset({oauth.SCOPE}), user.sub, user.email, moment)
            back: dict[str, str | None] = {"code": code}
        elif decision == "deny":
            back = {"error": "access_denied", "error_description": "The person using Darkroom said no."}
        else:
            return page(400, CANT_CONNECT, "Choose Allow or Deny. " + AGAIN, cookies=clear)
    monitoring.log("assistant approved" if decision == "allow" else "assistant denied")
    return redirect(oauth.with_params(str(params["redirect_uri"]), {**back, "state": params.get("state"), "iss": iss}), clear)


def principal(request: Request) -> Principal | None:
    presented = bearer_of(request)
    iss = issuer_of(request)
    if presented is None or iss is None:
        return None
    moment = now()
    with db.session(engine_of(request)) as opened:
        found = oauth.access_of(opened, presented, oauth.resource(iss), moment)
        gone = None if found is None else oauth.approver_gone(opened, request.settings, found.sub, found.email, moment)
    if found is None:
        return None
    if gone is None and found.last_used is not None and moment - found.last_used < oauth.TOUCH_EVERY:
        return Principal("assistant", found.sub, found.email, None, (), grant=found.grant_id, scopes=found.scopes)
    with db.session(engine_of(request), writing=True) as opened:
        if gone is not None:
            oauth.revoke_grant(opened, found.grant_id, gone, moment)
        else:
            oauth.touch(opened, found, moment)
    if gone is not None:
        monitoring.log("assistant connection ended", reason=gone)
        return None
    return Principal("assistant", found.sub, found.email, None, (), grant=found.grant_id, scopes=found.scopes)


def challenge(request: Request) -> Response:
    iss = issuer_of(request)
    www = 'Bearer realm="Darkroom"' + (f', resource_metadata="{oauth.resource_metadata_url(iss)}"' if iss else "")
    if header(request, "Authorization"):
        www += ', error="invalid_token"'
    why = CONNECT if iss else oauth.unavailable_reason(request.settings)
    return Response(401, json.dumps({"error": why}).encode(), headers={"WWW-Authenticate": www})


def origin_ok(request: Request) -> bool:
    origin = header(request, "Origin")
    if origin is None:
        return True
    try:
        netloc = urllib.parse.urlsplit(origin.strip()).netloc.lower()
    except ValueError:
        return False
    return origin.strip().lower() != "null" and netloc == (header(request, "Host") or "").strip().lower()


def rpc_stream(request: Request) -> Response:
    return Response(405, b"", "text/plain", {"Allow": "POST"})


def rpc(request: Request) -> Response:
    if not origin_ok(request):
        return json_response({"error": "Origin not allowed."}, 403)
    try:
        message = validate.json_object(request.body, limit=MAX_RPC)
    except validate.Invalid as error:
        return json_response({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {error}; send one JSON-RPC message per request"}}, 400)
    reply = mcp.handle(message, request)
    if reply is None:
        return Response(202, b"", "text/plain")
    return json_response(reply)

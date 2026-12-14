from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import secrets
import urllib.parse
from dataclasses import dataclass
from typing import Any

from sqlalchemy import CursorResult, delete, exists, or_, select, update
from sqlalchemy.orm import Session

from darkroom import oidc
from darkroom.config import Settings, demo_allowed, local_host, no_auth_allowed
from darkroom.storage.models import OAUTH_AUTH_METHODS, OAuthClient, OAuthCode, OAuthConsent, OAuthGrant, OAuthToken, User

SCOPE = "assistant"
SCOPES = (SCOPE,)
OLD_SCOPES = {"read": SCOPE}
ACCESS_PREFIX = "dra_"
REFRESH_PREFIX = "drr_"
CODE_PREFIX = "drc_"
CLIENT_PREFIX = "drk_"
LOCAL_SUB = "local"
ACCESS_TTL = 3600.0
REFRESH_TTL = 90 * 86_400.0
CODE_TTL = 600.0
CONSENT_TTL = 600.0
UNCONSENTED_TTL = 24 * 3600.0
MAX_UNCONSENTED = 50
MAX_UNCONSENTED_ALL = 1000
KEEP = 30 * 86_400.0
MAX_BODY = 8 * 1024
MAX_NAME = 100
MAX_REDIRECTS = 10
MAX_URI = 2000
GRANT_TYPES = ("authorization_code", "refresh_token")
LOOPBACK = ("127.0.0.1", "::1", "localhost")
TOUCH_EVERY = 60.0
APPROVER_SEEN_DAYS = oidc.NO_RECHECK_DAYS

HOSTNAME = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*")
HOST_HEADER = re.compile(r"(?:[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?|\[[0-9a-f:.]+\])(?::\d{1,5})?")
VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")
CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")

UNKNOWN_APP = ("Darkroom doesn't know this assistant any more (it was never approved, or it was removed). Remove Darkroom from the assistant and add it again, "
               "then connect.")
NO_ADDRESS = ("Set Darkroom's public address (DARKROOM_PUBLIC_URL, or the address step of the setup wizard) to the https:// address you open Darkroom at, "
              "so assistants can connect.")
BAD_ADDRESS = "Darkroom's public address must be an https:// address (or http:// on a home-network name) for assistants to connect."


class OAuthError(Exception):
    def __init__(self, error: str, description: str, status: int = 400) -> None:
        super().__init__(description)
        self.error, self.description, self.status = error, description, status

    def body(self) -> dict[str, str]:
        return {"error": self.error, "error_description": self.description}


class PageError(Exception):
    pass


class RedirectError(OAuthError):
    def __init__(self, error: str, description: str, redirect_uri: str, state: str | None) -> None:
        super().__init__(error, description)
        self.redirect_uri, self.state = redirect_uri, state


def hashed(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def same(a: str | None, b: str) -> bool:
    return a is not None and hmac.compare_digest(a, b)


def rows(result: object) -> int:
    assert isinstance(result, CursorResult)
    return result.rowcount


def issuer(settings: Settings, host: str | None) -> str | None:
    public = settings.public_url
    if public:
        try:
            parts = urllib.parse.urlsplit(public)
            name = parts.hostname or ""
            _ = parts.port
        except ValueError:
            return None
        if parts.username or parts.password or parts.path not in ("", "/") or parts.query or parts.fragment or not name:
            return None
        if parts.scheme == "https" or (parts.scheme == "http" and local_host(name)):
            return f"{parts.scheme}://{parts.netloc.lower()}"
        return None
    if not demo_allowed(settings):
        return None
    given = (host or "").strip().lower()
    if not HOST_HEADER.fullmatch(given):
        return None
    try:
        given_name = urllib.parse.urlsplit("//" + given).hostname
    except ValueError:
        return None
    return "http://" + given if given_name and local_host(given_name) else None


def unavailable_reason(settings: Settings) -> str:
    return BAD_ADDRESS if settings.public_url else NO_ADDRESS


def resource(iss: str) -> str:
    return iss + "/mcp"


def resource_metadata_url(iss: str) -> str:
    return iss + "/.well-known/oauth-protected-resource/mcp"


def protected_resource_metadata(iss: str) -> dict[str, object]:
    return {"resource": resource(iss), "authorization_servers": [iss], "scopes_supported": list(SCOPES), "bearer_methods_supported": ["header"],
            "resource_name": "Darkroom"}


def authorization_server_metadata(iss: str) -> dict[str, object]:
    return {"issuer": iss, "authorization_endpoint": iss + "/oauth/authorize", "token_endpoint": iss + "/oauth/token",
            "registration_endpoint": iss + "/oauth/register", "revocation_endpoint": iss + "/oauth/revoke",
            "response_types_supported": ["code"], "grant_types_supported": list(GRANT_TYPES), "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": list(OAUTH_AUTH_METHODS), "revocation_endpoint_auth_methods_supported": list(OAUTH_AUTH_METHODS),
            "scopes_supported": list(SCOPES), "authorization_response_iss_parameter_supported": True}


def check_redirect_uri(uri: object) -> str:
    def bad(why: str) -> OAuthError:
        return OAuthError("invalid_redirect_uri", why)
    if not isinstance(uri, str) or not uri or len(uri) > MAX_URI:
        raise bad(f"Each redirect URI must be a string of at most {MAX_URI} characters.")
    if not uri.isascii() or any(ord(ch) <= 32 or ord(ch) == 127 for ch in uri) or "\\" in uri:
        raise bad("A redirect URI can't contain spaces, control characters, backslashes or non-ASCII characters.")
    try:
        parts = urllib.parse.urlsplit(uri)
        _ = parts.port
    except ValueError:
        raise bad("That redirect URI isn't a valid URI.") from None
    if "#" in uri:
        raise bad("A redirect URI can't have a fragment.")
    if "@" in parts.netloc:
        raise bad("A redirect URI can't have a user name or password.")
    host = parts.hostname or ""
    if parts.scheme == "https":
        if not HOSTNAME.fullmatch(host):
            raise bad("An https:// redirect URI must name a host.")
    elif parts.scheme == "http":
        if host not in LOOPBACK:
            raise bad("An http:// redirect URI must be to this computer (127.0.0.1, [::1] or localhost); use https:// otherwise.")
    else:
        raise bad("A redirect URI must be https://, or http:// to this computer. Other schemes aren't supported.")
    return uri


def loopback(uri: str) -> tuple[str, str, str] | None:
    parts = urllib.parse.urlsplit(uri)
    return (parts.hostname or "", parts.path, parts.query) if parts.scheme == "http" and parts.hostname in LOOPBACK else None


def redirect_matches(registered: list[str], given: object) -> bool:
    try:
        checked = check_redirect_uri(given)
    except OAuthError:
        return False
    if checked in registered:
        return True
    key = loopback(checked)
    return key is not None and any(loopback(r) == key for r in registered)


def parse_scope(value: object, error: str = "invalid_scope") -> frozenset[str]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return frozenset({SCOPE})
    if not isinstance(value, str):
        raise OAuthError(error, "scope must be a string.")
    parts = {OLD_SCOPES.get(part, part) for part in value.split()}
    unknown = parts - set(SCOPES)
    if unknown:
        raise OAuthError(error, f"Unknown scope {sorted(unknown)[0]!r}: Darkroom has {', '.join(SCOPES)}.")
    return frozenset(parts | {SCOPE})


def scope_text(scopes: frozenset[str] | set[str]) -> str:
    return " ".join(s for s in SCOPES if s in scopes)


def check_resource(given: object, canonical: str, redirect: tuple[str, str | None] | None = None) -> None:
    if given is None or given == "":
        return
    if not isinstance(given, str) or given.rstrip("/") != canonical:
        why = f"Darkroom can only issue tokens for {canonical}."
        if redirect is not None:
            raise RedirectError("invalid_target", why, *redirect)
        raise OAuthError("invalid_target", why)


def pkce_ok(verifier: object, challenge: str) -> bool:
    if not isinstance(verifier, str) or not VERIFIER.fullmatch(verifier):
        return False
    made = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return hmac.compare_digest(made, challenge)


def with_params(uri: str, params: dict[str, str | None]) -> str:
    parts = urllib.parse.urlsplit(uri)
    extra = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    return urllib.parse.urlunsplit(parts._replace(query=(parts.query + "&" if parts.query else "") + extra))


def client_name(meta: dict[str, Any]) -> str | None:
    name = meta.get("client_name")
    if name is None:
        return None
    if not isinstance(name, str) or len(name) > MAX_NAME or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise OAuthError("invalid_client_metadata", f"client_name must be text of at most {MAX_NAME} characters.")
    return name.strip() or None


def register(opened: Session, meta: object, now: float) -> dict[str, object]:
    def bad(why: str) -> OAuthError:
        return OAuthError("invalid_client_metadata", why)
    if not isinstance(meta, dict):
        raise bad("Send the client metadata as a JSON object.")
    uris = meta.get("redirect_uris")
    if not isinstance(uris, list) or not 1 <= len(uris) <= MAX_REDIRECTS:
        raise OAuthError("invalid_redirect_uri", f"redirect_uris must list 1 to {MAX_REDIRECTS} URIs.")
    checked = list(dict.fromkeys(check_redirect_uri(u) for u in uris))
    name = client_name(meta)
    method = meta.get("token_endpoint_auth_method", "none")
    if method not in OAUTH_AUTH_METHODS:
        raise bad(f"token_endpoint_auth_method must be one of {', '.join(OAUTH_AUTH_METHODS)}.")
    grants = meta.get("grant_types", list(GRANT_TYPES))
    if not isinstance(grants, list) or not grants or any(g not in GRANT_TYPES for g in grants) or "authorization_code" not in grants:
        raise bad("grant_types must be authorization_code, and optionally refresh_token.")
    responses = meta.get("response_types", ["code"])
    if not isinstance(responses, list) or not responses or any(r != "code" for r in responses):
        raise bad("response_types must be [\"code\"].")
    scope = meta.get("scope")
    shown_scope = scope_text(parse_scope(scope, "invalid_client_metadata")) if scope is not None else None
    housekeeping(opened, now)
    unapproved = ~exists().where(OAuthGrant.client_id == OAuthClient.id)
    for limit, recent in ((MAX_UNCONSENTED, OAuthClient.created < now - CONSENT_TTL), (MAX_UNCONSENTED_ALL, OAuthClient.created.is_not(None))):
        surplus = select(OAuthClient.id).where(unapproved, recent).order_by(OAuthClient.created.desc(), OAuthClient.id).offset(limit - 1)
        opened.execute(delete(OAuthClient).where(OAuthClient.id.in_(surplus)))
    client_id = CLIENT_PREFIX + secrets.token_urlsafe(24)
    secret = secrets.token_urlsafe(32) if method != "none" else None
    opened.add(OAuthClient(id=client_id, name=name, redirect_uris=json.dumps(checked), auth_method=method, secret_hash=hashed(secret) if secret else None,
                           created=now))
    opened.flush()
    out: dict[str, object] = {"client_id": client_id, "client_id_issued_at": int(now), "redirect_uris": checked, "token_endpoint_auth_method": method,
                              "grant_types": list(dict.fromkeys(grants)), "response_types": ["code"]}
    if name:
        out["client_name"] = name
    if shown_scope:
        out["scope"] = shown_scope
    if secret:
        out.update(client_secret=secret, client_secret_expires_at=0)
    return out


def get_client(opened: Session, client_id: object) -> OAuthClient | None:
    if not isinstance(client_id, str) or not client_id.startswith(CLIENT_PREFIX) or len(client_id) > 100:
        return None
    found = opened.get(OAuthClient, client_id)
    return found if found is not None and same(found.id, client_id) else None


def basic_credentials(authorization: str | None) -> tuple[str, str] | None:
    value = (authorization or "").strip()
    if value[:6].lower() != "basic ":
        return None
    try:
        user, sep, password = binascii.a2b_base64(value[6:].strip(), strict_mode=True).decode().partition(":")
    except (ValueError, binascii.Error):
        sep = ""
    if not sep:
        raise OAuthError("invalid_client", "The Basic credentials couldn't be read.", 401)
    return urllib.parse.unquote_plus(user), urllib.parse.unquote_plus(password)


def authenticate_client(opened: Session, form: dict[str, str], authorization: str | None) -> OAuthClient:
    basic = basic_credentials(authorization)
    form_id, form_secret = form.get("client_id"), form.get("client_secret")
    if basic and form_secret is not None:
        raise OAuthError("invalid_request", "Send the client secret one way only.")
    if basic and form_id is not None and form_id != basic[0]:
        raise OAuthError("invalid_client", "The client_id doesn't match the credentials.", 401)
    client = get_client(opened, basic[0] if basic else form_id)
    if client is None:
        raise OAuthError("invalid_client", "Darkroom doesn't know this client. Register it again.", 401)
    secret = basic[1] if basic else form_secret
    if client.auth_method == "none":
        if secret:
            raise OAuthError("invalid_client", "This client was registered without a secret.", 401)
        return client
    sent_as = "client_secret_basic" if basic else "client_secret_post" if form_secret is not None else None
    if sent_as != client.auth_method or not secret or not same(client.secret_hash, hashed(secret)):
        raise OAuthError("invalid_client", "The client's credentials are wrong.", 401)
    return client


@dataclass(frozen=True)
class AuthRequest:
    client_id: str
    client_name: str | None
    redirect_uri: str
    scope: frozenset[str]
    state: str | None
    code_challenge: str
    resource: str

    def params(self) -> dict[str, str | None]:
        return {"client_id": self.client_id, "redirect_uri": self.redirect_uri, "scope": scope_text(self.scope), "state": self.state,
                "code_challenge": self.code_challenge, "resource": self.resource}


def check_authorize(opened: Session, query: dict[str, list[str]], iss: str) -> AuthRequest:
    if any(len(v) > 1 for v in query.values()):
        raise PageError("The request to connect has a parameter more than once. Try connecting again from the assistant.")
    q = {k: v[0] for k, v in query.items()}
    client = get_client(opened, q.get("client_id"))
    if client is None:
        raise PageError(UNKNOWN_APP)
    redirect = q.get("redirect_uri")
    if not isinstance(redirect, str) or not redirect_matches(json.loads(client.redirect_uris), redirect):
        raise PageError("The assistant asked to return to an address it didn't register, so Darkroom won't send you there.")
    state = q.get("state")

    def back(error: str, why: str) -> RedirectError:
        return RedirectError(error, why, redirect, state)
    if q.get("response_type") != "code":
        raise back("unsupported_response_type", "Darkroom supports response_type=code only.")
    if q.get("code_challenge_method") != "S256":
        raise back("invalid_request", "PKCE with code_challenge_method=S256 is required.")
    challenge = q.get("code_challenge") or ""
    if not CHALLENGE.fullmatch(challenge):
        raise back("invalid_request", "code_challenge must be an S256 challenge (43 base64url characters).")
    try:
        scope = parse_scope(q.get("scope"))
    except OAuthError as error:
        raise back(error.error, error.description) from None
    canonical = resource(iss)
    check_resource(q.get("resource"), canonical, (redirect, state))
    return AuthRequest(client.id, client.name, redirect, scope, state, challenge, canonical)


def start_consent(opened: Session, params: dict[str, str | None], now: float) -> str:
    token = secrets.token_urlsafe(32)
    opened.add(OAuthConsent(token_hash=hashed(token), params=json.dumps(params), created=now))
    opened.flush()
    return token


def take_consent(opened: Session, token: str | None, now: float) -> dict[str, Any] | None:
    if not token or len(token) > 200:
        return None
    key = hashed(token)
    found = opened.get(OAuthConsent, key)
    if found is None or not same(found.token_hash, key):
        return None
    created, params = found.created, found.params
    if rows(opened.execute(delete(OAuthConsent).where(OAuthConsent.token_hash == key))) != 1:
        return None
    if now - created > CONSENT_TTL:
        return None
    loaded = json.loads(params)
    return loaded if isinstance(loaded, dict) else None


def approve(opened: Session, params: dict[str, Any], scope: frozenset[str], sub: str, email: str | None, now: float) -> str:
    grant = OAuthGrant(client_id=params["client_id"], sub=sub, email=email, scope=scope_text(scope), resource=params["resource"], created=now)
    opened.add(grant)
    opened.flush()
    code = CODE_PREFIX + secrets.token_urlsafe(32)
    opened.add(OAuthCode(code_hash=hashed(code), client_id=params["client_id"], grant_id=grant.id, redirect_uri=params["redirect_uri"],
                         code_challenge=params["code_challenge"], resource=params["resource"], created=now))
    opened.flush()
    return code


def approver_gone(opened: Session, settings: Settings, sub: str | None, email: str | None, now: float) -> str | None:
    if not sub:
        return "user_removed"
    if sub == LOCAL_SUB:
        return None if no_auth_allowed(settings) else "sign_in_changed"
    if oidc.is_demo_sub(sub):
        return None if demo_allowed(settings) else "sign_in_changed"
    if no_auth_allowed(settings) or not oidc.configured(settings):
        return "sign_in_changed"
    lapsed = oidc.access_lapsed(opened, settings, sub, email, now)
    if lapsed:
        return lapsed
    user = opened.get(User, sub)
    if user is None or user.last_seen is None or now - user.last_seen > APPROVER_SEEN_DAYS * 86_400:
        return "approver_not_seen"
    return None


def revoke_grant(opened: Session, grant_id: int, reason: str, now: float) -> bool:
    done = rows(opened.execute(update(OAuthGrant).where(OAuthGrant.id == grant_id, OAuthGrant.revoked.is_(None)).values(revoked=now, revoked_reason=reason))) == 1
    opened.execute(delete(OAuthCode).where(OAuthCode.grant_id == grant_id))
    opened.execute(delete(OAuthToken).where(OAuthToken.grant_id == grant_id))
    return done


def cut_off(opened: Session, settings: Settings, grant: OAuthGrant, now: float) -> bool:
    why = approver_gone(opened, settings, grant.sub, grant.email, now)
    if why:
        revoke_grant(opened, grant.id, why, now)
    return why is not None


def issue(opened: Session, grant: OAuthGrant, now: float) -> tuple[dict[str, object], str]:
    access, refresh = ACCESS_PREFIX + secrets.token_urlsafe(32), REFRESH_PREFIX + secrets.token_urlsafe(32)
    opened.add_all([OAuthToken(token_hash=hashed(access), kind="access", grant_id=grant.id, created=now, expires=now + ACCESS_TTL),
                    OAuthToken(token_hash=hashed(refresh), kind="refresh", grant_id=grant.id, created=now, expires=now + REFRESH_TTL)])
    opened.flush()
    return ({"access_token": access, "token_type": "Bearer", "expires_in": int(ACCESS_TTL), "refresh_token": refresh, "scope": scope_text(parse_scope(grant.scope))},
            hashed(refresh))


def token(opened: Session, settings: Settings, client: OAuthClient, form: dict[str, str], iss: str, now: float) -> dict[str, object]:
    housekeeping(opened, now)
    canonical = resource(iss)
    grant_type = form.get("grant_type")
    if grant_type not in GRANT_TYPES:
        raise OAuthError("unsupported_grant_type", "grant_type must be authorization_code or refresh_token.")
    check_resource(form.get("resource"), canonical)
    if grant_type == "authorization_code":
        return exchange_code(opened, settings, client, form, canonical, now)
    return refresh(opened, settings, client, form, canonical, now)


def exchange_code(opened: Session, settings: Settings, client: OAuthClient, form: dict[str, str], canonical: str, now: float) -> dict[str, object]:
    code, verifier = form.get("code"), form.get("code_verifier")
    if not code or not form.get("redirect_uri"):
        raise OAuthError("invalid_request", "code and redirect_uri are required.")
    if not verifier:
        raise OAuthError("invalid_request", "code_verifier is required (PKCE).")
    key = hashed(code)
    found = opened.get(OAuthCode, key)
    if found is None or not same(found.code_hash, key):
        raise OAuthError("invalid_grant", "That code isn't valid.")
    if rows(opened.execute(update(OAuthCode).where(OAuthCode.code_hash == key, OAuthCode.used.is_(None)).values(used=now))) != 1:
        revoke_grant(opened, found.grant_id, "code_reuse", now)
        raise OAuthError("invalid_grant", "That code was already used.")
    if now - found.created > CODE_TTL:
        raise OAuthError("invalid_grant", "That code has expired.")
    if found.client_id != client.id or found.redirect_uri != form["redirect_uri"]:
        raise OAuthError("invalid_grant", "That code was issued to another client or redirect_uri.")
    if not pkce_ok(verifier, found.code_challenge):
        raise OAuthError("invalid_grant", "code_verifier doesn't match the code_challenge.")
    grant = opened.get(OAuthGrant, found.grant_id)
    if (grant is None or grant.revoked is not None or found.resource != canonical or grant.resource != canonical
            or cut_off(opened, settings, grant, now)):
        raise OAuthError("invalid_grant", "That code is no longer valid.")
    return issue(opened, grant, now)[0]


def refresh(opened: Session, settings: Settings, client: OAuthClient, form: dict[str, str], canonical: str, now: float) -> dict[str, object]:
    presented = form.get("refresh_token")
    if not presented:
        raise OAuthError("invalid_request", "refresh_token is required.")
    key = hashed(presented)
    found = opened.get(OAuthToken, key)
    grant = opened.get(OAuthGrant, found.grant_id) if found is not None and found.kind == "refresh" and same(found.token_hash, key) else None
    if found is None or grant is None or grant.client_id != client.id:
        raise OAuthError("invalid_grant", "That refresh token isn't valid.")
    if grant.revoked is None and cut_off(opened, settings, grant, now):
        raise OAuthError("invalid_grant", "The person who approved this connection can no longer sign in to Darkroom.")
    if found.consumed is not None:
        revoke_grant(opened, grant.id, "refresh_reuse", now)
        raise OAuthError("invalid_grant", "That refresh token was already used; the connection has been revoked.")
    if grant.revoked is not None or found.expires <= now or grant.resource != canonical:
        raise OAuthError("invalid_grant", "That refresh token is no longer valid.")
    if form.get("scope") and not parse_scope(form.get("scope")) <= parse_scope(grant.scope):
        raise OAuthError("invalid_scope", "A refresh can't add scopes the person didn't approve.")
    if rows(opened.execute(update(OAuthToken).where(OAuthToken.token_hash == key, OAuthToken.consumed.is_(None)).values(consumed=now))) != 1:
        revoke_grant(opened, grant.id, "refresh_reuse", now)
        raise OAuthError("invalid_grant", "That refresh token was already used; the connection has been revoked.")
    out, new_hash = issue(opened, grant, now)
    opened.execute(update(OAuthToken).where(OAuthToken.token_hash == key).values(replaced_by=new_hash))
    return out


def revoke(opened: Session, client: OAuthClient, presented: str | None, now: float) -> None:
    if not presented or len(presented) > 200:
        return
    key = hashed(presented)
    found = opened.get(OAuthToken, key)
    if found is None or not same(found.token_hash, key):
        return
    grant = opened.get(OAuthGrant, found.grant_id)
    if grant is not None and grant.client_id == client.id:
        revoke_grant(opened, grant.id, "revoked_by_client", now)


@dataclass(frozen=True)
class Access:
    grant_id: int
    client_id: str
    sub: str
    email: str | None
    scopes: frozenset[str]
    last_used: float | None


def access_of(opened: Session, presented: str, canonical: str, now: float) -> Access | None:
    if not presented.startswith(ACCESS_PREFIX) or len(presented) > 200:
        return None
    key = hashed(presented)
    found = opened.execute(select(OAuthToken.token_hash, OAuthToken.expires, OAuthGrant.id, OAuthGrant.client_id, OAuthGrant.scope, OAuthGrant.resource,
                                  OAuthGrant.revoked, OAuthGrant.sub, OAuthGrant.email, OAuthGrant.last_used)
                           .join(OAuthGrant, OAuthGrant.id == OAuthToken.grant_id).where(OAuthToken.token_hash == key, OAuthToken.kind == "access")).first()
    if found is None or not same(found.token_hash, key) or found.expires <= now or found.revoked is not None or found.resource != canonical or not found.sub:
        return None
    return Access(found.id, found.client_id, found.sub, found.email, parse_scope(found.scope), found.last_used)


def touch(opened: Session, access: Access, now: float) -> None:
    stale = or_(OAuthGrant.last_used.is_(None), OAuthGrant.last_used < now - TOUCH_EVERY)
    opened.execute(update(OAuthGrant).where(OAuthGrant.id == access.grant_id, stale).values(last_used=now))
    opened.execute(update(OAuthClient).where(OAuthClient.id == access.client_id, or_(OAuthClient.last_used.is_(None), OAuthClient.last_used < now - TOUCH_EVERY))
                   .values(last_used=now))


@dataclass(frozen=True)
class Connection:
    id: int
    client: str | None
    who: str
    created: float
    last_used: float | None


def cut_off_gone(opened: Session, settings: Settings, now: float) -> int:
    ended = 0
    for grant in opened.execute(select(OAuthGrant).where(OAuthGrant.revoked.is_(None))).scalars().all():
        ended += cut_off(opened, settings, grant, now)
    return ended


def connections(opened: Session) -> list[Connection]:
    has_tokens = exists().where(OAuthToken.grant_id == OAuthGrant.id)
    found = opened.execute(select(OAuthGrant.id, OAuthClient.name, OAuthGrant.sub, OAuthGrant.email, OAuthGrant.created, OAuthGrant.last_used)
                           .join(OAuthClient, OAuthClient.id == OAuthGrant.client_id).where(OAuthGrant.revoked.is_(None), has_tokens)
                           .order_by(OAuthGrant.created.desc(), OAuthGrant.id.desc())).all()
    return [Connection(row.id, row.name, row.email or ("Darkroom without sign-in" if row.sub == LOCAL_SUB else row.sub or ""), row.created, row.last_used)
            for row in found]


def housekeeping(opened: Session, now: float) -> None:
    opened.execute(delete(OAuthCode).where(OAuthCode.created < now - CODE_TTL))
    opened.execute(delete(OAuthConsent).where(OAuthConsent.created < now - CONSENT_TTL))
    opened.execute(delete(OAuthToken).where(OAuthToken.expires < now - KEEP))
    has_tokens = exists().where(OAuthToken.grant_id == OAuthGrant.id)
    has_codes = exists().where(OAuthCode.grant_id == OAuthGrant.id)
    opened.execute(delete(OAuthGrant).where(OAuthGrant.revoked.is_(None), OAuthGrant.created < now - CODE_TTL, ~has_tokens, ~has_codes))
    opened.execute(delete(OAuthGrant).where(OAuthGrant.revoked < now - KEEP))
    opened.execute(delete(OAuthClient).where(OAuthClient.created < now - UNCONSENTED_TTL, ~exists().where(OAuthGrant.client_id == OAuthClient.id)))

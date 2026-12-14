from __future__ import annotations

from typing import Annotated

from darkroom.server import assistant_oauth as oauth
from darkroom.server import contract
from darkroom.server.auth import now
from darkroom.server.common import Request, Response, engine_of, error_response, header, json_response, path_id
from darkroom.storage import db

NO_CONNECTION = "That assistant connection is already gone"


def list_assistants(request: Request) -> Annotated[Response, contract.Assistants]:
    iss = oauth.issuer(request.settings, header(request, "Host"))
    with db.session(engine_of(request), writing=True) as opened:
        oauth.cut_off_gone(opened, request.settings, now())
        found = oauth.connections(opened)
    return json_response({
        "url": None if iss is None else oauth.resource(iss),
        "reason": None if iss is not None else oauth.unavailable_reason(request.settings),
        "connections": [{"id": item.id, "client": item.client, "who": item.who, "created": item.created, "last_used": item.last_used} for item in found],
    })


def disconnect(request: Request) -> Annotated[Response, contract.Ok]:
    grant_id = path_id(request)
    if grant_id is None:
        return error_response(NO_CONNECTION, 404)
    with db.session(engine_of(request), writing=True) as opened:
        ended = oauth.revoke_grant(opened, grant_id, "disconnected_in_settings", now())
    if not ended:
        return error_response(NO_CONNECTION, 404)
    return json_response({"ok": True})

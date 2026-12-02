from __future__ import annotations

from typing import Annotated

from darkroom import validate
from darkroom.config import demo_allowed
from darkroom.domain import demo
from darkroom.server import contract
from darkroom.server.common import Request, Response, engine_of, error_response, json_response, now
from darkroom.storage import db

MAX_BODY = 1024
NOT_DEMO = "not found"


def syncthing_state(request: Annotated[Request, contract.DemoSyncthingBody]) -> Annotated[Response, contract.Ok]:
    if not demo_allowed(request.settings):
        return error_response(NOT_DEMO, 404)
    try:
        body = validate.json_object(request.body, limit=MAX_BODY)
        state = validate.text(body, "state", limit=40)
    except validate.Invalid as error:
        return error_response(str(error), 400)
    if state not in demo.SYNCTHING_STATES:
        return error_response(f"state must be one of {', '.join(demo.SYNCTHING_STATES)}", 400)
    with db.session(engine_of(request), writing=True) as opened:
        demo.syncthing_state(opened, request.settings, state, now())
    return json_response({"ok": True})


def immich_state(request: Annotated[Request, contract.DemoImmichBody]) -> Annotated[Response, contract.Ok]:
    if not demo_allowed(request.settings):
        return error_response(NOT_DEMO, 404)
    try:
        body = validate.json_object(request.body, limit=MAX_BODY)
        slug = validate.text(body, "person", limit=63)
        state = validate.text(body, "state", limit=40)
    except validate.Invalid as error:
        return error_response(str(error), 400)
    if state not in demo.IMMICH_STATES:
        return error_response(f"state must be one of {', '.join(demo.IMMICH_STATES)}", 400)
    with db.session(engine_of(request), writing=True) as opened:
        if not demo.immich_state(opened, slug, state, now()):
            return error_response("no such person", 404)
    return json_response({"ok": True})


def transfers_state(request: Annotated[Request, contract.DemoTransfersBody]) -> Annotated[Response, contract.Ok]:
    if not demo_allowed(request.settings):
        return error_response(NOT_DEMO, 404)
    try:
        body = validate.json_object(request.body, limit=MAX_BODY)
        state = validate.text(body, "state", limit=40)
    except validate.Invalid as error:
        return error_response(str(error), 400)
    if state not in ("seeded", "moves_unreadable"):
        return error_response("state must be seeded or moves_unreadable", 400)
    with db.session(engine_of(request), writing=True) as opened:
        demo.reset_transfers(opened)
    if state == "moves_unreadable":
        demo.MOVES_UNREADABLE.add(state)
    return json_response({"ok": True})


def parity_state(request: Annotated[Request, contract.DemoParityBody]) -> Annotated[Response, contract.Ok]:
    if not demo_allowed(request.settings):
        return error_response(NOT_DEMO, 404)
    try:
        body = validate.json_object(request.body, limit=MAX_BODY)
        state = validate.text(body, "state", limit=40)
    except validate.Invalid as error:
        return error_response(str(error), 400)
    if state not in demo.PARITY_STATES:
        return error_response(f"state must be one of {', '.join(demo.PARITY_STATES)}", 400)
    demo.parity_state(state)
    return json_response({"ok": True})


def same_shot_state(request: Annotated[Request, contract.DemoSameShotBody]) -> Annotated[Response, contract.Ok]:
    if not demo_allowed(request.settings):
        return error_response(NOT_DEMO, 404)
    try:
        body = validate.json_object(request.body, limit=MAX_BODY)
        state = validate.text(body, "state", limit=40)
    except validate.Invalid as error:
        return error_response(str(error), 400)
    if state not in demo.SAME_SHOT_STATES:
        return error_response(f"state must be one of {', '.join(demo.SAME_SHOT_STATES)}", 400)
    with db.session(engine_of(request), writing=True) as opened:
        demo.same_shot_state(opened, state, now())
    return json_response({"ok": True})

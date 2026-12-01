from __future__ import annotations

from typing import Annotated, cast

from sqlalchemy.orm import Session

from darkroom import config, monitoring, validate
from darkroom.domain import demo, review, same_shot_photo, same_shot_resolution, thumbs, transfer_library
from darkroom.providers import immich
from darkroom.server import contract
from darkroom.server.api.review import who
from darkroom.server.api.transfer import failed, tags_of
from darkroom.server.common import Request, Response, engine_of, error_response, header, json_response, now, path_id
from darkroom.storage import db, paths
from darkroom.storage.models import Person
from darkroom.storage.paths import Photos

MAX_BODY = 1024
LIMIT = 100
NO_HOLD = "no such same-shot photo"
NO_PICTURE = "no such picture"
FIELDS = ("action", "asset_id")
THUMB_HEADERS = {"Cache-Control": "private, no-cache", "X-Content-Type-Options": "nosniff", "Content-Disposition": "inline"}
NO_PERSON = transfer_library.NO_PERSON
KNOWN_SOURCES = ("import", "backfill")


def own_person(opened: Session, request: Request) -> Person | None:
    person_id = review.person_of_session(opened, *who(request))
    return None if person_id is None else opened.get(Person, person_id)


def reader_of(settings: config.Settings) -> same_shot_resolution.ReadBack | None:
    return demo.same_shot_read_back if config.demo_allowed(settings) else None


def view_of(row: dict[str, object]) -> contract.SameShotView:
    source = row["source"]
    candidates = cast(list[dict[str, object]], row["candidates"])
    return {"id": cast(int, row["id"]), "taken": cast("str | None", row["taken"]), "edited": row["edited"] is True, "crowded": row["crowded"] is True,
            "source": cast(contract.SameShotSource, source) if source in KNOWN_SOURCES else None, "bulk": row.get("bulk") is True,
            "candidates": [cast(contract.SameShotCandidate, {"asset_id": each["asset_id"], "library": each.get("library", "managed"), "kind": each.get("kind", "IMAGE"),
                                                            "camera": each.get("camera") is True, "size": each.get("size") is True,
                                                            "more_pixels": each.get("more_pixels") is True, "locked": each.get("locked") is True}) for each in candidates]}


def list_same_shot(request: Request) -> Annotated[Response, contract.SameShotList]:
    with db.session(engine_of(request)) as opened:
        person = own_person(opened, request)
        if person is None:
            return json_response({"ready": False, "reason": NO_PERSON, "holds": [], "total": 0, "bulk": 0, "immich_url": None})
        rows = same_shot_resolution.listing(opened, person, LIMIT, detailed=True)
        total = same_shot_resolution.pending_total(opened, person)
    views = [view_of(row) for row in rows]
    return json_response({"ready": True, "reason": None, "holds": views, "total": total, "bulk": sum(1 for each in views if each["bulk"]),
                          "immich_url": request.settings.immich_url or None})


def same_shot_photo_thumb(request: Request) -> Response:
    wanted = path_id(request)
    if wanted is None:
        return error_response(NO_HOLD, 404)
    try:
        with db.session(engine_of(request)) as opened:
            person = own_person(opened, request)
            if person is None:
                return error_response(NO_HOLD, 404)
            hold = same_shot_resolution.held_of(opened, person.id, wanted)
            data = same_shot_photo.thumbnail(opened, Photos(request.settings.photos_root), person, hold)
    except same_shot_resolution.NoSuchHold:
        return error_response(NO_HOLD, 404)
    except (thumbs.NotAPhoto, paths.OutsideRoot):
        return error_response(NO_PICTURE, 404)
    return Response(200, data, "image/jpeg", THUMB_HEADERS)


def same_shot_candidate_thumb(request: Request) -> Response:
    wanted, asset = path_id(request), request.params.get("asset", "")
    if wanted is None or not immich.is_canonical_id(asset):
        return error_response(NO_PICTURE, 404)
    try:
        with db.session(engine_of(request)) as opened:
            person = own_person(opened, request)
            if person is None:
                return error_response(NO_HOLD, 404)
            hold = same_shot_resolution.held_of(opened, person.id, wanted)
            if asset not in same_shot_resolution.candidates_of(hold) or hold.owner_id != person.immich_user_id:
                return error_response(NO_PICTURE, 404)
            opened.expunge(person)
        found = transfer_library.open_source(request.settings, person).thumbnail(asset, tags_of(header(request, "If-None-Match")))
    except same_shot_resolution.NoSuchHold:
        return error_response(NO_HOLD, 404)
    except transfer_library.NotReady as waiting:
        return error_response(str(waiting), 409)
    except LookupError:
        return error_response(NO_PICTURE, 404)
    except immich.ImmichFailed as failure:
        return failed(failure)
    headers = THUMB_HEADERS if found.etag is None else {**THUMB_HEADERS, "ETag": f'"{found.etag}"'}
    if found.data is None:
        return Response(304, b"", "image/jpeg", headers)
    return Response(200, found.data, "image/jpeg", headers)


def resolve_same_shot(request: Annotated[Request, contract.SameShotBody]) -> Annotated[Response, contract.SameShotReply]:
    wanted = path_id(request)
    if wanted is None:
        return error_response(NO_HOLD, 404)
    try:
        body = validate.json_object(request.body, limit=MAX_BODY)
        if set(body) - set(FIELDS):
            raise same_shot_resolution.Refused("the request has a field that no decision takes")
        action = validate.text(body, "action", limit=20)
        asset = validate.text_or_none(body, "asset_id", limit=64)
        with db.session(engine_of(request)) as opened:
            person = own_person(opened, request)
            if person is None:
                return error_response(NO_HOLD, 404)
            done = same_shot_resolution.act(opened, request.settings, None, person, wanted, action, asset, person.id, now(), read=reader_of(request.settings))
            reply: contract.SameShotDecided = {"id": done.id, "status": cast(contract.SameShotStatus, done.status)}
    except validate.Invalid as error:
        return error_response(str(error), 400)
    except same_shot_resolution.NoSuchHold:
        return error_response(NO_HOLD, 404)
    except same_shot_resolution.Refused as error:
        return error_response(str(error), 422)
    except same_shot_resolution.Conflict as error:
        return error_response(str(error), 409)
    except same_shot_resolution.Unavailable as error:
        monitoring.log("same-shot decision could not reach Immich")
        return error_response(str(error), 503)
    return json_response({"hold": reply})


def bulk_same_shot(request: Annotated[Request, contract.SameShotBulkBody]) -> Annotated[Response, contract.SameShotBulkReply]:
    try:
        body = validate.json_object(request.body, limit=MAX_BODY)
        if set(body) != {"hold_ids"}:
            raise validate.Invalid("hold_ids is required, and nothing else is taken")
        wanted = validate.whole_numbers(body, "hold_ids", most=LIMIT)
        if not wanted:
            raise validate.Invalid("hold_ids needs at least one photo")
        with db.session(engine_of(request)) as opened:
            person = own_person(opened, request)
            if person is None:
                return error_response(NO_HOLD, 404)
            done = same_shot_resolution.tier2(opened, request.settings, None, person, person.id, now(), read=reader_of(request.settings), only=set(wanted))
    except validate.Invalid as error:
        return error_response(str(error), 400)
    return json_response({"resolved": done.resolved, "left": done.left, "unavailable": done.unavailable})

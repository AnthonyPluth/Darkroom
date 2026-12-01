from __future__ import annotations

from datetime import date
from typing import Annotated

from darkroom import validate
from darkroom.domain import review, thumbs, transfer_cameras, transfer_library, transfer_view
from darkroom.providers import immich
from darkroom.server import contract
from darkroom.server.api.review import who
from darkroom.server.common import Request, Response, engine_of, error_response, first_query, header, json_response, now
from darkroom.storage import db
from darkroom.storage.models import Person
from sqlalchemy.orm import Session

NO_PHOTO = "no such photo"
NO_CAMERA = "no such camera"
NO_TRANSFER = "no such transfer"
MAX_BODY = 100_000
MAX_DIGITS = 12
THUMB_HEADERS = {"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff", "Content-Disposition": "inline"}


class BadDay(ValueError):
    pass


def tags_of(raw: str | None) -> frozenset[str]:
    if raw is None:
        return frozenset()
    return frozenset(part.strip().removeprefix("W/").strip('"') for part in raw.split(","))


def own_person(request: Request) -> tuple[Person, list[transfer_library.Recipient]] | None:
    with db.session(engine_of(request)) as opened:
        person_id = review.person_of_session(opened, *who(request))
        person = None if person_id is None else opened.get(Person, person_id)
        if person is None:
            return None
        opened.expunge(person)
        return person, transfer_library.recipients(opened, person)


def source_of(request: Request) -> tuple[transfer_library.Source, list[transfer_library.Recipient]]:
    found = own_person(request)
    if found is None:
        raise transfer_library.NotReady("no_person", transfer_library.NO_PERSON)
    person, others = found
    return transfer_library.open_source(request.settings, person), others


def failed(failure: immich.ImmichFailed) -> Response:
    return error_response(str(failure), 503 if isinstance(failure, immich.Unavailable) else 502)


def day(request: Request, name: str) -> date | None:
    raw = first_query(request, name)
    if raw is None or raw == "":
        return None
    try:
        if len(raw) != 10:
            raise ValueError(name)
        return date.fromisoformat(raw)
    except ValueError:
        raise BadDay(f"{name} must be a day like 2016-03-05") from None


def list_cameras(request: Request) -> Annotated[Response, contract.TransferCameras]:
    try:
        source, others = source_of(request)
        shots = source.shots()
    except transfer_library.NotReady as waiting:
        return json_response({"ready": False, "code": waiting.code, "reason": str(waiting), "cameras": [], "recipients": [], "complete": True})
    except immich.ImmichFailed as failure:
        return failed(failure)
    listed: list[contract.TransferCamera] = [{"id": camera.id, "label": camera.label, "count": camera.count, "samples": list(camera.samples),
                                                "first": camera.first, "last": camera.last, "approximate": camera.approximate} for camera in transfer_cameras.group(shots.found)]
    return json_response({"ready": True, "code": None, "reason": None, "cameras": listed, "complete": shots.complete,
                          "recipients": [{"id": other.id, "name": other.name} for other in others]})


def camera_photos(request: Request) -> Annotated[Response, contract.TransferPhotos]:
    wanted = request.params.get("camera", "")
    try:
        since, until = day(request, "from"), day(request, "to")
    except BadDay as error:
        return error_response(str(error), 400)
    try:
        source, others = source_of(request)
        shots = source.shots()
    except transfer_library.NotReady as waiting:
        return error_response(str(waiting), 409)
    except immich.ImmichFailed as failure:
        return failed(failure)
    known = {camera.id: camera for camera in transfer_cameras.group(shots.found)}
    if wanted not in known:
        return error_response(NO_CAMERA, 404)
    found = transfer_cameras.photos_of(shots.found, wanted, since, until)
    return json_response({"camera": {"id": wanted, "label": known[wanted].label, "count": known[wanted].count, "first": known[wanted].first, "last": known[wanted].last,
                               "approximate": known[wanted].approximate},
                          "photos": [{"id": photo.id, "name": photo.name, "taken": photo.taken} for photo in found], "total": len(found), "complete": shots.complete,
                          "recipients": [{"id": other.id, "name": other.name} for other in others]})


def kept_thumbnail(request: Request, source: transfer_library.Source, wanted: str, known: frozenset[str]) -> thumbs.Thumb:
    with db.session(engine_of(request)) as opened:
        mine = signed_in(opened, request)
        sha1 = None if mine is None else transfer_view.ledger_sha1(opened, mine, wanted)
    if sha1 is None:
        raise LookupError(NO_PHOTO)
    return source.kept(wanted, sha1, known)


def photo_thumb(request: Request) -> Response:
    wanted = request.params.get("asset", "")
    if not immich.is_canonical_id(wanted):
        return error_response(NO_PHOTO, 404)
    try:
        source, _ = source_of(request)
        try:
            found = source.thumbnail(wanted, tags_of(header(request, "If-None-Match")))
        except LookupError:
            found = kept_thumbnail(request, source, wanted, tags_of(header(request, "If-None-Match")))
    except transfer_library.NotReady as waiting:
        return error_response(str(waiting), 409)
    except LookupError:
        return error_response(NO_PHOTO, 404)
    except immich.ImmichFailed as failure:
        return failed(failure)
    headers = THUMB_HEADERS if found.etag is None else {**THUMB_HEADERS, "ETag": f'"{found.etag}"'}
    if found.data is None:
        return Response(304, b"", "image/jpeg", headers)
    return Response(200, found.data, "image/jpeg", headers)


def signed_in(opened: Session, request: Request) -> Person | None:
    person_id = review.person_of_session(opened, *who(request))
    return None if person_id is None else opened.get(Person, person_id)


def list_transfers(request: Request) -> Annotated[Response, contract.TransferList]:
    with db.session(engine_of(request)) as opened:
        mine = signed_in(opened, request)
        if mine is None:
            return error_response(transfer_library.NO_PERSON, 409)
        return json_response({"transfers": transfer_view.listing(opened, mine)})


def transfer_one(request: Request) -> Annotated[Response, contract.TransferDetail]:
    wanted = request.params.get("transfer", "")
    if not wanted.isdigit() or len(wanted) > MAX_DIGITS:
        return error_response(NO_TRANSFER, 404)
    with db.session(engine_of(request)) as opened:
        mine = signed_in(opened, request)
        if mine is None:
            return error_response(transfer_library.NO_PERSON, 409)
        try:
            return json_response(transfer_view.detail(opened, mine, int(wanted)))
        except LookupError:
            return error_response(NO_TRANSFER, 404)


def photos_of(body: dict[str, object]) -> list[str]:
    value = body.get("photos")
    if not isinstance(value, list):
        raise validate.Invalid("photos must be a list of photo ids")
    if len(value) > transfer_view.MOST_PER_START:
        raise validate.Invalid(transfer_view.TOO_MANY)
    if not all(isinstance(entry, str) and immich.is_canonical_id(entry) for entry in value):
        raise validate.Invalid("photos must be a list of photo ids")
    return [str(entry) for entry in value]


def start_transfer(request: Annotated[Request, contract.TransferStartBody]) -> Annotated[Response, contract.TransferStarted]:
    try:
        body = validate.json_object(request.body, limit=MAX_BODY)
        recipient = validate.whole_number(body, "recipient", minimum=1)
        wanted = photos_of(body)
    except validate.Invalid as error:
        return error_response(str(error), 400)
    try:
        with db.session(engine_of(request)) as opened:
            mine = signed_in(opened, request)
            if mine is None:
                return error_response(transfer_library.NO_PERSON, 409)
            started = transfer_view.start(opened, request.settings, mine, recipient, wanted, now())
            made = None if started.transfer_id is None else transfer_view.detail(opened, mine, started.transfer_id)["transfer"]
    except transfer_view.CannotStart as refusal:
        return json_response({"error": str(refusal), "code": refusal.code}, 409)
    except immich.ImmichFailed as failure:
        return failed(failure)
    return json_response({"transfer": made, "planned": started.planned, "reopened": started.reopened, "refused": started.refused, "skipped": started.skipped},
                         201 if made else 200)

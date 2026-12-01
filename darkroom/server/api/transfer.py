from __future__ import annotations

from datetime import date
from typing import Annotated

from darkroom.domain import review, transfer_cameras, transfer_library
from darkroom.providers import immich
from darkroom.server import contract
from darkroom.server.api.review import who
from darkroom.server.common import Request, Response, engine_of, error_response, first_query, header, json_response
from darkroom.storage import db
from darkroom.storage.models import Person

NO_PHOTO = "no such photo"
NO_CAMERA = "no such camera"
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


def photo_thumb(request: Request) -> Response:
    wanted = request.params.get("asset", "")
    if not immich.is_canonical_id(wanted):
        return error_response(NO_PHOTO, 404)
    try:
        source, _ = source_of(request)
        found = source.thumbnail(wanted, tags_of(header(request, "If-None-Match")))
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

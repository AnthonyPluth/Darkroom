from __future__ import annotations

from datetime import date
from typing import Annotated

from darkroom import config, validate
from darkroom.domain import demo, review, thumbs, transfer_camera_move, transfer_cameras, transfer_library, transfer_view
from darkroom.providers import immich
from darkroom.server import contract
from darkroom.server.api.review import who
from darkroom.server.common import Request, Response, engine_of, error_response, first_query, header, json_response, now
from darkroom.server.job_names import CAMERA_MOVE_JOB, TRANSFER_JOB
from darkroom.storage import db
from darkroom.storage.models import Person
from sqlalchemy.orm import Session

NO_PHOTO = "no such photo"
NO_CAMERA = "no such camera"
NO_TRANSFER = "no such transfer"
NO_MOVE = "no such move"
MAX_BODY = 100_000
MAX_DIGITS = 12
THUMB_HEADERS = {"Cache-Control": "private, no-cache", "X-Content-Type-Options": "nosniff", "Content-Disposition": "inline"}


class BadDay(ValueError):
    pass


def tags_of(raw: str | None) -> frozenset[str]:
    if raw is None:
        return frozenset()
    return frozenset(part.strip().removeprefix("W/").strip('"') for part in raw.split(","))


def source_of(request: Request) -> tuple[transfer_library.Source, list[transfer_library.Recipient]]:
    with db.session(engine_of(request)) as opened:
        person_id = review.person_of_session(opened, *who(request))
        person = None if person_id is None else opened.get(Person, person_id)
        if person is None:
            raise transfer_library.NotReady("no_person", transfer_library.NO_PERSON)
        others = transfer_library.recipients(opened, person)
        return transfer_library.open_source(request.settings, person), others


def woken(request: Request, job: str) -> None:
    if request.wake is not None:
        request.wake(job)


def failed(failure: immich.ImmichFailed) -> Response:
    return error_response(str(failure), 503 if isinstance(failure, immich.Unavailable) else 502)


FIRST_DAY, LAST_DAY = date(1900, 1, 1), date(2200, 12, 31)


def checked_day(value: date, name: str) -> date:
    if not FIRST_DAY <= value <= LAST_DAY:
        raise BadDay(f"{name} must be a day between 1900 and 2200")
    return value


def day(request: Request, name: str) -> date | None:
    raw = first_query(request, name)
    if raw is None or raw == "":
        return None
    try:
        if len(raw) != 10:
            raise ValueError(name)
        return checked_day(date.fromisoformat(raw), name)
    except ValueError:
        raise BadDay(f"{name} must be a day like 2016-03-05") from None


def camera_row(camera: transfer_cameras.Camera) -> contract.TransferCamera:
    return {"id": camera.id, "label": camera.label, "count": camera.count, "samples": list(camera.samples), "first": camera.first, "last": camera.last,
            "approximate": camera.approximate, "estimate": camera.estimate}


def body_day(body: dict[str, object], name: str) -> date | None:
    raw = body.get(name)
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or len(raw) != 10:
        raise BadDay(f"{name} must be a day like 2016-03-05")
    try:
        return checked_day(date.fromisoformat(raw), name)
    except ValueError:
        raise BadDay(f"{name} must be a day like 2016-03-05") from None


def list_cameras(request: Request) -> Annotated[Response, contract.TransferCameras]:
    try:
        source, others = source_of(request)
        cameras = source.cameras()
    except transfer_library.NotReady as waiting:
        return json_response({"ready": False, "code": waiting.code, "reason": str(waiting), "cameras": [], "hidden": [], "recipients": []})
    except immich.ImmichFailed as failure:
        return failed(failure)
    with db.session(engine_of(request)) as opened:
        mine = signed_in(opened, request)
        away = frozenset() if mine is None else transfer_camera_move.hidden_ids(opened, mine)
    listed = [camera_row(camera) for camera in cameras if camera.id not in away]
    tucked: list[contract.TransferHiddenCamera] = [{"id": camera.id, "label": camera.label, "count": camera.count} for camera in cameras if camera.id in away]
    return json_response({"ready": True, "code": None, "reason": None, "cameras": listed, "hidden": tucked,
                          "recipients": [{"id": other.id, "name": other.name} for other in others]})


def camera_of(request: Request) -> tuple[transfer_library.Source, list[transfer_library.Recipient], transfer_cameras.Camera]:
    wanted = request.params.get("camera", "")
    source, others = source_of(request)
    known = next((camera for camera in source.cameras() if camera.id == wanted), None)
    if known is None:
        raise LookupError(NO_CAMERA)
    return source, others, known


def camera_photos(request: Request) -> Annotated[Response, contract.TransferPhotos]:
    try:
        since, until = day(request, "from"), day(request, "to")
    except BadDay as error:
        return error_response(str(error), 400)
    try:
        source, others, known = camera_of(request)
        shown = source.preview(known, since, until)
    except transfer_library.NotReady as waiting:
        return error_response(str(waiting), 409)
    except LookupError:
        return error_response(NO_CAMERA, 404)
    except transfer_cameras.RangeTooWide as wide:
        return error_response(str(wide), 409)
    except immich.ImmichFailed as failure:
        return failed(failure)
    return json_response({"camera": {"id": known.id, "label": known.label, "count": shown.total, "first": known.first, "last": known.last, "approximate": known.approximate, "estimate": shown.estimate},
                          "photos": [{"id": photo.id, "name": photo.name, "taken": photo.taken} for photo in shown.photos], "total": shown.total,
                          "recipients": [{"id": other.id, "name": other.name} for other in others]})


def set_hidden(request: Request, hiding: bool) -> Response:
    wanted = request.params.get("camera", "")
    try:
        source, _ = source_of(request)
        if not source.holds(wanted):
            raise LookupError(NO_CAMERA)
    except transfer_library.NotReady as waiting:
        return error_response(str(waiting), 409)
    except LookupError:
        return error_response(NO_CAMERA, 404)
    except immich.ImmichFailed as failure:
        return failed(failure)
    with db.session(engine_of(request)) as opened:
        mine = signed_in(opened, request)
        if mine is None:
            return error_response(transfer_library.NO_PERSON, 409)
        if hiding:
            transfer_camera_move.hide(opened, mine, wanted, now())
        else:
            transfer_camera_move.show(opened, mine, wanted)
    return json_response({"hidden": hiding})


def hide_camera(request: Request) -> Annotated[Response, contract.TransferHidden]:
    return set_hidden(request, True)


def show_camera(request: Request) -> Annotated[Response, contract.TransferHidden]:
    return set_hidden(request, False)


def start_camera_move(request: Annotated[Request, contract.TransferCameraMoveBody]) -> Annotated[Response, contract.TransferCameraMoveView]:
    try:
        body = validate.json_object(request.body, limit=MAX_BODY)
        recipient = validate.whole_number(body, "recipient", minimum=1)
        since, until = body_day(body, "since"), body_day(body, "until")
    except (validate.Invalid, BadDay) as error:
        return error_response(str(error), 400)
    try:
        _, _, known = camera_of(request)
    except transfer_library.NotReady as waiting:
        return error_response(str(waiting), 409)
    except LookupError:
        return error_response(NO_CAMERA, 404)
    except immich.ImmichFailed as failure:
        return failed(failure)
    with db.session(engine_of(request)) as opened:
        mine = signed_in(opened, request)
        if mine is None:
            return error_response(transfer_library.NO_PERSON, 409)
        try:
            made = transfer_camera_move.begin(opened, mine, recipient, known, since, until, now())
        except transfer_camera_move.CannotMove as refusal:
            return json_response({"error": str(refusal), "code": refusal.code}, 409)
        if config.demo_allowed(request.settings):
            transfer_camera_move.settle(opened, request.settings, made.id, now())
        view = transfer_camera_move.view_of(opened, mine, made.id)
    woken(request, CAMERA_MOVE_JOB)
    return json_response(view, 201)


def camera_moves(request: Request) -> Annotated[Response, contract.TransferCameraMoves]:
    if config.demo_allowed(request.settings) and demo.MOVES_UNREADABLE:
        return error_response("Darkroom could not read the moves still being prepared", 409)
    with db.session(engine_of(request)) as opened:
        mine = signed_in(opened, request)
        if mine is None:
            return error_response(transfer_library.NO_PERSON, 409)
        return json_response({"moves": transfer_camera_move.listing(opened, mine, now())})


def camera_move_one(request: Request) -> Annotated[Response, contract.TransferCameraMoveView]:
    wanted = request.params.get("move", "")
    if not wanted.isdigit() or len(wanted) > MAX_DIGITS:
        return error_response(NO_MOVE, 404)
    with db.session(engine_of(request)) as opened:
        mine = signed_in(opened, request)
        if mine is None:
            return error_response(transfer_library.NO_PERSON, 409)
        try:
            return json_response(transfer_camera_move.view_of(opened, mine, int(wanted)))
        except LookupError:
            return error_response(NO_MOVE, 404)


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
    if made is not None:
        woken(request, TRANSFER_JOB)
    return json_response({"transfer": made, "planned": started.planned, "reopened": started.reopened, "refused": started.refused, "skipped": started.skipped},
                         201 if made else 200)

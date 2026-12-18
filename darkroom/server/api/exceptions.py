from __future__ import annotations

from collections.abc import Callable
from typing import Annotated

from darkroom import validate
from darkroom.domain import backfill_decisions, exception_thumbs, exceptions, hold_resolutions, review
from darkroom.server import contract
from darkroom.server.job_names import RUN_NOW_JOB
from darkroom.server.api.review import THUMB_HEADERS, BadQuery, photos_of, who, whole
from darkroom.server.common import Request, Response, engine_of, error_response, first_query, json_response, now, path_id
from darkroom.storage import db

NO_EXCEPTION = "no such exception"
NO_RUN = "no such run"
NOT_RUNNABLE = "Darkroom has no step to run now for this kind of photo."
MAX_PAGE = 100_000
MAX_BODY = 1024
TIME_FIELDS = ("offset_minutes", "taken_local")
COMPANION_FIELD = "companion_id"
ACCOUNT_FIELD = "account_id"


def one_of(request: Request, name: str, choices: tuple[str, ...] | list[str]) -> str | None:
    raw = first_query(request, name) or None
    if raw is not None and raw not in choices:
        raise BadQuery(f"{name} is one of {', '.join(choices)}")
    return raw


def wanted_of(request: Request) -> tuple[exceptions.Wanted, bool, int]:
    state = one_of(request, "state", exceptions.STATES) or "needs_you"
    kind = one_of(request, "type", list(exceptions.TYPES))
    source = one_of(request, "source", exceptions.SOURCES)
    unmatched = first_query(request, "person") == "none"
    person = None if unmatched else whole(request, "person")
    export = whole(request, "export")
    grouped = one_of(request, "grouped", ("0", "1")) != "0"
    page = whole(request, "page", MAX_PAGE)
    if grouped and page is not None:
        raise BadQuery("page is only for grouped=0")
    return exceptions.Wanted(state, kind, person, unmatched, source, export), grouped, page or 0


def list_exceptions(request: Request) -> Annotated[Response, contract.Exceptions]:
    try:
        wanted, grouped, page = wanted_of(request)
    except BadQuery as error:
        return error_response(str(error), 400)
    with db.session(engine_of(request)) as opened:
        reply = exceptions.listing(opened, wanted, grouped, page, now())
    return json_response(reply)


def exception_one(request: Request) -> Annotated[Response, contract.ExceptionDetail]:
    wanted, kind = path_id(request), request.params.get("kind", "")
    if wanted is None or kind not in exceptions.KINDS:
        return error_response(NO_EXCEPTION, 404)
    try:
        with db.session(engine_of(request)) as opened:
            reply = exceptions.detail(opened, kind, wanted, now())
    except exceptions.NoSuchException:
        return error_response(NO_EXCEPTION, 404)
    return json_response(reply)


def exception_thumb(request: Request) -> Response:
    wanted, kind = path_id(request), request.params.get("kind", "")
    if wanted is None or kind not in exceptions.KINDS:
        return error_response(NO_EXCEPTION, 404)
    try:
        with db.session(engine_of(request)) as opened:
            data = exception_thumbs.thumb(opened, photos_of(request), kind, wanted)
    except exceptions.NoSuchException:
        return error_response(NO_EXCEPTION, 404)
    return Response(200, data, "image/jpeg", THUMB_HEADERS)


def woken(request: Request) -> None:
    if request.wake is not None:
        request.wake(RUN_NOW_JOB)


def run_exception(request: Request) -> Annotated[Response, contract.ExceptionRunReply]:
    wanted, kind = path_id(request), request.params.get("kind", "")
    if wanted is None:
        return error_response(NO_EXCEPTION, 404)
    try:
        with db.session(engine_of(request), writing=True) as opened:
            reply = exceptions.ask(opened, kind, wanted, review.person_of_session(opened, *who(request)), now())
    except exceptions.NoSuchException:
        return error_response(NO_EXCEPTION, 404)
    except exceptions.NotRunnable:
        return error_response(NOT_RUNNABLE, 409)
    woken(request)
    return json_response({"run": reply}, 202)


def run_all(request: Request) -> Annotated[Response, contract.ExceptionRunAllReply]:
    with db.session(engine_of(request), writing=True) as opened:
        ids, people, handed = exceptions.ask_all(opened, review.person_of_session(opened, *who(request)), now())
    if people and request.backfill is not None:
        request.backfill(people, handed)
    woken(request)
    return json_response({"ids": ids}, 202)


def run_one(request: Request) -> Annotated[Response, contract.ExceptionRunReply]:
    wanted = path_id(request)
    if wanted is None:
        return error_response(NO_RUN, 404)
    try:
        with db.session(engine_of(request)) as opened:
            reply = exceptions.run_view(opened, wanted)
    except exceptions.NoSuchRun:
        return error_response(NO_RUN, 404)
    return json_response({"run": reply})


def decided(request: Request, decide: Callable[..., dict[str, object]]) -> Response:
    wanted = path_id(request)
    if wanted is None:
        return error_response(NO_EXCEPTION, 404)
    try:
        with db.session(engine_of(request), writing=True) as opened:
            reply = decide(opened, wanted, review.person_of_session(opened, *who(request)), now())
    except (exceptions.NoSuchException, backfill_decisions.NoSuchItem):
        return error_response(NO_EXCEPTION, 404)
    except backfill_decisions.Conflict as error:
        return error_response(str(error), 409)
    return json_response({"exception": reply})


def leave_out(request: Request) -> Annotated[Response, contract.ExceptionDecided]:
    return decided(request, exceptions.leave_out)


def undo_leave_out(request: Request) -> Annotated[Response, contract.ExceptionDecided]:
    return decided(request, exceptions.undo_leave_out)


def sent(request: Request, decide: Callable[..., dict[str, object]]) -> Response:
    wanted = path_id(request)
    if wanted is None:
        return error_response(NO_EXCEPTION, 404)
    try:
        reply = decide(wanted)
    except validate.Invalid as error:
        return error_response(str(error), 400)
    except (exceptions.NoSuchException, backfill_decisions.NoSuchItem):
        return error_response(NO_EXCEPTION, 404)
    except backfill_decisions.Conflict as error:
        return error_response(str(error), 409)
    except hold_resolutions.Refused as error:
        return error_response(str(error), 422)
    woken(request)
    return json_response(reply, 202)


def send_as_is(request: Request) -> Annotated[Response, contract.ExceptionSent]:
    def decide(wanted: int) -> dict[str, object]:
        with db.session(engine_of(request)) as opened:
            seen = exceptions.file_now(opened, photos_of(request), wanted)
        with db.session(engine_of(request), writing=True) as opened:
            return exceptions.send_as_is(opened, wanted, seen, review.person_of_session(opened, *who(request)), now())
    return sent(request, decide)


def capture_time(request: Annotated[Request, contract.ExceptionCaptureTimeBody]) -> Annotated[Response, contract.ExceptionSent]:
    def decide(wanted: int) -> dict[str, object]:
        body = validate.json_object(request.body, limit=MAX_BODY)
        if set(body) - set(TIME_FIELDS):
            raise hold_resolutions.Refused("the request has a field that a capture time does not take")
        with db.session(engine_of(request), writing=True) as opened:
            return exceptions.capture_time(opened, wanted, body.get("offset_minutes"), body.get("taken_local"), review.person_of_session(opened, *who(request)), now())
    return sent(request, decide)


def safe_name(request: Request) -> Annotated[Response, contract.ExceptionSent]:
    def decide(wanted: int) -> dict[str, object]:
        with db.session(engine_of(request), writing=True) as opened:
            return exceptions.safe_name(opened, wanted, review.person_of_session(opened, *who(request)), now())
    return sent(request, decide)


def companion(request: Annotated[Request, contract.ExceptionCompanionBody]) -> Annotated[Response, contract.ExceptionSent]:
    def decide(wanted: int) -> dict[str, object]:
        body = validate.json_object(request.body, limit=MAX_BODY)
        if set(body) - {COMPANION_FIELD}:
            raise validate.Invalid("the request has a field that choosing a companion does not take")
        chosen = validate.whole_number(body, COMPANION_FIELD, minimum=1)
        with db.session(engine_of(request), writing=True) as opened:
            return exceptions.companion(opened, wanted, chosen, review.person_of_session(opened, *who(request)), now())
    return sent(request, decide)


def live_choice(request: Request, choose: Callable[..., dict[str, object]]) -> Response:
    def decide(wanted: int) -> dict[str, object]:
        with db.session(engine_of(request), writing=True) as opened:
            return choose(opened, wanted, review.person_of_session(opened, *who(request)), now())
    return sent(request, decide)


def split(request: Request) -> Annotated[Response, contract.ExceptionSent]:
    return live_choice(request, exceptions.split)


def half_alone(request: Request) -> Annotated[Response, contract.ExceptionSent]:
    return live_choice(request, exceptions.half_alone)


def accept_parts(request: Request) -> Annotated[Response, contract.ExceptionSent]:
    return live_choice(request, exceptions.accept_parts)


def new_live(request: Request) -> Annotated[Response, contract.ExceptionSent]:
    return live_choice(request, exceptions.new_live)


def send_new(request: Request) -> Annotated[Response, contract.ExceptionSent]:
    return live_choice(request, exceptions.send_new)


def send_to_immich(request: Request) -> Annotated[Response, contract.ExceptionSent]:
    return live_choice(request, exceptions.send_to_immich)


def retry_pixels(request: Request) -> Annotated[Response, contract.ExceptionSent]:
    return live_choice(request, exceptions.retry_pixels)


def send_alone(request: Request) -> Annotated[Response, contract.ExceptionSent]:
    return live_choice(request, exceptions.send_alone)


def source_account(request: Annotated[Request, contract.ExceptionAccountBody]) -> Annotated[Response, contract.ExceptionSent]:
    def decide(wanted: int) -> dict[str, object]:
        body = validate.json_object(request.body, limit=MAX_BODY)
        if set(body) - {ACCOUNT_FIELD}:
            raise validate.Invalid("the request has a field that choosing a Google account does not take")
        chosen = validate.whole_number(body, ACCOUNT_FIELD, minimum=1)
        with db.session(engine_of(request), writing=True) as opened:
            return exceptions.source_account(opened, wanted, chosen, review.person_of_session(opened, *who(request)), now())
    return sent(request, decide)


def off_pixels(request: Request) -> Annotated[Response, contract.ExceptionDecided]:
    return decided(request, exceptions.off_pixels)

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import replace
from typing import Annotated

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from darkroom import monitoring, validate
from darkroom.dates import utc_now
from darkroom.domain import browser_jobs, claim_signal, downloads, exports, google_password, lost_jobs, renewal
from darkroom.server import contract
from darkroom.server.common import Request, Response, error_response, json_response
from darkroom.storage import db
from darkroom.storage.models import BrowserJob

MAX_WORKER_BODY = 64 * 1024
MAX_MESSAGE = 500
MAX_RESULT = 32 * 1024
MAX_OPENING_MS = 60 * 60 * 1000
JOB_ID_DIGITS = 12
MAX_CLAIM_WAIT = 20
clock = time.monotonic


class NotFound(LookupError):
    pass


def now() -> float:
    return utc_now().timestamp()


def engine_of(request: Request) -> Engine:
    if request.engine is None:
        raise RuntimeError("this route needs the database")
    return request.engine


def since(name: str, earlier: float | None, moment: float) -> dict[str, float]:
    return {} if earlier is None else {name: round(max(0.0, moment - earlier), 1)}


def job_id_of(request: Request) -> int:
    raw = request.params.get("id", "")
    if not raw.isdigit() or len(raw) > JOB_ID_DIGITS:
        raise NotFound("no such job")
    return int(raw)


def body_of(request: Request) -> dict[str, object]:
    return validate.json_object(request.body, limit=MAX_WORKER_BODY)


def number_of(request: Request) -> int:
    raw = request.params.get("number", "")
    if not raw.isascii() or not raw.isdigit() or len(raw) > 4:
        raise validate.Invalid("the part number must be a whole number")
    return int(raw)


def answer(request: Request, work: Callable[[Session, float], BrowserJob | None]) -> Response:
    def reply(opened: Session, moment: float) -> dict[str, object]:
        job = work(opened, moment)
        return {"job": browser_jobs.for_worker(job) if job is not None else None}

    return reply_with(request, reply)


def reply_with(request: Request, work: Callable[[Session, float], dict[str, object]]) -> Response:
    moment = now()
    try:
        with db.session(engine_of(request), writing=True) as opened:
            browser_jobs.worker_seen(opened, moment)
            body = work(opened, moment)
    except validate.Invalid as error:
        return error_response(str(error), 400)
    except (NotFound, browser_jobs.NoSuchJob):
        return error_response("no such job", 404)
    except browser_jobs.NotOpen:
        return error_response("this job is no longer running", 409)
    except (browser_jobs.BadReason, ValueError) as error:
        return error_response(str(error), 400)
    return json_response(body)


def claim_wait(request: Request) -> int:
    body = body_of(request)
    return validate.whole_number(body, "wait", maximum=MAX_CLAIM_WAIT) if validate.present(body, "wait") else 0


def claim(request: Annotated[Request, contract.ClaimBody]) -> Annotated[Response, contract.WorkerReply]:
    taken: list[tuple[str, dict[str, float]]] = []

    def work(opened: Session, moment: float) -> BrowserJob | None:
        lane = validate.text(body_of(request), "lane", required=False, limit=20) or browser_jobs.ANY_LANE
        job = browser_jobs.claim(opened, moment, lane)
        if job is not None:
            taken.append((job.kind, since("queued_seconds", job.created, moment)))
        return job

    try:
        until = clock() + claim_wait(request)
    except validate.Invalid as error:
        return error_response(str(error), 400)
    waited = 0.0
    while True:
        seen = claim_signal.SIGNAL.seen()
        response = answer(request, work)
        began = clock()
        if taken or response.status != 200 or began >= until:
            break
        told = claim_signal.SIGNAL.wait(seen, until - began)
        waited += clock() - began
        if not told or request.gone():
            break
    for kind, queued in taken:
        monitoring.log("browser job claimed", kind=kind, **queued)
    return replace(response, waited=waited)


def started(request: Annotated[Request, contract.StartedBody]) -> Annotated[Response, contract.WorkerReply]:
    def work(opened: Session, moment: float) -> None:
        body_of(request)
        lost = lost_jobs.worker_started(opened, request.settings, moment)
        monitoring.log("browser worker started", jobs_ended=len(lost))

    return answer(request, work)


def heartbeat(request: Annotated[Request, contract.HeartbeatBody]) -> Annotated[Response, contract.WorkerReply]:
    def work(opened: Session, moment: float) -> BrowserJob:
        body_of(request)
        return browser_jobs.heartbeat(opened, job_id_of(request), moment)

    return answer(request, work)


def opened(request: Annotated[Request, contract.OpenedBody]) -> Annotated[Response, contract.WorkerReply]:
    def work(session: Session, moment: float) -> BrowserJob:
        body = body_of(request)
        folders, start = (validate.whole_number(body, name, maximum=MAX_OPENING_MS) / 1000 for name in ("folders_ms", "start_ms"))
        job, first = browser_jobs.opened(session, job_id_of(request), moment)
        if first:
            monitoring.log("browser opened", kind=job.kind, folders_seconds=round(folders, 1), start_seconds=round(start, 1), **since("since_claim_seconds", job.started, moment))
        return job

    return answer(request, work)


def progress(request: Annotated[Request, contract.ProgressBody]) -> Annotated[Response, contract.WorkerReply]:
    def work(opened: Session, moment: float) -> BrowserJob:
        message = validate.text(body_of(request), "message", limit=MAX_MESSAGE)
        return browser_jobs.progress(opened, job_id_of(request), message, moment)

    return answer(request, work)


def on_screen(request: Annotated[Request, contract.OnScreenBody]) -> Annotated[Response, contract.WorkerReply]:
    def work(opened: Session, moment: float) -> BrowserJob:
        body_of(request)
        return browser_jobs.on_screen(opened, job_id_of(request), moment)

    return answer(request, work)


def password(request: Annotated[Request, contract.PasswordBody]) -> Annotated[Response, contract.PasswordReply]:
    half = google_password.share_half(request.settings)

    def work(opened: Session, moment: float) -> dict[str, object]:
        body_of(request)
        handed = google_password.hand_out(opened, request.settings, half, job_id_of(request), moment)
        return {"password": None, "saved": None} if handed is None else {"password": handed[0], "saved": handed[1]}

    return reply_with(request, work)


def password_outcome(request: Annotated[Request, contract.PasswordOutcomeBody]) -> Annotated[Response, contract.WorkerReply]:
    def work(opened: Session, moment: float) -> dict[str, object]:
        body = body_of(request)
        outcome, saved = validate.text(body, "outcome", limit=20), body.get("saved")
        if outcome not in ("accepted", "refused"):
            raise validate.Invalid("outcome must be accepted or refused")
        if isinstance(saved, bool) or not isinstance(saved, int | float):
            raise validate.Invalid("saved must be a number")
        google_password.settle(opened, job_id_of(request), saved, outcome == "accepted", moment)
        return {"job": None}

    return reply_with(request, work)


def waiting(request: Annotated[Request, contract.WaitingBody]) -> Annotated[Response, contract.WorkerReply]:
    def work(opened: Session, moment: float) -> BrowserJob:
        body = body_of(request)
        reason = validate.text(body, "reason", limit=20)
        why = validate.text(body, "left_because", required=False, limit=40)
        waited = browser_jobs.has_waited(opened, job_id_of(request))
        job = browser_jobs.waiting(opened, request.settings, job_id_of(request), reason, moment)
        named = {"left_because": why if why in browser_jobs.PROMPT_LEFT_REASONS else "other"} if why else {}
        monitoring.log("browser job waiting for a person", kind=job.kind, reason=reason, **named, **({} if waited else since("since_open_seconds", job.browser_opened, moment)))
        return job

    return answer(request, work)


def done(request: Annotated[Request, contract.DoneBody]) -> Annotated[Response, contract.WorkerReply]:
    def work(opened: Session, moment: float) -> BrowserJob:
        body = body_of(request)
        result = body.get("result", {})
        if not isinstance(result, dict):
            raise validate.Invalid("result must be an object")
        if len(request.body) > MAX_RESULT:
            raise validate.Invalid("result is too large")
        job_id = job_id_of(request)
        kind = browser_jobs.open_job(opened, job_id).kind
        listing = exports.listing_from_result(result) if kind == exports.STATUS_KIND else None
        if kind == exports.DOWNLOAD_KIND:
            downloads.finish(opened, request.settings, job_id, moment)
            monitoring.log("export downloaded")
        job = browser_jobs.done(opened, job_id, result, moment)
        if job.kind in browser_jobs.SCHEDULE_KINDS:
            renewal.schedule_recorded(opened, request.settings, job, moment)
            monitoring.log("export schedule recorded", kind=job.kind)
        if listing is not None:
            found = exports.reconcile(opened, browser_jobs.account_of(opened, job.account_id), listing, moment)
            monitoring.log("export listing reconciled", announced=found.announced, in_progress=found.in_progress, expired=found.expired, requeued=found.requeued)
        if job.kind == browser_jobs.CONNECT_KIND:
            queued, _ = exports.check_now(opened, moment, only=[job.account_id])
            monitoring.log("export status check asked for after a sign-in", queued=len(queued))
        waited = browser_jobs.has_waited(opened, job.id)
        monitoring.log("browser job done", kind=job.kind, **({} if waited else since("since_open_seconds", job.browser_opened, moment)))
        return job

    return answer(request, work)


def failed(request: Annotated[Request, contract.FailedBody]) -> Annotated[Response, contract.WorkerReply]:
    def work(opened: Session, moment: float) -> BrowserJob:
        body = body_of(request)
        message = validate.text(body, "message", limit=MAX_MESSAGE)
        folder = validate.text(body, "failure_dir", required=False, limit=MAX_MESSAGE)
        reason = validate.text(body, "reason", required=False, limit=MAX_MESSAGE)
        files = body.get("files", [])
        if not isinstance(files, list) or len(files) > len(browser_jobs.CAPTURE_FILES) or not all(isinstance(name, str) for name in files):
            raise validate.Invalid("files must be a list of at most two file names")
        job = browser_jobs.failed(opened, request.settings, job_id_of(request), message, folder or None, files, moment)
        downloads.job_failed(opened, job, moment)
        renewal.job_failed(opened, request.settings, job, moment)
        named = {"reason": reason if reason in browser_jobs.LAUNCH_REASONS else "other"} if reason else {}
        monitoring.log("browser job failed", kind=job.kind, captured=job.failure_dir is not None, **named,
                       **since("since_claim_seconds", job.started, moment), **since("since_open_seconds", job.browser_opened, moment))
        return job

    return answer(request, work)


def download_plan(request: Annotated[Request, contract.DownloadPlanBody]) -> Annotated[Response, contract.DownloadPlan]:
    def work(opened: Session, moment: float) -> dict[str, object]:
        body_of(request)
        browser_jobs.heartbeat(opened, job_id_of(request), moment)
        return downloads.plan(opened, request.settings, job_id_of(request))

    return reply_with(request, work)


def gap_of(body: dict[str, object], name: str) -> int | None:
    return None if body.get(name) is None else validate.whole_number(body, name, maximum=downloads.MAX_GAP_SECONDS)


def telemetry(opened: Session, body: dict[str, object], event: str, job_id: int, number: int, moment: float) -> dict[str, object]:
    downloading = validate.whole_number(body, "downloading", maximum=downloads.MAX_DOWNLOADING)
    since_click, since_answer = gap_of(body, "since_click"), gap_of(body, "since_answer")
    if event == "clicked":
        return downloads.clicked(opened, job_id, number, downloading, since_click, since_answer, moment)
    clicks = validate.whole_number(body, "clicks", maximum=downloads.MAX_CLICKS)
    return downloads.prompted(opened, job_id, number, downloading, clicks, since_click, since_answer, moment)


def part(request: Annotated[Request, contract.PartBody]) -> Annotated[Response, contract.PartReply]:
    def work(opened: Session, moment: float) -> dict[str, object]:
        body = body_of(request)
        job_id, number = job_id_of(request), number_of(request)
        event = validate.text(body, "event", limit=20)
        browser_jobs.heartbeat(opened, job_id, moment)
        if event == "attempt":
            counted = None if body.get("google_downloads") is None else validate.whole_number(body, "google_downloads", maximum=exports.MAX_GOOGLE_DOWNLOADS)
            reply = downloads.attempt(opened, request.settings, job_id, number, moment, counted)
        elif event == "space":
            reply = downloads.space(opened, request.settings, job_id, number, moment)
        elif event == "progress":
            reply = downloads.progress(opened, job_id, number, validate.whole_number(body, "bytes", maximum=downloads.MAX_PART_BYTES), moment)
        elif event == "done":
            filename = validate.text(body, "filename", limit=200)
            reply = downloads.part_done(opened, request.settings, job_id, number, filename, validate.whole_number(body, "bytes", minimum=1, maximum=downloads.MAX_PART_BYTES), moment)
        elif event == "failed":
            reply = downloads.part_failed(opened, job_id, number, validate.text(body, "reason", limit=20), moment)
        elif event in ("clicked", "prompted"):
            reply = telemetry(opened, body, event, job_id, number, moment)
        else:
            raise validate.Invalid("event must be space, attempt, progress, done, failed, clicked or prompted")
        if event not in ("space", "progress", "clicked", "prompted"):
            monitoring.log("export part reported", outcome=event, allowed=reply["allowed"] is True, gave_up=reply["gave_up"] is True)
        return reply

    return reply_with(request, work)

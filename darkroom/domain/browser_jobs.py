from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Literal

from sqlalchemy import ColumnElement, and_, case, exists, func, or_, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, aliased

from darkroom import dates
from darkroom.config import Settings, sign_in_link
from darkroom.domain import alerts, claim_signal, events
from darkroom.storage import db
from darkroom.storage.models import BrowserJob, Event, GoogleAccount, Setting
from darkroom.storage.paths import OutsideRoot, browser_state

LEASE_SECONDS = 180.0
CONNECT_KIND = "connect"
KINDS = ("noop", CONNECT_KIND, "schedule")
LONG_KINDS = ("download",)
ANY_LANE = "any"
INTERACTIVE_LANE = "interactive"
LANES = (ANY_LANE, INTERACTIVE_LANE)
RENEW_KIND = "renew"
GUARDED_KINDS = (CONNECT_KIND, "schedule", "status", RENEW_KIND)
SCHEDULE_KINDS = ("schedule", RENEW_KIND)
MAYBE_CREATED = "ScheduleNotConfirmed"
QUEUED_STATUSES = ("queued", "running", "waiting_for_user")
WAITING_REASONS = ("sign_in", "verify", "wrong_account")
OPEN_STATUSES = ("running", "waiting_for_user")
EXPIRED_MESSAGE = "the worker stopped reporting"
WORKER_LAST_SEEN = "worker_last_seen"
WORKER_STARTED = "browser_worker_started"
ON_SCREEN = "browser_on_screen"
WAITING_EVENT = "browser_job_waiting"
KIND = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
MAX_LIST = 200
LAUNCH_REASONS = ("launch_timeout", "sandbox_unavailable", "profile_in_use", "permission_denied", "display_unavailable", "browser_missing", "browser_exited")
PROMPT_LEFT_REASONS = ("not_locked_down", "other_address", "unreadable", "no_field", "field_not_ready", "no_account", "other_account", "other_tab", "nothing_handed", "refused", "asked_again", "outcome_unknown")
CAPTURE_FILES = ("screenshot.png", "page.html")
FOUND = "found"
MISSING = "missing"


class UnknownKind(ValueError):
    pass


class UnknownAccount(LookupError):
    pass


class NoSuchJob(LookupError):
    pass


class NotOpen(ValueError):
    pass


class AlreadyOpen(ValueError):
    pass


class Busy(AlreadyOpen):
    pass


class NothingToCheck(LookupError):
    pass


class BadReason(ValueError):
    pass


class NotExtended(ValueError):
    pass


class UnknownLane(ValueError):
    pass


def failure_folder(account_id: int, job_id: int) -> str:
    return f"_browser/{account_id}/failures/{job_id}"


def sign_in_key(account_id: int) -> str:
    return f"browser:sign-in:{account_id}"


def account_of(opened: Session, account_id: int) -> GoogleAccount:
    account = opened.get(GoogleAccount, account_id)
    if account is None:
        raise UnknownAccount(f"no Google account {account_id}")
    return account


def enqueue(opened: Session, account_id: int, kind: str, payload: dict[str, object] | None, now: float) -> BrowserJob:
    if kind not in KINDS or kind in GUARDED_KINDS or not KIND.match(kind):
        raise UnknownKind(f"{kind!r} is not a browser job kind")
    return queue(opened, account_id, kind, payload, now)


def queue(opened: Session, account_id: int, kind: str, payload: dict[str, object] | None, now: float) -> BrowserJob:
    account_of(opened, account_id)
    job = BrowserJob(account_id=account_id, kind=kind, status="queued", payload=json.dumps(payload or {}), created=now)
    opened.add(job)
    opened.flush()
    events.record(opened, now, "browser_job_queued", str(job.id), kind)
    claim_signal.after_commit(opened)
    return job


def schedule_attempt_pending(opened: Session, account_id: int) -> bool:
    found = opened.execute(select(BrowserJob.id).where(BrowserJob.account_id == account_id, BrowserJob.kind.in_(SCHEDULE_KINDS), BrowserJob.status.in_(QUEUED_STATUSES)).limit(1)).first()
    return found is not None or unchecked_schedule(opened, account_id) is not None


def has_open_onboarding_job(opened: Session, account_id: int) -> bool:
    found = opened.execute(select(BrowserJob.id).where(BrowserJob.account_id == account_id, BrowserJob.kind.in_(GUARDED_KINDS), BrowserJob.status.in_(QUEUED_STATUSES)).limit(1)).first()
    return found is not None


def check_answer(job: BrowserJob) -> str | None:
    result = json.loads(job.result or "{}") if job.status == "failed" else {}
    if not isinstance(result, dict) or not result.get("checked"):
        return None
    return FOUND if result.get("found") else MISSING


def left_uncertain(job: BrowserJob) -> bool:
    message = job.message or ""
    return job.status == "failed" and (message.startswith(MAYBE_CREATED) or message == EXPIRED_MESSAGE) and check_answer(job) is None


def unchecked_schedule(opened: Session, account_id: int) -> BrowserJob | None:
    latest = opened.execute(select(BrowserJob).where(BrowserJob.account_id == account_id, BrowserJob.kind.in_(SCHEDULE_KINDS)).order_by(BrowserJob.id.desc()).limit(1)).scalar_one_or_none()
    return latest if latest is not None and left_uncertain(latest) else None


def is_unchecked(opened: Session, job: BrowserJob) -> bool:
    stuck = unchecked_schedule(opened, job.account_id)
    return stuck is not None and stuck.id == job.id


def schedule_of(account: GoogleAccount) -> tuple[float | None, float | None] | None:
    created, end = dates.instant_or_none(account.schedule_created), dates.instant_or_none(account.schedule_end)
    if (account.schedule_created is not None and created is None) or (account.schedule_end is not None and end is None):
        return None
    return created, end


def schedule_end_of(account: GoogleAccount) -> float | None:
    found = schedule_of(account)
    return None if found is None else found[1]


def schedule_unusable(account: GoogleAccount) -> bool:
    return schedule_of(account) is None


def schedule_live(account: GoogleAccount, now: float) -> bool:
    found = schedule_of(account)
    return found is not None and found[0] is not None and (found[1] is None or found[1] > now)


def extends(account: GoogleAccount, times: tuple[float, float]) -> tuple[float, float]:
    end = schedule_end_of(account)
    if end is not None and times[1] <= end:
        raise NotExtended("a renewal must end after the schedule it renews")
    return times


def mark_schedule_checked(opened: Session, account_id: int, now: float, found: bool = False) -> BrowserJob:
    account = account_of(opened, account_id)
    job = unchecked_schedule(opened, account_id)
    if job is None:
        raise NothingToCheck("there is no schedule attempt waiting to be checked")
    if found:
        created = job.started if job.started is not None else job.created
        account.schedule_created, account.schedule_end = extends(account, (created, dates.one_year_after(created)))
    job.result = json.dumps({"checked": True, "found": True} if found else {"checked": True})
    events.record(opened, now, "schedule_checked", str(job.id), FOUND if found else MISSING)
    return job


def lock_account(opened: Session, account_id: int) -> GoogleAccount:
    try:
        db.write_lock(opened)
        locked = opened.execute(update(GoogleAccount).where(GoogleAccount.id == account_id).values(id=GoogleAccount.id).returning(GoogleAccount.id)).scalar_one_or_none()
    except OperationalError as error:
        if not db.is_busy(error):
            raise
        raise Busy("Darkroom is busy with another change; try again in a moment") from None
    if locked is None:
        raise UnknownAccount(f"no Google account {account_id}")
    return account_of(opened, account_id)


def lock_scheduled_accounts(opened: Session) -> None:
    try:
        db.write_lock(opened)
        opened.execute(update(GoogleAccount).where(GoogleAccount.schedule_end.is_not(None)).values(id=GoogleAccount.id))
    except OperationalError as error:
        if not db.is_busy(error):
            raise
        raise Busy("Darkroom is busy with another change; try again in a moment") from None


def enqueue_once(opened: Session, account_id: int, kind: str, now: float) -> BrowserJob:
    account = lock_account(opened, account_id)
    if kind == "schedule" and schedule_live(account, now):
        raise AlreadyOpen("this account already has an export schedule")
    if kind == "schedule" and unchecked_schedule(opened, account_id) is not None:
        raise AlreadyOpen("the last schedule attempt may have created an export; check Takeout and say so before trying again")
    end = schedule_end_of(account)
    ended = schedule_unusable(account) or (end is not None and end <= now)
    statuses = QUEUED_STATUSES if kind != "schedule" or ended else (*QUEUED_STATUSES, "done")
    kinds = SCHEDULE_KINDS if kind == "schedule" else (kind,)
    busy = opened.execute(select(BrowserJob.id).where(BrowserJob.account_id == account_id, BrowserJob.kind.in_(kinds), BrowserJob.status.in_(statuses)).limit(1)).first()
    if busy is not None:
        raise AlreadyOpen(f"a {kind} job for this account is already waiting, running or done")
    return queue(opened, account_id, kind, {"email": account.email}, now)


def open_sign_in(opened: Session, account_id: int) -> BrowserJob | None:
    mine = select(BrowserJob).where(BrowserJob.account_id == account_id).order_by(BrowserJob.id).limit(1)
    waits = opened.execute(mine.where(BrowserJob.status == "waiting_for_user")).scalar_one_or_none()
    return waits or opened.execute(mine.where(BrowserJob.kind == CONNECT_KIND, BrowserJob.status.in_(QUEUED_STATUSES))).scalar_one_or_none()


def start_sign_in(opened: Session, account_id: int, now: float) -> tuple[BrowserJob | None, bool]:
    account = lock_account(opened, account_id)
    found = open_sign_in(opened, account_id)
    if found is not None or account.session_state != "needs_sign_in":
        return found, False
    return queue(opened, account_id, CONNECT_KIND, {"email": account.email}, now), True


def lock_queued_accounts(opened: Session) -> None:
    try:
        db.write_lock(opened)
        opened.execute(update(GoogleAccount).where(GoogleAccount.id.in_(select(BrowserJob.account_id).where(BrowserJob.status == "queued"))).values(id=GoogleAccount.id))
    except OperationalError as error:
        if not db.is_busy(error):
            raise
        raise Busy("Darkroom is busy with another change; try again in a moment") from None


def is_open(job: type[BrowserJob]) -> ColumnElement[bool]:
    return job.status.in_(OPEN_STATUSES)


def held_since(opened: Session, now: float) -> float:
    return max(now - LEASE_SECONDS, worker_started_at(opened) or 0.0)


def lease_just_expired(job: type[BrowserJob], since: float) -> ColumnElement[bool]:
    return and_(job.status == "failed", job.message == EXPIRED_MESSAGE, job.finished > since)


def may_start(since: float, lane: str) -> ColumnElement[bool]:
    other = aliased(BrowserJob)
    profile_free = ~exists().where(other.account_id == BrowserJob.account_id, or_(is_open(other), lease_just_expired(other, since)))
    allowed = and_(BrowserJob.status == "queued", profile_free)
    return and_(allowed, BrowserJob.kind.not_in(LONG_KINDS)) if lane == INTERACTIVE_LANE else allowed


def claim(opened: Session, now: float, lane: str = ANY_LANE) -> BrowserJob | None:
    if lane not in LANES:
        raise UnknownLane(f"{lane!r} is not a claim lane")
    lock_queued_accounts(opened)
    first = case((BrowserJob.kind.in_(LONG_KINDS), 1), else_=0)
    chosen = opened.execute(select(BrowserJob.id).where(may_start(held_since(opened, now), lane)).order_by(first, BrowserJob.id).limit(1)).scalar_one_or_none()
    if chosen is None:
        return None
    taken = opened.execute(
        update(BrowserJob)
        .where(BrowserJob.id == chosen, BrowserJob.status == "queued")
        .values(status="running", started=now, heartbeat=now)
        .returning(BrowserJob.id)
    ).scalar_one_or_none()
    if taken is None:
        return None
    job = opened.get(BrowserJob, taken)
    assert job is not None
    opened.refresh(job)
    events.record(opened, now, "browser_job_claimed", str(job.id), job.kind)
    return job


def open_job(opened: Session, job_id: int) -> BrowserJob:
    job = opened.get(BrowserJob, job_id)
    if job is None:
        raise NoSuchJob(f"no browser job {job_id}")
    if job.status not in OPEN_STATUSES:
        raise NotOpen(f"browser job {job_id} is {job.status}")
    return job


def leased_job(opened: Session, job_id: int, now: float) -> BrowserJob:
    job = open_job(opened, job_id)
    if job.heartbeat is None or job.heartbeat < held_since(opened, now):
        raise NotOpen(f"browser job {job_id} lost its lease")
    return job


def email_of(job: BrowserJob) -> str | None:
    payload = json.loads(job.payload or "{}")
    email = payload.get("email") if isinstance(payload, dict) else None
    return email.strip().lower() if isinstance(email, str) else None


def heartbeat(opened: Session, job_id: int, now: float) -> BrowserJob:
    job = open_job(opened, job_id)
    job.heartbeat = now
    return job


def opened(session: Session, job_id: int, now: float) -> tuple[BrowserJob, bool]:
    job = heartbeat(session, job_id, now)
    first = job.browser_opened is None
    if first:
        job.browser_opened = now
    return job, first


def has_waited(opened: Session, job_id: int) -> bool:
    return opened.execute(select(Event.id).where(Event.subject == str(job_id), Event.type == WAITING_EVENT).limit(1)).first() is not None


def progress(opened: Session, job_id: int, message: str, now: float) -> BrowserJob:
    job = heartbeat(opened, job_id, now)
    previous = job.message
    job.message = message
    if job.status == "waiting_for_user":
        resumed_from_sign_in = previous in WAITING_REASONS
        job.status = "running"
        alerts.close(opened, sign_in_key(job.account_id), now)
        if resumed_from_sign_in:
            account = account_of(opened, job.account_id)
            account.session_state = "ok"
            account.session_checked = now
    return job


def waiting(opened: Session, settings: Settings, job_id: int, reason: str, now: float) -> BrowserJob:
    if reason not in WAITING_REASONS:
        raise BadReason(f"{reason!r} is not a reason to wait")
    job = heartbeat(opened, job_id, now)
    job.status = "waiting_for_user"
    job.message = reason
    account = account_of(opened, job.account_id)
    account.session_state = "needs_sign_in"
    account.session_checked = now
    kind, wording = ("wrong_account", alerts.wrong_account(account.email)) if reason == "wrong_account" else ("sign_in_needed", alerts.sign_in_needed(account.email))
    alerts.close_other_kinds(opened, sign_in_key(job.account_id), kind, now)
    alerts.open_alert(opened, settings, sign_in_key(job.account_id), kind, account.email, wording, sign_in_link(settings, job.account_id), now,
                      about=alerts.account(job.account_id))
    events.record(opened, now, WAITING_EVENT, str(job.id), reason)
    return job


def schedule_times(result: dict[str, object]) -> tuple[float, float]:
    created, end = result.get("schedule_created"), result.get("schedule_end")
    if isinstance(created, bool) or isinstance(end, bool) or not isinstance(created, int | float) or not isinstance(end, int | float):
        raise ValueError("a schedule job's result needs schedule_created and schedule_end as numbers")
    if not dates.is_instant(created) or not dates.is_instant(end):
        raise ValueError("schedule_created and schedule_end must be times between 1970 and 2100")
    if not 0 < created < end:
        raise ValueError("schedule_end must be after schedule_created")
    return float(created), float(end)


def done(opened: Session, job_id: int, result: dict[str, object], now: float) -> BrowserJob:
    job = open_job(opened, job_id)
    times = extends(account_of(opened, job.account_id), schedule_times(result)) if job.kind in SCHEDULE_KINDS else None
    job.status = "done"
    job.result = json.dumps(result)
    job.finished = now
    job.heartbeat = now
    alerts.close(opened, sign_in_key(job.account_id), now)
    account = account_of(opened, job.account_id)
    account.session_state = "ok"
    account.session_checked = now
    if times is not None:
        account.schedule_created, account.schedule_end = times
    events.record(opened, now, "browser_job_done", str(job.id), job.kind)
    claim_signal.after_commit(opened)
    return job


def captured_files(settings: Settings, job: BrowserJob, files: Sequence[str]) -> list[str]:
    for name in files:
        if name not in CAPTURE_FILES:
            raise ValueError("files may only name screenshot.png or page.html")
    try:
        folder = browser_state(settings.photos_root, settings.browser_root).failures(str(job.account_id), str(job.id))
    except OutsideRoot:
        return []
    return [name for name in CAPTURE_FILES if name in files and (folder / name).is_file()]


def capture_link(settings: Settings, job: BrowserJob, files: Sequence[str]) -> str | None:
    if not files or not settings.public_url:
        return None
    return f"{settings.public_url}/api/browser/failures/{job.id}/{files[0]}"


def fail(opened: Session, settings: Settings, job: BrowserJob, message: str, files: Sequence[str], now: float) -> BrowserJob:
    claim_signal.after_commit(opened)
    present = captured_files(settings, job, files)
    if job.status == "waiting_for_user":
        alerts.close(opened, sign_in_key(job.account_id), now)
    job.status = "failed"
    job.message = message
    job.finished = now
    job.failure_dir = failure_folder(job.account_id, job.id) if present else None
    link = capture_link(settings, job, present)
    account = account_of(opened, job.account_id)
    if job.kind == RENEW_KIND and left_uncertain(job):
        events.record(opened, now, "browser_job_failed", str(job.id), message)
        return job
    alerts.open_alert(opened, settings, f"browser:failed:{job.id}", "failure", str(job.id), alerts.failure(f"Browser job {job.id} ({job.kind}) for {account.email}"), link, now,
                      about=alerts.account(job.account_id))
    events.record(opened, now, "browser_job_failed", str(job.id), message)
    return job


def failed(opened: Session, settings: Settings, job_id: int, message: str, failure_dir: str | None, files: Sequence[str], now: float) -> BrowserJob:
    job = open_job(opened, job_id)
    if failure_dir is not None and failure_dir != failure_folder(job.account_id, job.id):
        raise ValueError("failure_dir is not this job's failure folder")
    if files and failure_dir is None:
        raise ValueError("files need the failure_dir they were written to")
    return fail(opened, settings, job, message, files if failure_dir is not None else [], now)


def expire_leases(opened: Session, settings: Settings, now: float) -> list[BrowserJob]:
    stale = now - LEASE_SECONDS
    expired = []
    for job in opened.execute(select(BrowserJob).where(BrowserJob.status.in_(OPEN_STATUSES), BrowserJob.heartbeat < stale)).scalars():
        expired.append(fail(opened, settings, job, EXPIRED_MESSAGE, [], now))
    return expired


def worker_started(opened: Session, settings: Settings, now: float) -> list[BrowserJob]:
    db.upsert(opened, Setting, {"key": WORKER_STARTED, "value": repr(now)}, ("key",))
    claim_signal.after_commit(opened)
    return [fail(opened, settings, job, EXPIRED_MESSAGE, [], now) for job in opened.execute(select(BrowserJob).where(is_open(BrowserJob)).order_by(BrowserJob.id)).scalars().all()]


def list_jobs(opened: Session, account_id: int | None, limit: int = 50) -> Sequence[BrowserJob]:
    query = select(BrowserJob).order_by(BrowserJob.id.desc()).limit(min(limit, MAX_LIST))
    if account_id is not None:
        query = query.where(BrowserJob.account_id == account_id)
    return opened.execute(query).scalars().all()


def worker_seen(opened: Session, now: float) -> None:
    db.upsert(opened, Setting, {"key": WORKER_LAST_SEEN, "value": repr(now)}, ("key",))


def on_screen(opened: Session, job_id: int, now: float) -> BrowserJob:
    job = heartbeat(opened, job_id, now)
    db.upsert(opened, Setting, {"key": ON_SCREEN, "value": str(job.id)}, ("key",))
    return job


def job_on_screen(opened: Session) -> int | None:
    setting = opened.get(Setting, ON_SCREEN)
    if setting is None or not setting.value or not setting.value.isdigit():
        return None
    job = opened.get(BrowserJob, int(setting.value))
    return job.id if job is not None and job.status == "waiting_for_user" else None


def stored_moment(opened: Session, key: str) -> float | None:
    setting = opened.get(Setting, key)
    return float(setting.value) if setting is not None and setting.value else None


def worker_last_seen(opened: Session) -> float | None:
    return stored_moment(opened, WORKER_LAST_SEEN)


def worker_started_at(opened: Session) -> float | None:
    return stored_moment(opened, WORKER_STARTED)


def unresolved_jobs(opened: Session, account_id: int | None) -> list[BrowserJob]:
    query = select(BrowserJob).where(BrowserJob.status.in_(QUEUED_STATUSES))
    if account_id is not None:
        query = query.where(BrowserJob.account_id == account_id)
    found = list(opened.execute(query).scalars())
    accounts = {account_id} if account_id is not None else set(opened.execute(select(BrowserJob.account_id).where(BrowserJob.kind.in_(SCHEDULE_KINDS), BrowserJob.status == "failed").distinct()).scalars())
    for each in accounts:
        stuck = unchecked_schedule(opened, each)
        if stuck is not None:
            found.append(stuck)
    return found


def as_dict(job: BrowserJob, settings: Settings | None = None, needs_check: bool = False) -> dict[str, object]:
    return {
        "id": job.id,
        "account_id": job.account_id,
        "kind": job.kind,
        "status": job.status,
        "created": job.created,
        "started": job.started,
        "heartbeat": job.heartbeat,
        "finished": job.finished,
        "browser_opened": job.browser_opened,
        "message": job.message or "",
        "needs_check": needs_check,
        "checked": check_answer(job) if job.kind in SCHEDULE_KINDS else None,
        "has_capture": job.failure_dir is not None,
        "capture_files": captured_files(settings, job, CAPTURE_FILES) if settings is not None and job.failure_dir is not None else [],
    }


def for_worker(job: BrowserJob) -> dict[str, object]:
    return {"id": job.id, "kind": job.kind, "account": str(job.account_id), "payload": json.loads(job.payload or "{}")}


def holds_profile(opened: Session, account_id: int, now: float) -> Literal["open", "lease_expired"] | None:
    mine = BrowserJob.account_id == account_id
    if opened.execute(select(func.count(BrowserJob.id)).where(mine, is_open(BrowserJob))).scalar_one():
        return "open"
    if opened.execute(select(func.count(BrowserJob.id)).where(mine, lease_just_expired(BrowserJob, held_since(opened, now)))).scalar_one():
        return "lease_expired"
    return None

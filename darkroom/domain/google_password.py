from __future__ import annotations

import hashlib
from typing import Final, Literal

from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from darkroom import monitoring, oidc
from darkroom.config import Settings
from darkroom.domain import browser_jobs, events, share_check
from darkroom.storage import db, secretbox, share_key, stored_settings
from darkroom.storage.models import GoogleAccount, GooglePassword

State = Literal["none", "saved", "refused", "unreadable"]
MOST_UNCONFIRMED: Final = 3
SAVED: Final = "google_password_saved"
REMOVED: Final = "google_password_removed"
REFUSED: Final = "google_password_refused"
PURPOSE: Final = "darkroom google password v1 account "
NO_SHARE: Final = ("Darkroom didn't save the password, because the photo share didn't pass its check. Check that the share is mounted. "
                   "If you have never run bind-share, run it once first (docs/deploy/share.md).")
NO_SHARE_KEY: Final = (f"Darkroom didn't save the password, because it can't read or write its key file {share_key.SHARE_KEY_FILE} on the photo share. "
                       "Check the share's permissions. Darkroom never replaces that file.")


class ShareNotReady(Exception):
    pass


def share_half_to_save(engine: Engine, settings: Settings) -> bytes:
    if not settings.secret_key:
        raise secretbox.Unreadable("there is no secret key")
    with db.session(engine) as opened:
        token = stored_settings.recorded_share(opened)
    if share_check.sentinel_problem(settings.photos_root, token) is not None:
        raise ShareNotReady(NO_SHARE)
    try:
        return share_key.read_or_create(settings.photos_root)
    except share_key.Unusable:
        raise ShareNotReady(NO_SHARE_KEY) from None


def share_half(settings: Settings) -> bytes | None:
    try:
        return share_key.read(settings.photos_root)
    except share_key.Unusable:
        return None


def sealing_key(settings: Settings, half: bytes, account_id: int) -> str:
    if not settings.secret_key:
        raise secretbox.Unreadable("there is no secret key")
    both = hashlib.sha256(settings.secret_key.encode()).digest() + half
    return HKDF(algorithm=SHA256(), length=32, salt=None, info=f"{PURPOSE}{account_id}".encode()).derive(both).hex()


def unsealed(settings: Settings, half: bytes | None, row: GooglePassword) -> str | None:
    if half is None:
        return None
    try:
        return secretbox.unseal(row.password_sealed, sealing_key(settings, half, row.account_id))
    except secretbox.Unreadable:
        return None


def is_refused(row: GooglePassword) -> bool:
    return row.refused_at is not None or row.unconfirmed >= MOST_UNCONFIRMED


def states(opened: Session, settings: Settings, account_ids: list[int]) -> dict[int, State]:
    rows = list(opened.execute(select(GooglePassword).where(GooglePassword.account_id.in_(account_ids))).scalars())
    half = share_half(settings) if rows else None
    found: dict[int, State] = dict.fromkeys(account_ids, "none")
    for row in rows:
        found[row.account_id] = "refused" if is_refused(row) else "saved" if unsealed(settings, half, row) is not None else "unreadable"
    return found


def save(opened: Session, settings: Settings, half: bytes, account_id: int, plain: str, member: str, now: float) -> None:
    db.write_lock(opened)
    sealed = secretbox.seal(plain, sealing_key(settings, half, account_id))
    db.upsert(opened, GooglePassword, {"account_id": account_id, "password_sealed": sealed, "saved_at": now, "saved_by": member, "refused_at": None, "unconfirmed": 0}, ("account_id",))
    events.record(opened, now, SAVED, str(account_id))


def forget(opened: Session, account_id: int, now: float) -> bool:
    db.write_lock(opened)
    gone = opened.execute(delete(GooglePassword).where(GooglePassword.account_id == account_id).returning(GooglePassword.account_id)).scalar_one_or_none()
    if gone is not None:
        events.record(opened, now, REMOVED, str(account_id))
    return gone is not None


def whose_member_is_gone(opened: Session, settings: Settings, now: float) -> list[int]:
    rows = opened.execute(select(GooglePassword.account_id, GooglePassword.saved_by, GooglePassword.saved_at).order_by(GooglePassword.account_id)).all()
    return [row.account_id for row in rows if oidc.access_ended_since(opened, settings, row.saved_by, row.saved_at, now)]


def forget_ended(engine: Engine, settings: Settings, now: float) -> int:
    with db.session(engine) as opened:
        if not whose_member_is_gone(opened, settings, now):
            return 0
    with db.session(engine, writing=True) as opened:
        gone = [forget(opened, account_id, now) for account_id in whose_member_is_gone(opened, settings, now)]
    monitoring.log("saved google passwords forgotten; whoever saved them can no longer sign in", count=sum(gone))
    return sum(gone)


def told(kind: str, outcome: str) -> None:
    monitoring.log("saved google password asked for", kind=kind, outcome=outcome)


def hand_out(opened: Session, settings: Settings, half: bytes | None, job_id: int, now: float) -> tuple[str, float] | None:
    db.write_lock(opened)
    job = browser_jobs.leased_job(opened, job_id, now)
    account = opened.get(GoogleAccount, job.account_id)
    row = opened.get(GooglePassword, job.account_id, populate_existing=True)
    if row is None or account is None or browser_jobs.email_of(job) != account.email.strip().lower():
        told(job.kind, "none")
        return None
    if oidc.access_ended_since(opened, settings, row.saved_by, row.saved_at, now):
        forget(opened, row.account_id, now)
        told(job.kind, "ended")
        return None
    if oidc.member_gone(opened, settings, row.saved_by, None, now) is not None:
        told(job.kind, "lapsed")
        return None
    if is_refused(row):
        told(job.kind, "refused")
        return None
    plain = unsealed(settings, half, row)
    if plain is None:
        told(job.kind, "unreadable")
        return None
    row.unconfirmed += 1
    told(job.kind, "handed")
    return plain, row.saved_at


def settle(opened: Session, job_id: int, saved: float, accepted: bool, now: float) -> None:
    db.write_lock(opened)
    job = browser_jobs.leased_job(opened, job_id, now)
    row = opened.get(GooglePassword, job.account_id, populate_existing=True)
    if row is None or row.saved_at != saved:
        return
    if accepted:
        row.unconfirmed = 0
    elif row.refused_at is None:
        row.refused_at = now
        events.record(opened, now, REFUSED, str(job.account_id))
    monitoring.log("saved google password settled", kind=job.kind, outcome="accepted" if accepted else "refused")

from __future__ import annotations

from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from darkroom.domain import backfill, events, run_requests
from darkroom.storage import db
from darkroom.storage.models import ManagedBackfillDecision, ManagedBackfillItem

LEAVE_OUT: Final = "leave_out"
LEFT_OUT_EVENT: Final = "backfill_left_out"
UNDONE_EVENT: Final = "backfill_left_out_undone"
NOT_OFFERED: Final = "This photo can't be left out of Immich: that is offered only for a photo that needs you for a reason Darkroom does not retry."
RUNNING: Final = "Darkroom is checking this photo again now. Wait for that run to finish, then decide."
MAY_BE_SENT: Final = "This photo may already be in Immich, so it can't be left out."
NOT_LEFT_OUT: Final = "This photo is not left out of Immich, so there is nothing to undo."


class NoSuchItem(LookupError):
    pass


class Conflict(Exception):
    pass


def subject_of(row_id: int) -> str:
    return f"backfill {row_id}"


def open_decision(opened: Session, row_id: int) -> ManagedBackfillDecision | None:
    return opened.scalars(select(ManagedBackfillDecision).where(ManagedBackfillDecision.backfill_item_id == row_id, ManagedBackfillDecision.undone_at.is_(None))
                          .execution_options(populate_existing=True)).one_or_none()


def of_item(opened: Session, row_id: int) -> list[ManagedBackfillDecision]:
    return list(opened.scalars(select(ManagedBackfillDecision).where(ManagedBackfillDecision.backfill_item_id == row_id).order_by(ManagedBackfillDecision.id)))


def view(row: ManagedBackfillDecision) -> dict[str, object]:
    return {"id": row.id, "action": row.action, "prior_reason": row.prior_reason, "decided_by": row.decided_by_person_id, "decided_at": row.decided_at,
            "undone_at": row.undone_at, "undone_by": row.undone_by_person_id}


def item_of(opened: Session, row_id: int) -> ManagedBackfillItem:
    row = opened.get(ManagedBackfillItem, row_id, populate_existing=True)
    if row is None:
        raise NoSuchItem(row_id)
    return row


def leave_out(opened: Session, row_id: int, person_id: int | None, now: float) -> ManagedBackfillDecision:
    db.write_lock(opened)
    row = item_of(opened, row_id)
    reason = row.reason
    if row.outcome != "exception" or reason is None or reason not in backfill.LEAVE_OUT:
        raise Conflict(NOT_OFFERED)
    if run_requests.open_one(opened, run_requests.BACKFILL, row_id) is not None:
        raise Conflict(RUNNING)
    if backfill.copied(opened, row.item_id):
        raise Conflict(MAY_BE_SENT)
    decision = ManagedBackfillDecision(backfill_item_id=row.id, action=LEAVE_OUT, prior_reason=reason, prior_since=row.since, decided_by_person_id=person_id,
                                       decided_at=now)
    opened.add(decision)
    row.outcome, row.reason, row.since = backfill.OWNER_DECLINED, None, now
    events.record(opened, now, LEFT_OUT_EVENT, subject_of(row.id), f"Left out of Immich by its owner; it needed a look because: {reason}.")
    opened.flush()
    return decision


def undo(opened: Session, row_id: int, person_id: int | None, now: float) -> ManagedBackfillDecision:
    db.write_lock(opened)
    row = item_of(opened, row_id)
    decision = open_decision(opened, row_id)
    if row.outcome != backfill.OWNER_DECLINED or decision is None:
        raise Conflict(NOT_LEFT_OUT)
    row.outcome, row.reason, row.since = "exception", decision.prior_reason, decision.prior_since
    decision.undone_at, decision.undone_by_person_id = now, person_id
    events.record(opened, now, UNDONE_EVENT, subject_of(row.id), f"No longer left out of Immich; it needs a look again because: {decision.prior_reason}.")
    opened.flush()
    return decision

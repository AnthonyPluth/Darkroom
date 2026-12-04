from __future__ import annotations

from collections.abc import Iterable
from typing import Final

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from darkroom.storage import db
from darkroom.storage.models import RunRequest

HOLD: Final = "hold"
BACKFILL: Final = "backfill"
KINDS: Final = (HOLD, BACKFILL)
OPEN: Final = ("queued", "running")
STATES: Final = (*OPEN, "done", "failed")
OUTCOMES: Final = ("done", "unchanged", "failed", "nothing")
SHOWN: Final = 20
RESTARTED: Final = "Darkroom restarted before this run finished, so it did not finish. Ask again to run it now."


def view(row: RunRequest) -> dict[str, object]:
    return {"id": row.id, "kind": row.kind, "item_id": row.item_id, "state": row.state, "asked_by": row.asked_by_person_id, "asked_at": row.asked_at,
            "started_at": row.started_at, "finished_at": row.finished_at, "step": row.step, "outcome": row.outcome, "result": row.result}


def open_one(opened: Session, kind: str, item_id: int) -> RunRequest | None:
    return opened.scalars(select(RunRequest).where(RunRequest.kind == kind, RunRequest.item_id == item_id, RunRequest.state.in_(OPEN))
                          .order_by(RunRequest.id).limit(1)).first()


def queue(opened: Session, kind: str, item_id: int, person_id: int | None, now: float) -> tuple[RunRequest, bool]:
    db.write_lock(opened)
    found = open_one(opened, kind, item_id)
    if found is not None:
        return found, False
    row = RunRequest(kind=kind, item_id=item_id, asked_by_person_id=person_id, asked_at=now, state="queued")
    try:
        with opened.begin_nested():
            opened.add(row)
            opened.flush()
    except IntegrityError:
        found = open_one(opened, kind, item_id)
        if found is None:
            raise
        return found, False
    return row, True


def one(opened: Session, request_id: int) -> RunRequest | None:
    return opened.get(RunRequest, request_id, populate_existing=True)


def of_item(opened: Session, kind: str, item_id: int) -> list[dict[str, object]]:
    newest = opened.scalars(select(RunRequest).where(RunRequest.kind == kind, RunRequest.item_id == item_id).order_by(RunRequest.id.desc()).limit(SHOWN)).all()
    return [view(row) for row in reversed(newest)]


def latest(opened: Session, kind: str, item_ids: Iterable[int]) -> dict[int, dict[str, object]]:
    wanted = sorted(set(item_ids))
    if not wanted:
        return {}
    newest = select(RunRequest.item_id, RunRequest.id).where(RunRequest.kind == kind, RunRequest.item_id.in_(wanted)).order_by(RunRequest.id)
    last = {item_id: number for item_id, number in opened.execute(newest).all()}
    rows = opened.scalars(select(RunRequest).where(RunRequest.id.in_(last.values()))).all()
    return {row.item_id: view(row) for row in rows}


def next_queued(opened: Session, passed: Iterable[int] = ()) -> int | None:
    skipped = sorted(set(passed))
    found = select(RunRequest.id).where(RunRequest.state == "queued", *([RunRequest.id.not_in(skipped)] if skipped else []))
    return opened.scalar(found.order_by(RunRequest.id).limit(1))


def start(opened: Session, request_id: int, now: float) -> RunRequest | None:
    db.write_lock(opened)
    changed = opened.connection().execute(update(RunRequest).where(RunRequest.id == request_id, RunRequest.state == "queued").values(state="running", started_at=now, result=None))
    if changed.rowcount != 1:
        opened.rollback()
        return None
    opened.commit()
    return opened.get(RunRequest, request_id, populate_existing=True)


def waiting(opened: Session, request_id: int, line: str, state: str = "running") -> None:
    db.write_lock(opened)
    opened.execute(update(RunRequest).where(RunRequest.id == request_id, RunRequest.state == state).values(result=line))
    opened.commit()


def finish(opened: Session, request_id: int, state: str, step: str | None, outcome: str, line: str, now: float) -> None:
    db.write_lock(opened)
    opened.execute(update(RunRequest).where(RunRequest.id == request_id, RunRequest.state == "running")
                   .values(state=state, step=step, outcome=outcome, result=line, finished_at=now))
    opened.commit()


def recover(opened: Session, now: float) -> int:
    db.write_lock(opened)
    changed = opened.connection().execute(update(RunRequest).where(RunRequest.state == "running")
                             .values(state="failed", outcome="failed", result=RESTARTED, finished_at=now))
    opened.commit()
    return int(changed.rowcount or 0)

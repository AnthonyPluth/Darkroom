from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

from sqlalchemy import delete, or_, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from darkroom import config, monitoring
from darkroom.domain import events, transfer_cameras, transfer_engine, transfer_library, transfer_view
from darkroom.providers import immich
from darkroom.storage import db
from darkroom.storage.models import Person, Transfer, TransferCameraMove, TransferHiddenCamera, TransferItem

GIVE_UP_SECONDS = 86400.0
SHOWN_FAILED_SECONDS = 7 * 86400.0
MOST_LISTED = 20
CHUNK = 25
TICK_BUDGET_SECONDS = 3.0
MOST_ROUNDS = 4
NOT_SETTLED = "the camera kept changing while its photos were listed"
WAITING = "Waiting, will try again: {reason}"
GAVE_UP = "gave up after a day: {reason}"
ALREADY = "a move of this camera is already being prepared"
CAMERAS_PER_TICK = 10
MOST_SLICES_AT_ONCE = 1000


class CannotMove(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Days:
    since: date | None
    until: date | None


def days_of(move: TransferCameraMove) -> Days:
    return Days(None if move.since is None else date.fromisoformat(move.since), None if move.until is None else date.fromisoformat(move.until))


def hidden_ids(opened: Session, person: Person) -> frozenset[str]:
    return frozenset(opened.execute(select(TransferHiddenCamera.camera_id).where(TransferHiddenCamera.person_id == person.id)).scalars())


def hide(opened: Session, person: Person, camera_id: str, now: float) -> None:
    db.write_lock(opened)
    if camera_id not in hidden_ids(opened, person):
        opened.add(TransferHiddenCamera(person_id=person.id, camera_id=camera_id, created_at=now))
    opened.commit()


def show(opened: Session, person: Person, camera_id: str) -> None:
    db.write_lock(opened)
    opened.execute(delete(TransferHiddenCamera).where(TransferHiddenCamera.person_id == person.id, TransferHiddenCamera.camera_id == camera_id))
    opened.commit()


def variants_of(move: TransferCameraMove) -> tuple[transfer_cameras.Variant, ...]:
    return tuple(transfer_cameras.Variant(make, model, ()) for make, model in json.loads(move.variants))


def begin(opened: Session, person: Person, recipient_id: int, camera: transfer_cameras.Camera, since: date | None, until: date | None, now: float) -> TransferCameraMove:
    db.write_lock(opened)
    try:
        target = transfer_view.recipient_of(opened, person, recipient_id)
    except transfer_view.CannotStart as refusal:
        raise CannotMove(refusal.code, str(refusal)) from None
    camera_id = camera.id
    if opened.execute(select(TransferCameraMove.id).where(TransferCameraMove.source_person_id == person.id, TransferCameraMove.camera_id == camera_id,
                                                         TransferCameraMove.state == "resolving").limit(1)).first() is not None:
        raise CannotMove(transfer_view.REFUSED, ALREADY)
    move = TransferCameraMove(source_person_id=person.id, target_person_id=target.id, camera_id=camera_id, since=None if since is None else since.isoformat(),
                              until=None if until is None else until.isoformat(), created_at=now, updated_at=now,
                              variants=json.dumps([[variant.make, variant.model] for variant in camera.variants]))
    opened.add(move)
    opened.flush()
    events.record(opened, now, "transfer_camera_move_started", person.slug, f"to {target.slug}")
    opened.commit()
    return move


def fail(opened: Session, move: TransferCameraMove, reason: str, now: float) -> None:
    move.state, move.reason, move.updated_at = "failed", reason, now
    opened.commit()


def wait(opened: Session, move_id: int, reason: str, now: float) -> None:
    held = opened.get(TransferCameraMove, move_id, populate_existing=True)
    if held is None or held.state != "resolving":
        return
    if held.waiting_since is None:
        held.waiting_since = now
    if now - held.waiting_since >= GIVE_UP_SECONDS:
        fail(opened, held, GAVE_UP.format(reason=reason), now)
        return
    held.reason, held.updated_at = WAITING.format(reason=reason), now
    opened.commit()


def fail_by_id(opened: Session, move_id: int, reason: str, now: float) -> None:
    held = opened.get(TransferCameraMove, move_id, populate_existing=True)
    if held is not None:
        fail(opened, held, reason, now)


def step(opened: Session, settings: config.Settings, move_id: int, now: float, client: immich.Client | None = None) -> bool:
    move = opened.get(TransferCameraMove, move_id, populate_existing=True)
    if move is None or move.state != "resolving":
        return False
    person, target = opened.get(Person, move.source_person_id), opened.get(Person, move.target_person_id)
    if person is None or target is None:
        fail(opened, move, transfer_view.NO_RECIPIENT, now)
        return False
    wanted = days_of(move)
    try:
        source = transfer_library.open_source(settings, person)
        page = source.id_page(variants_of(move), wanted.since, wanted.until, move.cursor)
    except transfer_library.NotReady as waiting:
        opened.rollback()
        wait(opened, move_id, str(waiting), now)
        return False
    except immich.Unavailable as down:
        opened.rollback()
        wait(opened, move_id, str(down), now)
        return False
    except (immich.ImmichFailed, ValueError) as failure:
        opened.rollback()
        fail_by_id(opened, move_id, str(failure), now)
        return False
    already = set(opened.execute(select(TransferItem.source_asset_id).where(TransferItem.source_person_id == person.id, TransferItem.source_asset_id.in_(list(page.ids)),
                                                                           or_(TransferItem.state != "refused", TransferItem.transfer_id == move.transfer_id))).scalars())
    fresh_ids = [found for found in page.ids if found not in already]
    chunk, rest = fresh_ids[:CHUNK], len(fresh_ids) - min(len(fresh_ids), CHUNK)

    def record(planned: Transfer | None) -> None:
        held = opened.get(TransferCameraMove, move_id, populate_existing=True)
        if held is None:
            return
        held.transfer_id = held.transfer_id if planned is None else planned.id
        held.found += len(chunk)
        held.fresh += len(chunk)
        held.reason, held.updated_at, held.waiting_since = None, now, None
        if rest > 0:
            return
        if page.following is not None:
            held.cursor = page.following
        elif held.fresh == 0:
            held.cursor, held.state = None, "done"
        elif held.rounds >= MOST_ROUNDS:
            held.cursor, held.state, held.reason = None, "failed", NOT_SETTLED
        else:
            held.cursor, held.rounds, held.fresh = None, held.rounds + 1, 0

    if not chunk:
        record(None)
        opened.commit()
        return True
    try:
        transfer_view.start(opened, settings, person, target.id, chunk, now, client, into=move.transfer_id, before_commit=record)
    except transfer_view.CannotStart as refusal:
        opened.rollback()
        if refusal.code == transfer_view.NOT_READY:
            wait(opened, move_id, str(refusal), now)
        else:
            fail_by_id(opened, move_id, str(refusal), now)
        return False
    except immich.Unavailable as down:
        opened.rollback()
        wait(opened, move_id, str(down), now)
        return False
    except immich.ImmichFailed as failure:
        opened.rollback()
        fail_by_id(opened, move_id, str(failure), now)
        return False
    opened.commit()
    return True


def advance(opened: Session, settings: config.Settings, move_id: int, now: float, client: immich.Client | None = None, budget: float = 0.0,
            clock: Callable[[], float] | None = None) -> None:
    clock = clock or time.monotonic
    deadline = clock() + budget
    while step(opened, settings, move_id, now, client) and clock() < deadline:
        pass


def run_all(opened: Session, settings: config.Settings, now: float, client: immich.Client | None = None, budget: float = 0.0,
            clock: Callable[[], float] | None = None) -> int:
    clock = clock or time.monotonic
    waiting = list(opened.execute(select(TransferCameraMove.id).where(TransferCameraMove.state == "resolving")
                                  .order_by(TransferCameraMove.updated_at, TransferCameraMove.id).limit(CAMERAS_PER_TICK)).scalars())
    started = clock()
    for position, move_id in enumerate(waiting):
        left = budget - (clock() - started)
        if position > 0 and left <= 0:
            break
        try:
            advance(opened, settings, move_id, now, client, max(left, 0.0) / (len(waiting) - position), clock)
        except OperationalError as error:
            opened.rollback()
            monitoring.log("a camera move waits for the database", move=move_id, error=type(error).__name__)
        except Exception as error:
            opened.rollback()
            monitoring.log("a camera move failed", move=move_id, error=type(error).__name__)
            fail_by_id(opened, move_id, f"stopped by an unexpected {type(error).__name__}", now)
    return len(waiting)


def settle(opened: Session, settings: config.Settings, move_id: int, now: float) -> None:
    for _ in range(MOST_SLICES_AT_ONCE):
        move = opened.get(TransferCameraMove, move_id, populate_existing=True)
        if move is None or move.state != "resolving":
            return
        advance(opened, settings, move_id, now)


def view_of(opened: Session, person: Person, move_id: int) -> dict[str, object]:
    move = opened.get(TransferCameraMove, move_id)
    if move is None or move.source_person_id != person.id:
        raise LookupError("no such move")
    transfer = None if move.transfer_id is None else transfer_view.detail(opened, person, move.transfer_id)["transfer"]
    return {"id": move.id, "state": move.state, "found": move.found, "reason": move.reason,
            "code": "not_admin" if move.reason == transfer_engine.NOT_ADMIN else None, "transfer": transfer}


def listing(opened: Session, person: Person, now: float) -> list[dict[str, object]]:
    rows = opened.execute(select(TransferCameraMove).where(TransferCameraMove.source_person_id == person.id,
                                                           or_(TransferCameraMove.state == "resolving",
                                                               (TransferCameraMove.state == "failed") & (TransferCameraMove.updated_at >= now - SHOWN_FAILED_SECONDS)))
                          .order_by(TransferCameraMove.id.desc()).limit(MOST_LISTED)).scalars()
    found = []
    for move in rows:
        target = opened.get(Person, move.target_person_id)
        found.append({"id": move.id, "state": move.state, "found": move.found, "reason": move.reason, "recipient": "" if target is None else target.name,
                      "transfer": move.transfer_id})
    return found

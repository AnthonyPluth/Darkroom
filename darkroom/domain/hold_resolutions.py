from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Final, cast

from sqlalchemy import CursorResult, and_, exists, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from darkroom.domain import events, hold_states, holds, managed_metadata, media, xmp
from darkroom.storage import db
from darkroom.storage.models import HOLD_RESOLUTION_OFFSET_ACTIONS, ManagedHoldResolution, ManagedImportReceipt

RESOLVED_EVENT: Final = "managed_hold_resolved"
UNDONE_EVENT: Final = "managed_hold_undone"
APPLIED_EVENT: Final = "managed_hold_applied"
OPEN: Final = hold_states.OPEN_RESOLUTION_STATES
PRE_UPLOAD: Final = ("offset", "use_google", "capture_time", "drop_description")
POST_UPLOAD: Final = ("accept", "record_offset", "recheck")
POST_UPLOAD_STATES: Final = ("returned", "bytes_verified", "metadata_verified")
ENRICHABLE: Final = frozenset({"capture_time", "offset", "place", "description"})
SETTLED_ACCEPTED: Final = frozenset({"capture_time", "offset", "description"})
SETTLED_ACCEPTED_NO_PLACE_SENT: Final = SETTLED_ACCEPTED | {"place"}
SETTLED_LATE: Final = "not_settled"
LIVE_ROLES: Final = ("live_still", "live_video")
POST_UPLOAD_FAILURES: Final = ("still_differs", "still_unusable")
EASTMOST: Final = media.EASTMOST_OFFSET_MINUTES
WESTMOST: Final = media.WESTMOST_OFFSET_MINUTES
STEP: Final = 15
EARLIEST: Final = datetime(1900, 1, 1)
DAY_SECONDS: Final = 24 * 3600.0
LOCAL_TIME: Final = re.compile(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})")
NOT_HELD: Final = "this photo is no longer held"
ALREADY: Final = "this hold already has a resolution"
NOTHING_TO_UNDO: Final = "this hold has no resolution to undo"
SENT: Final = "already sent to Immich, so it can't be undone"
NOT_ALLOWED: Final = "this hold can't be resolved that way"
NEEDS_OFFSET: Final = "an offset is required, from -12:00 to +14:00 in 15-minute steps"
BAD_OFFSET: Final = "the offset must be a whole number of minutes from -720 to 840, a multiple of 15"
NO_OFFSET: Final = "this action takes no offset"
NEEDS_TIME: Final = "a capture time is required, as YYYY-MM-DDTHH:MM:SS with its offset"
BAD_TIME: Final = "the capture time must be a date and time as YYYY-MM-DDTHH:MM:SS, from 1900-01-01 to tomorrow, with no offset in the text"
NO_TIME: Final = "this action takes no capture time"
NO_GOOGLE: Final = "Google has no usable capture time for this photo"
GOOGLE_PLACE: Final = "this photo's place was in a different time zone then, so Immich would not show Google's time as UTC"
GOOGLE_OFFSET: Final = 0
PLACE: Final = "this photo's place was in a different time zone then, so Immich would not show the offset you gave"
UNREADABLE: Final = "the saved metadata of this photo can't be restored, so the resolution can't be undone"


def settled_accepted(differs: object, intended: managed_metadata.Intended | None) -> bool:
    if not isinstance(differs, list):
        return False
    sent_no_place = intended is not None and (intended.latitude is None or intended.longitude is None)
    return set(differs) <= (SETTLED_ACCEPTED_NO_PLACE_SENT if sent_no_place else SETTLED_ACCEPTED)


class Refused(ValueError):
    pass


class Conflict(ValueError):
    pass


class NoSuchHold(LookupError):
    pass


def open_row(opened: Session, receipt_id: int) -> ManagedHoldResolution | None:
    return opened.execute(select(ManagedHoldResolution).where(ManagedHoldResolution.receipt_id == receipt_id, ManagedHoldResolution.state.in_(OPEN))).scalar_one_or_none()


def offset_of(value: object) -> int:
    if value is None:
        raise Refused(NEEDS_OFFSET)
    if isinstance(value, bool) or not isinstance(value, int) or not WESTMOST <= value <= EASTMOST or value % STEP != 0:
        raise Refused(BAD_OFFSET)
    return value


def local_of(value: object) -> datetime:
    if value is None:
        raise Refused(NEEDS_TIME)
    found_parts = LOCAL_TIME.fullmatch(value) if isinstance(value, str) else None
    if found_parts is None:
        raise Refused(BAD_TIME)
    try:
        year, month, day, hour, minute, second = (int(part) for part in found_parts.groups())
        found = datetime(year, month, day, hour, minute, second)
    except ValueError as error:
        raise Refused(BAD_TIME) from error
    if found < EARLIEST:
        raise Refused(BAD_TIME)
    return found


def place_offset(receipt: ManagedImportReceipt, instant: float) -> int | None:
    intended = managed_metadata.intended_of(receipt.expected_metadata)
    if intended is None:
        return None
    return media.wall_clock_at(instant, intended.latitude, intended.longitude)[1]


def agrees_with_place(receipt: ManagedImportReceipt, wall: datetime, offset: int) -> bool:
    instant = media.utc_or_none(wall, offset)
    if instant is None:
        return False
    at_place = place_offset(receipt, instant)
    return at_place is None or at_place == offset


def wall_clock_of(receipt: ManagedImportReceipt) -> datetime | None:
    facts = holds.facts_of(receipt.hold_facts)
    raw = None if facts is None else facts.get("wall_clock")
    try:
        return local_of(raw)
    except Refused:
        return None


def google_instant(receipt: ManagedImportReceipt, now: float) -> float | None:
    facts = holds.facts_of(receipt.hold_facts)
    return None if facts is None else holds.usable_google_instant(facts.get("google_utc"), now)


def values_of(receipt: ManagedImportReceipt, action: str, offset_minutes: object, taken_local: object, now: float) -> tuple[int | None, str | None]:
    if action == "use_google":
        if offset_minutes is not None:
            raise Refused(NO_OFFSET)
        if taken_local is not None:
            raise Refused(NO_TIME)
        instant = google_instant(receipt, now)
        if instant is None:
            raise Refused(NO_GOOGLE)
        if place_offset(receipt, instant) not in (None, GOOGLE_OFFSET):
            raise Refused(GOOGLE_PLACE)
        return None, None
    if action not in HOLD_RESOLUTION_OFFSET_ACTIONS:
        if offset_minutes is not None:
            raise Refused(NO_OFFSET)
        if taken_local is not None:
            raise Refused(NO_TIME)
        return None, None
    offset = offset_of(offset_minutes)
    if action != "capture_time":
        if taken_local is not None:
            raise Refused(NO_TIME)
        if action == "offset":
            facts = holds.facts_of(receipt.hold_facts) or {}
            intended = managed_metadata.intended_of(receipt.expected_metadata)
            file_utc, google_utc = facts.get("file_utc"), facts.get("google_utc")
            google_date = intended is not None and xmp.CREATED in dict(intended.sidecar)
            known = google_utc if google_date else file_utc
            wall = wall_clock_of(receipt)
            if isinstance(known, (int, float)):
                agrees = place_offset(receipt, known) in (None, offset)
            else:
                agrees = wall is None or agrees_with_place(receipt, wall, offset)
            if not agrees:
                raise Refused(PLACE)
        return offset, None
    wall = local_of(taken_local)
    instant = media.utc_or_none(wall, offset)
    if instant is None or instant > now + DAY_SECONDS:
        raise Refused(BAD_TIME)
    if not agrees_with_place(receipt, wall, offset):
        raise Refused(PLACE)
    return offset, wall.isoformat(timespec="seconds")


def by_suffix(person_id: int | None) -> str:
    return "" if person_id is None else f", by person {person_id}"


def resolve(opened: Session, receipt_id: int, action: str, offset_minutes: object, taken_local: object, by: int | None, now: float) -> ManagedHoldResolution:
    db.write_lock(opened)
    receipt = opened.get(ManagedImportReceipt, receipt_id)
    if receipt is None or holds.source_of(receipt.resource_key) is None:
        raise NoSuchHold(receipt_id)
    hold = receipt.metadata_hold
    if hold is None or hold not in holds.ACTIONS or receipt.state == "committed":
        raise Conflict(NOT_HELD)
    if action not in holds.allowed(hold, holds.facts_of(receipt.hold_facts), now):
        raise Refused(NOT_ALLOWED)
    if open_row(opened, receipt_id) is not None:
        raise Conflict(ALREADY)
    offset, taken = values_of(receipt, action, offset_minutes, taken_local, now)
    row = ManagedHoldResolution(receipt_id=receipt_id, hold=hold, action=action, offset_minutes=offset, taken_local=taken, state="recorded", decided_by_person_id=by, decided_at=now)
    if action in (*PRE_UPLOAD, *POST_UPLOAD):
        row.previous_metadata = saved_receipt(receipt)
    try:
        with opened.begin_nested():
            opened.add(row)
            opened.flush()
    except IntegrityError as error:
        raise Conflict(ALREADY) from error
    events.record(opened, now, RESOLVED_EVENT, f"receipt {receipt_id}", f"{hold} {action}{by_suffix(by)}")
    return row


def chosen_without_a_person(opened: Session, receipt_id: int, action: str, now: float) -> ManagedHoldResolution:
    return resolve(opened, receipt_id, action, None, None, None, now)


def restorable(row: ManagedHoldResolution) -> dict[str, object] | None:
    try:
        saved = None if row.previous_metadata is None else json.loads(row.previous_metadata)
    except ValueError:
        return None
    if not isinstance(saved, dict) or not isinstance(saved.get("expected_metadata"), str):
        return None
    hold = saved.get("metadata_hold")
    facts = saved.get("hold_facts")
    if (hold is not None and not isinstance(hold, str)) or (facts is not None and not isinstance(facts, str)):
        return None
    return saved


def live_half(receipt: ManagedImportReceipt) -> bool:
    intended = managed_metadata.intended_of(receipt.expected_metadata)
    return intended is not None and intended.role in LIVE_ROLES


def unsent(receipt: ManagedImportReceipt) -> bool:
    return receipt.state == "prepared" and receipt.send_attempts == 0 and receipt.send_lease_until is None


def saved_receipt(receipt: ManagedImportReceipt) -> str:
    return json.dumps({"expected_metadata": receipt.expected_metadata, "metadata_hold": receipt.metadata_hold, "hold_facts": receipt.hold_facts,
                       "state": receipt.state, "updated_at": receipt.updated_at}, sort_keys=True)


def due(opened: Session, only: int | None = None) -> list[int]:
    resolution, receipt = ManagedHoldResolution, ManagedImportReceipt
    pre = and_(resolution.action.in_(PRE_UPLOAD), receipt.state != "committed",
               or_(receipt.metadata_hold.is_(None), receipt.metadata_hold == "mismatch"))
    post = and_(resolution.action.in_(POST_UPLOAD), receipt.state == "metadata_verified", receipt.metadata_hold.is_(None))
    resuming = and_(resolution.state == "applied", or_(pre, post))
    query = (select(resolution.id).join(receipt, receipt.id == resolution.receipt_id)
             .where(or_(and_(resolution.action.in_((*PRE_UPLOAD, *POST_UPLOAD)), resolution.state == "recorded"), resuming),
                    *(() if only is None else (receipt.id == only,)))
             .order_by(resolution.id))
    return list(opened.scalars(query))


def at_recording(receipt: ManagedImportReceipt, row: ManagedHoldResolution) -> bool:
    if receipt.metadata_hold != row.hold or (receipt.resource_key != receipt.compound_key and not (row.action in POST_UPLOAD and live_half(receipt))):
        return False
    if row.action in PRE_UPLOAD and not unsent(receipt):
        return False
    if row.action in POST_UPLOAD and (receipt.state not in POST_UPLOAD_STATES or receipt.asset_id is None):
        return False
    if row.previous_metadata is None:
        return receipt.updated_at <= row.decided_at
    return saved_receipt(receipt) == row.previous_metadata


def pending(opened: Session, resolution_id: int) -> tuple[ManagedHoldResolution, ManagedImportReceipt] | None:
    db.write_lock(opened)
    row = opened.get(ManagedHoldResolution, resolution_id, populate_existing=True)
    receipt = None if row is None else opened.get(ManagedImportReceipt, row.receipt_id, populate_existing=True)
    if row is None or receipt is None or row.action not in (*PRE_UPLOAD, *POST_UPLOAD) or row.state not in OPEN:
        opened.rollback()
        return None
    if row.state == "recorded" and not at_recording(receipt, row):
        opened.execute(update(ManagedHoldResolution).where(ManagedHoldResolution.id == row.id, ManagedHoldResolution.state == "recorded").values(state="superseded"))
        opened.commit()
        return None
    opened.commit()
    return row, receipt


def plan(row: ManagedHoldResolution, before: managed_metadata.Intended, tags: dict[str, object], google: xmp.GoogleMetadata,
         name: str | None = None, corrects: bool = True) -> managed_metadata.Intended:
    wall = local_of(row.taken_local) if row.action == "capture_time" else None
    offset = row.offset_minutes if row.action != "drop_description" else (before.offset if before.taken_from in ("owner", "original") else None)
    instant = before.taken_utc if row.action == "drop_description" and before.taken_from in ("owner", "original") else None
    if row.action == "use_google":
        offset, instant = GOOGLE_OFFSET, google.taken_utc
    owner = managed_metadata.OwnerValues(offset, wall, instant, row.action == "drop_description")
    return managed_metadata.intend(tags, google, before.kind, owner=owner, name=name, corrects=corrects)


def apply(opened: Session, row: ManagedHoldResolution, receipt: ManagedImportReceipt, tags: dict[str, object], google: xmp.GoogleMetadata, now: float,
          name: str | None = None, corrects: bool = True) -> bool:
    if row.state == "applied":
        return True
    previous = saved_receipt(receipt)
    before = managed_metadata.intended_of(receipt.expected_metadata)
    if before is None or before.role != "single" or before.hold != row.hold:
        return False
    if row.action == "use_google" and google.taken_utc is None:
        return False
    intended = plan(row, before, tags, google, name, corrects)
    if before.taken_utc is not None and before.taken_utc != intended.taken_utc:
        return False
    db.write_lock(opened)
    recorded = exists().where(ManagedHoldResolution.id == row.id, ManagedHoldResolution.state == "recorded")
    query = (update(ManagedImportReceipt).where(ManagedImportReceipt.id == receipt.id, ManagedImportReceipt.state == "prepared",
             ManagedImportReceipt.send_attempts == 0, ManagedImportReceipt.send_lease_until.is_(None), ManagedImportReceipt.updated_at == receipt.updated_at,
             ManagedImportReceipt.metadata_hold == receipt.metadata_hold, ManagedImportReceipt.expected_metadata == receipt.expected_metadata,
             ManagedImportReceipt.hold_facts == receipt.hold_facts, recorded)
             .values(expected_metadata=managed_metadata.snapshot(intended), metadata_hold=intended.hold,
                     hold_facts=managed_metadata.held_facts(tags, google, intended), updated_at=now))
    changed = opened.connection().execute(query).rowcount == 1
    if changed:
        result = "cleared" if intended.hold is None else f"rehold:{intended.hold}"
        row.previous_metadata, row.result, row.applied_at = previous, result, now
        row.state = "applied" if intended.hold is None else "superseded"
        events.record(opened, now, APPLIED_EVENT, f"receipt {receipt.id}", result)
    opened.commit()
    return changed and intended.hold is None


def undoable(receipt: ManagedImportReceipt, row: ManagedHoldResolution) -> bool:
    if row.state == "recorded":
        return True
    return row.state == "applied" and unsent(receipt) and restorable(row) is not None


def restore(opened: Session, receipt: ManagedImportReceipt, saved: dict[str, object], now: float) -> bool:
    changes: dict[str, object] = {"expected_metadata": saved["expected_metadata"], "metadata_hold": saved.get("metadata_hold"), "updated_at": now}
    if "hold_facts" in saved:
        changes["hold_facts"] = saved["hold_facts"]
    result = opened.execute(update(ManagedImportReceipt).where(ManagedImportReceipt.id == receipt.id, ManagedImportReceipt.state == "prepared",
                                                                ManagedImportReceipt.send_attempts == 0, ManagedImportReceipt.send_lease_until.is_(None))
                            .values(**changes))
    assert isinstance(result, CursorResult)
    opened.expire(receipt)
    return result.rowcount == 1


def supersede(opened: Session, resolution_id: int, now: float) -> bool:
    db.write_lock(opened)
    row = opened.get(ManagedHoldResolution, resolution_id, populate_existing=True)
    receipt = None if row is None else opened.get(ManagedImportReceipt, row.receipt_id, populate_existing=True)
    if row is None or receipt is None or row.state not in OPEN:
        opened.rollback()
        return False
    if row.state == "applied":
        saved = restorable(row)
        if not unsent(receipt) or saved is None or not restore(opened, receipt, saved, now):
            opened.rollback()
            return False
    changed = opened.connection().execute(update(ManagedHoldResolution).where(ManagedHoldResolution.id == row.id, ManagedHoldResolution.state == row.state)
                                         .values(state="superseded")).rowcount == 1
    opened.commit()
    return changed


def undo(opened: Session, receipt_id: int, by: int | None, now: float) -> ManagedHoldResolution:
    db.write_lock(opened)
    receipt = opened.get(ManagedImportReceipt, receipt_id)
    if receipt is None or holds.source_of(receipt.resource_key) is None:
        raise NoSuchHold(receipt_id)
    row = open_row(opened, receipt_id)
    if row is None:
        raise Conflict(NOTHING_TO_UNDO)
    if row.state == "applied":
        saved = restorable(row)
        if not unsent(receipt):
            raise Conflict(SENT)
        if saved is None:
            raise Conflict(UNREADABLE)
        if not restore(opened, receipt, saved, now):
            raise Conflict(SENT)
    changed = opened.connection().execute(update(ManagedHoldResolution).where(ManagedHoldResolution.id == row.id, ManagedHoldResolution.state == row.state)
                                         .values(state="undone", undone_at=now)).rowcount == 1
    if not changed:
        raise Conflict("the resolution changed, so it couldn't be undone")
    opened.refresh(row)
    events.record(opened, now, UNDONE_EVENT, f"receipt {receipt_id}", f"{row.hold} {row.action}{by_suffix(by)}")
    return row


def view(row: ManagedHoldResolution, receipt: ManagedImportReceipt) -> dict[str, object]:
    return {"id": row.id, "receipt_id": row.receipt_id, "hold": row.hold, "action": row.action, "offset_minutes": row.offset_minutes, "taken_local": row.taken_local,
            "state": row.state, "result": row.result, "decided_by_person_id": row.decided_by_person_id, "decided_at": row.decided_at, "applied_at": row.applied_at,
            "undone_at": row.undone_at, "can_undo": undoable(receipt, row)}


def attach(opened: Session, found: list[dict[str, object]], now: float) -> None:
    ids = [int(str(row["id"])) for row in found]
    resolution = ManagedHoldResolution
    candidates = (select(resolution).where(resolution.receipt_id.in_(ids), or_(resolution.state.in_(OPEN), resolution.result.in_(POST_UPLOAD_FAILURES)))
                  .order_by(resolution.id))
    rows = {row.receipt_id: row for row in opened.scalars(candidates)}
    google = [int(str(row["id"])) for row in found if "use_google" in cast(list[str], row["actions"])]
    receipts = {receipt.id: receipt for receipt in opened.execute(select(ManagedImportReceipt).where(ManagedImportReceipt.id.in_({*rows, *google}))).scalars()}
    for row in found:
        number = int(str(row["id"]))
        if number in google and place_offset(receipts[number], cast(float, google_instant(receipts[number], now))) not in (None, GOOGLE_OFFSET):
            row["actions"] = [action for action in cast(list[str], row["actions"]) if action != "use_google"]
        row["resolution"] = view(rows[number], receipts[number]) if number in rows else None

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Final

from sqlalchemy import ColumnElement, and_, exists, or_, select
from sqlalchemy.orm import Session

from darkroom.domain import backfill, dedupe, events, hold_resolutions, managed_ingest, media, pixel_folder, run_requests, takeout_copies, xmp
from darkroom.storage import db, paths
from darkroom.storage.models import ManagedBackfillDecision, ManagedBackfillItem, MediaItem, Person, RunRequest
from darkroom.storage.paths import Photos

LEAVE_OUT: Final = "leave_out"
LEFT_OUT_EVENT: Final = "backfill_left_out"
UNDONE_EVENT: Final = "backfill_left_out_undone"
NOT_OFFERED: Final = "This photo can't be left out of Immich: that is offered only for a photo that needs you for a reason Darkroom does not retry."
RUNNING: Final = "Darkroom is checking this photo again now. Wait for that run to finish, then decide."
MAY_BE_SENT: Final = "This photo may already be in Immich, so it can't be left out."
NOT_LEFT_OUT: Final = "This photo is not left out of Immich, so there is nothing to undo."
SEND_AS_IS: Final = "send_as_is"
CAPTURE_TIME: Final = backfill.OWNER_TIME
SAFE_NAME: Final = backfill.OWNER_NAME
OFFERED_FOR: Final = {SEND_AS_IS: "changed", CAPTURE_TIME: "unreadable", SAFE_NAME: "name_refused"}
SENT_EVENT: Final = "backfill_send_as_is"
TIME_EVENT: Final = "backfill_capture_time"
NAME_EVENT: Final = "backfill_safe_name"
NOT_SENDABLE: Final = "This is offered only for a single photo from Google Takeout that needs you for that reason."
LIVE: Final = "This photo is half of a Live Photo, so Darkroom does not send it on its own."
GONE: Final = "The file is not in the folder now, so there is nothing to send. Put it back, then check again."
EMPTY: Final = "The file in the folder is empty, so there is nothing to send."
SAME: Final = "The file has the bytes Darkroom recorded again, so Check again sends it as it was."
MOVED: Final = "The file or its record changed while Darkroom read it. Try again."
REMOVING: Final = "Darkroom is removing a copy of this photo now. Wait for that to finish, then decide."
NO_SAFE_NAME: Final = "Darkroom can't make a safe name for this file: its name has no suffix Immich takes."
CHOSEN: Final = "You already chose this for the photo. Check again sends it."
UNSAFE: Final = re.compile("[\r\n\x00/\\\\\ud800-\udfff]")
SUFFIX: Final = re.compile(r"[A-Za-z0-9]{1,10}")
STEM_LIMIT: Final = 200
STAND_IN: Final = "photo"


class NoSuchItem(LookupError):
    pass


class Conflict(Exception):
    pass


def subject_of(row_id: int) -> str:
    return f"backfill {row_id}"


@dataclass(frozen=True)
class Seen:
    path: str
    recorded_sha1: str
    recorded_bytes: int
    sha1: str
    bytes: int


def open_decision(opened: Session, row_id: int) -> ManagedBackfillDecision | None:
    return opened.scalars(select(ManagedBackfillDecision).where(ManagedBackfillDecision.backfill_item_id == row_id, ManagedBackfillDecision.undone_at.is_(None),
                                                                ManagedBackfillDecision.action == LEAVE_OUT)
                          .execution_options(populate_existing=True)).one_or_none()


def of_item(opened: Session, row_id: int) -> list[ManagedBackfillDecision]:
    return list(opened.scalars(select(ManagedBackfillDecision).where(ManagedBackfillDecision.backfill_item_id == row_id).order_by(ManagedBackfillDecision.id)))


def view(row: ManagedBackfillDecision) -> dict[str, object]:
    return {"id": row.id, "action": row.action, "prior_reason": row.prior_reason, "decided_by": row.decided_by_person_id, "decided_at": row.decided_at,
            "undone_at": row.undone_at, "undone_by": row.undone_by_person_id, "sha1": row.sha1, "prior_sha1": row.prior_sha1, "offset_minutes": row.offset_minutes,
            "taken_local": row.taken_local, "upload_name": row.upload_name}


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


def safe_name(name: str) -> str | None:
    stem, dot, suffix = name.rpartition(".")
    if not dot or SUFFIX.fullmatch(suffix) is None:
        return None
    cleaned = "".join("_" if UNSAFE.match(char) or not char.isprintable() else char for char in stem)[:STEM_LIMIT].strip()
    found = f"{cleaned or STAND_IN}.{suffix}"
    return found if managed_ingest.nameable(found) else None


def chosen() -> ColumnElement[bool]:
    decision = ManagedBackfillDecision
    unchecked = and_(decision.sha1 == MediaItem.sha1, decision.decided_at >= ManagedBackfillItem.checked_at)
    same = or_(and_(decision.action == SAFE_NAME, ManagedBackfillItem.reason == OFFERED_FOR[SAFE_NAME]),
               and_(decision.action == SEND_AS_IS, ManagedBackfillItem.reason == OFFERED_FOR[SEND_AS_IS], unchecked))
    return exists(select(decision.id).where(decision.backfill_item_id == ManagedBackfillItem.id, decision.undone_at.is_(None), same))


def sendable(source: str | None, motion: str | None, path: str | None, action: str, already: bool = False, removing: bool = False, alone: bool = True) -> bool:
    if source != "takeout" or motion is not None or path is None or not alone or (already and action != CAPTURE_TIME) or (removing and action == SEND_AS_IS):
        return False
    return action != SAFE_NAME or safe_name(PurePosixPath(path).name) is not None


def alone_of(opened: Session, row_ids: list[int]) -> set[int]:
    if not row_ids:
        return set()
    rows = opened.execute(select(ManagedBackfillItem.id, Person, MediaItem).join(Person, Person.id == ManagedBackfillItem.person_id)
                          .join(MediaItem, MediaItem.id == ManagedBackfillItem.item_id)
                          .where(ManagedBackfillItem.id.in_(sorted(set(row_ids))))).all()
    placed = [(row_id, person, item) for row_id, person, item in rows if item.source == "takeout" and item.path.startswith(f"{person.slug}/google-only/")]
    live = backfill.live_of(opened, [(person, item) for _row, person, item in placed])
    return {row_id for row_id, _person, item in placed if item.id not in live}


def chosen_for(opened: Session, row_id: int) -> bool:
    found = select(ManagedBackfillItem.id).join(MediaItem, MediaItem.id == ManagedBackfillItem.item_id).where(ManagedBackfillItem.id == row_id, chosen())
    return opened.execute(found.limit(1)).first() is not None


def offered(opened: Session, row_id: int, action: str) -> tuple[ManagedBackfillItem, MediaItem, Person]:
    row = item_of(opened, row_id)
    if row.outcome != "exception" or row.reason != OFFERED_FOR[action]:
        raise Conflict(NOT_SENDABLE)
    item, person = opened.get(MediaItem, row.item_id, populate_existing=True), opened.get(Person, row.person_id)
    if item is None or person is None or item.source != "takeout" or not item.path.startswith(f"{person.slug}/google-only/") or row.motion is not None:
        raise Conflict(NOT_SENDABLE)
    if run_requests.open_one(opened, run_requests.BACKFILL, row_id) is not None:
        raise Conflict(RUNNING)
    if backfill.copied(opened, row.item_id):
        raise Conflict(MAY_BE_SENT)
    if backfill.live_half(opened, person, item):
        raise Conflict(LIVE)
    if action != CAPTURE_TIME and chosen_for(opened, row_id):
        raise Conflict(CHOSEN)
    return row, item, person


Decided = tuple[ManagedBackfillDecision, RunRequest]


def decide(opened: Session, row: ManagedBackfillItem, decision: ManagedBackfillDecision, person_id: int | None, now: float) -> Decided:
    decision.backfill_item_id, decision.prior_reason, decision.prior_since = row.id, str(row.reason), row.since
    decision.decided_by_person_id, decision.decided_at = person_id, now
    opened.add(decision)
    run, _ = run_requests.queue(opened, run_requests.BACKFILL, row.id, person_id, now)
    opened.flush()
    return decision, run


def file_now(opened: Session, photos: Photos, row_id: int) -> Seen:
    row = item_of(opened, row_id)
    item, person = opened.get(MediaItem, row.item_id), opened.get(Person, row.person_id)
    if item is None or person is None:
        raise NoSuchItem(row_id)
    if item.source != "takeout" or not item.path.startswith(f"{person.slug}/google-only/") or row.outcome != "exception" or row.reason != OFFERED_FOR[SEND_AS_IS]:
        raise Conflict(NOT_SENDABLE)
    if run_requests.open_one(opened, run_requests.BACKFILL, row_id) is not None:
        raise Conflict(RUNNING)
    try:
        with paths.open_library_file(photos, person.slug, item.path) as handle:
            size = os.fstat(handle.fileno()).st_size
            sha1 = backfill.sha1_of(handle)
    except (ValueError, OSError) as error:
        raise Conflict(GONE) from error
    if size <= 0:
        raise Conflict(EMPTY)
    if sha1 == item.sha1 and size == item.bytes:
        raise Conflict(SAME)
    return Seen(item.path, item.sha1, item.bytes, sha1, size)


def send_as_is(opened: Session, row_id: int, seen: Seen, person_id: int | None, now: float) -> Decided:
    db.write_lock(opened)
    row, item, _person = offered(opened, row_id, SEND_AS_IS)
    if (item.path, item.sha1, item.bytes) != (seen.path, seen.recorded_sha1, seen.recorded_bytes):
        raise Conflict(MOVED)
    if takeout_copies.removing(opened, [item.id]):
        raise Conflict(REMOVING)
    decided = decide(opened, row, ManagedBackfillDecision(action=SEND_AS_IS, prior_sha1=item.sha1, prior_bytes=item.bytes, sha1=seen.sha1, bytes=seen.bytes),
                      person_id, now)
    dedupe.forget_confirmation(opened, item)
    item.sha1, item.bytes, item.indexed_at = seen.sha1, seen.bytes, now
    pixel_folder.requeue_new_contents(opened, item, now)
    events.record(opened, now, SENT_EVENT, subject_of(row.id), "Its owner chose to send the file as it is now; Darkroom recorded its new checksum and checks it again.")
    opened.flush()
    return decided


def time_values(item: MediaItem, offset_minutes: object, taken_local: object, now: float) -> tuple[int, str]:
    offset = hold_resolutions.offset_of(offset_minutes)
    wall = hold_resolutions.local_of(taken_local)
    instant = media.utc_or_none(wall, offset)
    if instant is None or instant > now + hold_resolutions.DAY_SECONDS:
        raise hold_resolutions.Refused(hold_resolutions.BAD_TIME)
    google = xmp.GoogleMetadata.of(item.sidecar_json)
    if media.wall_clock_at(instant, google.lat, google.lon)[1] not in (None, offset):
        raise hold_resolutions.Refused(hold_resolutions.PLACE)
    return offset, wall.isoformat(timespec="seconds")


def capture_time(opened: Session, row_id: int, offset_minutes: object, taken_local: object, person_id: int | None, now: float) -> Decided:
    db.write_lock(opened)
    row, item, _person = offered(opened, row_id, CAPTURE_TIME)
    offset, local = time_values(item, offset_minutes, taken_local, now)
    decided = decide(opened, row, ManagedBackfillDecision(action=CAPTURE_TIME, offset_minutes=offset, taken_local=local), person_id, now)
    events.record(opened, now, TIME_EVENT, subject_of(row.id), f"Its owner supplied the capture time, with offset {xmp.offset_text(offset)}; Darkroom sends it as XMP.")
    opened.flush()
    return decided


def safe_name_for(opened: Session, row_id: int, person_id: int | None, now: float) -> Decided:
    db.write_lock(opened)
    row, item, _person = offered(opened, row_id, SAFE_NAME)
    name = safe_name(PurePosixPath(item.path).name)
    if name is None:
        raise Conflict(NO_SAFE_NAME)
    decided = decide(opened, row, ManagedBackfillDecision(action=SAFE_NAME, upload_name=name), person_id, now)
    events.record(opened, now, NAME_EVENT, subject_of(row.id), "Its owner chose to send it under a safe name; the file in the folder keeps its name.")
    opened.flush()
    return decided

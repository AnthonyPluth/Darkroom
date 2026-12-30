from __future__ import annotations

import os
from collections.abc import Collection
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Final, NamedTuple

from sqlalchemy import ColumnElement, and_, exists, or_, select
from sqlalchemy.orm import Session

from darkroom.domain import (accounts, backfill, backfill_live, dedupe, events, hold_resolutions, managed_compound, media, pixel_folder,
                             run_requests, takeout_copies, transfer_ledger, xmp)
from darkroom.providers import exiftool
from darkroom.storage import db, paths
from darkroom.storage.models import (DedupeDecision, Export, GoogleAccount, ManagedBackfillDecision, ManagedBackfillItem, ManagedCompound,
                                     ManagedCompoundMember, ManagedImportIntent, MediaItem, Person, RunRequest, known_contents, made_for)
from darkroom.storage.paths import Photos

LEAVE_OUT: Final = "leave_out"
LEFT_OUT_EVENT: Final = "backfill_left_out"
UNDONE_EVENT: Final = "backfill_left_out_undone"
NOT_OFFERED: Final = "This photo can't be left out of Immich: that is offered only for a photo that needs you for a reason Darkroom does not retry."
RUNNING: Final = "Darkroom is checking this photo again now. Wait for that run to finish, then decide."
MAY_BE_SENT: Final = backfill.MAY_BE_SENT
NOT_LEFT_OUT: Final = "This photo is not left out of Immich, so there is nothing to undo."
SEND_AS_IS: Final = backfill.OWNER_AS_IS
CAPTURE_TIME: Final = backfill.OWNER_TIME
SAFE_NAME: Final = backfill.OWNER_NAME
OFFERED_FOR: Final = {SEND_AS_IS: "changed", CAPTURE_TIME: "unreadable", SAFE_NAME: "name_refused"}
SENT_EVENT: Final = "backfill_send_as_is"
TIME_EVENT: Final = "backfill_capture_time"
NAME_EVENT: Final = backfill.SAFE_NAME_EVENT[0]
NOT_SENDABLE: Final = "This is offered only for a single photo from Google Takeout that needs you for that reason."
LIVE: Final = "This photo is half of a Live Photo, so Darkroom does not send it on its own."
GONE: Final = "The file is not in the folder now, so there is nothing to send. Put it back, then check again."
EMPTY: Final = "The file in the folder is empty, so there is nothing to send."
SAME: Final = "The file has the bytes Darkroom recorded again, so Check again sends it as it was."
HALF_GONE: Final = "One half of this Live Photo is not in the folder now, so there is nothing to send. Put it back, then check again."
HALF_EMPTY: Final = "One half of this Live Photo is empty in the folder, so there is nothing to send."
HALF_UNREADABLE: Final = "Darkroom can't read the two files as a photo and its video now, so it can't send them as they are."
OWN_MOTION: Final = "The photo holds a motion video of its own now, so Darkroom can't send the two files as one Live Photo."
MOVED: Final = "The file or its record changed while Darkroom read it. Try again."
REMOVING: Final = backfill.REMOVING
NO_SAFE_NAME: Final = "Darkroom can't make a safe name for this file: its name has no suffix Immich takes."
CHOSEN: Final = "You already chose this for the photo. Check again sends it."
COMPANION: Final = backfill.OWNER_COMPANION
SPLIT: Final = "split"
HALF_ALONE: Final = backfill.OWNER_HALF_ALONE
ACCEPT_PARTS: Final = "accept_parts"
NEW_LIVE: Final = backfill.OWNER_NEW_LIVE
LIVE_FOR: Final = {COMPANION: "live_ambiguous", SPLIT: "live_ambiguous", HALF_ALONE: "live_partial", ACCEPT_PARTS: "compound_conflict",
                   NEW_LIVE: "compound_conflict"}
LIVE_EVENTS: Final = {
    COMPANION: ("backfill_companion", "Its owner chose its companion; Darkroom sends the two as one Live Photo."),
    SPLIT: ("backfill_split", "Its owner chose to send the still and the video as separate items."),
    HALF_ALONE: backfill.HALF_ALONE_EVENT,
    ACCEPT_PARTS: ("backfill_accept_parts", "Its owner accepted Immich's parts as they are; Darkroom links, hides and changes nothing in Immich."),
    NEW_LIVE: ("backfill_new_live", "Its owner chose to send the pair as a new Live Photo; Darkroom checks Immich again before it sends anything."),
}
NOT_LIVE: Final = "This is offered only for a photo from Google Takeout that needs you for that Live Photo reason."
LIVE_CHOSEN: Final = "You already chose how to send this Live Photo. Check again sends it that way."
NOT_A_CANDIDATE: Final = "That photo can't be this one's companion: choose a still or a video from the same folder and export that also needs you."
NO_PAIR_HELD: Final = "Darkroom holds no Live Photo of this pair to send again, so there is nothing to send as a new Live Photo."
SEND_NEW: Final = "send_new"
SEND_TO_IMMICH: Final = "send_to_immich"
SOURCE_ACCOUNT: Final = backfill.OWNER_ACCOUNT
OFF_PIXELS: Final = backfill.OWNER_OFF_PIXELS
RETRY_PIXELS: Final = backfill.OWNER_RETRY_PIXELS
SEND_ALONE: Final = backfill.OWNER_SEND_ALONE
RETRY_IMPORT: Final = "retry_import"
CHECK_AGAIN: Final = "check_again"
MORE_FOR: Final = {SEND_NEW: "unusable", SEND_TO_IMMICH: "not_in_immich", SOURCE_ACCOUNT: "no_source_account", OFF_PIXELS: "no_source_account",
                   RETRY_PIXELS: "pixel_refused", SEND_ALONE: "export_unfinished"}
MAPPED_FOR: Final = (SOURCE_ACCOUNT, OFF_PIXELS, RETRY_PIXELS)
MORE_EVENTS: Final = {
    SEND_NEW: ("backfill_send_new", "Its owner chose to send a new copy to this person's library; Darkroom sends it only where Immich holds no usable copy of "
                                    "these bytes for this person."),
    SEND_TO_IMMICH: ("backfill_send_to_immich", "Its owner chose to send it to Immich; Darkroom sends it only where Immich holds no copy of these bytes for this person."),
    SOURCE_ACCOUNT: backfill.ACCOUNT_EVENT,
    OFF_PIXELS: ("backfill_off_pixels", "Its owner chose to leave it off the Pixels; Immich keeps its copy."),
    RETRY_PIXELS: ("backfill_retry_pixels", "Its owner asked Darkroom to move its Pixel copies to the Immich original again."),
    SEND_ALONE: ("backfill_send_alone", "Its owner chose to send it without its companions; Darkroom sends it as a single photo."),
}
NOT_MORE: Final = "This is offered only for a photo that needs you for that reason."
NOT_SINGLE: Final = backfill.NOT_SINGLE
NOT_EXPIRED: Final = backfill.NOT_EXPIRED
NO_ACCOUNT: Final = "That Google account doesn't serve this person: choose one of the accounts listed for the photo."
HELD_TWICE: Final = backfill.HELD_TWICE
IN_IMMICH: Final = backfill.IN_IMMICH
OFF_TEXT: Final = "Immich holds this photo, and you chose to leave it off the Pixels."
safe_name: Final = backfill.safe_name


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
    partner: Seen | None = None

    def recorded_as(self, item: MediaItem) -> bool:
        return (self.path, self.recorded_sha1, self.recorded_bytes) == (item.path, item.sha1, item.bytes)

    def changed(self) -> bool:
        return (self.sha1, self.bytes) != (self.recorded_sha1, self.recorded_bytes)


def open_decision(opened: Session, row_id: int) -> ManagedBackfillDecision | None:
    return opened.scalars(select(ManagedBackfillDecision).where(ManagedBackfillDecision.backfill_item_id == row_id, ManagedBackfillDecision.undone_at.is_(None),
                                                                ManagedBackfillDecision.action == LEAVE_OUT)
                          .execution_options(populate_existing=True)).one_or_none()


def of_item(opened: Session, row_id: int) -> list[ManagedBackfillDecision]:
    return list(opened.scalars(select(ManagedBackfillDecision).where(ManagedBackfillDecision.backfill_item_id == row_id).order_by(ManagedBackfillDecision.id)))


def view(row: ManagedBackfillDecision) -> dict[str, object]:
    return {"id": row.id, "action": row.action, "prior_reason": row.prior_reason, "decided_by": row.decided_by_person_id, "decided_at": row.decided_at,
            "undone_at": row.undone_at, "undone_by": row.undone_by_person_id, "sha1": row.sha1, "prior_sha1": row.prior_sha1, "offset_minutes": row.offset_minutes,
            "taken_local": row.taken_local, "upload_name": row.upload_name, "companion_id": row.companion_id, "account_id": row.account_id}


def item_of(opened: Session, row_id: int) -> ManagedBackfillItem:
    row = opened.get(ManagedBackfillItem, row_id, populate_existing=True)
    if row is None:
        raise NoSuchItem(row_id)
    return row


def leave_out(opened: Session, row_id: int, person_id: int | None, now: float) -> ManagedBackfillDecision:
    db.write_lock(opened)
    row = item_of(opened, row_id)
    reason = row.reason
    if row.outcome != "exception" or reason is None or reason not in backfill.LEAVE_OUT or backfill.retried_of(opened, [row.id]):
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


class Half(NamedTuple):
    row: ManagedBackfillItem
    item: MediaItem
    person: Person


@dataclass(frozen=True)
class Whole:
    still: Half
    video: Half
    refusal: str | None

    @property
    def halves(self) -> tuple[Half, Half]:
        return self.still, self.video


def changed_takeouts(opened: Session, asked: ColumnElement[bool]) -> list[Half]:
    row = ManagedBackfillItem
    found = opened.execute(select(row, MediaItem, Person).join(MediaItem, MediaItem.id == row.item_id).join(Person, Person.id == row.person_id)
                           .where(asked, row.outcome == "exception", row.reason == OFFERED_FOR[SEND_AS_IS], row.motion.is_(None), MediaItem.source == "takeout",
                                  MediaItem.person_id == row.person_id, known_contents(), ~transfer_ledger.moved(row.person_id))
                           .order_by(row.id).execution_options(populate_existing=True)).all()
    return [Half(held, item, person) for held, item, person in found if backfill.placed(person, item)]


def wholes_of(opened: Session, row_ids: Collection[int]) -> dict[int, Whole]:
    asked = changed_takeouts(opened, ManagedBackfillItem.id.in_(sorted(set(row_ids)))) if row_ids else []
    people: dict[int, list[Half]] = {}
    for half in asked:
        people.setdefault(half.person.id, []).append(half)
    records: dict[backfill_live.Pair, backfill.PairRecord] = {}
    for mine in people.values():
        person = mine[0].person
        records |= backfill.pair_records(opened, person, set(backfill.pairs_of(opened, person, [half.item for half in mine]).values()))
    if not records:
        return {}
    halves = {half.item.id: half for half in changed_takeouts(opened, ManagedBackfillItem.item_id.in_(sorted({item for pair in records for item in pair.items})))}
    wholes = {pair: (halves[pair.still], halves[pair.video]) for pair, record in records.items() if halves.keys() >= set(pair.items) and record.stands(pair)}
    rows, items = [half.row.id for half in halves.values()], list(halves)
    running, removing = running_of(opened, rows), takeout_copies.removing(opened, items)
    copied = backfill.copied_of(opened, items, {number for record in records.values() if record.unsent() for number in record.receipt_ids()})
    waiting = set(opened.scalars(select(ManagedBackfillItem.id).join(MediaItem, MediaItem.id == ManagedBackfillItem.item_id)
                                 .where(ManagedBackfillItem.id.in_(rows), chosen())))
    result: dict[int, Whole] = {}
    for pair, (still, video) in wholes.items():
        mine_rows = {still.row.id, video.row.id}
        refusal = (RUNNING if mine_rows & running else MAY_BE_SENT if not records[pair].unsent() or copied & set(pair.items) else CHOSEN if mine_rows & waiting
                   else REMOVING if removing & set(pair.items) else None)
        result |= dict.fromkeys(mine_rows, Whole(still, video, refusal))
    return {number: whole for number, whole in result.items() if number in set(row_ids)}


def whole_of(opened: Session, row_id: int) -> Whole | None:
    return wholes_of(opened, [row_id]).get(row_id)


Decided = tuple[ManagedBackfillDecision, RunRequest]


def stamped(opened: Session, row: ManagedBackfillItem, decision: ManagedBackfillDecision, person_id: int | None, now: float) -> ManagedBackfillDecision:
    decision.backfill_item_id, decision.prior_reason, decision.prior_since = row.id, str(row.reason), row.since
    decision.decided_by_person_id, decision.decided_at = person_id, now
    opened.add(decision)
    return decision


def decide(opened: Session, row: ManagedBackfillItem, decision: ManagedBackfillDecision, person_id: int | None, now: float) -> Decided:
    stamped(opened, row, decision, person_id, now)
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
    if (whole := whole_of(opened, row_id)) is not None:
        return halves_now(photos, whole, row_id)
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


def half_now(photos: Photos, half: Half) -> tuple[Seen, dict[str, object] | None]:
    item = half.item
    try:
        with paths.open_library_file(photos, half.person.slug, item.path) as handle:
            size = os.fstat(handle.fileno()).st_size
            sha1 = backfill.sha1_of(handle)
            pinned = paths.OPEN_FILES / str(handle.fileno())
            try:
                tags = exiftool.read([pinned]).get(pinned) if size > 0 else None
            except (exiftool.Missing, exiftool.Unreadable):
                tags = None
    except (ValueError, OSError) as error:
        raise Conflict(HALF_GONE) from error
    if size <= 0:
        raise Conflict(HALF_EMPTY)
    return Seen(item.path, item.sha1, item.bytes, sha1, size), tags


def halves_now(photos: Photos, whole: Whole, row_id: int) -> Seen:
    if whole.refusal is not None:
        raise Conflict(whole.refusal)
    (still, still_tags), (video, video_tags) = (half_now(photos, half) for half in whole.halves)
    if not still.changed() and not video.changed():
        raise Conflict(SAME)
    for tags, kind in ((still_tags, "image/"), (video_tags, "video/")):
        if tags is None or "Error" in tags or not str(tags.get("File:MIMEType", "")).startswith(kind):
            raise Conflict(HALF_UNREADABLE)
    if managed_compound.embedded_motion(still_tags or {}):
        raise Conflict(OWN_MOTION)
    mine, other = (still, video) if whole.still.row.id == row_id else (video, still)
    return replace(mine, partner=other)


def as_is(seen: Seen) -> ManagedBackfillDecision:
    return ManagedBackfillDecision(action=SEND_AS_IS, prior_sha1=seen.recorded_sha1, prior_bytes=seen.recorded_bytes, sha1=seen.sha1, bytes=seen.bytes)


def send_both_as_is(opened: Session, whole: Whole, row_id: int, seen: Seen, person_id: int | None, now: float) -> Decided:
    if whole.refusal is not None:
        raise Conflict(whole.refusal)
    mine, other = whole.halves if whole.still.row.id == row_id else whole.halves[::-1]
    if seen.partner is None or not seen.recorded_as(mine.item) or not seen.partner.recorded_as(other.item):
        raise Conflict(MOVED)
    decided = decide(opened, mine.row, as_is(seen), person_id, now)
    stamped(opened, other.row, as_is(seen.partner), person_id, now)
    for half, found in ((mine, seen), (other, seen.partner)):
        if found.changed():
            take_contents(opened, half.row, half.item, found, now)
    opened.flush()
    return decided


def send_as_is(opened: Session, row_id: int, seen: Seen, person_id: int | None, now: float) -> Decided:
    db.write_lock(opened)
    if (whole := whole_of(opened, row_id)) is not None:
        return send_both_as_is(opened, whole, row_id, seen, person_id, now)
    row, item, _person = offered(opened, row_id, SEND_AS_IS)
    if seen.partner is not None or not seen.recorded_as(item):
        raise Conflict(MOVED)
    if takeout_copies.removing(opened, [item.id]):
        raise Conflict(REMOVING)
    decided = decide(opened, row, as_is(seen), person_id, now)
    take_contents(opened, row, item, seen, now)
    opened.flush()
    return decided


def take_contents(opened: Session, row: ManagedBackfillItem, item: MediaItem, seen: Seen, now: float) -> None:
    dedupe.forget_confirmation(opened, item)
    item.sha1, item.bytes, item.indexed_at = seen.sha1, seen.bytes, now
    pixel_folder.requeue_new_contents(opened, item, now)
    events.record(opened, now, SENT_EVENT, subject_of(row.id), "Its owner chose to send the file as it is now; Darkroom recorded its new checksum and checks it again.")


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
    events.record(opened, now, NAME_EVENT, subject_of(row.id), backfill.SAFE_NAME_EVENT[1])
    opened.flush()
    return decided


def live_offered(opened: Session, row_id: int, action: str) -> tuple[ManagedBackfillItem, MediaItem, Person]:
    row = item_of(opened, row_id)
    if row.outcome != "exception" or row.reason != LIVE_FOR[action]:
        raise Conflict(NOT_LIVE)
    item, person = opened.get(MediaItem, row.item_id, populate_existing=True), opened.get(Person, row.person_id)
    if item is None or person is None or item.source != "takeout" or not item.path.startswith(f"{person.slug}/google-only/") or row.motion is not None:
        raise Conflict(NOT_LIVE)
    if run_requests.open_one(opened, run_requests.BACKFILL, row_id) is not None:
        raise Conflict(RUNNING)
    if takeout_copies.removing(opened, [item.id]):
        raise Conflict(REMOVING)
    choice = backfill.live_choices(opened, [item.id]).get(item.id)
    if choice is not None and (choice.action in backfill.OWNER_ALONE or action in (COMPANION, SPLIT)):
        raise Conflict(LIVE_CHOSEN)
    return row, item, person


def side_of(path: str) -> str | None:
    found = PurePosixPath(path)
    return "still" if backfill.is_still(found) else "video" if backfill.is_video(found) else None


def takeout_sources(opened: Session, item_ids: Collection[int]) -> dict[int, set[tuple[int, PurePosixPath]]]:
    decision = DedupeDecision
    found: dict[int, set[tuple[int, PurePosixPath]]] = {}
    for item_id, export_id, source in opened.execute(select(decision.takeout_item_id, decision.export_id, decision.source_path)
                                                     .where(decision.takeout_item_id.in_(sorted(item_ids)), decision.source_path.is_not(None),
                                                            decision.reversed_at.is_(None))):
        if item_id is not None:
            found.setdefault(item_id, set()).add((export_id, PurePosixPath(str(source))))
    return found


def one_group(mine: set[tuple[int, PurePosixPath]], theirs: set[tuple[int, PurePosixPath]]) -> bool:
    return any(export_id == other_export and backfill.named_together(source, other) for export_id, source in mine for other_export, other in theirs)


Pairing = tuple[ManagedBackfillItem, MediaItem]


def candidates_of(opened: Session, asked: list[Pairing]) -> dict[int, list[Pairing]]:
    asked = [(row, item) for row, item in asked if side_of(item.path) is not None and item.export_id is not None]
    if not asked:
        return {}
    found = opened.execute(select(ManagedBackfillItem, MediaItem).join(MediaItem, MediaItem.id == ManagedBackfillItem.item_id)
                           .where(ManagedBackfillItem.person_id.in_({row.person_id for row, _ in asked}), ManagedBackfillItem.outcome == "exception",
                                  ManagedBackfillItem.reason == LIVE_FOR[COMPANION], ManagedBackfillItem.motion.is_(None), MediaItem.source == "takeout",
                                  MediaItem.person_id == ManagedBackfillItem.person_id, MediaItem.export_id.in_({item.export_id for _, item in asked}),
                                  ~transfer_ledger.moved(ManagedBackfillItem.person_id))
                           .order_by(MediaItem.path, MediaItem.id)).all()
    others = [(other_row, other) for other_row, other in found if side_of(other.path) is not None]
    wanted = {item.id for _, item in asked} | {other.id for _, other in others}
    sources = takeout_sources(opened, wanted)
    chosen = backfill.live_choices(opened, [other.id for _, other in others])
    copied = backfill.copied_of(opened, [other.id for _, other in others]) | takeout_copies.removing(opened, [other.id for _, other in others])
    running = running_of(opened, [other_row.id for other_row, _ in others])
    result: dict[int, list[Pairing]] = {}
    for row, item in asked:
        side, mine = side_of(item.path), {source for source in sources.get(item.id, set()) if source[0] == item.export_id}
        result[row.id] = [(other_row, other) for other_row, other in others
                          if other_row.id != row.id and other_row.person_id == row.person_id and other.export_id == item.export_id
                          and side is not None and side_of(other.path) == backfill.OTHER[side] and one_group(mine, sources.get(other.id, set()))
                          and other.id not in chosen and other.id not in copied and other_row.id not in running]
    return result


def running_of(opened: Session, row_ids: Collection[int]) -> set[int]:
    if not row_ids:
        return set()
    return set(opened.scalars(select(RunRequest.item_id).where(RunRequest.kind == run_requests.BACKFILL, RunRequest.item_id.in_(sorted(set(row_ids))),
                                                               RunRequest.state.in_(run_requests.OPEN))))


def candidates(opened: Session, row: ManagedBackfillItem, item: MediaItem) -> list[Pairing]:
    return candidates_of(opened, [(row, item)]).get(row.id, [])


def companions_of(opened: Session, row_id: int) -> list[dict[str, object]]:
    if COMPANION not in live_offers(opened, row_id):
        return []
    row = item_of(opened, row_id)
    item = opened.get(MediaItem, row.item_id)
    if item is None:
        return []
    return [{"id": other_row.id, "name": PurePosixPath(other.path).name} for other_row, other in candidates(opened, row, item)]


def conflict_compound(opened: Session, person: Person, item: MediaItem) -> ManagedCompound | None:
    compound, member, intent = ManagedCompound, ManagedCompoundMember, ManagedImportIntent
    return opened.scalars(select(compound).join(member, member.compound_id == compound.id).join(intent, intent.id == compound.intent_id)
                          .where(intent.kind == backfill.KIND, intent.person_id == person.id, member.resource_key == f"{backfill.SOURCE}{item.id}",
                                 compound.compound_key.startswith(backfill_live.LIVE_KEY, autoescape=True))
                          .order_by(compound.id.desc()).limit(1).execution_options(populate_existing=True)).first()


def held_again(compound: ManagedCompound | None) -> bool:
    return compound is not None and compound.hold == managed_compound.CONFLICT and compound.committed_at is None


def conflict_partners(opened: Session, row: ManagedBackfillItem, item: MediaItem) -> list[ManagedBackfillItem]:
    return partners_of(opened, [(row, item)]).get(row.id, [])


def partners_of(opened: Session, asked: list[Pairing]) -> dict[int, list[ManagedBackfillItem]]:
    keys = {f"{backfill.SOURCE}{item.id}": row for row, item in asked}
    if not keys:
        return {}
    compound, member, intent = ManagedCompound, ManagedCompoundMember, ManagedImportIntent
    latest: dict[int, int] = {}
    for key, person_id, compound_id in opened.execute(select(member.resource_key, intent.person_id, compound.id).join(member, member.compound_id == compound.id)
                                                      .join(intent, intent.id == compound.intent_id)
                                                      .where(intent.kind == backfill.KIND, member.resource_key.in_(keys),
                                                             compound.compound_key.startswith(backfill_live.LIVE_KEY, autoescape=True))
                                                      .order_by(compound.id.desc())):
        if person_id == keys[key].person_id and keys[key].id not in latest:
            latest[keys[key].id] = compound_id
    members: dict[int, set[int]] = {}
    if latest:
        for compound_id, key in opened.execute(select(member.compound_id, member.resource_key).where(member.compound_id.in_(set(latest.values())))):
            if (number := backfill_live.item_id(key)) is not None:
                members.setdefault(compound_id, set()).add(number)
    items = {number for found in members.values() for number in found}
    receipts = {row.receipt_id for row, _ in asked if row.id not in latest and row.receipt_id is not None}
    found = opened.scalars(select(ManagedBackfillItem).where(or_(ManagedBackfillItem.item_id.in_(items), ManagedBackfillItem.receipt_id.in_(receipts)),
                                                             ManagedBackfillItem.outcome == "exception", ManagedBackfillItem.reason == LIVE_FOR[ACCEPT_PARTS])
                           .order_by(ManagedBackfillItem.id)).all()
    alone = {number for number, choice in backfill.live_choices(opened, [other.item_id for other in found]).items() if choice.action in backfill.OWNER_ALONE}
    result: dict[int, list[ManagedBackfillItem]] = {}
    for row, item in asked:
        mine = latest.get(row.id)
        result[row.id] = [other for other in found if other.id != row.id and other.person_id == row.person_id and other.item_id not in alone
                          and (other.item_id in members.get(mine, set()) and other.item_id != item.id if mine is not None
                               else row.receipt_id is not None and other.receipt_id == row.receipt_id)]
    return result


def partners_blocked(opened: Session, partners: list[ManagedBackfillItem]) -> str | None:
    if running_of(opened, [other.id for other in partners]):
        return RUNNING
    if takeout_copies.removing(opened, [other.item_id for other in partners]):
        return REMOVING
    return None


def held_compounds(opened: Session, asked: list[Pairing]) -> set[int]:
    keys = {f"{backfill.SOURCE}{item.id}": (row.id, row.person_id) for row, item in asked}
    if not keys:
        return set()
    compound, member, intent = ManagedCompound, ManagedCompoundMember, ManagedImportIntent
    latest: dict[int, ManagedCompound] = {}
    for key, person_id, found in opened.execute(select(member.resource_key, intent.person_id, compound).join(member, member.compound_id == compound.id)
                                                .join(intent, intent.id == compound.intent_id)
                                                .where(intent.kind == backfill.KIND, member.resource_key.in_(keys),
                                                       compound.compound_key.startswith(backfill_live.LIVE_KEY, autoescape=True))
                                                .order_by(compound.id.desc()).execution_options(populate_existing=True)):
        row_id, owner = keys[key]
        if person_id == owner and row_id not in latest:
            latest[row_id] = found
    return {row_id for row_id, found in latest.items() if held_again(found)}


def live_offers_of(opened: Session, row_ids: Collection[int]) -> dict[int, list[str]]:
    if not row_ids:
        return {}
    found = opened.execute(select(ManagedBackfillItem, MediaItem, Person.slug).join(MediaItem, MediaItem.id == ManagedBackfillItem.item_id)
                           .join(Person, Person.id == ManagedBackfillItem.person_id)
                           .where(ManagedBackfillItem.id.in_(sorted(row_ids)), ManagedBackfillItem.outcome == "exception",
                                  ManagedBackfillItem.reason.in_(set(LIVE_FOR.values())), ManagedBackfillItem.motion.is_(None), MediaItem.source == "takeout")).all()
    asked = [(row, item) for row, item, slug in found if item.path.startswith(f"{slug}/google-only/")]
    if not asked:
        return {}
    running = running_of(opened, [row.id for row, _ in asked])
    gone = takeout_copies.removing(opened, [item.id for _, item in asked])
    offers: dict[int, list[str]] = {row.id: [] for row, item in asked if row.id in running or item.id in gone}
    asked = [(row, item) for row, item in asked if row.id not in offers]
    choices = backfill.live_choices(opened, [item.id for _, item in asked])
    copied = backfill.copied_of(opened, [item.id for _, item in asked])
    open_choice = [(row, item) for row, item in asked if item.id not in choices]
    paired = candidates_of(opened, [(row, item) for row, item in open_choice if row.reason == LIVE_FOR[COMPANION] and item.id not in copied])
    conflicts = [(row, item) for row, item in asked if row.reason == LIVE_FOR[ACCEPT_PARTS]]
    held = held_compounds(opened, conflicts)
    partners = partners_of(opened, conflicts)
    every = [other for found in partners.values() for other in found]
    busy = running_of(opened, [other.id for other in every])
    removed = takeout_copies.removing(opened, [other.item_id for other in every])
    blocked = {row_id for row_id, found in partners.items() if any(other.id in busy or other.item_id in removed for other in found)}
    for row, item in asked:
        choice = choices.get(item.id)
        if choice is not None and choice.action in backfill.OWNER_ALONE:
            continue
        wanted = {COMPANION: bool(paired.get(row.id)),
                  SPLIT: choice is None and item.id not in copied,
                  HALF_ALONE: item.id not in copied,
                  ACCEPT_PARTS: row.id not in blocked,
                  NEW_LIVE: row.id in held and row.id not in blocked}
        offers[row.id] = [action for action, reason in LIVE_FOR.items() if row.reason == reason and wanted[action]]
    return offers


def live_offers(opened: Session, row_id: int) -> list[str]:
    return live_offers_of(opened, [row_id]).get(row_id, [])


def noted(opened: Session, row: ManagedBackfillItem, action: str, person_id: int | None, now: float, companion: int | None = None) -> ManagedBackfillDecision:
    decision = ManagedBackfillDecision(backfill_item_id=row.id, action=action, prior_reason=str(row.reason), prior_since=row.since, decided_by_person_id=person_id,
                                       decided_at=now, companion_id=companion)
    opened.add(decision)
    kind, text = LIVE_EVENTS[action]
    events.record(opened, now, kind, subject_of(row.id), text)
    return decision


def chosen_for_all(opened: Session, rows: list[ManagedBackfillItem], action: str, person_id: int | None, now: float) -> Decided:
    if (blocked := partners_blocked(opened, rows[1:])) is not None:
        raise Conflict(blocked)
    decisions = [noted(opened, other, action, person_id, now) for other in rows]
    runs = [run_requests.queue(opened, run_requests.BACKFILL, other.id, person_id, now)[0] for other in rows]
    opened.flush()
    return decisions[0], runs[0]


def companion(opened: Session, row_id: int, companion_id: int, person_id: int | None, now: float) -> Decided:
    db.write_lock(opened)
    row, item, _person = live_offered(opened, row_id, COMPANION)
    found = next(((other_row, other) for other_row, other in candidates(opened, row, item) if other_row.id == companion_id), None)
    if found is None:
        raise Conflict(NOT_A_CANDIDATE)
    other_row, other = found
    if backfill.copied(opened, item.id):
        raise Conflict(MAY_BE_SENT)
    if backfill.chosen_pair(item, other) is None:
        raise Conflict(NOT_A_CANDIDATE)
    decision = noted(opened, row, COMPANION, person_id, now, other_row.id)
    noted(opened, other_row, COMPANION, person_id, now, row.id)
    run, _ = run_requests.queue(opened, run_requests.BACKFILL, row.id, person_id, now)
    opened.flush()
    return decision, run


def split(opened: Session, row_id: int, person_id: int | None, now: float) -> Decided:
    db.write_lock(opened)
    row, item, _person = live_offered(opened, row_id, SPLIT)
    if backfill.copied(opened, item.id):
        raise Conflict(MAY_BE_SENT)
    return chosen_for_all(opened, [row, *(other_row for other_row, _ in candidates(opened, row, item))], SPLIT, person_id, now)


def half_alone(opened: Session, row_id: int, person_id: int | None, now: float) -> Decided:
    db.write_lock(opened)
    row, item, _person = live_offered(opened, row_id, HALF_ALONE)
    if backfill.copied(opened, item.id):
        raise Conflict(MAY_BE_SENT)
    return chosen_for_all(opened, [row], HALF_ALONE, person_id, now)


def accept_parts(opened: Session, row_id: int, person_id: int | None, now: float) -> Decided:
    db.write_lock(opened)
    row, item, _person = live_offered(opened, row_id, ACCEPT_PARTS)
    return chosen_for_all(opened, [row, *conflict_partners(opened, row, item)], ACCEPT_PARTS, person_id, now)


def new_live(opened: Session, row_id: int, person_id: int | None, now: float) -> Decided:
    db.write_lock(opened)
    row, item, person = live_offered(opened, row_id, NEW_LIVE)
    compound = conflict_compound(opened, person, item)
    if compound is None or not held_again(compound):
        raise Conflict(NO_PAIR_HELD)
    partners = conflict_partners(opened, row, item)
    if (blocked := partners_blocked(opened, partners)) is not None:
        raise Conflict(blocked)
    managed_compound.release_conflict(opened, compound.id)
    decision = noted(opened, row, NEW_LIVE, person_id, now)
    for other in partners:
        noted(opened, other, NEW_LIVE, person_id, now)
    run, _ = run_requests.queue(opened, run_requests.BACKFILL, row.id, person_id, now)
    opened.flush()
    return decision, run


def decided_of(opened: Session, item_ids: Collection[int]) -> dict[int, set[str]]:
    found: dict[int, set[str]] = {}
    if item_ids:
        for item_id, action in opened.execute(select(ManagedBackfillItem.item_id, ManagedBackfillDecision.action)
                                              .join(ManagedBackfillDecision, ManagedBackfillDecision.backfill_item_id == ManagedBackfillItem.id)
                                              .join(MediaItem, MediaItem.id == ManagedBackfillItem.item_id)
                                              .where(ManagedBackfillItem.item_id.in_(sorted(set(item_ids))), ManagedBackfillDecision.undone_at.is_(None),
                                                     made_for(MediaItem.sha1, MediaItem.bytes))):
            found.setdefault(item_id, set()).add(action)
    return found


@dataclass(frozen=True)
class More:
    refusals: dict[str, str | None]
    extra: list[str]

    def offers(self) -> list[str]:
        return [action for action, refusal in self.refusals.items() if refusal is None] + self.extra


def more_of(opened: Session, row_ids: Collection[int]) -> dict[int, More]:
    if not row_ids:
        return {}
    found = opened.execute(select(ManagedBackfillItem, MediaItem, Person).join(MediaItem, MediaItem.id == ManagedBackfillItem.item_id)
                           .join(Person, Person.id == ManagedBackfillItem.person_id)
                           .where(ManagedBackfillItem.id.in_(sorted(set(row_ids))), ManagedBackfillItem.reason.in_(set(MORE_FOR.values())))
                           .order_by(ManagedBackfillItem.id).execution_options(populate_existing=True)).all()
    if not found:
        return {}
    items = [item.id for _row, item, _person in found]
    running = running_of(opened, [row.id for row, _item, _person in found])
    decided = decided_of(opened, items)
    facts = backfill.send_facts(opened, [(row, item, person) for row, item, person in found if row.reason in (MORE_FOR[SEND_NEW], MORE_FOR[SEND_TO_IMMICH],
                                                                                                           MORE_FOR[SEND_ALONE])])
    gone = takeout_copies.removing(opened, items)
    copied = backfill.copied_of(opened, items)
    exports = {item.export_id for row, item, _person in found if item.export_id is not None and row.reason == MORE_FOR[SEND_ALONE]}
    status = dict(opened.execute(select(Export.id, Export.status).where(Export.id.in_(sorted(exports)))).all()) if exports else {}
    serving = {person_id: bool(accounts.accounts_serving(opened, person_id)) for person_id in {person.id for row, _item, person in found if row.reason == MORE_FOR[SOURCE_ACCOUNT]}}

    def refusal(row: ManagedBackfillItem, item: MediaItem, person: Person, action: str) -> str | None:
        if row.outcome != ("mapped" if action in MAPPED_FOR else "exception"):
            return NOT_MORE
        if row.id in running:
            return RUNNING
        if item.id in gone:
            return REMOVING
        if action in MAPPED_FOR:
            if OFF_PIXELS in decided.get(item.id, set()):
                return NOT_MORE
            return NO_ACCOUNT if action == SOURCE_ACCOUNT and not serving.get(person.id) else None
        return backfill.send_refusal(action, row, item, person, facts) or (CHOSEN if action in decided.get(item.id, set()) else None)

    result: dict[int, More] = {}
    for row, item, person in found:
        refusals = {action: refusal(row, item, person, action) for action, reason in MORE_FOR.items() if reason == row.reason}
        extra: list[str] = []
        idle = row.outcome == "exception" and row.id not in running
        if row.reason == MORE_FOR[RETRY_PIXELS] and None in refusals.values():
            extra.append(CHECK_AGAIN)
        elif row.reason == MORE_FOR[SEND_ALONE] and idle and item.export_id is not None and status.get(item.export_id) == "failed":
            extra.append(RETRY_IMPORT)
        elif (row.reason == MORE_FOR[SEND_ALONE] and idle and item.id not in gone and SEND_ALONE in decided.get(item.id, set())
              and item.id not in copied):
            extra.append(CHECK_AGAIN)
        result[row.id] = More(refusals, extra)
    return result


def more_offers_of(opened: Session, row_ids: Collection[int]) -> dict[int, list[str]]:
    return {row_id: found.offers() for row_id, found in more_of(opened, row_ids).items()}


def more_offers(opened: Session, row_id: int) -> list[str]:
    return more_offers_of(opened, [row_id]).get(row_id, [])


def more_offered(opened: Session, row_id: int, action: str) -> ManagedBackfillItem:
    row = item_of(opened, row_id)
    found = more_of(opened, [row_id]).get(row_id)
    refusal = NOT_MORE if found is None else found.refusals.get(action, NOT_MORE)
    if refusal is not None:
        raise Conflict(refusal)
    return row


def account_choices(opened: Session, person_id: int) -> list[dict[str, object]]:
    serving = accounts.accounts_serving(opened, person_id)
    if not serving:
        return []
    found = opened.execute(select(GoogleAccount.id, GoogleAccount.email).where(GoogleAccount.id.in_(sorted(serving)))
                           .order_by(GoogleAccount.email, GoogleAccount.id)).all()
    return [{"id": number, "email": email} for number, email in found]


def more(opened: Session, row: ManagedBackfillItem, action: str, person_id: int | None, now: float, account: int | None = None) -> ManagedBackfillDecision:
    item = opened.get(MediaItem, row.item_id)
    if item is None:
        raise Conflict(NOT_MORE)
    decision = ManagedBackfillDecision(backfill_item_id=row.id, action=action, prior_reason=str(row.reason), prior_since=row.since, decided_by_person_id=person_id,
                                       decided_at=now, account_id=account, sha1=item.sha1, bytes=item.bytes)
    opened.add(decision)
    kind, text = MORE_EVENTS[action]
    events.record(opened, now, kind, subject_of(row.id), text)
    return decision


def sent_by_run(opened: Session, row_id: int, action: str, person_id: int | None, now: float, account: int | None = None) -> Decided:
    db.write_lock(opened)
    row = more_offered(opened, row_id, action)
    if action == SOURCE_ACCOUNT and account not in {found["id"] for found in account_choices(opened, row.person_id)}:
        raise Conflict(NO_ACCOUNT)
    decision = more(opened, row, action, person_id, now, account)
    run, _ = run_requests.queue(opened, run_requests.BACKFILL, row.id, person_id, now)
    opened.flush()
    return decision, run


def send_new(opened: Session, row_id: int, person_id: int | None, now: float) -> Decided:
    return sent_by_run(opened, row_id, SEND_NEW, person_id, now)


def send_to_immich(opened: Session, row_id: int, person_id: int | None, now: float) -> Decided:
    return sent_by_run(opened, row_id, SEND_TO_IMMICH, person_id, now)


def retry_pixels(opened: Session, row_id: int, person_id: int | None, now: float) -> Decided:
    return sent_by_run(opened, row_id, RETRY_PIXELS, person_id, now)


def send_alone(opened: Session, row_id: int, person_id: int | None, now: float) -> Decided:
    return sent_by_run(opened, row_id, SEND_ALONE, person_id, now)


def source_account(opened: Session, row_id: int, account_id: int, person_id: int | None, now: float) -> Decided:
    return sent_by_run(opened, row_id, SOURCE_ACCOUNT, person_id, now, account_id)


def off_pixels(opened: Session, row_id: int, person_id: int | None, now: float) -> ManagedBackfillDecision:
    db.write_lock(opened)
    row = more_offered(opened, row_id, OFF_PIXELS)
    decision = more(opened, row, OFF_PIXELS, person_id, now)
    row.reason, row.since, row.checked_at = None, now, now
    opened.flush()
    return decision

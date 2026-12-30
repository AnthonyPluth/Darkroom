from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Final, NamedTuple

from sqlalchemy import ColumnElement, Select, String, and_, exists, false, func, or_, select, union, update
from sqlalchemy.orm import Session, aliased

from darkroom import config, monitoring
from darkroom.domain import (accounts, alerts, backfill_diagnostics, backfill_live, copy_removals, events, hold_resolutions, immich_reconcile, managed_compound, managed_ingest, managed_manifest, managed_metadata,
                             managed_upload, media, pixel_folder, pixel_source, run_requests, same_shot, transfer_ledger, trashed_pairs, xmp)
from darkroom.domain.ingest import pairing, tick_steps
from darkroom.domain.managed_upload import Report
from darkroom.providers import exiftool, immich
from darkroom.storage import db, paths
from darkroom.storage.models import (HOLD_ACTIONS, DedupeDecision, Export, ImmichAsset, ManagedAssetOrigin, ManagedAssetVersion, ManagedBackfillDecision,
                                     ManagedBackfillItem, ManagedCompound, ManagedCompoundMember, ManagedHoldResolution, ManagedImportIntent,
                                     ManagedImportReceipt, ManagedPixelSource, ManagedSameShotHold, MediaItem, Person, PixelCopy, RunRequest, TakeoutEntry, UNKNOWN_SHA1, known_contents, made_for)
from darkroom.storage.paths import Photos

ON: Final = "on"
KIND: Final = "backfill"
MANIFEST: Final = managed_manifest.MEDIA_ITEM
KEY: Final = same_shot.BACKFILL_KEY
SOURCE: Final = "media-item:"
IMMICH_FOLDER: Final = "immich"
RETRIED: Final = ("pending", "mismatch", "export_unfinished")
UNUSABLE_RECHECK: Final = "unusable_recheck"
EARLIER_SKIPS: Final = ("no_gps", "embedded_motion", UNUSABLE_RECHECK)
DECLINED: Final = managed_upload.DECLINED
UNFINISHED: Final = "export_unfinished"
LIVE_IN_FLIGHT: Final = "live_photo"
LIVE_DEAD_END: Final = "live_partial"
REVISIT: Final = (*RETRIED, LIVE_IN_FLIGHT, *EARLIER_SKIPS)
UNVERIFIED: Final = ("returned", "bytes_verified")
UNSETTLED: Final = ("mismatch", "not_linked")
DECIDED: Final = ("upload", "represented")
COVERED: Final = managed_compound.COVERED
DIFFERS: Final = managed_compound.DIFFERS
NOT_EXTRACTED: Final = managed_compound.NOT_EXTRACTED
MOTIONS: Final = managed_compound.MOTIONS
SETTLED: Final = ("mapped", COVERED)
OWNER_DECLINED: Final = "owner_declined"
HOLD_NAMES: Final = ("unknown_offset", "no_instant", "unwritable", "not_enriched", managed_ingest.NOT_SETTLED, "not_linked")
CHECK_AGAIN: Final = ("missing", "changed", "unreadable", "live_ambiguous", "live_partial", "compound_conflict", "unusable", "not_in_immich", *HOLD_NAMES)
LEAVE_OUT: Final = ("missing", "changed", "unreadable", "name_refused", "live_partial", "unusable")
OWNER_AS_IS: Final = "send_as_is"
OWNER_TIME: Final = "capture_time"
OWNER_NAME: Final = "safe_name"
OWNER_COMPANION: Final = "companion"
OWNER_SEND_ALONE: Final = "send_alone"
OWNER_HALF_ALONE: Final = "half_alone"
OWNER_ALONE: Final = ("split", OWNER_HALF_ALONE, "accept_parts", OWNER_SEND_ALONE)
HALF_ALONE_EVENT: Final = ("backfill_half_alone", "Its owner chose to send the half that is here alone.")
NAME_REFUSED: Final = "name_refused"
SAFE_NAME_EVENT: Final = ("backfill_safe_name", "Its owner chose to send it under a safe name; the file in the folder keeps its name.")
UNSAFE: Final = re.compile("[\r\n\x00/\\\\\ud800-\udfff]")
SUFFIX: Final = re.compile(r"[A-Za-z0-9]{1,10}")
STEM_LIMIT: Final = 200
STAND_IN: Final = "photo"
NO_SOURCE: Final = "no_source_account"
ACCOUNT_EVENT: Final = ("backfill_source_account", "Its owner chose the Google account it came from; Darkroom never sends it to that account's Pixels.")
UNWRITABLE: Final = "unwritable"
WITHOUT_DESCRIPTION: Final = "drop_description"
OFFSET_HOLD: Final = "unknown_offset"
TAKEOUT_ONLY_TIER: Final = 5
OWNER_NEW_LIVE: Final = "new_live"
OWNER_SENDS: Final = {"send_new": "unusable", "send_to_immich": "not_in_immich"}
OWNER_ACCOUNT: Final = "source_account"
OWNER_OFF_PIXELS: Final = "off_pixels"
OWNER_RETRY_PIXELS: Final = "retry_pixels"
MOVES_COPIES: Final = ("pixel_refused", "no_source_account")
EXPIRED: Final = "expired"
CHUNK: Final = 1024 * 1024
LIVE_SECONDS: Final = 1.0
BY_PHONE: Final = "phone"
BY_MATCH: Final = "match"
BY_PHONE_MATCH: Final = "phone_match"
REPRESENTED_BY: Final = (BY_PHONE, BY_MATCH)
REPRESENTED: Final = "represented"
MOTION_RECORDED: Final = "motion_recorded"
NO_LONGER_A_HALF: Final = "no_longer_a_half"
HELD_REASONS: Final = (LIVE_DEAD_END, "live_ambiguous")
SEPARATOR: Final = backfill_diagnostics.SEPARATOR
SOURCES: Final = ("phone", "takeout")
HELD_EVENT: Final = "backfill held live photo halves"
HELD_CAUSES: Final[dict[str, str]] = {
    "other_person": "the photo now belongs to another person",
    "unknown_contents": "its file changed and could not be fingerprinted",
    "outside_folders": "it is no longer in the person's google-only/ or originals/immich/ folder",
    "transferred": "it, or the other half of the Live Photo it was frozen in, was moved to another person in Immich, so it is no longer listed",
    MOTION_RECORDED: ("its row records a motion-photo outcome, which the lone-half step never looks at; the motion-clip step covers or sends a video half "
                      "of a motion photo, and held_motion_clips says why one stays"),
    "export_missing": "its export's record is gone",
    **{f"export_{status}": f"its export is {status}, not imported, so the lone-half step skips it" for status in
       ("announced", "downloading", "downloaded", "unpacking", "importing", "failed", "expired")},
    "phone_partner_unrecorded": "a phone original whose linked Immich asset is not recorded, or not as another phone original",
    "phone_partner_not_original": "a phone original whose linked partner is not this person's phone original in originals/immich/",
    "phone_pair_changed": "a phone Live Photo whose recorded pair no longer stands (its files, Immich rows or export changed)",
    "phone_pair_not_retried": "a phone Live Photo whose pair stands now; only Check again maps it",
    "phone_live_unlinked": "a phone original recorded as part of a Live Photo in Immich, but not as one linked pair",
    NO_LONGER_A_HALF: "no companion is found any more, so the lone-half step skips it; Check again would treat it as a single photo",
    "frozen_compound": "it is a member of a Live Photo frozen for sending",
    "live_choice_recorded": "an owner's Live Photo choice is recorded for it",
    "partner_chose_alone": "its recorded pair's other half was chosen to go alone",
    "partner_left_out": "its pair's other half was left out",
    "paired_not_retried": "its Takeout paths pair it now; only Check again sends the pair",
    **{f"ambiguous_{cause}": text for cause, text in (
        (backfill_live.SEVERAL_STILLS, "its Takeout paths give one video two or more stills"),
        (backfill_live.SEVERAL_VIDEOS, "its Takeout paths give one still two or more videos"),
        (backfill_live.CONFLICTING_PAIRS, "its Takeout paths put it in two or more different pairs, in one export or across exports"))},
    f"{REPRESENTED}_by_{BY_PHONE}": "its companion's Takeout entry is recorded as a phone original Darkroom holds",
    f"{REPRESENTED}_by_{BY_PHONE_MATCH}": "its companion matched a phone original through a dedupe decision",
    f"{REPRESENTED}_by_{BY_MATCH}": "its companion matched another photo through a dedupe decision, or a tier other than Takeout-only",
    "may_be_in_immich": "a receipt or mapping says it may already be in Immich",
    "copy_being_removed": "a copy of it is being removed",
    "left_out": "it was left out",
    "nothing_refuses": "nothing refuses it: the next batch should send it alone",
    "ambiguity_gone_not_retried": "held as ambiguous, but nothing refuses it now; only Check again retries it",
}
MOVED: Final = "moved"
IMPORTED: Final = "imported"
ENDED: Final = ("failed", "expired")
NOT_SINGLE: Final = "This is offered only for a single photo in the person's Takeout or Immich originals folder."
NOT_EXPIRED: Final = "Its export can still be imported: retry the export's import, and Darkroom backfills the photo once that import finishes."
HELD_TWICE: Final = "Immich holds more than one copy of this photo, so Darkroom sends no other. Check again once Immich holds one or none."
IN_IMMICH: Final = "Immich holds a copy of this photo now, so Darkroom sends none. Check again maps the photo to that copy."
REMOVING: Final = "Darkroom is removing a copy of this photo now. Wait for that to finish, then decide."
MAY_BE_SENT: Final = "This photo may already be in Immich, so it can't be left out."
OFF: Final = "off"
NOT_OWNED: Final = "not_owned"
NOT_CHOSEN: Final = "not_chosen"
CHANGED: Final = "changed_bytes"
NEW_LIVE_CHOSEN: Final = "new_live_chosen"
AFTER_SEND: Final = (IN_IMMICH, HELD_TWICE, MAY_BE_SENT)
GATE: Final = {
    OFF: ("backfill is turned off for this person.", False),
    NOT_OWNED: ("the photo is no longer in this person's folder, or it was moved to another person.", True),
    NOT_CHOSEN: ("the choice to send it no longer stands, or it was made for other bytes of the file.", True),
    CHANGED: ("the file's bytes changed after it was held.", True),
    NOT_SINGLE: ("it is no longer a single photo: part of a Live Photo or a motion photo turned up beside it.", False),
    NOT_EXPIRED: ("its export can be imported again, and the photo goes with that import.", False),
    HELD_TWICE: ("Immich holds more than one copy of it now.", False),
    IN_IMMICH: ("Immich holds a copy of it now.", True),
    REMOVING: ("Darkroom is removing a copy of it now.", False),
    MAY_BE_SENT: ("Immich may already hold it from another upload.", True),
    NEW_LIVE_CHOSEN: ("you chose to send it with its other half as a new Live Photo.", True),
}
STUCK_SECONDS: Final = 24 * 3600.0
BATCH: Final = 1000
DRAIN_BATCHES: Final = 30
DRAIN_SECONDS: Final = 1200.0
VERIFY_ROUNDS: Final = 3
ROUND_SECONDS: Final = 3.0
PERSON: Final = "backfill_person"
REASONS: Final[dict[str, str]] = {
    "missing": "the file is not a plain file in the person's folder any more",
    "changed": "the file's bytes are not the ones Darkroom recorded",
    "unreadable": "the file's metadata could not be read",
    "name_refused": "Immich does not take a file with this name",
    "live_photo": "a Live Photo whose companion cannot be established from its recorded Takeout paths",
    "live_partial": "one half of the Live Photo is missing or is already represented by another photo",
    "live_ambiguous": "the Live Photo's Takeout paths do not identify just one still and one video",
    "embedded_motion": ("an earlier version held this Live Photo because its still contains its own motion video. The next run uploads the still alone, "
                        "and its separate video too unless it is the same file as the still's own"),
    "compound_conflict": "Immich already holds conflicting parts of the Live Photo",
    "no_gps": "an earlier version skipped this photo because it has no location; the next backfill run uploads it like any other",
    "same_shot": ("an earlier version held this photo because it looks like one Immich already holds with other bytes. Such photos now upload like any other, "
                  "so the next run uploads it"),
    "export_unfinished": ("its Takeout export failed or expired before it was imported, so its companions may be unknown; retry a failed export's import "
                          "from the Exports page and it is backfilled once that import finishes; an expired export cannot finish, so its photos stay listed"),
    "unusable": "Immich's asset is trashed, offline, in an external library or another person's",
    UNUSABLE_RECHECK: "an earlier version found Immich's asset unusable without noting whether it was only in Immich's trash; the next run checks it again",
    "pending": "Immich could not be reached or has not finished yet; Darkroom tries again",
    "not_in_immich": "the phone original is not recorded as stored in Immich",
    "no_source_account": "uploaded, but its Google account is not known, so it never goes to a Pixel",
    "pixel_refused": "mapped, but its Pixel copies could not be moved to the Immich original",
    **{hold: text for hold, text in managed_metadata.REASONS.items() if hold != "not_extracted"},
    managed_ingest.NOT_SETTLED: "Immich's metadata did not match for a day",
}
MOTION_EVENT: Final = "backfill held motion clips"
MAPPED_STILL: Final = "mapped"
STILL_WAITING: Final = "waiting"
NOT_FOUND: Final = "not_found"
AMBIGUOUS: Final = "ambiguous"
UNRECORDED: Final = "unrecorded"
OTHER_EXPORT: Final = "other_export"
HELD_OTHER: Final = "held_other"
MOTION_STILLS: Final[dict[str, str]] = {
    MAPPED_STILL: "the still is mapped to a verified Immich version of its bytes",
    STILL_WAITING: "the backfill has still to try the still",
    **{f"held_{reason}": f"the still is held as {reason}" for reason in REASONS},
    HELD_OTHER: "the still is held for a reason the backfill no longer gives",
    "mapped_unverified": "the still is mapped, but not to a verified Immich version of its current bytes",
    "no_row": "the still has no backfill row and the backfill does not select it",
    COVERED: "the still is itself covered by another photo",
    DECLINED: "the still was declined: Immich has it only in its trash",
    OWNER_DECLINED: "the still was left out",
    UNRECORDED: ("a differing clip's one still of its export in its folder, named with it, whose row does not record the clip's motion outcome "
                 "(no row, or the motion outcome was never written to it)"),
    OTHER_EXPORT: "a differing clip's one still in its folder, named with it, is of another export of the person's",
    NOT_FOUND: "no still is found: a covered clip's recorded still is gone, another person's or not a still, or no still in a differing clip's folder is named with it",
    AMBIGUOUS: "two or more stills in a differing clip's folder are named with it (of its export, or of other exports when its export has none)",
}
MOTION_CAUSES: Final[dict[str, str]] = {
    **{cause: HELD_CAUSES[cause] for cause in ("other_person", "unknown_contents", "outside_folders", "transferred", "export_missing")},
    **{f"export_{status}": f"its export is {status}, not imported, so the motion-clip step skips it" for status in
       ("announced", "downloading", "downloaded", "unpacking", "importing", "failed", "expired")},
    "still_not_found": "it is covered, and its recorded still is gone, another person's or not a still",
    "still_not_mapped": "it is covered by its still, which is not mapped to a verified Immich version yet; it is marked covered once the still is",
    "still_waiting": ("the backfill has still to try the one still found for it; it goes alone once the still is mapped or held (a differing clip with no "
                      "still, or several, goes alone on its recorded result)"),
    "may_be_in_immich": "a receipt other than its own single upload's, or a mapping, says it may already be in Immich",
    "copy_being_removed": "a copy of it is being removed",
    "live_choice_recorded": "an owner's Live Photo choice is recorded for it",
    "nothing_refuses": "nothing refuses it: the next batch should mark it covered or send it alone",
}


@dataclass
class Summary:
    mapped: int = 0
    queued: int = 0
    handled: int = 0
    sent: int = 0
    failed: int = 0
    cleared: int = 0
    unverified: int = 0
    declined: int = 0
    covered: int = 0
    exceptions: Counter[str] = field(default_factory=Counter)
    causes: Counter[str] = field(default_factory=Counter)
    stalled: dict[int, backfill_diagnostics.Stalled] = field(default_factory=dict)
    left_before: int = 0
    left_after: int = 0
    unfinished: bool = False
    tried: set[int] = field(default_factory=set)

    def add(self, other: Summary) -> None:
        self.mapped, self.queued, self.covered = self.mapped + other.mapped, self.queued + other.queued, self.covered + other.covered
        self.handled, self.sent, self.unverified = self.handled + other.handled, self.sent + other.sent, self.unverified + other.unverified
        self.failed, self.cleared, self.declined = self.failed + other.failed, self.cleared + other.cleared, self.declined + other.declined
        self.exceptions.update(other.exceptions)
        self.causes.update(other.causes)
        self.stalled.update(other.stalled)


@dataclass(frozen=True)
class Tools:
    read: xmp.Reader = exiftool.read
    motion: Callable[[Path], tuple[str, int] | None] = exiftool.embedded_video
    pause: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic


@dataclass(frozen=True)
class Drain:
    stop: Callable[[], bool]
    proceed: Callable[[], bool]
    batches: int = DRAIN_BATCHES
    seconds: float = DRAIN_SECONDS
    clock: Callable[[], float] = time.monotonic


@dataclass(frozen=True)
class Verified:
    asset: immich.Asset
    snapshot: str
    receipt: ManagedImportReceipt | None = None


def due(opened: Session) -> list[Person]:
    people = opened.execute(select(Person).where(Person.managed_backfill == ON).order_by(Person.id)).scalars().all()
    return [person for person in people if immich.is_canonical_id(person.immich_user_id)]


def copied(opened: Session, item_id: int) -> bool:
    return item_id in copied_of(opened, [item_id])


def copied_of(opened: Session, item_ids: Sequence[int], besides: Collection[int] = ()) -> set[int]:
    keys = {f"{prefix}{item_id}": item_id for item_id in item_ids for prefix in (KEY, SOURCE)}
    if not keys:
        return set()
    may_be_sent = or_(ManagedImportReceipt.state != "prepared", ManagedImportReceipt.metadata_hold.is_(None),
                      ManagedImportReceipt.metadata_hold.not_in(managed_metadata.HELD_BEFORE_UPLOAD))
    mapped = select(ManagedBackfillItem.item_id.cast(String)).where(ManagedBackfillItem.item_id.in_(set(keys.values())), ManagedBackfillItem.outcome.in_(SETTLED))
    receipts = (select(ManagedImportReceipt.resource_key).join(ManagedImportIntent, ManagedImportIntent.id == ManagedImportReceipt.intent_id)
                .where(ManagedImportIntent.kind == KIND, ManagedImportReceipt.resource_key.in_(keys), may_be_sent,
                       *((ManagedImportReceipt.id.not_in(sorted(besides)),) if besides else ())))
    return {keys[found] if found in keys else int(found) for found in opened.scalars(union(mapped, receipts))}


def exceptions(opened: Session, person_id: int) -> dict[str, list[int]]:
    found: dict[str, list[int]] = defaultdict(list)
    rows = opened.execute(select(ManagedBackfillItem.reason, ManagedBackfillItem.item_id).join(MediaItem, MediaItem.id == ManagedBackfillItem.item_id)
                          .where(ManagedBackfillItem.person_id == person_id, ManagedBackfillItem.reason.is_not(None), ~transfer_ledger.moved(person_id))
                          .order_by(ManagedBackfillItem.item_id)).all()
    for reason, item_id in rows:
        found[str(reason)].append(item_id)
    return dict(found)


def note(opened: Session, person: Person, item_id: int, reason: str | None, now: float, version_id: int | None = None, receipt_id: int | None = None) -> bool:
    opened.commit()
    db.write_lock(opened)
    item = opened.get(MediaItem, item_id, populate_existing=True)
    if item is None or item.person_id != person.id:
        opened.commit()
        return False
    written = record(opened, person, item_id, reason, now, version_id, receipt_id)
    opened.commit()
    return written


def left_out(opened: Session, item_ids: Sequence[int]) -> set[int]:
    if not item_ids:
        return set()
    return set(opened.scalars(select(ManagedBackfillItem.item_id).where(ManagedBackfillItem.item_id.in_(sorted(set(item_ids))),
                                                                        ManagedBackfillItem.outcome == OWNER_DECLINED).execution_options(populate_existing=True)))


def decided(opened: Session, item_id: int, action: str) -> ManagedBackfillDecision | None:
    return opened.scalars(select(ManagedBackfillDecision).join(ManagedBackfillItem, ManagedBackfillItem.id == ManagedBackfillDecision.backfill_item_id)
                          .join(MediaItem, MediaItem.id == ManagedBackfillItem.item_id)
                          .where(ManagedBackfillItem.item_id == item_id, ManagedBackfillDecision.action == action, ManagedBackfillDecision.undone_at.is_(None),
                                 made_for(MediaItem.sha1, MediaItem.bytes))
                          .order_by(ManagedBackfillDecision.id.desc()).limit(1).execution_options(populate_existing=True)).first()


class Source(NamedTuple):
    id: int
    path: str
    captured_utc: float | None
    export_id: int | None
    sidecar_from_still: bool


@dataclass(frozen=True)
class Planned:
    clip: int
    clip_contents: tuple[str, str, int, str, int | None]
    motion: str
    still: int | None
    still_contents: tuple[str, str, int, str, int | None] | None


@dataclass(frozen=True)
class Choice:
    action: str
    partner: int | None = None


def live_choices(opened: Session, item_ids: Collection[int]) -> dict[int, Choice]:
    if not item_ids:
        return {}
    decision, partner = ManagedBackfillDecision, aliased(ManagedBackfillItem)
    rows = opened.execute(select(ManagedBackfillItem.item_id, decision.action, partner.item_id).select_from(decision)
                          .join(ManagedBackfillItem, ManagedBackfillItem.id == decision.backfill_item_id).outerjoin(partner, partner.id == decision.companion_id)
                          .join(MediaItem, MediaItem.id == ManagedBackfillItem.item_id)
                          .where(ManagedBackfillItem.item_id.in_(sorted(item_ids)), decision.action.in_((OWNER_COMPANION, *OWNER_ALONE)), decision.undone_at.is_(None),
                                 made_for(MediaItem.sha1, MediaItem.bytes))
                          .order_by(decision.id)).all()
    found: dict[int, Choice] = {}
    for item_id, action, partner_id in rows:
        if action in OWNER_ALONE or item_id not in found or found[item_id].action not in OWNER_ALONE:
            found[item_id] = Choice(action, partner_id if action == OWNER_COMPANION else None)
    return found


def new_live_chosen(opened: Session, item_ids: Collection[int]) -> bool:
    return any(decided(opened, item_id, OWNER_NEW_LIVE) is not None for item_id in item_ids)


def as_is_chosen() -> ColumnElement[bool]:
    item, decision = aliased(MediaItem), ManagedBackfillDecision
    return exists(select(decision.id).where(decision.backfill_item_id == ManagedBackfillItem.id, decision.action == OWNER_AS_IS, decision.undone_at.is_(None),
                                            item.id == ManagedBackfillItem.item_id, decision.sha1 == item.sha1, decision.bytes == item.bytes))


def pair_as_is(opened: Session, pair: backfill_live.Pair) -> bool:
    found = opened.scalars(select(ManagedBackfillItem.item_id).where(ManagedBackfillItem.item_id.in_(pair.items), as_is_chosen()))
    return set(found) == set(pair.items)


def pair_refusal(opened: Session, item_id: int) -> str | None:
    return NEW_LIVE_CHOSEN if decided(opened, item_id, OWNER_NEW_LIVE) is not None and not alone_chosen(opened, item_id) else None


def alone_chosen(opened: Session, item_id: int) -> bool:
    found = live_choices(opened, [item_id]).get(item_id)
    return found is not None and found.action in OWNER_ALONE


def chosen_pair(still: MediaItem | Source, video: MediaItem | Source) -> backfill_live.Pair | None:
    if not (is_still(PurePosixPath(still.path)) and is_video(PurePosixPath(video.path))):
        still, video = video, still
    if not (is_still(PurePosixPath(still.path)) and is_video(PurePosixPath(video.path))) or still.export_id is None or still.export_id != video.export_id:
        return None
    return backfill_live.Pair(still.id, video.id, still.export_id)


def chosen_pairs(choices: dict[int, Choice], sources: dict[int, Source]) -> dict[int, backfill_live.Pair]:
    found = {}
    for item_id, choice in choices.items():
        partner = choice.partner
        if choice.action != OWNER_COMPANION or partner is None:
            continue
        mine, theirs = sources.get(item_id), sources.get(partner)
        pair = None if mine is None or theirs is None else chosen_pair(mine, theirs)
        if pair is not None:
            found[item_id] = pair
    return found


@dataclass(frozen=True)
class Grouped:
    frozen: backfill_live.Groups
    recorded: backfill_live.Groups
    chosen: dict[int, backfill_live.Pair]
    alone: set[int]
    paired: dict[int, backfill_live.Pair]
    pairs: dict[int, backfill_live.Pair]


def grouped(opened: Session, person: Person, wanted: Collection[int], halves: Collection[int], rows: dict[int, Source]) -> Grouped:
    nothing = backfill_live.Groups({}, {})
    frozen = backfill_live.frozen(opened, person.id, str(person.immich_user_id), wanted) if wanted else nothing
    choices = live_choices(opened, wanted)
    choices |= live_choices(opened, {choice.partner for choice in choices.values() if choice.partner is not None} - choices.keys())
    alone = {item_id for item_id, choice in choices.items() if choice.action in OWNER_ALONE}
    chosen = {item_id: pair for item_id, pair in chosen_pairs(choices, rows).items() if not frozen.pairs.keys() & set(pair.items)}
    recorded = backfill_live.recorded(opened, person.id, set(halves) - frozen.holds.keys(), rows.keys()) if halves else nothing
    paired = recorded.pairs | chosen | frozen.pairs
    unasked = {half for pair in paired.values() for half in pair.items} - choices.keys()
    apart = alone | {item_id for item_id, choice in live_choices(opened, unasked).items() if choice.action in OWNER_ALONE}
    return Grouped(frozen, recorded, chosen, alone, paired, {item_id: pair for item_id, pair in paired.items() if not apart & set(pair.items)})


def pairs_of(opened: Session, person: Person, items: Sequence[MediaItem]) -> dict[int, backfill_live.Pair]:
    wanted, exports = {item.id for item in items}, {item.export_id for item in items if item.export_id is not None}
    of_wanted = select(DedupeDecision.export_id).where(DedupeDecision.takeout_item_id.in_(sorted(wanted)))
    beside = select(DedupeDecision.takeout_item_id).where(DedupeDecision.export_id.in_(of_wanted), DedupeDecision.takeout_item_id.is_not(None))
    rows = takeout_sources(opened, person, or_(MediaItem.id.in_(sorted(wanted)), MediaItem.export_id.in_(sorted(exports)), MediaItem.id.in_(beside)))
    return grouped(opened, person, wanted, wanted, {row.id: row for row in rows}).pairs


@dataclass(frozen=True)
class PairRecord:
    compound: ManagedCompound | None
    receipts: tuple[ManagedImportReceipt, ...]
    resolving: bool

    def stands(self, pair: backfill_live.Pair) -> bool:
        if self.compound is None:
            return not self.receipts
        return self.compound.hold is None and sorted(row.resource_key for row in self.receipts) == sorted(f"{SOURCE}{item}" for item in pair.items)

    def unsent(self) -> bool:
        return ((self.compound is None or self.compound.committed_at is None) and not self.resolving
                and all(hold_resolutions.unsent(row) and row.asset_id is None and row.metadata_hold in (None, *managed_metadata.HELD_BEFORE_UPLOAD) for row in self.receipts))

    def receipt_ids(self) -> set[int]:
        return {row.id for row in self.receipts}


def pair_records(opened: Session, person: Person, pairs: Collection[backfill_live.Pair]) -> dict[backfill_live.Pair, PairRecord]:
    if not pairs:
        return {}
    compound, intent, receipt, resolution = ManagedCompound, ManagedImportIntent, ManagedImportReceipt, ManagedHoldResolution
    keys = sorted({pair.key for pair in pairs})
    held = {(export_id, found.compound_key): found for found, export_id in opened.execute(
        select(compound, intent.export_id).join(intent, intent.id == compound.intent_id)
        .where(intent.kind == KIND, intent.person_id == person.id, intent.owner_id == str(person.immich_user_id), compound.compound_key.in_(keys))
        .order_by(intent.id.desc()).execution_options(populate_existing=True))}
    receipts: dict[tuple[int, str], list[ManagedImportReceipt]] = defaultdict(list)
    for row in opened.scalars(select(receipt).where(receipt.intent_id.in_(sorted({found.intent_id for found in held.values()})), receipt.compound_key.in_(keys))
                              .order_by(receipt.id).execution_options(populate_existing=True)):
        receipts[row.intent_id, row.compound_key].append(row)
    resolving = set(opened.scalars(select(resolution.receipt_id).where(resolution.state.in_(hold_resolutions.OPEN), resolution.receipt_id.in_(
        sorted({row.id for rows in receipts.values() for row in rows})))))
    result = {}
    for pair in pairs:
        found = held.get((pair.export, pair.key))
        rows = () if found is None else tuple(receipts.get((found.intent_id, found.compound_key), ()))
        result[pair] = PairRecord(found, rows, any(row.id in resolving for row in rows))
    return result


def owner_paired(opened: Session, pair: backfill_live.Pair) -> bool:
    choices = live_choices(opened, pair.items)
    return choices.get(pair.still) == Choice(OWNER_COMPANION, pair.video) and choices.get(pair.video) == Choice(OWNER_COMPANION, pair.still)


def owner_sent(opened: Session, item_id: int, reason: str) -> bool:
    return any(decided(opened, item_id, action) is not None for action, wanted in OWNER_SENDS.items() if wanted == reason)


def sent_alone(opened: Session, item_id: int) -> bool:
    return decided(opened, item_id, OWNER_SEND_ALONE) is not None


def alone_after(opened: Session, item_id: int, export: Export) -> bool:
    return export.status == EXPIRED and sent_alone(opened, item_id)


def off_pixels(opened: Session, item_id: int) -> bool:
    return decided(opened, item_id, OWNER_OFF_PIXELS) is not None


def phone_original(person: Person, item: MediaItem) -> bool:
    return item.source == "phone" and item.path.startswith(f"{person.slug}/originals/{IMMICH_FOLDER}/")


def read_folders(person: Person, item: MediaItem) -> tuple[tuple[str, ...], ...]:
    return paths.BACKFILL_FOLDERS if phone_original(person, item) else paths.GOOGLE_ONLY_FOLDERS


def owner_values(opened: Session, item_id: int) -> managed_metadata.OwnerValues | None:
    found = decided(opened, item_id, OWNER_TIME)
    if found is None or found.offset_minutes is None or found.taken_local is None:
        return None
    return managed_metadata.OwnerValues(found.offset_minutes, datetime.fromisoformat(found.taken_local))


def upload_name(opened: Session, item_id: int) -> str | None:
    found = decided(opened, item_id, OWNER_NAME)
    return None if found is None or found.upload_name is None or not managed_ingest.nameable(found.upload_name) else found.upload_name


def safe_name(name: str) -> str | None:
    stem, dot, suffix = name.rpartition(".")
    if not dot or SUFFIX.fullmatch(suffix) is None:
        return None
    cleaned = "".join("_" if UNSAFE.match(char) or not char.isprintable() else char for char in stem)[:STEM_LIMIT].strip()
    found = f"{cleaned or STAND_IN}.{suffix}"
    return found if managed_ingest.nameable(found) else None


def record(opened: Session, person: Person, item_id: int, reason: str | None, now: float, version_id: int | None, receipt_id: int | None) -> bool:
    row = opened.execute(select(ManagedBackfillItem).where(ManagedBackfillItem.item_id == item_id).execution_options(populate_existing=True)).scalar_one_or_none()
    if row is not None and row.outcome == OWNER_DECLINED:
        return False
    outcome = "mapped" if version_id is not None else DECLINED if reason == DECLINED else "exception"
    if outcome == DECLINED:
        reason, receipt_id = None, None
    if row is None:
        row = ManagedBackfillItem(person_id=person.id, item_id=item_id, outcome=outcome, checked_at=now, since=now)
        opened.add(row)
    elif (row.outcome, row.reason) != (outcome, reason):
        row.since = now
    row.person_id, row.outcome, row.reason, row.version_id, row.receipt_id, row.checked_at = person.id, outcome, reason, version_id, receipt_id, now
    return True


def revisit_resolution(opened: Session, person: Person, intent: ManagedImportIntent, receipt: ManagedImportReceipt,
                       item_id: int, hold: str | None, now: float) -> None:
    item = opened.get(MediaItem, item_id, populate_existing=True)
    current = opened.get(Person, person.id, populate_existing=True)
    if (item is None or current is None or current.immich_user_id != intent.owner_id or current.managed_backfill != ON
            or item.person_id != person.id or not ((item.source == "takeout" and item.path.startswith(f"{person.slug}/google-only/")) or phone_original(person, item))
            or item.export_id != intent.export_id
            or (item.sha1, item.bytes) != (receipt.source_sha1, receipt.expected_bytes)):
        return
    found = opened.scalars(select(ManagedBackfillItem).where(ManagedBackfillItem.item_id == item.id, ManagedBackfillItem.person_id == person.id,
                                                            ManagedBackfillItem.outcome == "exception", ManagedBackfillItem.reason.in_(HOLD_ACTIONS))
                           .execution_options(populate_existing=True)).one_or_none()
    if found is not None:
        record(opened, person, item.id, hold or "pending", now, None, None)
        for waiting in opened.scalars(select(ManagedBackfillItem).where(ManagedBackfillItem.covered_by_item_id == item.id, ManagedBackfillItem.person_id == person.id,
                                                                       ManagedBackfillItem.outcome == "exception")):
            record(opened, person, waiting.item_id, "pending", now, None, None)


def reopen(opened: Session, person: Person, item_id: int, now: float) -> None:
    found = opened.scalar(select(ManagedBackfillItem.id).where(ManagedBackfillItem.item_id == item_id, ManagedBackfillItem.person_id == person.id,
                                                               ManagedBackfillItem.outcome == "exception", ManagedBackfillItem.reason.in_(HOLD_ACTIONS)))
    if found is not None:
        record(opened, person, item_id, "pending", now, None, None)


def version_of(opened: Session, person: Person, asset_id: str, sha1: str, size: int, kind: str, video_id: str | None, snapshot: str, now: float) -> ManagedAssetVersion:
    owner = str(person.immich_user_id)
    db.write_lock(opened)
    version = opened.execute(select(ManagedAssetVersion).where(ManagedAssetVersion.person_id == person.id, ManagedAssetVersion.owner_id == owner,
                                                               ManagedAssetVersion.asset_id == asset_id, ManagedAssetVersion.sha1 == sha1)
                             .execution_options(populate_existing=True)).scalar_one_or_none()
    if version is None:
        version = ManagedAssetVersion(person_id=person.id, owner_id=owner, asset_id=asset_id, sha1=sha1, bytes=size, kind=kind, state=pixel_source.VERIFIED,
                                      linked_video_asset_id=video_id, metadata_snapshot=snapshot, seen_at=now, bytes_verified_at=now)
        opened.add(version)
    elif version.state != pixel_source.VERIFIED or version.library_id is not None or version.bytes != size:
        if version.bytes is not None and version.bytes != size:
            raise immich.NotCustody("the recorded Immich version holds another size")
        version.bytes, version.state, version.library_id, version.seen_at, version.bytes_verified_at = size, pixel_source.VERIFIED, None, now, now
    if video_id is not None and version.linked_video_asset_id != video_id:
        if version.linked_video_asset_id is not None:
            raise immich.NotCustody("the recorded Immich version is linked to another video")
        version.linked_video_asset_id, version.metadata_snapshot = video_id, snapshot
    opened.flush()
    return version


def origin(opened: Session, version: ManagedAssetVersion, kind: str, item: MediaItem, receipt: ManagedImportReceipt | None, now: float) -> None:
    key = f"{SOURCE}{item.id}"
    found = opened.execute(select(ManagedAssetOrigin.id).where(ManagedAssetOrigin.version_id == version.id, ManagedAssetOrigin.kind == kind,
                                                               ManagedAssetOrigin.source_key == key)).first()
    if found is not None:
        return
    linked = {} if receipt is None else {"intent_id": receipt.intent_id, "receipt_id": receipt.id, "receipt_state": receipt.state}
    opened.add(ManagedAssetOrigin(version_id=version.id, person_id=version.person_id, owner_id=version.owner_id, asset_id=version.asset_id, sha1=version.sha1,
                                  kind=kind, source_key=key, evidence_snapshot=json.dumps({"item": item.id, "backfill": True}, sort_keys=True),
                                  recorded_at=now, **linked))
    opened.flush()


def pixels(opened: Session, item: MediaItem, version_id: int, now: float, report: Summary) -> str | None:
    if opened.execute(select(PixelCopy.id).where(PixelCopy.item_id == item.id).limit(1)).first() is None:
        return None
    try:
        report.queued += pixel_folder.queue_managed(opened, item, version_id, now, existing_only=True)
    except pixel_source.NotManaged:
        opened.rollback()
        return "pixel_refused"
    opened.commit()
    return None


class Moved(RuntimeError):
    pass


def unusable_reason(error: immich.ImmichFailed) -> str:
    return DECLINED if managed_upload.kind_of(error) == managed_upload.TRASHED else "unusable"


def contents(item: MediaItem) -> tuple[str, str, int, str, int | None]:
    return item.path, item.sha1, item.bytes, item.source, item.export_id


class Backfill:
    def __init__(self, opened: Session, settings: config.Settings, photos: Photos, person: Person, reader: immich.ManagedReader, now: float, tools: Tools) -> None:
        self.opened, self.settings, self.photos, self.person, self.reader, self.now, self.tools = opened, settings, photos, person, reader, now, tools
        self.owner_id = str(person.immich_user_id)
        self.report = Summary()
        self.handled: set[int] = set()
        self.held_receipt: int | None = None
        self.awaiting: dict[int, int] = {}
        self.motions: dict[int, tuple[int, str, tuple[tuple[str, int], tuple[str, int]]]] = {}
        self.borrowed: dict[int, str] = {}
        self.unpaired: set[int] = set()
        self.chosen: dict[int, backfill_live.Pair] = {}
        self.stalled: dict[int, backfill_diagnostics.Stalled] = {}
        self.sources: Sequence[Source] | None = None
        self.base, self.began = now, tools.clock()

    def mapped(self, item: MediaItem, version: ManagedAssetVersion, reason: str | None, receipt_id: int | None, queue: bool) -> None:
        version_id = version.id
        self.opened.commit()
        if left_out(self.opened, [item.id]):
            return
        refused = pixels(self.opened, item, version_id, self.now, self.report) if queue else None
        if not note(self.opened, self.person, item.id, reason or refused, self.now, version_id, receipt_id):
            return
        self.report.mapped += 1
        if reason or refused:
            self.report.exceptions[str(reason or refused)] += 1

    def exception(self, item: MediaItem, reason: str, receipt_id: int | None = None, count: bool = True) -> None:
        if note(self.opened, self.person, item.id, reason, self.now, None, receipt_id) and count:
            self.tally(reason, 1)

    def tally(self, reason: str, found: int) -> None:
        if reason == DECLINED:
            self.report.declined += found
        else:
            self.report.exceptions[reason] += found

    def current(self, ids: tuple[int, int], saved: list[tuple[str, str, int, str, int | None]]) -> bool:
        person = self.opened.get(Person, self.person.id, populate_existing=True)
        if person is None or person.managed_backfill != ON or person.immich_user_id != self.owner_id:
            return False
        for item_id, before in zip(ids, saved, strict=True):
            current = self.opened.get(MediaItem, item_id, populate_existing=True)
            if current is None or current.person_id != person.id or contents(current) != before:
                return False
            export = None if current.export_id is None else self.opened.get(Export, current.export_id, populate_existing=True)
            if export is not None and export.status != IMPORTED:
                return False
        return True

    def pair_linked(self, still: immich.Asset, video: immich.Asset, receipt: ManagedImportReceipt | None) -> bool:
        if still.live_video_id == video.id:
            return video.visibility == "hidden"
        accepted = None if receipt is None else managed_metadata.shown_link(receipt)
        return accepted is not None and accepted == still.live_video_id and managed_metadata.own_hidden_video(self.reader, still)

    def verify_pair(self, items: tuple[MediaItem, MediaItem], ids: tuple[str, str],
                    receipts: tuple[ManagedImportReceipt | None, ManagedImportReceipt | None]) -> tuple[Verified, Verified]:
        still, video = (self.reader.get_asset(asset_id) for asset_id in ids)
        if still.kind != "IMAGE" or video.kind != "VIDEO" or still.id == video.id or not self.pair_linked(still, video, receipts[0]):
            raise immich.NotCustody("Immich's assets are not one linked Live Photo")
        verified = []
        for item, asset, receipt in zip(items, (still, video), receipts, strict=True):
            if asset.sha1 != item.sha1 or (receipt is not None and (receipt.verified_sha1, receipt.verified_bytes) != (item.sha1, item.bytes)):
                raise immich.ChecksumMismatch("the Live Photo's verified original differs from the file Darkroom recorded")
            self.reader.verify_original(asset.id, item.sha1, item.bytes)
            snapshot = str(receipt.metadata_evidence) if receipt is not None else json.dumps({"origin": "phone", "live_video_id": asset.live_video_id},
                                                                                            sort_keys=True)
            verified.append(Verified(asset, snapshot, receipt))
        return verified[0], verified[1]

    def mapped_pair(self, items: tuple[MediaItem, MediaItem], found: tuple[Verified, Verified], kind: str, wanted: Callable[[], bool]) -> None:
        db.write_lock(self.opened)
        if not wanted() or left_out(self.opened, [item.id for item in items]):
            self.opened.rollback()
            raise Moved("the Live Photo changed while the backfill ran")
        mapped = []
        for item, member in zip(items, found, strict=True):
            asset, receipt = member.asset, member.receipt
            linked = asset.live_video_id if asset.live_video_id == found[1].asset.id else None
            version = version_of(self.opened, self.person, asset.id, item.sha1, item.bytes, asset.kind, linked, member.snapshot, self.now)
            origin(self.opened, version, kind, item, receipt, self.now)
            receipt_id = None if receipt is None else receipt.id
            record(self.opened, self.person, item.id, None, self.now, version.id, receipt_id)
            mapped.append((version.id, receipt_id))
        self.opened.commit()
        self.report.mapped += 2
        for item, (version_id, receipt_id) in zip(items, mapped, strict=True):
            refused = pixels(self.opened, item, version_id, self.now, self.report)
            if refused and note(self.opened, self.person, item.id, refused, self.now, version_id, receipt_id):
                self.report.exceptions[refused] += 1

    def pair_exception(self, items: tuple[MediaItem, MediaItem], reason: str, receipts: dict[int, int] | None = None) -> None:
        self.opened.commit()
        db.write_lock(self.opened)
        counted = 0
        for item_id in [item.id for item in items]:
            current = self.opened.get(MediaItem, item_id, populate_existing=True)
            mapped = self.opened.scalar(select(ManagedBackfillItem.id).where(ManagedBackfillItem.item_id == item_id,
                                                                             ManagedBackfillItem.outcome == "mapped"))
            if (current is not None and current.person_id == self.person.id and mapped is None
                    and record(self.opened, self.person, item_id, reason, self.now, None, None if receipts is None else receipts.get(item_id))):
                counted += 1
        self.opened.commit()
        if counted:
            self.tally(reason, counted)

    def stored_phone(self, item_id: int) -> list[ImmichAsset]:
        return list(self.opened.scalars(select(ImmichAsset).where(ImmichAsset.person_id == self.person.id,
                                                                ImmichAsset.original_item_id == item_id)
                                        .order_by(ImmichAsset.id).execution_options(populate_existing=True)))

    def phone_partner(self, item: MediaItem, first: ImmichAsset) -> tuple[tuple[MediaItem, MediaItem], tuple[str, str]] | str:
        query = select(ImmichAsset).where(ImmichAsset.person_id == self.person.id, ImmichAsset.asset_id == first.linked_asset_id)
        linked = self.opened.execute(query.execution_options(populate_existing=True)).scalar_one_or_none()
        if linked is None or linked.original_item_id is None or linked.original_item_id == item.id:
            return "phone_partner_unrecorded"
        other = self.opened.get(MediaItem, linked.original_item_id, populate_existing=True)
        if other is None or other.person_id != self.person.id or other.source != "phone" or not other.path.startswith(f"{self.person.slug}/originals/{IMMICH_FOLDER}/"):
            return "phone_partner_not_original"
        items, records = ((other, item), (linked, first)) if first.kind == "live_video" else ((item, other), (first, linked))
        still, video = records
        return items, (still.asset_id, video.asset_id)

    def phone_pair_stands(self, ids: tuple[int, int], asset_ids: tuple[str, str], saved: list[tuple[str, str, int, str, int | None]]) -> bool:
        if not self.current(ids, saved):
            return False
        live = [self.stored_phone(half) for half in ids]
        if any(len(rows) != 1 for rows in live):
            return False
        still_row, video_row = live[0][0], live[1][0]
        return (still_row.kind == "photo" and video_row.kind == "live_video" and still_row.status == video_row.status == "stored"
                and (still_row.asset_id, video_row.asset_id) == asset_ids and (video_row.linked_asset_id, still_row.linked_asset_id) == asset_ids
                and all(expected[2] > 0 and expected[1] == row.sha1 for expected, row in zip(saved, (still_row, video_row), strict=True)))

    def phone_pair(self, item: MediaItem, first: ImmichAsset) -> None:
        found = self.phone_partner(item, first)
        if isinstance(found, str):
            self.exception(item, "live_partial")
            return
        items, asset_ids = found
        ids = items[0].id, items[1].id
        self.handled.update(ids)
        if self.half_left_out(items):
            return
        saved = [contents(half) for half in items]

        def wanted() -> bool:
            return self.phone_pair_stands(ids, asset_ids, saved)

        if not wanted():
            self.pair_exception(items, "live_partial")
            return
        self.finish_pair(items, asset_ids, (None, None), "phone", wanted)

    def finish_pair(self, items: tuple[MediaItem, MediaItem], ids: tuple[str, str],
                    receipts: tuple[ManagedImportReceipt | None, ManagedImportReceipt | None], kind: str, wanted: Callable[[], bool]) -> None:
        try:
            found = self.verify_pair(items, ids, receipts)
            self.mapped_pair(items, found, kind, wanted)
        except Moved:
            return
        except (immich.NotCustody, immich.NotVisible) as error:
            self.opened.rollback()
            self.pair_exception(items, unusable_reason(error))
        except immich.ChecksumMismatch:
            self.pair_exception(items, "changed")
        except immich.ImmichFailed:
            self.pair_exception(items, "pending")

    def half_left_out(self, items: tuple[MediaItem, MediaItem]) -> bool:
        self.opened.commit()
        if not left_out(self.opened, [item.id for item in items]):
            return False
        self.handled.update(item.id for item in items)
        self.pair_exception(items, "live_partial")
        return True

    def phone(self, item: MediaItem) -> None:
        assets = self.stored_phone(item.id)
        if len(assets) == 1 and assets[0].linked_asset_id is not None:
            self.phone_pair(item, assets[0])
            return
        reason = self.phone_problem(item, assets)
        if reason is not None and owner_sent(self.opened, item.id, reason) and self.refusal(item) is None:
            self.handled.add(item.id)
            self.takeout(item)
        elif reason is not None:
            self.exception(item, reason)

    def refusal(self, item: MediaItem) -> str | None:
        return checked(self.opened, self.person, item, own_receipt(self.opened, self.person, item))

    def still_sendable(self, item: MediaItem, receipt_id: int) -> bool:
        return gate(self.opened, self.person, item.id, item.sha1, item.bytes, receipt_id, item.id in self.unpaired) is None

    def phone_problem(self, item: MediaItem, assets: Sequence[ImmichAsset]) -> str | None:
        stored = [asset for asset in assets if asset.status == "stored"]
        if any(asset.kind == "live_video" or asset.linked_asset_id is not None for asset in assets):
            return LIVE_DEAD_END
        if len(stored) != 1 or item.bytes <= 0:
            return "not_in_immich"
        try:
            asset = self.reader.get_asset(stored[0].asset_id)
            if asset.sha1 != item.sha1:
                return "changed"
            self.reader.verify_original(asset.id, item.sha1, item.bytes)
            version = version_of(self.opened, self.person, asset.id, item.sha1, item.bytes, asset.kind, None, json.dumps({"origin": "phone"}), self.now)
        except (immich.NotCustody, immich.NotVisible) as error:
            self.opened.rollback()
            return unusable_reason(error)
        except immich.ChecksumMismatch:
            return "changed"
        except immich.ImmichFailed:
            return "pending"
        origin(self.opened, version, "phone", item, None, self.now)
        self.mapped(item, version, None, None, True)
        return None

    def intent(self, export: Export | None) -> ManagedImportIntent:
        intent = ManagedImportIntent
        query = select(intent).where(intent.person_id == self.person.id, intent.owner_id == str(self.person.immich_user_id), intent.kind == KIND,
                                     intent.export_id.is_(None) if export is None else intent.export_id == export.id).order_by(intent.id).limit(1)
        found = self.opened.execute(query).scalar_one_or_none()
        if found is None:
            db.write_lock(self.opened)
            found = self.opened.execute(query).scalar_one_or_none()
            if found is None:
                found = intent(person_id=self.person.id, export_id=None if export is None else export.id, owner_id=str(self.person.immich_user_id),
                               kind=KIND, resource_manifest=MANIFEST, created_at=self.now)
                self.opened.add(found)
                self.opened.flush()
            self.opened.commit()
        return found

    def receipt(self, intent: ManagedImportIntent, item: MediaItem, handle: BinaryIO) -> int | None:
        query = receipt_query(intent, item)
        found = self.opened.execute(query).scalar_one_or_none()
        if found is not None:
            return found
        pinned = paths.OPEN_FILES / str(handle.fileno())
        tags = self.tools.read([pinned]).get(pinned)
        owner = owner_values(self.opened, item.id)
        if tags is None or "Error" in tags:
            if owner is None:
                return None
            tags = {}
        kind: managed_metadata.Kind = "VIDEO" if PurePosixPath(item.path).suffix.lower() in media.VIDEO_SUFFIXES else "IMAGE"
        borrowed = self.borrowed.get(item.id) if item.sidecar_json is None else None
        google = xmp.GoogleMetadata.of(item.sidecar_json if borrowed is None else borrowed)
        intended = managed_metadata.intend(tags, google, kind, corrects=not item.sidecar_from_still and borrowed is None, name=PurePosixPath(item.path).name,
                                           owner=owner or managed_metadata.OwnerValues())
        db.write_lock(self.opened)
        found = self.opened.execute(query).scalar_one_or_none()
        current = self.opened.get(MediaItem, item.id, populate_existing=True)
        export = None if current is None or current.export_id is None else self.opened.get(Export, current.export_id, populate_existing=True)
        if found is None and (current is None or (current.person_id, current.path, current.sha1, current.bytes) != (self.person.id, item.path, item.sha1, item.bytes)
                              or (export is not None and export.status != IMPORTED and not alone_after(self.opened, item.id, export))
                              or left_out(self.opened, [item.id])):
            self.opened.commit()
            raise Moved("the photo changed while the backfill ran")
        if found is None and item.id in self.unpaired and pair_refusal(self.opened, item.id) is not None:
            self.opened.commit()
            raise Moved("a new Live Photo was chosen while the backfill ran")
        if found is None:
            key = f"{KEY}{item.id}"
            row = ManagedImportReceipt(intent_id=intent.id, resource_key=key, compound_key=key, source_sha1=item.sha1, expected_bytes=item.bytes,
                                       expected_metadata=managed_metadata.snapshot(intended),
                                       hold_facts=managed_metadata.held_facts(tags, google, intended), updated_at=self.now)
            self.opened.add(row)
            self.opened.flush()
            managed_ingest.record_automatic_time(self.opened, row.id, intended, self.now)
            found = row.id
        self.opened.commit()
        return found

    def takeout(self, item: MediaItem, track: bool = True) -> None:
        self.held_receipt = None
        reason = self.takeout_problem(item)
        waiting = (track and reason in ("pending", *UNSETTLED) and self.held_receipt is not None
                   and managed_upload.fresh(self.opened, self.held_receipt).state in UNVERIFIED)
        if waiting and self.held_receipt is not None:
            self.awaiting[item.id] = self.held_receipt
        if reason is not None and reason != MOVED:
            self.exception(item, reason, self.held_receipt if reason == same_shot.HOLD else None, count=not waiting)

    def represented(self, item: MediaItem, intent: ManagedImportIntent) -> tuple[int, ManagedAssetOrigin | None] | None:
        receipt_id = self.opened.execute(receipt_query(intent, item)).scalar_one_or_none()
        hold = None if receipt_id is None else same_shot.hold_of(self.opened, receipt_id)
        if receipt_id is None or hold is None or hold.status != "represented":
            return None
        found = self.opened.execute(select(ManagedAssetOrigin).where(ManagedAssetOrigin.person_id == self.person.id, ManagedAssetOrigin.kind == "takeout",
                                                                     ManagedAssetOrigin.source_key == f"{same_shot.DECISION_PREFIX}{hold.id}")
                                    .execution_options(populate_existing=True)).scalar_one_or_none()
        return receipt_id, found

    def map_represented(self, item: MediaItem, intent: ManagedImportIntent) -> str | None:
        self.opened.commit()
        db.write_lock(self.opened)
        settled = self.represented(item, intent)
        current = self.opened.get(MediaItem, item.id, populate_existing=True)
        person = self.opened.get(Person, self.person.id, populate_existing=True)
        if (settled is None or current is None or current.person_id != self.person.id or person is None or person.managed_backfill != ON
                or person.immich_user_id != self.owner_id):
            self.opened.commit()
            return MOVED
        receipt_id, found = settled
        version = None if found is None else self.opened.get(ManagedAssetVersion, found.version_id, populate_existing=True)
        if version is None or version.state != pixel_source.VERIFIED or version.library_id is not None or version.owner_id != self.owner_id:
            record(self.opened, self.person, item.id, "unusable", self.now, None, receipt_id)
            self.opened.commit()
            self.report.exceptions["unusable"] += 1
            return MOVED
        record(self.opened, self.person, item.id, None, self.now, version.id, receipt_id)
        self.opened.commit()
        self.report.mapped += 1
        return None

    def pair_input(self, item: MediaItem, role: managed_compound.MemberRole, handle: BinaryIO,
                   still_sidecar: str | None = None) -> managed_compound.Planned | str:
        found = self.pair_plan(item, role, handle, still_sidecar)
        return found if isinstance(found, str) else found[0]

    def pair_plan(self, item: MediaItem, role: managed_compound.MemberRole, handle: BinaryIO,
                  still_sidecar: str | None = None) -> tuple[managed_compound.Planned, str | None] | str:
        pinned = paths.OPEN_FILES / str(handle.fileno())
        tags = self.tools.read([pinned]).get(pinned)
        if tags is None or "Error" in tags:
            return "unreadable"
        if role == "live_still" and managed_compound.embedded_motion(tags):
            return "pending"
        kind: managed_metadata.Kind = "IMAGE" if role == "live_still" else "VIDEO"
        borrowed = item.sidecar_from_still or (item.sidecar_json is None and still_sidecar is not None)
        sidecar = item.sidecar_json if item.sidecar_json is not None else still_sidecar
        google = xmp.GoogleMetadata.of(sidecar)
        intended = managed_metadata.intend(tags, google, kind, role, corrects=not borrowed, name=PurePosixPath(item.path).name)
        return managed_compound.Planned(f"{SOURCE}{item.id}", role, item.sha1, item.bytes, intended), managed_metadata.held_facts(tags, google, intended)

    def drive_pair(self, intent: ManagedImportIntent, pair: backfill_live.Pair, items: tuple[MediaItem, MediaItem],
                   frozen: managed_compound.Frozen, handles: list[BinaryIO], names: list[str]) -> str | None:
        if frozen.hold is not None:
            return frozen.hold
        still_id, video_id = (frozen.receipts.get(f"{SOURCE}{item.id}") for item in items)
        if still_id is None or video_id is None:
            return "live_partial"
        still, video = (managed_upload.fresh(self.opened, receipt_id) for receipt_id in (still_id, video_id))
        for item, receipt in zip(items, (still, video), strict=True):
            if (receipt.source_sha1, receipt.expected_bytes) != (item.sha1, item.bytes):
                return "changed"
        if still.state == video.state == "committed":
            return None
        try:
            decision, linked = managed_upload.preflight_matches(self.reader, still, video)
            if decision == "conflict":
                managed_compound.set_hold(self.opened, intent.id, pair.key, managed_compound.CONFLICT)
                return managed_compound.CONFLICT
            if linked is not None:
                for row, asset_id in zip((still, video), linked, strict=True):
                    managed_upload.move(self.opened, row, ("prepared",), self.now, state="returned", asset_id=asset_id, upload_outcome="duplicate")
        except immich.ImmichFailed:
            self.opened.rollback()
            return "pending"

        def resource(row: ManagedImportReceipt, handle: BinaryIO, name: str) -> managed_metadata.Resource:
            def original() -> immich.UploadSource:
                handle.seek(0)
                return immich.UploadSource(handle, row.expected_bytes, row.source_sha1)
            return managed_metadata.Resource(row.id, original, name)

        report = managed_metadata.complete_live_photo(self.opened, self.reader, resource(video, handles[1], names[1]),
                                                      resource(still, handles[0], names[0]), self.now, self.tools.pause)
        if report.outcome == "unusable":
            managed_compound.set_hold(self.opened, intent.id, pair.key, managed_compound.UNUSABLE)
            return "unusable"
        for receipt_id in (still_id, video_id):
            row = managed_upload.fresh(self.opened, receipt_id)
            if row.metadata_hold in managed_ingest.TERMINAL:
                return row.metadata_hold
            if managed_ingest.gave_up(self.opened, row, self.now):
                return managed_ingest.NOT_SETTLED
        return None if report.outcome == "verified" else "pending"

    def takes_chosen_files(self, pair: backfill_live.Pair, items: tuple[MediaItem, MediaItem]) -> bool:
        record = pair_records(self.opened, self.person, [pair])[pair]
        now = {f"{SOURCE}{item.id}": (item.sha1, item.bytes) for item in items}
        return (record.compound is not None and record.stands(pair) and record.unsent()
                and any((row.source_sha1, row.expected_bytes) != now[row.resource_key] for row in record.receipts) and pair_as_is(self.opened, pair)
                and not copied_of(self.opened, pair.items, record.receipt_ids()))

    def takeout_pair_problem(self, intent: ManagedImportIntent, pair: backfill_live.Pair, items: tuple[MediaItem, MediaItem],
                             wanted: Callable[[], bool]) -> str | None:
        names = [PurePosixPath(item.path).name for item in items]
        if not all(managed_ingest.nameable(name) for name in names):
            return "name_refused"
        if managed_manifest.resource_of(intent.resource_manifest) != "media_item":
            return "pending"
        previous = managed_compound.settled(self.opened, intent.id, pair.key)
        if previous is not None and previous.hold is not None:
            return previous.hold
        if previous is not None and previous.committed_at is not None:
            return None
        again = previous is not None and self.takes_chosen_files(pair, items)
        self.opened.commit()
        with contextlib.ExitStack() as stack:
            try:
                handles = [stack.enter_context(paths.open_library_file(self.photos, self.person.slug, item.path)) for item in items]
                if any(item.bytes <= 0 or os.fstat(handle.fileno()).st_size != item.bytes or sha1_of(handle) != item.sha1
                       for item, handle in zip(items, handles, strict=True)):
                    return "changed"
                members = [] if previous is not None and not again else [self.pair_input(items[0], "live_still", handles[0]),
                                                          self.pair_input(items[1], "live_video", handles[1], items[0].sidecar_json)]
            except (ValueError, FileNotFoundError, NotADirectoryError, IsADirectoryError):
                return "missing"
            except (exiftool.Missing, exiftool.Unreadable, OSError):
                return "pending"
            plans = [member for member in members if not isinstance(member, str)]
            if len(plans) != len(members):
                return next(member for member in members if isinstance(member, str))
            try:
                if previous is None:
                    frozen = managed_compound.freeze(self.opened, intent.id, pair.key, plans, self.now, wanted)
                elif again:
                    frozen = managed_compound.freeze_again(self.opened, previous.id, plans, self.now, lambda: wanted() and self.takes_chosen_files(pair, items))
                    monitoring.log("a frozen Live Photo took the files its owner chose", compound=previous.id)
                else:
                    db.write_lock(self.opened)
                    if not wanted():
                        self.opened.rollback()
                        return MOVED
                    frozen = managed_compound.frozen(self.opened, previous)
                    self.opened.commit()
            except managed_compound.Refused:
                return MOVED
            return self.drive_pair(intent, pair, items, frozen, handles, [managed_metadata.sendable_name(name, handle) for name, handle in zip(names, handles, strict=True)])

    def takeout_pair(self, pair: backfill_live.Pair, items: tuple[MediaItem, MediaItem], frozen: bool) -> None:
        self.handled.update(pair.items)
        saved = [contents(item) for item in items]
        export = self.opened.get(Export, pair.export, populate_existing=True)
        if export is None or export.status != IMPORTED:
            self.pair_exception(items, "export_unfinished")
            return
        motion = None if frozen else self.motion_of(items)
        if motion is not None:
            self.motion_pair(items, motion)
            return
        if not frozen and any(copied(self.opened, item.id) for item in items):
            self.copied_pair(items)
            return
        intent = self.intent(export)

        def current() -> bool:
            found = self.opened.get(Export, pair.export, populate_existing=True)
            return found is not None and found.status == IMPORTED and self.current(pair.items, saved)

        def wanted() -> bool:
            if not current() or left_out(self.opened, list(pair.items)):
                return False
            if frozen:
                return True
            if any(copied(self.opened, item.id) for item in items):
                return False
            if self.chosen.get(pair.still) == pair:
                return owner_paired(self.opened, pair)
            check = backfill_live.recorded(self.opened, self.person.id, pair.items, pair.items, pair.export)
            return check.pairs.get(pair.still) == pair

        reason = self.takeout_pair_problem(intent, pair, items, wanted)
        if reason == managed_compound.CONFLICT and not new_live_chosen(self.opened, pair.items):
            reason = self.conflict_alone(intent, pair, items)
            if reason is None:
                return
        if reason == managed_compound.CONFLICT:
            members = {row.resource_key: row.id for row in managed_metadata.members(self.opened, intent.id, pair.key)}
            self.pair_exception(items, reason, {item.id: members[f"{SOURCE}{item.id}"] for item in items if f"{SOURCE}{item.id}" in members})
            return
        if reason is not None:
            if reason != MOVED:
                self.pair_exception(items, reason)
            return
        rows = {row.resource_key: row for row in managed_metadata.members(self.opened, intent.id, pair.key)}
        still, video = (rows.get(f"{SOURCE}{half}") for half in pair.items)
        if still is None or video is None or still.state != "committed" or video.state != "committed" or still.asset_id is None or video.asset_id is None:
            self.pair_exception(items, "pending")
            return
        self.finish_pair(items, (still.asset_id, video.asset_id), (still, video), "takeout", current)

    def motion_of(self, items: tuple[MediaItem, MediaItem]) -> str | None:
        still, video = items
        with contextlib.ExitStack() as stack:
            try:
                handle = stack.enter_context(paths.open_library_file(self.photos, self.person.slug, still.path))
                pinned = paths.OPEN_FILES / str(handle.fileno())
                tags = self.tools.read([pinned]).get(pinned)
            except (ValueError, OSError, exiftool.Missing, exiftool.Unreadable):
                return None
            if tags is None or "Error" in tags or not managed_compound.embedded_motion(tags):
                return None
            try:
                clip = stack.enter_context(paths.open_library_file(self.photos, self.person.slug, video.path))
                if any(item.bytes <= 0 or os.fstat(source.fileno()).st_size != item.bytes or sha1_of(source) != item.sha1
                       for item, source in ((still, handle), (video, clip))):
                    return "changed"
                embedded = self.tools.motion(pinned)
            except (ValueError, FileNotFoundError, NotADirectoryError, IsADirectoryError):
                return "missing"
            except (exiftool.Missing, exiftool.Unreadable, OSError):
                return "pending"
        return managed_compound.motion(embedded, (video.sha1, video.bytes))

    def alone(self, pair: tuple[MediaItem, MediaItem], items: Sequence[MediaItem]) -> None:
        still, video = pair
        if video.sidecar_json is None and still.sidecar_json is not None:
            self.borrowed[video.id] = still.sidecar_json
        for item in items:
            row = self.row_of(item.id)
            if row is None or row.outcome not in SETTLED:
                self.takeout(item)

    def lone_halves(self, items: Sequence[MediaItem], halves: Collection[int], recorded: backfill_live.Groups, frozen: backfill_live.Groups) -> set[int]:
        found = [item for item in items if item.id in halves and item.id not in frozen.holds and item.id not in recorded.pairs
                 and recorded.holds.get(item.id, LIVE_DEAD_END) == LIVE_DEAD_END and placed(self.person, item)]
        if not found:
            return set()
        return {item.id for item in found} - set().union(*(refused for _cause, refused in self.lone_refusals(found)))

    def lone_refusals(self, found: Sequence[MediaItem]) -> list[tuple[str, set[int]]]:
        ids = [item.id for item in found]
        moving = set(self.opened.scalars(select(ManagedBackfillItem.item_id).where(ManagedBackfillItem.item_id.in_(ids), ManagedBackfillItem.motion.is_not(None))))
        return [(REPRESENTED, represented_companions(self.opened, found)), ("may_be_in_immich", copied_of(self.opened, ids)),
                ("copy_being_removed", copy_removals.removing(self.opened, ids)), ("live_choice_recorded", set(live_choices(self.opened, ids))),
                ("left_out", left_out(self.opened, ids)), (MOTION_RECORDED, moving)]

    def decide_alone(self, item: MediaItem, then: str) -> bool:
        self.opened.commit()
        db.write_lock(self.opened)
        current = self.opened.get(MediaItem, item.id, populate_existing=True)
        row = self.row_of(item.id)
        if (current is None or current.person_id != self.person.id or (current.sha1, current.bytes, current.path) != (item.sha1, item.bytes, item.path)
                or (row is not None and (row.outcome != "exception" or row.motion is not None)) or live_choices(self.opened, [item.id])
                or copied(self.opened, item.id) or copy_removals.removing(self.opened, [item.id])):
            self.opened.commit()
            return False
        return self.alone_recorded(item, then, "a Live Photo half Darkroom cannot pair goes to Immich alone")

    def alone_recorded(self, item: MediaItem, then: str, said: str) -> bool:
        record(self.opened, self.person, item.id, LIVE_DEAD_END, self.now, None, None)
        self.opened.flush()
        row = self.row_of(item.id)
        if row is None:
            self.opened.rollback()
            return False
        self.opened.add(ManagedBackfillDecision(backfill_item_id=row.id, action=OWNER_HALF_ALONE, prior_reason=LIVE_DEAD_END, prior_since=row.since,
                                                decided_by_person_id=None, decided_at=self.now))
        kind, text = HALF_ALONE_EVENT
        events.record(self.opened, self.now, kind, f"backfill {row.id}", text)
        if then != LIVE_DEAD_END:
            record(self.opened, self.person, item.id, then, self.now, None, None)
        self.opened.commit()
        monitoring.log(said, item=item.id)
        return True

    def lone_backlog(self, only: int | None) -> None:
        row = ManagedBackfillItem
        imported = or_(MediaItem.export_id.is_(None), exists(select(Export.id).where(Export.id == MediaItem.export_id, Export.status == IMPORTED)))
        query = (select(MediaItem).join(row, row.item_id == MediaItem.id)
                 .where(row.person_id == self.person.id, row.outcome == "exception", row.reason == LIVE_DEAD_END, row.motion.is_(None),
                        MediaItem.person_id == self.person.id, known_contents(), google_only(self.person), imported,
                        ~transfer_ledger.moved(self.person.id), *(() if only is None else (MediaItem.id == only,)))
                 .order_by(MediaItem.id))
        found = self.opened.scalars(query).all()
        if not found:
            return
        takeouts = self.sources = takeout_sources(self.opened, self.person)
        halves = live_halves(self.opened, self.person, takeouts, found)
        ids = {item.id for item in found}
        frozen = backfill_live.frozen(self.opened, self.person.id, self.owner_id, ids)
        recorded = backfill_live.recorded(self.opened, self.person.id, halves - frozen.holds.keys(), {item.id for item in takeouts})
        lone = self.lone_halves(found, halves, recorded, frozen)
        for item in found:
            if item.id in lone:
                self.decide_alone(item, "pending")

    def held_clips(self, only: int | None, *selected: ColumnElement[bool]) -> list[tuple[ManagedBackfillItem, MediaItem]]:
        row = ManagedBackfillItem
        found = self.opened.execute(select(row, MediaItem).join(MediaItem, MediaItem.id == row.item_id)
                                    .where(row.person_id == self.person.id, row.outcome == "exception", row.reason == LIVE_DEAD_END, row.motion.in_(MOTIONS),
                                           *selected, *(() if only is None else (MediaItem.id == only,)))
                                    .order_by(MediaItem.id)).all()
        return [(held, item) for held, item in found if is_video(PurePosixPath(item.path))]

    def motion_backlog(self, only: int | None) -> None:
        imported = or_(MediaItem.export_id.is_(None), exists(select(Export.id).where(Export.id == MediaItem.export_id, Export.status == IMPORTED)))
        found = self.held_clips(only, MediaItem.person_id == self.person.id, known_contents(), google_only(self.person), imported,
                                ~transfer_ledger.moved(self.person.id))
        planned = [Planned(clip.id, contents(clip), str(held.motion), *self.planned_still(held, plan[0])) for held, clip in found
                   if (plan := self.clip_plan(clip, held))[2] is None and (held.motion != COVERED or plan[0] is not None)]
        for one in planned:
            if one.motion == COVERED:
                self.cover_clip(one)
            else:
                self.clip_alone(one)

    def planned_still(self, held: ManagedBackfillItem, still: MediaItem | None) -> tuple[int | None, tuple[str, str, int, str, int | None] | None]:
        return (still.id, contents(still)) if held.motion == COVERED and still is not None else (None, None)

    def clip_plan(self, clip: MediaItem, held: ManagedBackfillItem) -> tuple[MediaItem | None, str, str | None]:
        if held.motion == COVERED:
            still = self.covering_still(held)
            if still is None:
                return None, NOT_FOUND, "still_not_found"
            state = self.still_state(still)
            if state != MAPPED_STILL:
                return still, state, "still_not_mapped"
        else:
            still, state = self.nearby_still(clip, held)
            if still is not None and (self.still_state(still) if state in (UNRECORDED, OTHER_EXPORT) else state) == STILL_WAITING:
                return still, state, "still_waiting"
        mine = None if held.motion == COVERED else own_receipt(self.opened, self.person, clip)
        if clip.id in copied_of(self.opened, [clip.id], () if mine is None else (mine,)):
            return still, state, "may_be_in_immich"
        if copy_removals.removing(self.opened, [clip.id]):
            return still, state, "copy_being_removed"
        if live_choices(self.opened, [clip.id]):
            return still, state, "live_choice_recorded"
        return still, state, None

    def covering_still(self, held: ManagedBackfillItem) -> MediaItem | None:
        found = None if held.covered_by_item_id is None else self.opened.get(MediaItem, held.covered_by_item_id, populate_existing=True)
        return found if found is not None and found.person_id == self.person.id and is_still(PurePosixPath(found.path)) else None

    def nearby_still(self, clip: MediaItem, held: ManagedBackfillItem) -> tuple[MediaItem | None, str]:
        path = PurePosixPath(clip.path)
        row = ManagedBackfillItem
        nearby = self.opened.execute(select(MediaItem, row.motion).outerjoin(row, and_(row.item_id == MediaItem.id, row.person_id == self.person.id))
                                     .where(MediaItem.person_id == self.person.id, MediaItem.id != clip.id, MediaItem.source == "takeout",
                                            MediaItem.path.startswith(f"{path.parent}/", autoescape=True))
                                     .order_by(MediaItem.id).execution_options(populate_existing=True)).tuples().all()
        stills = [(item, motion) for item, motion in nearby if named_together(path, PurePosixPath(item.path))]
        same = [(item, motion) for item, motion in stills if item.export_id == clip.export_id]
        chosen = same or stills
        if len(chosen) != 1:
            return None, AMBIGUOUS if chosen else NOT_FOUND
        still, motion = chosen[0]
        if not same:
            return still, OTHER_EXPORT
        return still, self.still_state(still) if motion == held.motion else UNRECORDED

    def still_state(self, still: MediaItem) -> str:
        if self.still_version(still.id) is not None:
            return MAPPED_STILL
        if self.opened.scalar(select(MediaItem.id).where(MediaItem.id == still.id, *left_to_do(self.person))) is not None:
            return STILL_WAITING
        row = self.row_of(still.id)
        if row is None:
            return "no_row"
        if row.outcome == "mapped":
            return "mapped_unverified"
        if row.outcome == "exception":
            held = f"held_{row.reason}"
            return held if held in MOTION_STILLS else HELD_OTHER
        return row.outcome

    def clip_stands(self, one: Planned) -> bool:
        person = self.opened.get(Person, self.person.id, populate_existing=True)
        current = self.opened.get(MediaItem, one.clip, populate_existing=True)
        held = self.row_of(one.clip)
        if (person is None or person.managed_backfill != ON or person.immich_user_id != self.owner_id or current is None or contents(current) != one.clip_contents
                or not owned(self.opened, self.person, current) or held is None or (held.outcome, held.reason, held.motion) != ("exception", LIVE_DEAD_END, one.motion)):
            return False
        export = None if current.export_id is None else self.opened.get(Export, current.export_id, populate_existing=True)
        if current.export_id is not None and (export is None or export.status != IMPORTED):
            return False
        found, _state, refused = self.clip_plan(current, held)
        return refused is None and (one.motion != COVERED or (found is not None and found.id == one.still and contents(found) == one.still_contents))

    def cover_clip(self, one: Planned) -> None:
        self.opened.commit()
        db.write_lock(self.opened)
        kept = self.still_version(one.still) if one.still is not None and self.clip_stands(one) else None
        held = self.row_of(one.clip)
        if kept is None or held is None:
            self.opened.commit()
            return
        held.outcome, held.reason, held.version_id, held.receipt_id, held.checked_at, held.since = COVERED, None, kept.version_id, None, self.now, self.now
        held.covered_by_item_id = one.still
        self.opened.commit()
        self.report.covered += 1
        monitoring.log("a motion clip held as a Live Photo half is covered by its mapped still", item=one.clip)

    def clip_alone(self, one: Planned) -> bool:
        self.opened.commit()
        db.write_lock(self.opened)
        clip = self.opened.get(MediaItem, one.clip, populate_existing=True)
        if clip is None or not self.clip_stands(one):
            self.opened.commit()
            return False
        return self.alone_recorded(clip, "pending", "a motion clip held as a Live Photo half goes to Immich alone")

    def export_cause(self, item: MediaItem) -> str | None:
        if phone_original(self.person, item) or item.export_id is None:
            return None
        status = self.opened.scalar(select(Export.status).where(Export.id == item.export_id))
        return None if status == IMPORTED else f"export_{status or 'missing'}"

    def held_motion(self) -> dict[str, int]:
        found = self.held_clips(None)
        counted: Counter[str] = Counter()
        for held, clip in found:
            _still, state, cause = self.clip_plan(clip, held)
            outside = outside_cause(self.opened, self.person, clip, None)
            first = outside if outside != "other" else self.export_cause(clip) or cause or "nothing_refuses"
            counted[SEPARATOR.join((str(held.motion), state, first))] += 1
        return {"items": len(found), **dict(sorted(counted.items()))}

    def named_safely(self, item: MediaItem) -> str | None:
        name = safe_name(PurePosixPath(item.path).name)
        if name is None or not placed(self.person, item):
            return None
        self.opened.commit()
        db.write_lock(self.opened)
        current = self.opened.get(MediaItem, item.id, populate_existing=True)
        row = self.row_of(item.id)
        if (current is None or current.person_id != self.person.id or contents(current) != contents(item)
                or (row is not None and (row.outcome != "exception" or row.motion is not None)) or decided(self.opened, item.id, OWNER_NAME) is not None
                or copied(self.opened, item.id) or live_half(self.opened, self.person, item)):
            self.opened.commit()
            return None
        record(self.opened, self.person, item.id, NAME_REFUSED, self.now, None, None)
        self.opened.flush()
        row = self.row_of(item.id)
        if row is None:
            self.opened.rollback()
            return None
        self.opened.add(ManagedBackfillDecision(backfill_item_id=row.id, action=OWNER_NAME, prior_reason=NAME_REFUSED, prior_since=row.since,
                                                decided_by_person_id=None, decided_at=self.now, upload_name=name))
        kind, text = SAFE_NAME_EVENT
        events.record(self.opened, self.now, kind, f"backfill {row.id}", text)
        self.opened.commit()
        monitoring.log("a photo whose name Immich refuses goes under a safe name", item=item.id)
        return name

    def safe_name_backlog(self, only: int | None, limit: int) -> None:
        row = ManagedBackfillItem
        query = (select(MediaItem).join(row, row.item_id == MediaItem.id)
                 .where(row.person_id == self.person.id, row.outcome == "exception", row.reason == NAME_REFUSED, row.motion.is_(None), ~owner_chose(OWNER_NAME),
                        MediaItem.person_id == self.person.id, known_contents(), google_only(self.person),
                        ~transfer_ledger.moved(self.person.id), *(() if only is None else (MediaItem.id == only,)))
                 .order_by(MediaItem.id))
        found = [item for item in self.opened.scalars(query).all() if safe_name(PurePosixPath(item.path).name) is not None]
        if not found:
            return
        refused = live_of(self.opened, [(self.person, item) for item in found]) | copied_of(self.opened, [item.id for item in found])
        named = 0
        for item in found:
            if named >= limit:
                return
            if item.id not in refused and self.named_safely(item) is not None:
                named += 1
                self.opened.commit()
                db.write_lock(self.opened)
                record(self.opened, self.person, item.id, "pending", self.now, None, None)
                self.opened.commit()

    def standing_backlog(self, only: int | None, limit: int) -> None:
        self.safe_name_backlog(only, limit)
        self.account_backlog(only, limit)
        self.description_backlog(only, limit)

    def only_account(self) -> int | None:
        serving = accounts.accounts_serving(self.opened, self.person.id)
        return next(iter(serving)) if len(serving) == 1 else None

    def account_chosen(self, item_id: int) -> bool:
        self.opened.commit()
        db.write_lock(self.opened)
        account = self.only_account()
        row = self.row_of(item_id)
        item = self.opened.get(MediaItem, item_id, populate_existing=True)
        if (account is None or row is None or item is None or item.person_id != self.person.id or row.outcome != "mapped" or row.reason != NO_SOURCE
                or decided(self.opened, item_id, OWNER_ACCOUNT) is not None or off_pixels(self.opened, item_id) or copy_removals.removing(self.opened, [item_id])):
            self.opened.commit()
            return False
        self.opened.add(ManagedBackfillDecision(backfill_item_id=row.id, action=OWNER_ACCOUNT, prior_reason=NO_SOURCE, prior_since=row.since,
                                                decided_by_person_id=None, decided_at=self.now, account_id=account, sha1=item.sha1, bytes=item.bytes))
        kind, text = ACCOUNT_EVENT
        events.record(self.opened, self.now, kind, f"backfill {row.id}", text)
        self.opened.commit()
        monitoring.log("a photo of a person with one Google account takes that account as its source", item=item_id)
        self.move_copies(item_id)
        return True

    def account_backlog(self, only: int | None, limit: int) -> None:
        row = ManagedBackfillItem
        if self.only_account() is None:
            return
        found = list(self.opened.scalars(select(row.item_id).join(MediaItem, MediaItem.id == row.item_id)
                                        .where(row.person_id == self.person.id, row.outcome == "mapped", row.reason == NO_SOURCE, MediaItem.person_id == self.person.id,
                                               ~transfer_ledger.moved(self.person.id), ~owner_chose(OWNER_ACCOUNT), ~owner_chose(OWNER_OFF_PIXELS), *(() if only is None else (row.item_id == only,)))
                                        .order_by(row.item_id)))
        removing = copy_removals.removing(self.opened, found)
        chosen = 0
        for item_id in found:
            if chosen >= limit:
                return
            if item_id not in removing and self.account_chosen(item_id):
                chosen += 1

    def drops_description(self, receipt: ManagedImportReceipt) -> bool:
        intent = self.opened.get(ManagedImportIntent, receipt.intent_id, populate_existing=True)
        tail = receipt.resource_key.removeprefix(KEY)
        item_id = int(tail) if tail.isdigit() and receipt.resource_key.startswith(KEY) else None
        if (intent is None or intent.kind != KIND or intent.person_id != self.person.id or intent.owner_id != self.owner_id or item_id is None
                or receipt.resource_key != f"{KEY}{item_id}" or receipt.resource_key != receipt.compound_key or receipt.metadata_hold != UNWRITABLE
                or not hold_resolutions.unsent(receipt) or getattr(managed_metadata.intended_of(receipt.expected_metadata), "role", None) != "single"):
            return False
        item = self.opened.get(MediaItem, item_id, populate_existing=True)
        row = self.row_of(item_id)
        tried = self.opened.execute(select(ManagedHoldResolution.id).where(ManagedHoldResolution.receipt_id == receipt.id,
                                                                          or_(ManagedHoldResolution.action == WITHOUT_DESCRIPTION,
                                                                              ManagedHoldResolution.state.in_(hold_resolutions.OPEN))).limit(1)).first()
        return (item is not None and item.person_id == self.person.id and (item.sha1, item.bytes) == (receipt.source_sha1, receipt.expected_bytes)
                and row is not None and row.outcome == "exception" and row.reason == UNWRITABLE and tried is None)

    def without_description(self, receipt_id: int) -> bool:
        self.opened.commit()
        db.write_lock(self.opened)
        receipt = self.opened.get(ManagedImportReceipt, receipt_id, populate_existing=True)
        if receipt is None or not self.drops_description(receipt):
            self.opened.commit()
            return False
        try:
            hold_resolutions.chosen_without_a_person(self.opened, receipt_id, WITHOUT_DESCRIPTION, self.now)
        except (hold_resolutions.Refused, hold_resolutions.Conflict, hold_resolutions.NoSuchHold):
            self.opened.rollback()
            return False
        self.opened.commit()
        monitoring.log("a photo whose description can't be written goes without it", receipt=receipt_id)
        return True

    def description_backlog(self, only: int | None, limit: int) -> None:
        receipt, intent, resolution = ManagedImportReceipt, ManagedImportIntent, ManagedHoldResolution
        tried = exists(select(resolution.id).where(resolution.receipt_id == receipt.id,
                                                   or_(resolution.action == WITHOUT_DESCRIPTION, resolution.state.in_(hold_resolutions.OPEN))))
        row = ManagedBackfillItem
        waiting = exists(select(row.id).where(row.person_id == self.person.id, row.outcome == "exception", row.reason == UNWRITABLE,
                                              receipt.resource_key == KEY + row.item_id.cast(String)))
        query = (select(receipt).join(intent, intent.id == receipt.intent_id)
                 .where(intent.kind == KIND, intent.person_id == self.person.id, intent.owner_id == self.owner_id, receipt.metadata_hold == UNWRITABLE,
                        receipt.state == "prepared", receipt.send_attempts == 0, receipt.send_lease_until.is_(None), receipt.resource_key == receipt.compound_key,
                        receipt.resource_key.startswith(KEY, autoescape=True), ~tried, waiting, *(() if only is None else (receipt.resource_key == f"{KEY}{only}",)))
                 .order_by(receipt.id))
        found = {int(held.resource_key.removeprefix(KEY)): held for held in self.opened.scalars(query).all() if held.resource_key.removeprefix(KEY).isdigit()}
        if not found:
            return
        items = {item.id: item for item in self.opened.scalars(select(MediaItem).where(MediaItem.id.in_(found), MediaItem.person_id == self.person.id,
                                                                                          ~transfer_ledger.moved(self.person.id)))}
        ready = [held.id for item_id, held in sorted(found.items(), key=lambda pair: pair[1].id)
                 if item_id in items and (items[item_id].sha1, items[item_id].bytes) == (held.source_sha1, held.expected_bytes)
                 and getattr(managed_metadata.intended_of(held.expected_metadata), "role", None) == "single"]
        dropped = 0
        for receipt_id in ready:
            if dropped >= limit:
                return
            if self.without_description(receipt_id):
                dropped += 1

    def held_pairs(self, only: int | None) -> None:
        compound, member, intent = ManagedCompound, ManagedCompoundMember, ManagedImportIntent
        mine = () if only is None else (exists(select(member.id).where(member.compound_id == compound.id, member.resource_key == f"{SOURCE}{only}")),)
        found = self.opened.execute(select(compound.id, intent.id).join(intent, intent.id == compound.intent_id)
                                    .where(intent.kind == KIND, intent.person_id == self.person.id, intent.owner_id == self.owner_id,
                                           compound.compound_key.startswith(backfill_live.LIVE_KEY, autoescape=True), compound.hold == OFFSET_HOLD,
                                           compound.committed_at.is_(None), ~transfer_ledger.moved_compound(self.person.id), *mine)
                                    .order_by(compound.id)).tuples().all()
        self.opened.commit()
        for compound_id, intent_id in found:
            self.release_pair(compound_id, intent_id, again=only is not None)

    def held_members(self, compound_id: int, intent_id: int) -> tuple[list[MediaItem], list[ManagedImportReceipt]] | None:
        held = self.opened.get(ManagedCompound, compound_id, populate_existing=True)
        if held is None:
            return None
        keys = dict(self.opened.execute(select(ManagedCompoundMember.role, ManagedCompoundMember.resource_key)
                                        .where(ManagedCompoundMember.compound_id == compound_id)).tuples().all())
        receipts = {row.resource_key: row for row in managed_metadata.members(self.opened, intent_id, held.compound_key)}
        roles = [keys.get(role) for role in ("live_still", "live_video")]
        if len(keys) != 2 or None in roles or set(receipts) != set(keys.values()):
            return None
        rows = [receipts[str(key)] for key in roles]
        items = [self.opened.get(MediaItem, number, populate_existing=True) if (number := backfill_live.item_id(str(key))) is not None else None for key in roles]
        intended = [managed_metadata.intended_of(row.expected_metadata) for row in rows]
        if (any(row.state != "prepared" or row.send_attempts or row.send_lease_until is not None or row.asset_id is not None
                or row.metadata_hold not in (None, OFFSET_HOLD) for row in rows)
                or any(found is None or found.hold not in (None, OFFSET_HOLD) for found in intended)
                or any(item is None or item.person_id != self.person.id or not placed(self.person, item) or (item.sha1, item.bytes) != (row.source_sha1, row.expected_bytes)
                       for item, row in zip(items, rows, strict=True))
                or self.opened.execute(select(ManagedHoldResolution.id).where(ManagedHoldResolution.receipt_id.in_([row.id for row in rows]),
                                                                            ManagedHoldResolution.state.in_(hold_resolutions.OPEN)).limit(1)).first() is not None):
            return None
        return [item for item in items if item is not None], rows

    def release_pair(self, compound_id: int, intent_id: int, again: bool) -> None:
        found = self.held_members(compound_id, intent_id)
        self.opened.commit()
        if found is None:
            return
        items, rows = found
        held = [row for row in rows if getattr(managed_metadata.intended_of(row.expected_metadata), "hold", None) is not None]
        if (not again and held and all(row.hold_facts is not None for row in held)) or left_out(self.opened, [item.id for item in items]):
            return
        with contextlib.ExitStack() as stack:
            try:
                handles = [stack.enter_context(paths.open_library_file(self.photos, self.person.slug, item.path)) for item in items]
                if any(item.bytes <= 0 or os.fstat(handle.fileno()).st_size != item.bytes or sha1_of(handle) != item.sha1
                       for item, handle in zip(items, handles, strict=True)):
                    return
                first = self.pair_plan(items[0], "live_still", handles[0])
                second = self.pair_plan(items[1], "live_video", handles[1], items[0].sidecar_json)
            except (ValueError, OSError, exiftool.Missing, exiftool.Unreadable):
                self.opened.rollback()
                return
        if isinstance(first, str) or isinstance(second, str):
            return
        (still, still_facts), (video, video_facts) = first, second
        self.released(compound_id, rows, items, (still, managed_compound.zoned_like_still(still, video)), (still_facts, video_facts))

    def released(self, compound_id: int, rows: list[ManagedImportReceipt], items: list[MediaItem], plans: tuple[managed_compound.Planned, managed_compound.Planned],
                 facts: tuple[str | None, str | None]) -> None:
        table = ManagedImportReceipt
        db.write_lock(self.opened)

        def unchanged(row: ManagedImportReceipt) -> ColumnElement[bool]:
            return and_(table.id == row.id, table.state == "prepared", table.send_attempts == 0, table.send_lease_until.is_(None), table.asset_id.is_(None),
                        table.updated_at == row.updated_at, table.expected_metadata == row.expected_metadata, table.source_sha1 == row.source_sha1,
                        or_(table.metadata_hold.is_(None), table.metadata_hold == OFFSET_HOLD),
                        ~exists().where(ManagedHoldResolution.receipt_id == table.id, ManagedHoldResolution.state.in_(hold_resolutions.OPEN)))

        held = self.opened.get(ManagedCompound, compound_id, populate_existing=True)
        if held is None or held.hold != OFFSET_HOLD or held.committed_at is not None:
            self.opened.commit()
            return
        if any(plan.intended.hold is not None for plan in plans):
            for row, fact in zip(rows, facts, strict=True):
                if getattr(managed_metadata.intended_of(row.expected_metadata), "hold", None) is not None and fact is not None:
                    self.opened.connection().execute(update(table).where(unchanged(row)).values(hold_facts=fact))
            self.opened.commit()
            return
        written = [self.opened.connection().execute(update(table).where(unchanged(row)).values(
            expected_metadata=managed_metadata.snapshot(plan.intended), metadata_hold=None, hold_facts=None, updated_at=self.now)).rowcount
            for row, plan in zip(rows, plans, strict=True)]
        cleared = self.opened.connection().execute(update(ManagedCompound).where(ManagedCompound.id == compound_id, ManagedCompound.hold == OFFSET_HOLD,
                                                                                 ManagedCompound.committed_at.is_(None)).values(hold=None)).rowcount
        if written != [1, 1] or cleared != 1:
            self.opened.rollback()
            return
        for row, plan in zip(rows, plans, strict=True):
            managed_ingest.record_automatic_time(self.opened, row.id, plan.intended, self.now, released=True)
        for item in items:
            reopen(self.opened, self.person, item.id, self.now)
        self.opened.commit()
        monitoring.log("a Live Photo held for its time zone was released", compound=compound_id)

    def chosen_alone(self, item: MediaItem, pair: backfill_live.Pair | None, sources: dict[int, MediaItem]) -> None:
        self.handled.add(item.id)
        still, video = (None, None) if pair is None else (sources.get(pair.still), sources.get(pair.video))
        if still is not None and video is not None:
            self.alone((still, video), [item])
        else:
            self.takeout(item)

    def copied_pair(self, items: tuple[MediaItem, MediaItem]) -> None:
        try:
            trashed = managed_upload.any_trashed(self.reader, [item.sha1 for item in items])
        except immich.ImmichFailed:
            self.opened.rollback()
            self.pair_exception(items, "pending")
            return
        if not trashed:
            self.alone(items, items)
            return
        sent = [receipt for item in items if (receipt := self.single_receipt(item)) is not None]
        self.pair_exception(items, managed_compound.CONFLICT, {item.id: sent[0] for item in items} if sent else None)

    def single_receipt(self, item: MediaItem) -> int | None:
        row = self.row_of(item.id)
        if row is not None and row.receipt_id is not None:
            return row.receipt_id
        query = (select(ManagedImportReceipt.id).join(ManagedImportIntent, ManagedImportIntent.id == ManagedImportReceipt.intent_id)
                 .where(ManagedImportIntent.kind == KIND, ManagedImportIntent.person_id == self.person.id, ManagedImportReceipt.resource_key == f"{KEY}{item.id}")
                 .order_by(ManagedImportReceipt.id).limit(1))
        return self.opened.execute(query).scalar_one_or_none()

    def conflict_alone(self, intent: ManagedImportIntent, pair: backfill_live.Pair, items: tuple[MediaItem, MediaItem]) -> str | None:
        members = managed_metadata.members(self.opened, intent.id, pair.key)
        self.opened.commit()
        if len(members) != 2 or any(row.state != "prepared" or row.send_attempts or row.asset_id is not None for row in members):
            return managed_compound.CONFLICT
        try:
            seen = managed_upload.matches(self.reader, [item.sha1 for item in items])
        except immich.ImmichFailed:
            self.opened.rollback()
            return "pending"
        left_out_before = any([trashed_pairs.matched_only(self.opened, f"{KEY}{item.id}") for item in items])
        self.opened.commit()
        if left_out_before or any(found is not None and found.trashed for found in seen):
            return self.leave_trashed_pair(pair, items, seen)
        if pair_as_is(self.opened, pair):
            return managed_compound.CONFLICT
        self.unpaired.update(pair.items)
        try:
            self.alone(items, items)
        finally:
            self.unpaired.difference_update(pair.items)
        return None

    def leave_trashed_pair(self, pair: backfill_live.Pair, items: tuple[MediaItem, MediaItem], seen: list[immich.BulkMatch | None]) -> str | None:
        still, video = items
        if video.sidecar_json is None and still.sidecar_json is not None:
            self.borrowed[video.id] = still.sidecar_json
        self.unpaired.update(pair.items)
        try:
            for item, found in zip(items, seen, strict=True):
                row = self.row_of(item.id)
                if row is not None and row.outcome in (*SETTLED, DECLINED, OWNER_DECLINED):
                    continue
                if not self.only_matched(item):
                    continue
                if found is None or found.trashed:
                    self.exception(item, DECLINED)
                else:
                    self.takeout(item)
        finally:
            self.unpaired.difference_update(pair.items)
        return None

    def only_matched(self, item: MediaItem) -> bool:
        self.opened.commit()
        db.write_lock(self.opened)
        current = self.opened.get(MediaItem, item.id, populate_existing=True)
        if current is None or current.person_id != self.person.id:
            self.opened.commit()
            return False
        if self.row_of(item.id) is None:
            record(self.opened, self.person, item.id, "pending", self.now, None, None)
            self.opened.flush()
        row = self.row_of(item.id)
        kind, text = trashed_pairs.EVENT
        if row is not None and not trashed_pairs.recorded(self.opened, row.id):
            events.record(self.opened, self.now, kind, f"backfill {row.id}", text)
        self.opened.commit()
        return row is not None

    def motion_pair(self, items: tuple[MediaItem, MediaItem], motion: str) -> None:
        if motion not in MOTIONS:
            self.pair_exception(items, motion)
            return
        still, video = items
        self.motions[still.id] = (video.id, motion, ((still.sha1, still.bytes), (video.sha1, video.bytes)))
        for item in (still,) if motion == COVERED else items:
            row = self.row_of(item.id)
            if row is None or row.outcome != "mapped":
                self.takeout(item)

    def row_of(self, item_id: int) -> ManagedBackfillItem | None:
        return self.opened.execute(select(ManagedBackfillItem).where(ManagedBackfillItem.item_id == item_id, ManagedBackfillItem.person_id == self.person.id)
                                   .execution_options(populate_existing=True)).scalar_one_or_none()

    def motion_outcomes(self) -> None:
        for still_id, (video_id, motion, probed) in self.motions.items():
            self.opened.commit()
            db.write_lock(self.opened)
            alone = (still_id,) if motion == COVERED else (still_id, video_id)
            self.opened.execute(update(ManagedBackfillItem).where(ManagedBackfillItem.item_id.in_(alone), ManagedBackfillItem.person_id == self.person.id)
                                .values(motion=motion))
            self.opened.commit()
            if motion == COVERED:
                self.cover(still_id, video_id, probed)

    def still_version(self, still_id: int) -> ManagedBackfillItem | None:
        row = self.row_of(still_id)
        still = self.opened.get(MediaItem, still_id, populate_existing=True)
        if row is None or row.outcome != "mapped" or row.version_id is None or still is None or still.person_id != self.person.id:
            return None
        version = self.opened.get(ManagedAssetVersion, row.version_id, populate_existing=True)
        if (version is None or version.state != pixel_source.VERIFIED or version.library_id is not None or version.owner_id != self.owner_id
                or (version.sha1, version.bytes) != (still.sha1, still.bytes)):
            return None
        return row

    def cover(self, still_id: int, video_id: int, probed: tuple[tuple[str, int], tuple[str, int]]) -> None:
        self.opened.commit()
        db.write_lock(self.opened)
        video = self.opened.get(MediaItem, video_id, populate_existing=True)
        still = self.opened.get(MediaItem, still_id, populate_existing=True)
        if video is None or still is None or video.person_id != self.person.id or ((still.sha1, still.bytes), (video.sha1, video.bytes)) != probed:
            self.opened.commit()
            return
        kept = self.still_version(still_id)
        held = self.row_of(still_id)
        reason = None
        if kept is None:
            reason = held.reason if held is not None and held.outcome == "exception" and held.reason is not None else "pending"
        row = self.row_of(video_id)
        if row is not None and row.outcome == OWNER_DECLINED:
            self.opened.commit()
            return
        if row is None:
            row = ManagedBackfillItem(person_id=self.person.id, item_id=video_id, outcome="exception", reason="pending", checked_at=self.now, since=self.now)
            self.opened.add(row)
        trashed = held is not None and held.outcome == DECLINED
        if trashed:
            reason = None
        outcome = DECLINED if trashed else "exception" if kept is None else COVERED
        if (row.outcome, row.reason) != (outcome, reason):
            row.since = self.now
        row.outcome, row.reason, row.version_id, row.receipt_id, row.checked_at = outcome, reason, None if kept is None else kept.version_id, None, self.now
        row.covered_by_item_id, row.motion = still_id, COVERED
        self.opened.commit()
        if trashed:
            self.report.declined += 1
        elif reason is None:
            self.report.covered += 1
        else:
            self.report.exceptions[reason] += 1

    def stall(self, item: MediaItem, cause: str) -> tuple[str, None]:
        self.stalled[item.id] = backfill_diagnostics.stalled(cause, item.path, item.bytes)
        return "pending", None

    def sent(self, item: MediaItem, intent: ManagedImportIntent, name: str) -> tuple[str | int, Report | None]:
        self.stalled.pop(item.id, None)
        known = self.opened.execute(receipt_query(intent, item)).scalar_one_or_none()
        if known is not None:
            row = managed_upload.fresh(self.opened, known)
            if row.state == "committed":
                return known, Report("verified", "the receipt is committed")
            if row.metadata_hold in managed_ingest.TERMINAL:
                return known, Report("held", "the receipt is held for review")
        with contextlib.ExitStack() as handles:
            try:
                handle = handles.enter_context(paths.open_library_file(self.photos, self.person.slug, item.path, read_folders(self.person, item)))
                same = item.bytes > 0 and os.fstat(handle.fileno()).st_size == item.bytes and sha1_of(handle) == item.sha1
            except (ValueError, FileNotFoundError, NotADirectoryError, IsADirectoryError):
                return "missing", None
            except OSError:
                return self.stall(item, "file_read")
            if not same:
                return "changed", None
            try:
                receipt_id = self.receipt(intent, item, handle)
            except Moved:
                return MOVED, None
            except (exiftool.Missing, exiftool.Unreadable, OSError):
                return self.stall(item, "receipt_read")
            if receipt_id is None:
                return "unreadable", None
            if not self.still_sendable(item, receipt_id):
                return MOVED, None
            if not self.map_exact_duplicate(receipt_id):
                return self.stall(item, "duplicate_check")
            def original() -> immich.UploadSource:
                handle.seek(0)
                return immich.UploadSource(handle, item.bytes, item.sha1)
            unsent = managed_upload.fresh(self.opened, receipt_id).asset_id is None
            report = managed_metadata.complete_receipt(self.opened, self.reader, managed_metadata.Resource(receipt_id, original, managed_metadata.sendable_name(name, handle)), self.now,
                                                       self.tools.pause, polls=1, last=False)
            after = managed_upload.fresh(self.opened, receipt_id)
            if unsent and after.asset_id is not None:
                self.report.sent += 1
            elif unsent and after.state == "outcome_unknown":
                self.report.failed += 1
            if report.outcome == "pending":
                self.stalled[item.id] = backfill_diagnostics.stalled(report.cause or "waiting", item.path, item.bytes)
            return receipt_id, report

    def map_exact_duplicate(self, receipt_id: int) -> bool:
        row = managed_upload.fresh(self.opened, receipt_id)
        intended = managed_metadata.intended_of(row.expected_metadata)
        if row.state != "prepared" or intended is None or (intended.hold is not None and intended.hold in managed_metadata.HELD_BEFORE_UPLOAD):
            return True
        try:
            found = managed_upload.recovered(self.reader, row)
        except immich.ImmichFailed:
            self.opened.rollback()
            return False
        if found is not None:
            managed_upload.move(self.opened, row, ("prepared",), self.now, state="returned", asset_id=found, upload_outcome="duplicate")
        return True

    def takeout_problem(self, item: MediaItem) -> str | None:
        name = PurePosixPath(item.path).name
        if not managed_ingest.nameable(name):
            safe = upload_name(self.opened, item.id) or self.named_safely(item)
            if safe is None:
                return "name_refused"
            name = safe
        export = None if item.export_id is None else self.opened.get(Export, item.export_id)
        intent = self.intent(export)
        if self.represented(item, intent) is not None:
            return self.map_represented(item, intent)
        receipt_id, outcome = self.sent(item, intent, name)
        if isinstance(receipt_id, str) or outcome is None:
            return str(receipt_id)
        self.held_receipt = receipt_id
        if outcome.outcome == "verified":
            outcome = managed_metadata.commit_compound(self.opened, self.reader, intent.id, f"{KEY}{item.id}", self.now)
        row = managed_upload.fresh(self.opened, receipt_id)
        if row.state != "committed":
            managed_ingest.gave_up(self.opened, row, self.now)
            self.opened.commit()
            row = managed_upload.fresh(self.opened, receipt_id)
            if row.metadata_hold == UNWRITABLE:
                self.exception(item, UNWRITABLE, count=False)
                if not self.without_description(receipt_id):
                    self.tally(UNWRITABLE, 1)
                return MOVED
            if row.metadata_hold is not None:
                return row.metadata_hold
            return "unusable" if outcome.outcome == "unusable" else "pending"
        intended = managed_metadata.intended_of(row.expected_metadata)
        try:
            version = version_of(self.opened, self.person, str(row.asset_id), row.source_sha1, row.expected_bytes,
                                 "IMAGE" if intended is None else intended.kind, None, str(row.metadata_evidence), self.now)
        except immich.NotCustody:
            self.opened.rollback()
            return "unusable"
        origin(self.opened, version, "takeout" if export is not None else "other", item, row, self.now)
        if phone_original(self.person, item):
            origin(self.opened, version, "phone", item, None, self.now)
        known = export is not None or item.source == "phone"
        self.mapped(item, version, None if known else NO_SOURCE, row.id, known)
        if not known and self.account_chosen(item.id):
            self.report.exceptions[NO_SOURCE] -= 1
            self.report.exceptions = +self.report.exceptions
        return None

    def checked(self, receipt_id: int, last: bool) -> bool:
        row = managed_upload.fresh(self.opened, receipt_id)
        if row.metadata_hold in managed_ingest.TERMINAL:
            return True
        if row.state == "returned" and row.asset_id is not None:
            managed_upload.read_back(self.opened, self.reader, row, self.now, self.tools.pause, polls=1)
            row = managed_upload.fresh(self.opened, receipt_id)
        if row.state == "bytes_verified":
            intended = managed_metadata.intended_of(row.expected_metadata)
            if intended is not None:
                managed_metadata.verify_metadata(self.opened, self.reader, row.id, intended, self.now, self.tools.pause, None, polls=1, last=last)
            row = managed_upload.fresh(self.opened, receipt_id)
        return row.state in ("metadata_verified", "committed") or row.metadata_hold in managed_ingest.TERMINAL

    def settle(self) -> None:
        for turn in range(VERIFY_ROUNDS):
            if not self.awaiting:
                break
            if turn:
                self.tools.pause(ROUND_SECONDS)
                self.now = self.base + (self.tools.clock() - self.began)
            for item_id, receipt_id in list(self.awaiting.items()):
                if not self.checked(receipt_id, turn == VERIFY_ROUNDS - 1):
                    continue
                del self.awaiting[item_id]
                item = self.opened.get(MediaItem, item_id, populate_existing=True)
                if item is not None:
                    self.takeout(item, track=False)
        for item_id, receipt_id in list(self.awaiting.items()):
            if managed_upload.fresh(self.opened, receipt_id).metadata_hold is not None:
                del self.awaiting[item_id]
                item = self.opened.get(MediaItem, item_id, populate_existing=True)
                if item is not None:
                    self.takeout(item, track=False)
        if self.awaiting:
            self.report.exceptions["pending"] += len(self.awaiting)

    def convert_deferred(self) -> None:
        unconverted = exists(select(PixelCopy.id).where(PixelCopy.item_id == ManagedBackfillItem.item_id,
                                                        ~exists(select(ManagedPixelSource.id).where(ManagedPixelSource.copy_id == PixelCopy.id))))
        rows = self.opened.execute(select(ManagedBackfillItem).where(ManagedBackfillItem.person_id == self.person.id, ManagedBackfillItem.outcome == "mapped",
                                                                    ManagedBackfillItem.version_id.is_not(None), unconverted,
                                                                    or_(ManagedBackfillItem.reason.is_(None), ManagedBackfillItem.reason == "pixel_refused"),
                                                                    ~owner_chose(OWNER_OFF_PIXELS))
                                   .order_by(ManagedBackfillItem.item_id)).scalars().all()
        for row in rows:
            item_id, version_id, receipt_id, before = row.item_id, row.version_id, row.receipt_id, row.reason
            item = self.opened.get(MediaItem, item_id)
            version = None if version_id is None else self.opened.get(ManagedAssetVersion, version_id)
            if item is None or version_id is None or version is None or version.sha1 != item.sha1:
                continue
            refused = pixels(self.opened, item, version_id, self.now, self.report)
            written = refused == before or note(self.opened, self.person, item_id, refused, self.now, version_id, receipt_id)
            if refused and written:
                self.report.exceptions[refused] += 1

    def move_copies(self, item_id: int) -> bool:
        row = self.row_of(item_id)
        if row is None or row.outcome != "mapped" or row.reason not in MOVES_COPIES or row.version_id is None:
            return False
        if row.reason == "no_source_account" and decided(self.opened, item_id, OWNER_ACCOUNT) is None:
            return False
        item = self.opened.get(MediaItem, item_id, populate_existing=True)
        version_id, receipt_id = row.version_id, row.receipt_id
        version = self.opened.get(ManagedAssetVersion, version_id, populate_existing=True)
        if item is None or version is None or version.sha1 != item.sha1 or off_pixels(self.opened, item_id):
            return False
        refused = pixels(self.opened, item, version_id, self.now, self.report)
        if note(self.opened, self.person, item_id, refused, self.now, version_id, receipt_id) and refused:
            self.report.exceptions[refused] += 1
        self.report.handled = 1
        return True

    def held_halves(self) -> dict[str, int]:
        row = ManagedBackfillItem
        found = self.opened.execute(select(row, MediaItem).join(MediaItem, MediaItem.id == row.item_id)
                                    .where(row.person_id == self.person.id, row.outcome == "exception", row.reason.in_(HELD_REASONS))
                                    .order_by(MediaItem.id)).all()
        if not found:
            return {"items": 0}
        causes = {item.id: cause for held, item in found if (cause := self.outside_lone(held, item)) is not None}
        phones = [item for _held, item in found if item.id not in causes and phone_original(self.person, item)]
        causes |= {item.id: self.phone_cause(item) for item in phones}
        takeouts = [item for _held, item in found if item.id not in causes]
        if takeouts:
            causes |= self.takeout_causes(takeouts, {held.item_id: str(held.reason) for held, _item in found})
        counted = Counter(SEPARATOR.join((str(held.reason), item.source if item.source in SOURCES else "other", half_of(PurePosixPath(item.path)), causes[item.id]))
                          for held, item in found)
        return {"items": len(found), **dict(sorted(counted.items()))}

    def outside_lone(self, held: ManagedBackfillItem, item: MediaItem) -> str | None:
        found = outside_cause(self.opened, self.person, item, None)
        if found != "other":
            return found
        if held.motion is not None:
            return MOTION_RECORDED
        return self.export_cause(item)

    def phone_cause(self, item: MediaItem) -> str:
        assets = self.stored_phone(item.id)
        if len(assets) == 1 and assets[0].linked_asset_id is not None:
            found = self.phone_partner(item, assets[0])
            if isinstance(found, str):
                return found
            items, asset_ids = found
            ids = items[0].id, items[1].id
            if left_out(self.opened, list(ids)):
                return "partner_left_out"
            return "phone_pair_not_retried" if self.phone_pair_stands(ids, asset_ids, [contents(half) for half in items]) else "phone_pair_changed"
        if any(asset.kind == "live_video" or asset.linked_asset_id is not None for asset in assets):
            return "phone_live_unlinked"
        return NO_LONGER_A_HALF

    def takeout_causes(self, items: Sequence[MediaItem], reasons: dict[int, str]) -> dict[int, str]:
        takeouts = self.sources if self.sources is not None else takeout_sources(self.opened, self.person)
        halves = live_halves(self.opened, self.person, takeouts, items)
        ids = {item.id for item in items}
        frozen = backfill_live.frozen(self.opened, self.person.id, self.owner_id, ids)
        recorded = backfill_live.recorded(self.opened, self.person.id, halves - frozen.holds.keys(), {item.id for item in takeouts})
        causes: dict[int, str] = {}
        for item in items:
            if item.id not in halves:
                causes[item.id] = NO_LONGER_A_HALF
            elif item.id in frozen.holds:
                causes[item.id] = "frozen_compound"
            elif (pair := recorded.pairs.get(item.id)) is not None:
                causes[item.id] = self.paired_cause(item, pair)
            elif recorded.holds.get(item.id, LIVE_DEAD_END) != LIVE_DEAD_END:
                causes[item.id] = f"ambiguous_{recorded.causes[item.id]}"
        lone = [item for item in items if item.id not in causes]
        for cause, refused in self.lone_refusals(lone) if lone else []:
            if cause == REPRESENTED:
                these = [item for item in lone if item.id in refused and item.id not in causes]
                ways = [(way, represented_companions(self.opened, these, (way,))) for way in (BY_PHONE, BY_PHONE_MATCH)]
                causes |= {item.id: f"{REPRESENTED}_by_{next((way for way, found in ways if item.id in found), BY_MATCH)}" for item in these}
            else:
                causes |= {item_id: cause for item_id in sorted(refused) if item_id not in causes}
        for item in lone:
            causes.setdefault(item.id, "nothing_refuses" if reasons.get(item.id) == LIVE_DEAD_END else "ambiguity_gone_not_retried")
        return causes

    def paired_cause(self, item: MediaItem, pair: backfill_live.Pair) -> str:
        choices = live_choices(self.opened, pair.items)
        if item.id in choices:
            return "live_choice_recorded"
        if any(choice.action in OWNER_ALONE for choice in choices.values()):
            return "partner_chose_alone"
        if left_out(self.opened, list(pair.items)):
            return "partner_left_out"
        return "paired_not_retried"

    def left(self) -> int:
        return int(self.opened.scalar(select(func.count()).select_from(MediaItem).where(*left_to_do(self.person))) or 0)

    def run(self, limit: int, only: int | None = None) -> Summary:
        self.held_pairs(only)
        self.lone_backlog(only)
        self.motion_backlog(only)
        self.standing_backlog(only, limit)
        remaining = self.report.left_before = self.left()
        if only is not None and self.move_copies(only):
            self.report.left_after = self.left()
            return self.report
        if only is None:
            self.convert_deferred()
        row = ManagedBackfillItem
        mine = and_(row.item_id == MediaItem.id, row.person_id == self.person.id)
        retried = exists(select(row.id).where(mine, or_(row.reason.in_(REVISIT), recheck_conflict())))
        asked = asked_photo(self.person.id)
        checked = func.coalesce(select(row.checked_at).where(mine).scalar_subquery(), 0.0)
        one = () if only is None else (MediaItem.id == only,)
        waiting = self.opened.execute(select(MediaItem).where(*left_to_do(self.person, only), *one).order_by(~asked, retried, checked, MediaItem.id)
                                      .limit(limit)).scalars().all()
        self.report.tried = {item.id for item in waiting}
        pending = [item for item in waiting if item.source == "takeout"]
        exports = {item.export_id for item in pending if item.export_id is not None}
        status = dict(self.opened.execute(select(Export.id, Export.status).where(Export.id.in_(exports))).tuples().all()) if exports else {}
        takeouts = takeout_sources(self.opened, self.person) if pending else []
        if pending:
            self.sources = takeouts
        halves = live_halves(self.opened, self.person, takeouts, pending) if pending else set()
        rows = {item.id: item for item in takeouts}
        pending_ids = {item.id for item in pending}
        group = grouped(self.opened, self.person, pending_ids, halves, rows)
        frozen, recorded, alone, paired, pairs = group.frozen, group.recorded, group.alone, group.paired, group.pairs
        self.chosen = group.chosen
        sources = whole_items(self.opened, {half for item in waiting if (pair := paired.get(item.id)) is not None for half in pair.items} & rows.keys(),
                              ~transfer_ledger.moved(self.person.id))
        lone = self.lone_halves([item for item in pending if item.id not in alone and item.id not in paired], halves, recorded, frozen)
        for item in waiting:
            if item.id in self.handled:
                continue
            seen = None if item.export_id is None else status.get(item.export_id)
            if item.source == "phone":
                self.phone(item)
            elif seen == EXPIRED and sent_alone(self.opened, item.id) and self.refusal(item) is None:
                self.chosen_alone(item, None, sources)
            elif seen in ENDED:
                self.exception(item, "export_unfinished")
            elif item.export_id is not None and seen != IMPORTED:
                continue
            elif item.id in alone:
                self.chosen_alone(item, paired.get(item.id), sources)
            elif item.id in paired.keys() - pairs.keys():
                self.exception(item, "live_partial")
            elif (pair := pairs.get(item.id)) is not None:
                still, video = (sources.get(half) for half in pair.items)
                if still is None or video is None:
                    self.exception(item, "live_partial")
                elif not self.half_left_out((still, video)):
                    self.takeout_pair(pair, (still, video), item.id in frozen.pairs)
            elif item.id in frozen.holds:
                self.exception(item, LIVE_IN_FLIGHT)
            elif item.id in lone and self.decide_alone(item, LIVE_DEAD_END):
                self.chosen_alone(item, None, sources)
            elif item.id in halves:
                self.exception(item, recorded.holds.get(item.id, LIVE_DEAD_END))
            else:
                self.takeout(item)
        self.settle()
        self.motion_outcomes()
        self.report.left_after = self.left()
        self.report.cleared = max(remaining - self.report.left_after, 0)
        self.report.handled, self.report.unverified = len(waiting), len(self.awaiting)
        self.report.causes = Counter(one.cause for one in self.stalled.values())
        self.report.stalled = dict(self.stalled)
        return self.report


def asked_now() -> tuple[ColumnElement[bool], ...]:
    return RunRequest.kind == run_requests.BACKFILL, RunRequest.state == "queued", ManagedBackfillItem.checked_at < RunRequest.asked_at


def asked_photo(person_id: int, *more: ColumnElement[bool]) -> ColumnElement[bool]:
    row = ManagedBackfillItem
    return exists(select(RunRequest.id).join(row, row.id == RunRequest.item_id).where(row.item_id == MediaItem.id, row.person_id == person_id, *asked_now(), *more))


def asked_left(opened: Session, person: Person, at: float, tried: Collection[int] = ()) -> int:
    asked = opened.scalars(select(MediaItem.id).where(*left_to_do(person), asked_photo(person.id, RunRequest.asked_at <= at))).all()
    return len(set(asked) - set(tried))


def recheck_conflict() -> ColumnElement[bool]:
    row, receipt, member = ManagedBackfillItem, ManagedImportReceipt, aliased(ManagedImportReceipt)
    sent_member = exists(select(member.id).where(member.intent_id == receipt.intent_id, member.compound_key == receipt.compound_key,
                                                 or_(member.state != "prepared", member.send_attempts != 0, member.asset_id.is_not(None))))
    unsent = exists(select(receipt.id).where(receipt.id == row.receipt_id, receipt.resource_key.startswith(SOURCE), receipt.resource_key != receipt.compound_key,
                                             receipt.state == "prepared", receipt.send_attempts == 0, receipt.asset_id.is_(None), ~sent_member))
    unchosen = and_(unsent, ~owner_chose(OWNER_NEW_LIVE), ~owner_chose("accept_parts"), ~as_is_chosen())
    return and_(row.reason == managed_compound.CONFLICT, or_(row.receipt_id.is_(None), unchosen))


def owner_chose(action: str) -> ColumnElement[bool]:
    item = aliased(MediaItem)
    return exists(select(ManagedBackfillDecision.id).where(ManagedBackfillDecision.backfill_item_id == ManagedBackfillItem.id, ManagedBackfillDecision.action == action,
                                                           ManagedBackfillDecision.undone_at.is_(None), item.id == ManagedBackfillItem.item_id,
                                                           made_for(item.sha1, item.bytes)))


def retried() -> ColumnElement[bool]:
    row = ManagedBackfillItem
    ended = exists(select(Export.id).where(Export.id == MediaItem.export_id, Export.status.in_(ENDED)).correlate(MediaItem))
    still_ended = and_(row.reason == UNFINISHED, MediaItem.source == "takeout", ended)
    released = exists(select(ManagedSameShotHold.id).where(ManagedSameShotHold.receipt_id == row.receipt_id, ManagedSameShotHold.status.in_(DECIDED)))
    return or_(and_(or_(row.reason.in_(REVISIT), recheck_conflict()), ~still_ended), and_(row.reason == same_shot.HOLD, or_(row.receipt_id.is_(None), released)))


def retried_of(opened: Session, row_ids: Collection[int]) -> set[int]:
    if not row_ids:
        return set()
    return set(opened.scalars(select(ManagedBackfillItem.id).join(MediaItem, MediaItem.id == ManagedBackfillItem.item_id)
                              .where(ManagedBackfillItem.id.in_(sorted(set(row_ids))), ManagedBackfillItem.reason.is_not(None), retried(),
                                     ~transfer_ledger.moved(ManagedBackfillItem.person_id))))


def needing_you(opened: Session, person: Person, since: float) -> Counter[str]:
    row = ManagedBackfillItem
    found = opened.execute(select(row.reason, func.count()).join(MediaItem, MediaItem.id == row.item_id)
                           .where(row.person_id == person.id, row.reason.is_not(None), row.checked_at >= since, ~retried(), ~transfer_ledger.moved(person.id)).group_by(row.reason)).all()
    return Counter({str(reason): int(number) for reason, number in found})


def left_to_do(person: Person, again: int | None = None) -> tuple[ColumnElement[bool], ...]:
    row = ManagedBackfillItem
    mine = and_(row.item_id == MediaItem.id, row.person_id == person.id)
    asked = or_(row.reason.in_(CHECK_AGAIN), and_(row.reason == "name_refused", owner_chose(OWNER_NAME)),
                and_(row.reason == UNFINISHED, owner_chose(OWNER_SEND_ALONE)))
    checked_again = and_(MediaItem.id == again, row.outcome == "exception", asked) if again is not None else false()
    unsettled = ~exists(select(row.id).where(mine, or_(row.reason.is_(None), ~retried()), ~checked_again))
    finished = ~exists(select(Export.id).where(Export.id == MediaItem.export_id, Export.status.not_in((IMPORTED, *ENDED))))
    return MediaItem.person_id == person.id, known_contents(), or_(immich_originals(person), google_only(person)), unsettled, finished, ~transfer_ledger.moved(person.id)


def half_of(path: PurePosixPath) -> str:
    return "still" if is_still(path) else "video" if is_video(path) else "other"


def outside_cause(opened: Session, person: Person, item: MediaItem, status: str | None) -> str:
    in_folders = ((item.source == "takeout" and item.path.startswith(f"{person.slug}/google-only/"))
                  or (item.source == "phone" and item.path.startswith(f"{person.slug}/originals/{IMMICH_FOLDER}/")))
    if item.person_id != person.id:
        return "other_person"
    if item.sha1 == UNKNOWN_SHA1:
        return "unknown_contents"
    if not in_folders:
        return "outside_folders"
    if status is not None and status not in (IMPORTED, *ENDED):
        return f"export_{status}"
    if transfer_ledger.item_moved(opened, person.id, item):
        return "transferred"
    return "other"


def outside_batch(opened: Session, person: Person) -> dict[str, int]:
    row = ManagedBackfillItem
    found = opened.execute(select(row.reason, MediaItem).join(MediaItem, MediaItem.id == row.item_id)
                           .where(row.person_id == person.id, row.reason.is_not(None), retried(), ~transfer_ledger.moved(person.id)).order_by(MediaItem.id)).tuples().all()
    if not found:
        return {}
    selectable = set(opened.scalars(select(MediaItem.id).where(*left_to_do(person))))
    outside = [(str(reason), item) for reason, item in found if item.id not in selectable]
    if not outside:
        return {}
    exports = {item.export_id for _reason, item in outside if item.export_id is not None}
    status = dict(opened.execute(select(Export.id, Export.status).where(Export.id.in_(exports))).tuples().all()) if exports else {}
    causes = Counter(f"{reason}{backfill_diagnostics.SEPARATOR}{outside_cause(opened, person, item, None if item.export_id is None else status.get(item.export_id))}" for reason, item in outside)
    return {"items": len(outside), **dict(sorted(causes.items()))}


def google_only(person: Person) -> ColumnElement[bool]:
    return and_(MediaItem.source == "takeout", MediaItem.path.startswith(f"{person.slug}/google-only/"))


def takeout_sources(opened: Session, person: Person, *more: ColumnElement[bool]) -> Sequence[Source]:
    rows = (select(MediaItem.id, MediaItem.path, MediaItem.captured_utc, MediaItem.export_id, MediaItem.sidecar_from_still)
            .where(MediaItem.person_id == person.id, known_contents(), google_only(person), transfer_ledger.not_transferred(person.id, MediaItem.sha1), *more)
            .order_by(MediaItem.id))
    return [Source._make(row) for row in opened.execute(rows.execution_options(yield_per=backfill_live.ROWS))]


def whole_items(opened: Session, item_ids: Collection[int], *more: ColumnElement[bool]) -> dict[int, MediaItem]:
    if not item_ids:
        return {}
    return {item.id: item for item in opened.scalars(select(MediaItem).where(MediaItem.id.in_(sorted(item_ids)), *more))}


def immich_originals(person: Person) -> ColumnElement[bool]:
    return and_(MediaItem.source == "phone", MediaItem.path.startswith(f"{person.slug}/originals/{IMMICH_FOLDER}/"))


def owned(opened: Session, person: Person, item: MediaItem) -> bool:
    folder = immich_originals(person) if phone_original(person, item) else google_only(person)
    own = (MediaItem.person_id == person.id, known_contents(), folder, ~transfer_ledger.moved(person.id))
    return opened.scalar(select(MediaItem.id).where(MediaItem.id == item.id, *own)) is not None


def row_for(opened: Session, person: Person, item_id: int) -> ManagedBackfillItem | None:
    return opened.execute(select(ManagedBackfillItem).where(ManagedBackfillItem.item_id == item_id, ManagedBackfillItem.person_id == person.id)
                          .execution_options(populate_existing=True)).scalar_one_or_none()


@dataclass(frozen=True)
class SendFacts:
    removing: set[int]
    singles: set[int]
    stored: dict[int, int]
    status: dict[int, str]
    copied: set[int]


def send_facts(opened: Session, rows: Sequence[tuple[ManagedBackfillItem, MediaItem, Person]], besides: int | None = None) -> SendFacts:
    items = sorted({item.id for _row, item, _person in rows})
    exports = sorted({item.export_id for _row, item, _person in rows if item.export_id is not None})
    counted = opened.execute(select(ImmichAsset.original_item_id, func.count(ImmichAsset.id)).where(ImmichAsset.original_item_id.in_(items),
                             ImmichAsset.status == "stored").group_by(ImmichAsset.original_item_id)).all() if items else []
    stored = {item_id: number for item_id, number in counted if item_id is not None}
    status = dict(opened.execute(select(Export.id, Export.status).where(Export.id.in_(exports))).all()) if exports else {}
    return SendFacts(copy_removals.removing(opened, items), single_files(opened, rows), stored, status, copied_of(opened, items, () if besides is None else (besides,)))


def send_refusal(action: str, row: ManagedBackfillItem, item: MediaItem, person: Person, facts: SendFacts) -> str | None:
    if item.id in facts.removing:
        return REMOVING
    if action == OWNER_SEND_ALONE:
        if item.export_id is None or facts.status.get(item.export_id) != EXPIRED:
            return NOT_EXPIRED
        if not alone_ready(row, item, person):
            return NOT_SINGLE
    elif item.id not in facts.singles:
        return NOT_SINGLE
    stored = facts.stored.get(item.id, 0)
    if action in OWNER_SENDS and stored > 1:
        return HELD_TWICE
    if action == "send_to_immich" and stored == 1:
        return IN_IMMICH
    if item.id in facts.copied:
        return MAY_BE_SENT
    return None


def own_receipt(opened: Session, person: Person, item: MediaItem) -> int | None:
    return opened.scalar(select(ManagedImportReceipt.id).join(ManagedImportIntent, ManagedImportIntent.id == ManagedImportReceipt.intent_id)
                         .where(ManagedImportIntent.kind == KIND, ManagedImportIntent.person_id == person.id, ManagedImportReceipt.resource_key == f"{KEY}{item.id}",
                                ManagedImportReceipt.source_sha1 == item.sha1).order_by(ManagedImportReceipt.id).limit(1))


def refusal(opened: Session, person: Person, item: MediaItem, besides: int | None = None) -> str | None:
    if person.managed_backfill != ON:
        return OFF
    if not owned(opened, person, item):
        return NOT_OWNED
    export = None if item.export_id is None else opened.get(Export, item.export_id, populate_existing=True)
    if phone_original(person, item):
        actions = [action for action in OWNER_SENDS if decided(opened, item.id, action) is not None]
    elif item.export_id is not None and (export is None or export.status != IMPORTED):
        actions = [OWNER_SEND_ALONE] if sent_alone(opened, item.id) else []
    else:
        return None
    row = row_for(opened, person, item.id)
    if row is None or not actions:
        return NOT_CHOSEN
    facts = send_facts(opened, [(row, item, person)], besides)
    found = [send_refusal(action, row, item, person, facts) for action in actions]
    return None if None in found else found[0]


def tried(opened: Session, receipt_id: int | None) -> bool:
    receipt = None if receipt_id is None else opened.get(ManagedImportReceipt, receipt_id, populate_existing=True)
    return receipt is not None and not hold_resolutions.unsent(receipt)


def checked(opened: Session, person: Person, item: MediaItem, besides: int | None = None) -> str | None:
    found = refusal(opened, person, item, besides)
    return None if found in AFTER_SEND and tried(opened, besides) else found


def gate(opened: Session, person: Person, item_id: int, sha1: str, size: int, besides: int | None, unpaired: bool = False) -> str | None:
    opened.commit()
    db.write_lock(opened)
    current = opened.get(Person, person.id, populate_existing=True)
    item = opened.get(MediaItem, item_id, populate_existing=True)
    if current is None or item is None:
        found: str | None = NOT_OWNED
    elif (item.sha1, item.bytes) != (sha1, size):
        found = CHANGED
    else:
        found = checked(opened, current, item, besides) or (pair_refusal(opened, item.id) if unpaired else None)
    opened.commit()
    return found


def takeout_held(opened: Session, person: Person, item: MediaItem) -> bool:
    if not owned(opened, person, item):
        return True
    if alone_chosen(opened, item.id):
        return False
    alone = select(ManagedBackfillItem.id).where(ManagedBackfillItem.item_id == item.id, ManagedBackfillItem.person_id == person.id,
                                                 ManagedBackfillItem.motion.is_not(None), ManagedBackfillItem.outcome != COVERED)
    if opened.execute(alone.limit(1)).first() is not None:
        return False
    conflict = select(ManagedBackfillItem.id).where(ManagedBackfillItem.item_id == item.id, ManagedBackfillItem.person_id == person.id,
                                                    ManagedBackfillItem.reason == managed_compound.CONFLICT)
    if opened.execute(conflict.limit(1)).first() is not None:
        return True
    single = (select(ManagedImportReceipt.id).join(ManagedImportIntent, ManagedImportIntent.id == ManagedImportReceipt.intent_id)
              .where(ManagedImportIntent.kind == KIND, ManagedImportIntent.person_id == person.id, ManagedImportReceipt.resource_key == f"{KEY}{item.id}"))
    linked = (select(ManagedCompoundMember.id).join(ManagedCompound, ManagedCompound.id == ManagedCompoundMember.compound_id)
              .where(ManagedCompoundMember.resource_key == f"{SOURCE}{item.id}", or_(ManagedCompound.hold.is_(None), ManagedCompound.hold != managed_compound.CONFLICT)))
    if opened.execute(single.limit(1)).first() is not None and opened.execute(linked.limit(1)).first() is None:
        return False
    return paired(opened, person, item)


def paired(opened: Session, person: Person, item: MediaItem) -> bool:
    folder = str(PurePosixPath(item.path).parent)
    beside = takeout_sources(opened, person, MediaItem.path.startswith(f"{folder}/", autoescape=True))
    if item.id in live_halves(opened, person, [source for source in beside if str(PurePosixPath(source.path).parent) == folder], [item]):
        return True
    frozen = backfill_live.frozen(opened, person.id, str(person.immich_user_id), [item.id])
    return item.id in frozen.holds


def live_half(opened: Session, person: Person, item: MediaItem) -> bool:
    return item.id in live_of(opened, [(person, item)])


def live_of(opened: Session, wanted: Sequence[tuple[Person, MediaItem]]) -> set[int]:
    keys = {f"{SOURCE}{item.id}": item.id for _person, item in wanted}
    if not keys:
        return set()
    halves = {keys[key] for key in opened.scalars(select(ManagedCompoundMember.resource_key).where(ManagedCompoundMember.resource_key.in_(sorted(keys))))}
    people: dict[int, tuple[Person, list[MediaItem]]] = {}
    for person, item in wanted:
        people.setdefault(person.id, (person, []))[1].append(item)
    for person, mine in people.values():
        folders = sorted({str(PurePosixPath(item.path).parent) for item in mine})
        beside = takeout_sources(opened, person, or_(*(MediaItem.path.startswith(f"{folder}/", autoescape=True) for folder in folders)))
        for folder in folders:
            here = [source for source in beside if str(PurePosixPath(source.path).parent) == folder]
            halves |= live_halves(opened, person, here, [item for item in mine if str(PurePosixPath(item.path).parent) == folder])
        ids = {item.id for item in mine}
        halves |= set(backfill_live.frozen(opened, person.id, str(person.immich_user_id), sorted(ids)).holds) & ids
    return halves - {item_id for item_id, choice in live_choices(opened, halves).items() if choice.action in OWNER_ALONE}


def phone_halves(opened: Session, asked: Sequence[tuple[Person, MediaItem]]) -> set[int]:
    if not asked:
        return set()
    ids = sorted({item.id for _person, item in asked})
    halves = {number for number in opened.scalars(select(ImmichAsset.original_item_id).where(
        ImmichAsset.original_item_id.in_(ids), or_(ImmichAsset.linked_asset_id.is_not(None), ImmichAsset.kind == "live_video"))) if number is not None}
    people: dict[int, tuple[Person, list[tuple[MediaItem, PurePosixPath]]]] = {}
    for person, item in asked:
        path = PurePosixPath(item.path)
        if item.id not in halves and keys(path) is not None:
            people.setdefault(person.id, (person, []))[1].append((item, path))
    for person, mine in people.values():
        nearby = or_(*(MediaItem.path.startswith(f"{folder}/", autoescape=True) for folder in sorted({str(path.parent) for _item, path in mine})))
        beside = opened.execute(select(MediaItem.id, MediaItem.path).where(MediaItem.person_id == person.id, MediaItem.source == "phone", nearby)
                                .order_by(MediaItem.id)).all()
        halves |= {item.id for item, path in mine if any(other_id != item.id and named_together(path, PurePosixPath(other_path))
                                                         for other_id, other_path in beside)}
    return halves


def placed(person: Person, item: MediaItem) -> bool:
    return item.source == "takeout" and item.path.startswith(f"{person.slug}/google-only/")


def single_files(opened: Session, rows: Sequence[tuple[ManagedBackfillItem, MediaItem, Person]]) -> set[int]:
    wanted = [(row, item, person) for row, item, person in rows if row.motion is None]
    live = live_of(opened, [(person, item) for _row, item, person in wanted if placed(person, item)])
    phones = phone_halves(opened, [(person, item) for _row, item, person in wanted if phone_original(person, item)])
    return {item.id for _row, item, person in wanted
            if (item.id not in phones if phone_original(person, item) else placed(person, item) and item.id not in live)}


def alone_ready(row: ManagedBackfillItem, item: MediaItem, person: Person) -> bool:
    return placed(person, item) and row.motion is None


def receipt_query(intent: ManagedImportIntent, item: MediaItem) -> Select[int]:
    return select(ManagedImportReceipt.id).where(ManagedImportReceipt.intent_id == intent.id, ManagedImportReceipt.resource_key == f"{KEY}{item.id}",
                                                 ManagedImportReceipt.source_sha1 == item.sha1)


def sha1_of(handle: BinaryIO) -> str:
    digest = hashlib.sha1(usedforsecurity=False)  # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
    while chunk := handle.read(CHUNK):
        digest.update(chunk)
    handle.seek(0)
    return digest.hexdigest()


def is_video(path: PurePosixPath) -> bool:
    return path.suffix.lower() in media.VIDEO_SUFFIXES


def is_still(path: PurePosixPath) -> bool:
    return path.suffix.lower() in pairing.STILL_SUFFIXES


def keys(path: PurePosixPath) -> tuple[str, set[str]] | None:
    if is_still(path):
        return "still", {path.stem.lower()}
    if is_video(path):
        return "video", {path.stem.lower()} | ({path.name.lower()} if path.suffix.lower() == pairing.MOTION_CLIP_SUFFIX else set())
    return None


OTHER: Final = {"still": "video", "video": "still"}


def named_together(one: PurePosixPath, other: PurePosixPath) -> bool:
    mine, theirs = keys(one), keys(other)
    return mine is not None and theirs is not None and theirs[0] == OTHER[mine[0]] and one.parent == other.parent and bool(mine[1] & theirs[1])


def seconds_near(second: int) -> tuple[int, int, int]:
    return second - 1, second, second + 1


class Companions:
    def __init__(self, names: Collection[str] | None = None, seconds: Collection[int] | None = None) -> None:
        self.names, self.seconds = names, seconds
        self.named: set[tuple[str, object, str, str]] = set()
        self.timed: dict[tuple[str, object, int], list[float]] = defaultdict(list)
        self.lookups = 0

    def add(self, scope: object, path: PurePosixPath, captured: float | None) -> None:
        found = keys(path)
        if found is None:
            return
        kind, names = found
        self.named.update((kind, scope, str(path.parent), name) for name in names if self.names is None or name in self.names)
        if captured is not None and math.isfinite(captured) and (self.seconds is None or math.floor(captured) in self.seconds):
            self.timed[(kind, scope, math.floor(captured))].append(captured)

    def named_companion(self, scope: object, path: PurePosixPath) -> bool:
        found = keys(path)
        if found is None:
            return False
        kind, names = found
        self.lookups += len(names)
        return any((OTHER[kind], scope, str(path.parent), name) in self.named for name in names)

    def timed_companion(self, scope: object, path: PurePosixPath, captured: float | None) -> bool:
        found = keys(path)
        if found is None or captured is None or not math.isfinite(captured):
            return False
        self.lookups += 3
        second = math.floor(captured)
        return any(abs(other - captured) <= LIVE_SECONDS for nearby in seconds_near(second)
                   for other in self.timed.get((OTHER[found[0]], scope, nearby), ()))


def companions_for(candidates: Sequence[MediaItem | Source], sources: Mapping[int, Sequence[tuple[int, PurePosixPath]]]) -> Companions:
    names: set[str] = set()
    seconds: set[int] = set()
    for item in candidates:
        for path in (PurePosixPath(item.path), *(source for _, source in sources.get(item.id, ()))):
            found = keys(path)
            names.update(() if found is None else found[1])
        if item.captured_utc is not None and math.isfinite(item.captured_utc):
            seconds.update(seconds_near(math.floor(item.captured_utc)))
    return Companions(names, seconds)


def live_halves(opened: Session, person: Person, items: Sequence[MediaItem | Source], candidates: Sequence[MediaItem | Source], index: Companions | None = None) -> set[int]:
    wanted = {item.id for item in candidates}
    own = opened.execute(select(DedupeDecision.takeout_item_id, DedupeDecision.export_id, DedupeDecision.source_path)
                         .join(MediaItem, MediaItem.id == DedupeDecision.takeout_item_id)
                         .where(MediaItem.person_id == person.id, MediaItem.source == "takeout", DedupeDecision.source_path.is_not(None),
                                DedupeDecision.takeout_item_id.in_(sorted(wanted)))).all()
    sources: dict[int, list[tuple[int, PurePosixPath]]] = defaultdict(list)
    for item_id, export_id, source in own:
        if item_id in wanted:
            sources[item_id].append((export_id, PurePosixPath(str(source))))
    exports = {export_id for listed in sources.values() for export_id, _ in listed} | {item.export_id for item in candidates if item.export_id is not None}
    ledger = select(TakeoutEntry.export_id, TakeoutEntry.name).where(TakeoutEntry.export_id.in_(exports), TakeoutEntry.kind == "media")
    if exports:
        for export_id, name, item_id in opened.execute(ledger.add_columns(TakeoutEntry.item_id).where(TakeoutEntry.item_id.in_(sorted(wanted)))):
            if item_id is not None:
                sources[item_id].append((export_id, PurePosixPath(name)))
    found = index or companions_for(candidates, sources)
    for item in items:
        path = PurePosixPath(item.path)
        found.add(("library", str(path.parent)), path, item.captured_utc)
    if exports:
        for export_id, source in opened.execute(select(DedupeDecision.export_id, DedupeDecision.source_path)
                                                .where(DedupeDecision.export_id.in_(exports), DedupeDecision.source_path.is_not(None))
                                                .execution_options(yield_per=backfill_live.ROWS)):
            found.add(export_id, PurePosixPath(str(source)), None)
        for export_id, name, captured in opened.execute(ledger.add_columns(TakeoutEntry.captured_utc).execution_options(yield_per=backfill_live.ROWS)):
            path = PurePosixPath(name)
            found.add(export_id, path, None)
            found.add(("ledger", export_id), path, captured)
    halves: set[int] = set()
    for item in candidates:
        path = PurePosixPath(item.path)
        if keys(path) is None:
            continue
        scopes = {export_id for export_id, _ in sources[item.id]} | ({item.export_id} if item.export_id is not None else set())
        library = ("library", str(path.parent))
        if (found.named_companion(library, path) or found.timed_companion(library, path, item.captured_utc)
                or any(found.named_companion(export_id, source) for export_id, source in sources[item.id])
                or any(found.timed_companion(("ledger", export_id), path, item.captured_utc) for export_id in scopes)
                or (is_video(path) and item.sidecar_from_still)):
            halves.add(item.id)
    return halves


def represented_companions(opened: Session, candidates: Sequence[MediaItem], by: Collection[str] = REPRESENTED_BY) -> set[int]:
    wanted = {item.id for item in candidates}
    sources: dict[int, list[tuple[int, PurePosixPath]]] = defaultdict(list)
    for item_id, export_id, source in opened.execute(select(DedupeDecision.takeout_item_id, DedupeDecision.export_id, DedupeDecision.source_path)
                                                     .where(DedupeDecision.takeout_item_id.in_(sorted(wanted)), DedupeDecision.source_path.is_not(None))):
        if item_id is not None:
            sources[item_id].append((export_id, PurePosixPath(str(source))))
    for export_id, name, item_id in opened.execute(select(TakeoutEntry.export_id, TakeoutEntry.name, TakeoutEntry.item_id)
                                                   .where(TakeoutEntry.item_id.in_(sorted(wanted)), TakeoutEntry.kind == "media")):
        if item_id is not None:
            sources[item_id].append((export_id, PurePosixPath(name)))
    exports = {export_id for listed in sources.values() for export_id, _ in listed} | {item.export_id for item in candidates if item.export_id is not None}
    if not exports:
        return set()
    matched = and_(DedupeDecision.reversed_at.is_(None), or_(DedupeDecision.tier != TAKEOUT_ONLY_TIER, DedupeDecision.matched_item_id.is_not(None)))
    if BY_MATCH not in by:
        kept = aliased(MediaItem)
        matched = and_(matched, exists(select(kept.id).where(kept.id == DedupeDecision.matched_item_id, kept.source == "phone")))
    found = companions_for(candidates, sources)
    if BY_MATCH in by or BY_PHONE_MATCH in by:
        for export_id, source in opened.execute(select(DedupeDecision.export_id, DedupeDecision.source_path)
                                                .where(DedupeDecision.export_id.in_(exports), DedupeDecision.source_path.is_not(None), matched)):
            found.add(export_id, PurePosixPath(str(source)), None)
    phone = exists(select(MediaItem.id).where(MediaItem.id == TakeoutEntry.item_id, MediaItem.source == "phone"))
    decided = exists(select(DedupeDecision.id).where(DedupeDecision.id == TakeoutEntry.decision_id, matched))
    ways = [way for names, way in (((BY_PHONE,), phone), ((BY_MATCH, BY_PHONE_MATCH), decided)) if set(names) & set(by)]
    for export_id, name, captured in opened.execute(select(TakeoutEntry.export_id, TakeoutEntry.name, TakeoutEntry.captured_utc)
                                                    .where(TakeoutEntry.export_id.in_(exports), TakeoutEntry.kind == "media", or_(false(), *ways))):
        found.add(export_id, PurePosixPath(name), None)
        found.add(("ledger", export_id), PurePosixPath(name), captured)
    represented = set()
    for item in candidates:
        scopes = {export_id for export_id, _ in sources[item.id]} | ({item.export_id} if item.export_id is not None else set())
        if (any(found.named_companion(export_id, source) for export_id, source in sources[item.id])
                or any(found.timed_companion(("ledger", export_id), PurePosixPath(item.path), item.captured_utc) for export_id in scopes)):
            represented.add(item.id)
    return represented


def alert_stuck(opened: Session, settings: config.Settings, person: Person, now: float, notifier: alerts.Notifier | None) -> None:
    stuck = opened.execute(select(ManagedBackfillItem.since).join(MediaItem, MediaItem.id == ManagedBackfillItem.item_id)
                           .where(ManagedBackfillItem.person_id == person.id, ManagedBackfillItem.reason.is_not(None), retried(), ~transfer_ledger.moved(person.id),
                                  ManagedBackfillItem.since <= now - STUCK_SECONDS)).scalars().all()
    if not stuck:
        return
    db.write_lock(opened)
    managed_ingest.once(opened, settings, f"managed:backfill:{person.id}:stuck:{int(min(stuck))}", person.slug,
                        f"{alerts.counted(len(stuck), 'photo')} of {person.slug} could not be backfilled to Immich for more than a day. "
                        "Darkroom keeps every file as it is and tries again. Open Darkroom for details.", now, notifier, alerts.person(person.id))
    opened.commit()


def alert(opened: Session, settings: config.Settings, person: Person, now: float, notifier: alerts.Notifier | None) -> None:
    alert_stuck(opened, settings, person, now, notifier)
    found = needing_you(opened, person, now)
    lasting = sorted(found)
    if not lasting:
        return
    total = sum(found.values())
    listed = "; ".join(f"{found[reason]}: {REASONS.get(reason, reason)}" for reason in lasting)
    db.write_lock(opened)
    managed_ingest.once(opened, settings, f"managed:backfill:{person.id}:{'+'.join(lasting)}", person.slug,
                        f"{alerts.counted(total, 'photo')} of {person.slug} need a look before Immich holds them ({listed}). "
                        "Darkroom keeps every file as it is. Open Darkroom for details.", now, notifier, alerts.person(person.id))
    opened.commit()


def run_person(opened: Session, settings: config.Settings, photos: Photos, person: Person, now: float, client: immich.Client | None = None,
               tools: Tools | None = None, limit: int = BATCH, notifier: alerts.Notifier | None = None, only: int | None = None) -> Summary:
    if person.managed_backfill != ON or not immich.is_canonical_id(person.immich_user_id):
        return Summary()
    with tick_steps.ITEMS.one_at_a_time(PERSON, person.id):
        return run_held(opened, settings, photos, person, now, client, tools, limit, notifier, only)


def run_held(opened: Session, settings: config.Settings, photos: Photos, person: Person, now: float, client: immich.Client | None,
             tools: Tools | None, limit: int, notifier: alerts.Notifier | None, only: int | None) -> Summary:
    key = immich_reconcile.person_key(settings, person)
    reader = immich.ManagedReader(client or immich.Client.at(settings), key, str(person.immich_user_id), access="import")
    started = time.monotonic()
    monitoring.log("backfill batch started", person=person.id, limit=limit)
    batch = Backfill(opened, settings, photos, person, reader, now, tools or Tools())
    report = batch.run(limit, only)
    events.record(opened, now, "managed_backfill_run", person.slug, f"mapped {report.mapped}, covered {report.covered}, exceptions {sum(report.exceptions.values())}")
    opened.commit()
    alert(opened, settings, person, now, notifier)
    monitoring.log("Immich backfill ran", person=person.id, mapped=report.mapped, covered=report.covered, queued=report.queued, exceptions=sum(report.exceptions.values()))
    monitoring.log("backfill batch", person=person.id, items=report.handled, mapped=report.mapped, sent=report.sent, failed=report.failed, unverified=report.unverified,
                   declined=report.declined,
                   seconds=round(time.monotonic() - started), left_before=report.left_before, left_after=report.left_after)
    if report.causes:
        monitoring.log("backfill pending causes", person=person.id, **dict(sorted(report.causes.items())))
        monitoring.log("backfill pending by kind", person=person.id, **backfill_diagnostics.by_kind(report.stalled))
        monitoring.log("backfill pending by size", person=person.id, **backfill_diagnostics.by_size(report.stalled))
        pending_bytes = backfill_diagnostics.bytes_by_cause(report.stalled)
        monitoring.log("backfill pending bytes", person=person.id, **pending_bytes)
        monitoring.log("backfill immich account", person=person.id, **backfill_diagnostics.account_fields(reader, sum(pending_bytes.values())))
    if ages := backfill_diagnostics.pending_ages(opened, person.id, now):
        monitoring.log("backfill pending age", person=person.id, **ages)
    if outside := outside_batch(opened, person):
        monitoring.log("backfill pending outside the batch", person=person.id, **outside)
    if report.exceptions:
        monitoring.log("backfill exceptions", person=person.id, **{reason: count for reason, count in sorted(report.exceptions.items()) if reason in REASONS})
    if only is None:
        monitoring.log(HELD_EVENT, person=person.id, **batch.held_halves())
        monitoring.log(MOTION_EVENT, person=person.id, **batch.held_motion())
    return report


def run_item(opened: Session, settings: config.Settings, photos: Photos, row_id: int, now: float, client: immich.Client | None = None,
             tools: Tools | None = None, notifier: alerts.Notifier | None = None) -> tuple[Summary, ManagedBackfillItem | None] | None:
    row = opened.get(ManagedBackfillItem, row_id, populate_existing=True)
    person = None if row is None else opened.get(Person, row.person_id, populate_existing=True)
    if row is None or person is None:
        opened.rollback()
        return None
    item_id = row.item_id
    report = run_person(opened, settings, photos, person, now, client, tools, 1, notifier, item_id)
    opened.rollback()
    return report, opened.get(ManagedBackfillItem, row_id, populate_existing=True)


def progressed(report: Summary) -> bool:
    return bool(report.mapped or report.sent or (report.cleared and not report.exceptions["pending"]))


def moving(report: Summary) -> bool:
    return progressed(report) and not (report.failed and not report.sent)


def run_all(opened: Session, settings: config.Settings, photos: Photos, now: float, client: immich.Client | None = None, tools: Tools | None = None,
            drain: Drain | None = None, limit: int = BATCH, doing: Callable[[str, int], None] | None = None, people: Collection[int] | None = None) -> Summary:
    total = Summary()
    active = [person for person in due(opened) if people is None or person.id in people]
    batches, started, first = 0, drain.clock() if drain is not None else 0.0, True
    tried: dict[int, set[int]] = {}
    while active:
        again: list[Person] = []
        for person in active:
            if drain is not None and drain.stop():
                return total
            if drain is not None and not first:
                if batches >= drain.batches or drain.clock() - started >= drain.seconds:
                    total.unfinished = True
                    return total
                if not drain.proceed():
                    return total
            if not first:
                opened.rollback()
                reloaded = opened.get(Person, person.id, populate_existing=True)
                if reloaded is None or reloaded.managed_backfill != ON or not immich.is_canonical_id(reloaded.immich_user_id):
                    continue
                person = reloaded
            at = now if not batches or drain is None else now + (drain.clock() - started)
            if doing is not None:
                doing("backfill", person.id)
            try:
                report = run_person(opened, settings, photos, person, at, client, tools, limit)
                seen = tried.setdefault(person.id, set())
                seen.update(report.tried)
                if drain is not None and report.handled >= limit and (moving(report) or asked_left(opened, person, at, seen) > 0):
                    again.append(person)
            except (immich.ImmichFailed, immich_reconcile.NotReady, OSError) as error:
                opened.rollback()
                monitoring.log("Immich backfill postponed", person=person.id, error=type(error).__name__)
                continue
            batches += 1
            total.add(report)
        active, first = again, False
    return total

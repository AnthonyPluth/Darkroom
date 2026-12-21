from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy import ColumnElement, exists, or_, update
from sqlalchemy.orm import Session, aliased

from darkroom.domain import trashed_pairs
from darkroom.providers import immich
from darkroom.storage import db
from darkroom.storage.models import HOLD_ACTIONS, ManagedHoldResolution, ManagedImportIntent, ManagedImportReceipt

POLLS = 5
POLL_SECONDS = 2.0
NOT_EXTRACTED = "Immich has not extracted the metadata yet"
MAX_SENDS = 3
LEASE_SECONDS = 3600.0
VERIFIED = ("bytes_verified", "metadata_verified", "committed")
UNUSABLE = "unusable"
DECLINED = "declined"
TRASHED = "trashed"
TRASHED_FACTS = json.dumps({"kind": TRASHED}, sort_keys=True)
SAME_SHOT_HOLD = "same_shot"
DECIDED_ON_FINDING = ("not_enriched", "not_settled")
UNAVAILABLE = "Immich's asset is not an available managed original of this person"
Outcome = Literal["verified", "unusable", "pending", "held"]
Preflight = Literal["go", "conflict"]
Body = Callable[[], immich.MultipartUpload]
Pause = Callable[[float], None]


@dataclass(frozen=True)
class Report:
    outcome: Outcome
    reason: str
    cause: str | None = field(default=None, compare=False)


def cause_of(prefix: str, error: immich.ImmichFailed) -> str:
    if not isinstance(error.status, int) or isinstance(error.status, bool):
        return prefix
    return f"{prefix}_http_{error.status}" if error.detail is None else f"{prefix}_http_{error.status}_{error.detail}"


class Moved(Exception):
    pass


def fresh(opened: Session, receipt_id: int) -> ManagedImportReceipt:
    row = opened.get(ManagedImportReceipt, receipt_id, populate_existing=True)
    if row is None:
        raise LookupError("no such managed import receipt")
    opened.expunge(row)
    opened.commit()
    return row


def move(opened: Session, row: ManagedImportReceipt, before: tuple[str, ...], now: float, *checks: ColumnElement[bool], **values: object) -> bool:
    opened.commit()
    db.write_lock(opened)
    where = [ManagedImportReceipt.id == row.id, ManagedImportReceipt.state.in_(before), *checks]
    if row.asset_id is not None:
        where.append(ManagedImportReceipt.asset_id == row.asset_id)
    changed = opened.connection().execute(update(ManagedImportReceipt).where(*where).values(updated_at=now, **values)).rowcount == 1
    hold = values.get("metadata_hold")
    if changed and isinstance(hold, str) and (hold in HOLD_ACTIONS or hold == DECLINED):
        supersede_resolution(opened, row.id)
    if changed and hold in DECIDED_ON_FINDING:
        decide_on_finding(opened, row.id, now)
    opened.commit()
    return changed


def decide_on_finding(opened: Session, receipt_id: int, now: float) -> None:
    from darkroom.domain import hold_automatic
    hold_automatic.on_finding(opened, receipt_id, now)


def supersede_resolution(opened: Session, receipt_id: int) -> None:
    opened.execute(update(ManagedHoldResolution).where(ManagedHoldResolution.receipt_id == receipt_id, ManagedHoldResolution.state == "applied",
                                                       ManagedHoldResolution.result.in_(("cleared", "rechecked"))).values(state="superseded"))


def unusable_hold(kind: str) -> str:
    return DECLINED if kind == TRASHED else UNUSABLE


def hold_unusable(opened: Session, row: ManagedImportReceipt, before: tuple[str, ...], now: float, kind: str, reason: str = UNAVAILABLE) -> Report:
    move(opened, row, before, now, metadata_hold=unusable_hold(kind), hold_facts=json.dumps({"kind": kind}, sort_keys=True))
    return Report("unusable", reason)


def kind_of(error: immich.ImmichFailed) -> str:
    return error.kind if isinstance(error, immich.NotCustody) else "not_visible"


def compound_held(row: ManagedImportReceipt) -> ColumnElement[bool]:
    mate = aliased(ManagedImportReceipt)
    return ~exists().where(mate.intent_id == row.intent_id, mate.compound_key == row.compound_key, mate.metadata_hold == SAME_SHOT_HOLD)


def claim(opened: Session, row: ManagedImportReceipt, now: float) -> int:
    attempt, lease = row.send_attempts + 1, ManagedImportReceipt.send_lease_until
    if not move(opened, row, (row.state,), now, ManagedImportReceipt.send_attempts == row.send_attempts, or_(lease.is_(None), lease <= now), compound_held(row),
                ~trashed_pairs.match_only(row.resource_key),
                ManagedImportReceipt.metadata_hold == row.metadata_hold, ManagedImportReceipt.expected_metadata == row.expected_metadata,
                state="outcome_unknown", send_attempts=attempt, send_lease_until=now + LEASE_SECONDS):
        raise Moved
    return attempt


def release(opened: Session, row: ManagedImportReceipt, claimed: list[int], now: float) -> None:
    if claimed:
        move(opened, row, ("outcome_unknown",), now, ManagedImportReceipt.send_attempts == claimed[0], send_lease_until=None)


def in_flight(row: ManagedImportReceipt, now: float) -> bool:
    return row.state == "outcome_unknown" and row.send_lease_until is not None and row.send_lease_until > now


def recovered(reader: immich.ManagedReader, row: ManagedImportReceipt) -> str | None:
    match = reader.bulk_check(row.source_sha1)
    if match is None or match.trashed:
        return None
    return match.asset_id if match.asset_id in reader.managed_with_checksum(row.source_sha1) else None


def returned(opened: Session, reader: immich.ManagedReader, row: ManagedImportReceipt, asset_id: str, outcome: str, now: float,
             pause: Pause = time.sleep, polls: int = POLLS) -> Report:
    move(opened, row, ("prepared", "outcome_unknown"), now, state="returned", asset_id=asset_id, upload_outcome=outcome, send_lease_until=None)
    row = fresh(opened, row.id)
    if row.asset_id != asset_id:
        return Report("pending", "the receipt already names another Immich asset")
    return read_back(opened, reader, row, now, pause, polls)


def read_back(opened: Session, reader: immich.ManagedReader, row: ManagedImportReceipt, now: float, pause: Pause = time.sleep, polls: int = POLLS) -> Report:
    for attempt in range(polls):
        if attempt:
            pause(POLL_SECONDS)
        try:
            reader.verify_stored(str(row.asset_id), row.source_sha1, row.expected_bytes)
            break
        except immich.SizeNotReported:
            continue
        except (immich.NotCustody, immich.NotVisible) as error:
            return hold_unusable(opened, row, ("returned",), now, kind_of(error))
        except immich.ImmichFailed:
            return Report("pending", "Immich's checksum and size of the stored original could not be read and compared")
    else:
        return Report("pending", NOT_EXTRACTED)
    move(opened, row, ("returned",), now, state="bytes_verified", verified_sha1=row.source_sha1, verified_bytes=row.expected_bytes, bytes_verified_at=now)
    row = fresh(opened, row.id)
    return Report("verified", "Immich reports the source's checksum and size") if row.state in VERIFIED else Report("pending", "the receipt moved")


def send(opened: Session, reader: immich.ManagedReader, row: ManagedImportReceipt, body: Body, now: float, pause: Pause = time.sleep,
         polls: int = POLLS, uncertain: list[str] | None = None) -> Report | None:
    upload = body()
    if (upload.original.sha1, upload.original.size) != (row.source_sha1, row.expected_bytes):
        return Report("pending", "the upload body is not this receipt's source")
    claimed: list[int] = []
    try:
        result = reader.upload(upload, lambda: claimed.append(claim(opened, row, now)))
    except Moved:
        if uncertain is not None:
            uncertain.append("claim_moved")
        return None
    except immich.UploadUncertain as error:
        release(opened, row, claimed, now)
        if uncertain is not None:
            uncertain.append(cause_of("uncertain", error))
        return None
    except immich.ImmichFailed as error:
        release(opened, row, claimed, now)
        return Report("pending", "the upload was refused or could not be sent", cause_of("refused", error))
    return returned(opened, reader, fresh(opened, row.id), result.asset_id, result.status, now, pause, polls)


def upload_receipt(opened: Session, reader: immich.ManagedReader, receipt_id: int, body: Body, now: float, *,
                   expected_metadata: str | None = None, pause: Pause = time.sleep, polls: int = POLLS) -> Report:
    row = fresh(opened, receipt_id)
    intent = opened.get(ManagedImportIntent, row.intent_id)
    owner = None if intent is None else intent.owner_id
    opened.commit()
    if reader.access != "import" or owner is None or reader.owner_id != owner:
        return Report("pending", "the Immich key is not this import's owner", "key_not_owner")
    uncertain: list[str] = []
    for _ in range(MAX_SENDS):
        if expected_metadata is not None and expected_metadata != row.expected_metadata:
            return Report("pending", "the receipt's intended metadata changed")
        if row.metadata_hold == SAME_SHOT_HOLD:
            return Report("held", "the photo waits for the owner's decision")
        if row.state in VERIFIED:
            return Report("verified", "Immich reports the source's checksum and size")
        if row.state == "returned":
            return read_back(opened, reader, row, now, pause, polls)
        if in_flight(row, now):
            return Report("pending", "another upload attempt for this receipt is in flight", "in_flight")
        only_matched = trashed_pairs.matched_only(opened, row.resource_key)
        opened.commit()
        if row.state == "outcome_unknown" or only_matched:
            try:
                found = recovered(reader, row)
            except immich.ImmichFailed as error:
                return Report("pending", "the uncertain upload could not be checked by checksum", cause_of("recheck_failed", error))
            if found is not None:
                return returned(opened, reader, row, found, "duplicate", now, pause, polls)
        if only_matched:
            return Report("pending", "a half of a left-out Live Photo is only matched with Immich's copy, never uploaded", "match_only")
        report = send(opened, reader, row, body, now, pause, polls, uncertain)
        if report is not None:
            return report
        row = fresh(opened, receipt_id)
    return Report("pending", "the upload's outcome stayed unknown", uncertain[-1] if uncertain else "uncertain")


def explained(match: immich.BulkMatch | None, row: ManagedImportReceipt) -> bool:
    return match is not None and not match.trashed and (row.asset_id == match.asset_id or (row.asset_id is None and row.state == "outcome_unknown"))


def whole(reader: immich.ManagedReader, still: immich.BulkMatch, video: immich.BulkMatch) -> bool:
    try:
        seen_still, seen_video = reader.get_asset(still.asset_id), reader.get_asset(video.asset_id)
    except (immich.NotCustody, immich.NotVisible):
        return False
    return (seen_still.kind == "IMAGE" and seen_video.kind == "VIDEO" and seen_still.id != seen_video.id and seen_still.live_video_id == seen_video.id
            and seen_video.visibility == "hidden")


def matches(reader: immich.ManagedReader, sha1s: list[str]) -> list[immich.BulkMatch | None]:
    return [reader.bulk_check(sha1) for sha1 in sha1s]


def any_trashed(reader: immich.ManagedReader, sha1s: list[str]) -> bool:
    return any(seen is not None and seen.trashed for seen in matches(reader, sha1s))


def preflight(reader: immich.ManagedReader, still: ManagedImportReceipt, video: ManagedImportReceipt) -> Preflight:
    return preflight_matches(reader, still, video)[0]


def preflight_matches(reader: immich.ManagedReader, still: ManagedImportReceipt,
                      video: ManagedImportReceipt) -> tuple[Preflight, tuple[str, str] | None]:
    seen_video, seen_still = reader.bulk_check(video.source_sha1), reader.bulk_check(still.source_sha1)
    if seen_video is None and seen_still is None:
        return "go", None
    if any(seen is not None and seen.trashed for seen in (seen_video, seen_still)):
        return "conflict", None
    if seen_still is None:
        return ("go" if explained(seen_video, video) else "conflict"), None
    if seen_video is None:
        return "conflict", None
    if explained(seen_video, video) and explained(seen_still, still):
        return "go", None
    if whole(reader, seen_still, seen_video):
        return "go", (seen_still.asset_id, seen_video.asset_id)
    return "conflict", None

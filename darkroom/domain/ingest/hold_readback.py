from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import ColumnElement, exists, select, update
from sqlalchemy.orm import Session

from darkroom.domain import events, hold_resolutions, managed_metadata, managed_upload
from darkroom.providers import immich
from darkroom.storage import db
from darkroom.storage.models import ManagedEnrichmentGap, ManagedHoldResolution, ManagedImportIntent, ManagedImportReceipt

NOT_ENRICHED = "not_enriched"
GAP_EVENT = "managed_enrichment_gap"


@dataclass(frozen=True)
class Result:
    code: str
    hold: str | None
    facts: str | None = None
    evidence: str | None = None
    gap: str | None = None


def unusable(kind: str, link: str | None = None) -> Result:
    facts = {"kind": kind} if link is None else {"kind": kind, "link": link}
    return Result("still_unusable", managed_upload.unusable_hold(kind), json.dumps(facts, sort_keys=True))


def other_than_enrichment(intended: managed_metadata.Intended, seen: immich.Extracted, hold: str | None = NOT_ENRICHED) -> bool:
    differs = json.loads(managed_metadata.differences(intended, seen))["differs"]
    if hold == hold_resolutions.SETTLED_LATE:
        return not hold_resolutions.settled_accepted(differs, intended)
    return not set(differs) <= hold_resolutions.ENRICHABLE


def gap_of(receipt: ManagedImportReceipt, intended: managed_metadata.Intended, seen: immich.Extracted, check: bool) -> str | None:
    if check or receipt.metadata_hold not in (NOT_ENRICHED, hold_resolutions.SETTLED_LATE):
        return None
    found = managed_metadata.differences(intended, seen)
    return found if json.loads(found)["differs"] else None


def inspect(reader: immich.ManagedReader, receipt: ManagedImportReceipt, intended: managed_metadata.Intended,
            action: str, pause: Callable[[float], None] = time.sleep, automatic: bool = False, polls: int = managed_metadata.POLLS,
            final: bool = True, video_id: str | None = None) -> Result | None:
    asset_id = receipt.asset_id
    if asset_id is None:
        return None
    check = action == "recheck"
    seen: immich.Extracted | None = None
    stored = False
    try:
        for attempt in range(polls if check else 1):
            if attempt:
                pause(managed_metadata.POLL_SECONDS)
            try:
                reader.verify_stored(asset_id, receipt.source_sha1, receipt.expected_bytes)
            except immich.SizeNotReported:
                continue
            stored = True
            asset, seen = reader.extracted(asset_id)
            if asset.sha1 != receipt.source_sha1:
                return unusable("other_bytes")
            if asset.kind != intended.kind or (intended.role == "live_video" and asset.live_video_id != video_id):
                return unusable("unavailable")
            if intended.role == "live_still" and (link := managed_metadata.link_cause(reader, asset, video_id)) is not None:
                return unusable("unavailable", link)
            if seen is not None and automatic and not check and other_than_enrichment(intended, seen, receipt.metadata_hold):
                break
            if seen is not None and (not check or managed_metadata.problem(intended, asset, seen, asset.live_video_id) is None):
                return Result("rechecked" if check else "cleared", None, evidence=managed_metadata.evidence(asset, seen),
                              gap=gap_of(receipt, intended, seen, check))
    except (immich.NotCustody, immich.NotVisible) as error:
        return unusable(managed_upload.kind_of(error))
    except immich.ChecksumMismatch:
        return unusable("other_bytes")
    if not stored or (check and not final):
        return None
    hold = receipt.metadata_hold
    if seen is None:
        return Result("still_differs", hold, receipt.hold_facts) if check and hold != managed_upload.UNUSABLE else None
    if hold == managed_upload.UNUSABLE:
        hold = NOT_ENRICHED if managed_metadata.enrichable_duplicate(receipt.upload_outcome, intended) else "not_settled"
    return Result("still_differs", hold, managed_metadata.differences(intended, seen))


def apply(opened: Session, row: ManagedHoldResolution, receipt: ManagedImportReceipt, result: Result, bound: ColumnElement[bool], now: float) -> bool:
    db.write_lock(opened)
    recorded = exists().where(ManagedHoldResolution.id == row.id, ManagedHoldResolution.state == "recorded")
    model = ManagedImportReceipt
    changes: dict[str, object] = {"metadata_hold": result.hold, "hold_facts": result.facts, "updated_at": now}
    if result.evidence is not None:
        changes.update(state="metadata_verified", metadata_evidence=result.evidence, metadata_verified_at=now)
    elif result.code == "still_differs" and receipt.state != "bytes_verified":
        changes.update(state="bytes_verified", metadata_evidence=None, metadata_verified_at=None)
    if changes.get("state") in ("bytes_verified", "metadata_verified") and receipt.bytes_verified_at is None:
        changes.update(verified_sha1=receipt.source_sha1, verified_bytes=receipt.expected_bytes, bytes_verified_at=now)
    query = update(model).where(model.id == receipt.id, model.state == receipt.state, model.updated_at == receipt.updated_at,
                                model.intent_id == receipt.intent_id, model.resource_key == receipt.resource_key, model.compound_key == receipt.compound_key,
                                model.metadata_hold == receipt.metadata_hold, model.hold_facts == receipt.hold_facts,
                                model.asset_id == receipt.asset_id, model.source_sha1 == receipt.source_sha1, model.expected_bytes == receipt.expected_bytes,
                                model.expected_metadata == receipt.expected_metadata, recorded, bound).values(**changes)
    if opened.connection().execute(query).rowcount != 1:
        opened.rollback()
        return False
    row.state = "applied" if result.hold is None else "superseded"
    row.result, row.applied_at = result.code, now
    if result.hold is None and result.gap is not None:
        record_gap(opened, row, receipt, result.gap, now)
    events.record(opened, now, hold_resolutions.APPLIED_EVENT, f"receipt {receipt.id}", result.code)
    return True


def record_gap(opened: Session, row: ManagedHoldResolution, receipt: ManagedImportReceipt, gap: str, now: float) -> None:
    person_id = opened.scalar(select(ManagedImportIntent.person_id).where(ManagedImportIntent.id == receipt.intent_id))
    if person_id is None or receipt.asset_id is None:
        return
    differs = sorted(json.loads(gap)["differs"])
    opened.add(ManagedEnrichmentGap(receipt_id=receipt.id, resolution_id=row.id, person_id=person_id, asset_id=receipt.asset_id, differs=json.dumps(differs),
                                    facts=gap, recorded_at=now))
    events.record(opened, now, GAP_EVENT, f"receipt {receipt.id}", f"recorded for enrichment: {', '.join(differs)}")

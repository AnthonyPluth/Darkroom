from __future__ import annotations

from collections.abc import Collection
from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from darkroom.domain import alerts, managed_upload, trashed_pairs
from darkroom.storage import db
from darkroom.storage.models import DedupeDecision, Export, ManagedImportReceipt, ManagedSameShotHold, Person, TakeoutEntry

HOLD: Final = managed_upload.SAME_SHOT_HOLD
DECISION_PREFIX: Final = "same-shot:"
BACKFILL_KEY: Final = trashed_pairs.SINGLE_KEY
WAITS_FOR_REVERSAL: Final = "this photo looks like one already in Immich and waits for the owner's decision, so its decision stays as it is"
WAITS_FOR_REASSIGNMENT: Final = "this photo looks like one already in Immich and waits for the owner's decision, so it stays with its person"


def hold_of(opened: Session, receipt_id: int) -> ManagedSameShotHold | None:
    query = select(ManagedSameShotHold).where(ManagedSameShotHold.receipt_id == receipt_id)
    return opened.execute(query.execution_options(populate_existing=True)).scalar_one_or_none()


def pending_for_receipt_keys(opened: Session, keys: Collection[str]) -> bool:
    if not keys:
        return False
    query = (select(ManagedSameShotHold.id).join(ManagedImportReceipt, ManagedImportReceipt.id == ManagedSameShotHold.receipt_id)
             .where(ManagedImportReceipt.resource_key.in_(keys), ManagedSameShotHold.status == "pending").limit(1))
    return opened.execute(query).first() is not None


def pending_for_decision(opened: Session, decision_id: int) -> bool:
    entries = opened.execute(select(TakeoutEntry.id).where(TakeoutEntry.decision_id == decision_id)).scalars().all()
    item_id = opened.execute(select(DedupeDecision.takeout_item_id).where(DedupeDecision.id == decision_id)).scalar_one_or_none()
    keys = [f"takeout-entry:{entry_id}" for entry_id in entries] + ([] if item_id is None else [f"{BACKFILL_KEY}{item_id}"])
    return pending_for_receipt_keys(opened, keys)


def pending_for_item(opened: Session, item_id: int) -> bool:
    entries = opened.execute(select(TakeoutEntry.id).where(TakeoutEntry.item_id == item_id)).scalars().all()
    decisions = opened.execute(select(DedupeDecision.id).where(DedupeDecision.takeout_item_id == item_id)).scalars().all()
    keys = [f"takeout-entry:{entry_id}" for entry_id in entries] + [f"{BACKFILL_KEY}{item_id}"]
    return pending_for_receipt_keys(opened, keys) or any(pending_for_decision(opened, each) for each in decisions)


def alert_key(export: Export, person: Person) -> str:
    return f"managed:same_shot:{export.id}:{person.slug}"


def close_alert(opened: Session, export: Export, person: Person, now: float) -> None:
    opened.commit()
    db.write_lock(opened)
    alerts.close(opened, alert_key(export, person), now)
    opened.commit()

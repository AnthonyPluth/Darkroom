from __future__ import annotations

from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from darkroom.domain import events, hold_resolutions, same_shot
from darkroom.storage import db
from darkroom.storage.models import Export, ManagedImportIntent, ManagedImportReceipt, ManagedSameShotHold, Person

RELEASED_EVENT: Final = "same_shot_released"
RELEASED_NOTE: Final = "released to upload: the owner decided on 2026-12-02 that photos like this upload like any other (#689)"


def unsent_held(receipt: ManagedImportReceipt) -> bool:
    return receipt.metadata_hold == same_shot.HOLD and hold_resolutions.unsent(receipt)


def close_alert(opened: Session, hold: ManagedSameShotHold, now: float) -> None:
    receipt = opened.get(ManagedImportReceipt, hold.receipt_id)
    intent = None if receipt is None else opened.get(ManagedImportIntent, receipt.intent_id)
    export = None if intent is None or intent.kind != "import" or intent.export_id is None else opened.get(Export, intent.export_id)
    person = opened.get(Person, hold.person_id)
    if export is not None and person is not None:
        same_shot.close_alert(opened, export, person, now)


def release_pending(opened: Session, now: float, only: int | None = None) -> int:
    released = 0
    mine = () if only is None else (ManagedSameShotHold.receipt_id == only,)
    for hold_id in opened.scalars(select(ManagedSameShotHold.id).where(ManagedSameShotHold.status == "pending", *mine).order_by(ManagedSameShotHold.id)).all():
        db.write_lock(opened)
        hold = opened.get(ManagedSameShotHold, hold_id, populate_existing=True)
        receipt = None if hold is None else opened.get(ManagedImportReceipt, hold.receipt_id, populate_existing=True)
        if hold is None or receipt is None or hold.status != "pending" or not unsent_held(receipt):
            opened.rollback()
            continue
        hold.status, hold.resolved_at, hold.resolved_by = "upload", now, None
        receipt.metadata_hold, receipt.updated_at = None, now
        events.record(opened, now, RELEASED_EVENT, f"receipt {receipt.id}", f"hold {hold.id} {RELEASED_NOTE}")
        opened.commit()
        close_alert(opened, hold, now)
        released += 1
    return released

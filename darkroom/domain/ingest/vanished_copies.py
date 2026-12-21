from __future__ import annotations

from collections import Counter
from contextlib import nullcontext
from typing import Final

from sqlalchemy import exists, select, update
from sqlalchemy.orm import Session

from darkroom import config, monitoring
from darkroom.domain import events, hold_resolutions, holds, managed_ingest, managed_upload
from darkroom.domain.ingest import hold_apply, run, tick_steps
from darkroom.providers import immich
from darkroom.storage import db
from darkroom.storage.models import ManagedHoldResolution, ManagedImportIntent, ManagedImportReceipt, Person

KIND: Final = "not_visible"
REST: Final = "vanished"
EVENT: Final = "managed_copy_vanished"
TEXT: Final = "Immich answered that the copy Darkroom sent is not found, so the photo is left out of Immich and not sent again"
NOT_FOUND: Final = 404
UNCHANGED: Final = ("still_there", "unconfirmed", "not_bound", "moved")


def vanished(raw: str | None) -> bool:
    return (holds.facts_of(raw) or {}).get("kind") == KIND


def due(opened: Session, only: int | None = None) -> list[int]:
    receipt = ManagedImportReceipt
    query = (select(receipt.id, receipt.hold_facts)
             .where(receipt.metadata_hold == managed_ingest.UNUSABLE, receipt.state != "committed", receipt.asset_id.is_not(None),
                    receipt.resource_key == receipt.compound_key,
                    ~exists().where(ManagedHoldResolution.receipt_id == receipt.id, ManagedHoldResolution.state.in_(hold_resolutions.OPEN)),
                    *(() if only is None else (receipt.id == only,)))
             .order_by(receipt.id))
    return [receipt_id for receipt_id, facts in opened.execute(query).all() if vanished(facts)]


def gone(reader: immich.ManagedReader, asset_id: str) -> bool:
    reader.check_access()
    try:
        reader.custody(asset_id)
    except immich.NotVisible:
        pass
    except immich.NotCustody:
        return False
    except immich.ImmichFailed as error:
        if type(error) is not immich.ImmichFailed or error.status != NOT_FOUND:
            raise
    else:
        return False
    reader.verify_access()
    return True


def bound(opened: Session, receipt_id: int) -> tuple[ManagedImportReceipt, ManagedImportIntent, Person] | None:
    receipt = opened.get(ManagedImportReceipt, receipt_id, populate_existing=True)
    intent = None if receipt is None else opened.get(ManagedImportIntent, receipt.intent_id, populate_existing=True)
    person = None if intent is None else opened.get(Person, intent.person_id, populate_existing=True)
    if receipt is None or intent is None or person is None or person.immich_user_id != intent.owner_id or receipt.asset_id is None:
        return None
    return receipt, intent, person


def decline(opened: Session, receipt_id: int, seen: tuple[str, str | None, float], now: float) -> bool:
    db.write_lock(opened)
    found = bound(opened, receipt_id) if due(opened, receipt_id) else None
    if found is None:
        opened.rollback()
        return False
    receipt, intent, person = found
    if (receipt.asset_id, receipt.hold_facts, receipt.updated_at) != seen:
        opened.rollback()
        return False
    table = ManagedImportReceipt
    query = (update(table).where(table.id == receipt.id, table.state == receipt.state, table.updated_at == receipt.updated_at,
                                 table.metadata_hold == managed_ingest.UNUSABLE, table.hold_facts == receipt.hold_facts, table.asset_id == receipt.asset_id,
                                 ~exists().where(ManagedHoldResolution.receipt_id == table.id, ManagedHoldResolution.state.in_(hold_resolutions.OPEN)),
                                 hold_apply.owner_binding(receipt, intent, person))
             .values(metadata_hold=managed_ingest.DECLINED, updated_at=now))
    if opened.connection().execute(query).rowcount != 1:
        opened.rollback()
        return False
    managed_upload.supersede_resolution(opened, receipt.id)
    hold_apply.held_again(opened, receipt, intent, person, managed_ingest.DECLINED, now)
    events.record(opened, now, EVENT, f"receipt {receipt.id}", TEXT)
    opened.commit()
    return True


def check_one(opened: Session, settings: config.Settings, receipt_id: int, now: float, tools: run.Tools) -> str:
    found = bound(opened, receipt_id)
    if found is None:
        opened.rollback()
        return "not_bound"
    receipt, intent, person = found
    seen = (str(receipt.asset_id), receipt.hold_facts, receipt.updated_at)
    try:
        reader = managed_ingest.reader_of(settings, person, intent, tools.immich)
        opened.rollback()
        if not gone(reader, seen[0]):
            return "still_there"
    except immich.ImmichFailed as error:
        opened.rollback()
        monitoring.log("a copy Immich may no longer have was not confirmed gone", receipt=receipt_id, error=type(error).__name__)
        return "unconfirmed"
    return "declined" if decline(opened, receipt_id, seen, now) else "moved"


def summed(outcome: str) -> str:
    return "done" if outcome == "declined" else "failed" if outcome == "unconfirmed" else "unchanged"


def apply(opened: Session, settings: config.Settings, now: float, tools: run.Tools, step: tick_steps.Step | None = None,
          rest: tick_steps.Rest | None = None) -> Counter[str]:
    memory = rest or tick_steps.Rest(remembers=False)
    counts: Counter[str] = Counter()
    found = due(opened)
    before = tick_steps.receipt_signatures(opened, found)
    opened.rollback()
    waiting = []
    for receipt_id in found:
        if memory.resting(REST, receipt_id, before.get(receipt_id, ()), now):
            counts["resting"] += 1
        else:
            waiting.append(receipt_id)
    tried = 0
    for receipt_id in memory.within(REST, waiting, step):
        tried += 1
        with tick_steps.ITEMS.one_at_a_time(tick_steps.RECEIPT, receipt_id), step.item(receipt_id) if step is not None else nullcontext():
            outcome = check_one(opened, settings, receipt_id, now, tools)
        counts[outcome] += 1
        if step is not None:
            step.count(summed(outcome))
        if outcome in UNCHANGED:
            memory.unchanged(REST, receipt_id, tick_steps.receipt_signatures(opened, [receipt_id]).get(receipt_id, ()), now)
            opened.rollback()
        memory.ended(REST, receipt_id, summed(outcome), now)
    counts["not_reached"] += len(waiting) - tried
    if step is not None:
        step.count("resting", counts["resting"])
    if any(counts.values()):
        monitoring.log("vanished copies", **{name: counts[name] for name in ("declined", "still_there", "unconfirmed", "resting", "not_reached")})
    return counts

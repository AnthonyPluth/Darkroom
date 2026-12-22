from __future__ import annotations

from typing import Final

from sqlalchemy import ColumnElement, Exists, exists, or_, select
from sqlalchemy.orm import InstrumentedAttribute, Session

from darkroom.domain import enrich_gate, events, hold_resolutions, holds, managed_metadata, run_requests
from darkroom.domain.ingest import tick_steps
from darkroom.storage import db
from darkroom.storage.models import Event, ManagedEnrichment, ManagedEnrichmentReceipt, ManagedHoldResolution, ManagedImportReceipt, Person

HOLD: Final = "not_enriched"
SETTLED_LATE: Final = "not_settled"
HOLDS: Final = (HOLD, SETTLED_LATE)
DECISIONS: Final = ("accept", "record_offset")
FILLING: Final = ("planned", "outcome_unknown", "written")
RECORDED_EVENT: Final = "managed_hold_auto_recorded"
RECORDED_TEXT: Final = "Immich already had this photo, so its copy was accepted as it is and what it lacks was kept for enrichment, without the owner"
SETTLED_TEXT: Final = ("Immich showed another capture time or description than Google's for a day, or a place where Darkroom had none to send, "
                       "so its copy was accepted as it is and Google's values were kept for enrichment, without the owner")


def decision_of(facts: dict[str, object] | None, hold: str | None = HOLD, intended: managed_metadata.Intended | None = None) -> tuple[str, int | None] | None:
    differs = None if facts is None else facts.get("differs")
    if facts is None or not isinstance(differs, list) or not differs or not set(differs) <= hold_resolutions.ENRICHABLE:
        return None
    if hold == SETTLED_LATE:
        return ("accept", None) if hold_resolutions.settled_accepted(differs, intended) else None
    if hold != HOLD:
        return None
    offset = facts.get("intended_offset")
    if ("offset" in differs and type(offset) is int and hold_resolutions.WESTMOST <= offset <= hold_resolutions.EASTMOST
            and offset % hold_resolutions.STEP == 0):
        return "record_offset", offset
    return "accept", None


def filling(receipt_id: ColumnElement[int] | InstrumentedAttribute[int]) -> Exists:
    link, row = ManagedEnrichmentReceipt, ManagedEnrichment
    return exists().where(link.receipt_id == receipt_id, link.enrichment_id == row.id, row.state.in_(FILLING), Person.id == row.person_id,
                          or_(Person.managed_enrichment.is_(None), Person.managed_enrichment != enrich_gate.OFF))


def due(opened: Session, only: int | None = None) -> list[int]:
    receipt, resolution = ManagedImportReceipt, ManagedHoldResolution
    decided = exists().where(resolution.receipt_id == receipt.id, or_(resolution.state.in_(hold_resolutions.OPEN),
                                                                     resolution.hold.in_(HOLDS) & resolution.action.in_(DECISIONS)))
    query = (select(receipt.id, receipt.resource_key, receipt.compound_key, receipt.hold_facts, receipt.expected_metadata, receipt.metadata_hold)
             .where(receipt.metadata_hold.in_(HOLDS), receipt.state.in_(hold_resolutions.POST_UPLOAD_STATES), receipt.asset_id.is_not(None),
                    ~decided, ~filling(receipt.id), *(() if only is None else (receipt.id == only,)))
             .order_by(receipt.id))
    found = []
    for receipt_id, resource_key, compound_key, facts, snapshot, hold in opened.execute(query).all():
        intended = managed_metadata.intended_of(snapshot)
        single = intended is not None and intended.role == "single" and resource_key == compound_key
        half = intended is not None and intended.role in hold_resolutions.LIVE_ROLES and resource_key != compound_key
        if holds.source_of(resource_key) is not None and (single or half) and decision_of(holds.facts_of(facts), hold, intended) is not None:
            found.append(receipt_id)
    return found


def record(opened: Session, now: float) -> int:
    recorded = 0
    waiting = due(opened)
    opened.rollback()
    for receipt_id in waiting:
        recorded += record_held(opened, receipt_id, now)
    return recorded


def record_held(opened: Session, receipt_id: int, now: float) -> int:
    with tick_steps.ITEMS.one_at_a_time(tick_steps.RECEIPT, receipt_id):
        try:
            recorded = record_one(opened, receipt_id, now)
            opened.commit()
        except (hold_resolutions.Refused, hold_resolutions.Conflict, hold_resolutions.NoSuchHold):
            opened.rollback()
            return 0
    return recorded


def record_one(opened: Session, receipt_id: int, now: float) -> int:
    db.write_lock(opened)
    if not due(opened, receipt_id):
        return 0
    receipt = opened.get(ManagedImportReceipt, receipt_id, populate_existing=True)
    hold = None if receipt is None else receipt.metadata_hold
    decision = (None if receipt is None or hold is None
                else decision_of(holds.facts_of(receipt.hold_facts), hold, managed_metadata.intended_of(receipt.expected_metadata)))
    if decision is None:
        return 0
    hold_resolutions.resolve(opened, receipt_id, decision[0], decision[1], None, None, now)
    events.record(opened, now, RECORDED_EVENT, f"receipt {receipt_id}", SETTLED_TEXT if hold == SETTLED_LATE else RECORDED_TEXT)
    return 1


def on_finding(opened: Session, receipt_id: int, now: float) -> int:
    try:
        with opened.begin_nested():
            recorded = record_one(opened, receipt_id, now)
            if recorded:
                run_requests.queue(opened, run_requests.HOLD, receipt_id, None, now)
            return recorded
    except (hold_resolutions.Refused, hold_resolutions.Conflict, hold_resolutions.NoSuchHold):
        return 0


def decided(opened: Session, row: ManagedHoldResolution) -> bool:
    recorded = exists().where(Event.type == RECORDED_EVENT, Event.subject == f"receipt {row.receipt_id}", Event.time == row.decided_at)
    return row.decided_by_person_id is None and row.hold in HOLDS and row.action in DECISIONS and bool(opened.scalar(select(recorded)))

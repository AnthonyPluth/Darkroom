from __future__ import annotations

from collections.abc import Callable
from typing import Final

from sqlalchemy import ColumnElement, Exists, String, and_, exists, literal, or_, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.orm import InstrumentedAttribute, Session, aliased

from darkroom.domain import enrich_gate, events, hold_resolutions, holds, managed_metadata, managed_upload, run_requests, transfer_ledger
from darkroom.domain.ingest import tick_steps
from darkroom.storage import db
from darkroom.storage.models import (Event, ManagedBackfillDecision, ManagedBackfillItem, ManagedEnrichment, ManagedEnrichmentReceipt, ManagedHoldResolution, ManagedImportIntent,
                                     ManagedImportReceipt, Person)

HOLD: Final = "not_enriched"
SETTLED_LATE: Final = "not_settled"
HOLDS: Final = (HOLD, SETTLED_LATE)
DECISIONS: Final = ("accept", "record_offset")
RECHECK: Final = "recheck"
RECHECKED_HOLDS: Final = (managed_upload.UNUSABLE, SETTLED_LATE)
UNAVAILABLE: Final = "unavailable"
FILLING: Final = ("planned", "outcome_unknown", "written")
RECORDED_EVENT: Final = "managed_hold_auto_recorded"
RECHECKED_EVENT: Final = "managed_hold_auto_recheck"
OTHER_VIDEO_EVENT: Final = "managed_hold_auto_other_video"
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


def noted(kind: str, receipt_id: ColumnElement[int] | InstrumentedAttribute[int], *when: ColumnElement[bool]) -> Exists:
    subject = literal("receipt ") + sql_cast(receipt_id, String)
    return select(Event.id).where(Event.type == kind, Event.subject == subject, *when).correlate(ManagedImportReceipt, ManagedHoldResolution).exists()


def rechecked_since() -> ColumnElement[bool]:
    row = ManagedHoldResolution
    return and_(row.state == "superseded", row.result.is_not_distinct_from("still_unusable"), row.decided_by_person_id.is_(None),
                noted(RECORDED_EVENT, row.receipt_id, Event.time == row.decided_at), noted(RECHECKED_EVENT, row.receipt_id, Event.time > row.decided_at))


def waiting(opened: Session, among: tuple[str, ...], only: int | None,
            *more: ColumnElement[bool]) -> list[tuple[int, str, dict[str, object] | None, managed_metadata.Intended]]:
    receipt = ManagedImportReceipt
    query = (select(receipt.id, receipt.resource_key, receipt.compound_key, receipt.hold_facts, receipt.expected_metadata, receipt.metadata_hold)
             .where(receipt.metadata_hold.in_(among), receipt.state.in_(hold_resolutions.POST_UPLOAD_STATES), receipt.asset_id.is_not(None),
                    ~filling(receipt.id), *more, *(() if only is None else (receipt.id == only,)))
             .order_by(receipt.id))
    found = []
    for receipt_id, resource_key, compound_key, facts, snapshot, hold in opened.execute(query).all():
        intended = managed_metadata.intended_of(snapshot)
        if intended is None or holds.source_of(resource_key) is None:
            continue
        single = intended.role == "single" and resource_key == compound_key
        half = intended.role in hold_resolutions.LIVE_ROLES and resource_key != compound_key
        if single or half:
            found.append((receipt_id, str(hold), holds.facts_of(facts), intended))
    return found


def due(opened: Session, only: int | None = None) -> list[int]:
    resolution = ManagedHoldResolution
    decided = exists().where(resolution.receipt_id == ManagedImportReceipt.id,
                             or_(resolution.state.in_(hold_resolutions.OPEN),
                                 and_(resolution.hold.in_(HOLDS), resolution.action.in_(DECISIONS), ~rechecked_since())))
    return [receipt_id for receipt_id, hold, facts, intended in waiting(opened, HOLDS, only, ~decided) if decision_of(facts, hold, intended) is not None]


def worth_a_recheck(hold: str, facts: dict[str, object] | None, intended: managed_metadata.Intended) -> bool:
    if hold == managed_upload.UNUSABLE:
        return intended.role == "single" and facts is not None and facts.get("kind") == UNAVAILABLE
    differs = None if facts is None else facts.get("differs")
    return hold == SETTLED_LATE and not (isinstance(differs, list) and differs and all(isinstance(name, str) for name in differs))


def undecided() -> ColumnElement[bool]:
    return ~exists().where(ManagedHoldResolution.receipt_id == ManagedImportReceipt.id, ManagedHoldResolution.state.in_(hold_resolutions.OPEN))


def rechecks_due(opened: Session, only: int | None = None) -> list[int]:
    never = ~noted(RECHECKED_EVENT, ManagedImportReceipt.id)
    return [receipt_id for receipt_id, hold, facts, intended in waiting(opened, RECHECKED_HOLDS, only, undecided(), never)
            if worth_a_recheck(hold, facts, intended) and not moved_away(opened, receipt_id)]


def person_decided(opened: Session, receipt_id: int) -> bool:
    receipt, mate = ManagedImportReceipt, aliased(ManagedImportReceipt)
    halves = opened.execute(select(mate.id, mate.resource_key).join(receipt, and_(mate.intent_id == receipt.intent_id, mate.compound_key == receipt.compound_key))
                            .where(receipt.id == receipt_id)).all()
    items = [item for _, key in halves if (item := holds.backfill_item(key)) is not None]
    chosen = select(ManagedBackfillDecision.id).join(ManagedBackfillItem, ManagedBackfillItem.id == ManagedBackfillDecision.backfill_item_id).where(
        ManagedBackfillItem.item_id.in_(items), ManagedBackfillDecision.undone_at.is_(None))
    open_choice = select(ManagedHoldResolution.id).where(ManagedHoldResolution.receipt_id.in_([number for number, _ in halves]),
                                                         ManagedHoldResolution.state.in_(hold_resolutions.OPEN))
    return any(opened.execute(query.limit(1)).first() is not None for query in (chosen, open_choice))


def other_videos_due(opened: Session, only: int | None = None) -> list[int]:
    never = ~noted(OTHER_VIDEO_EVENT, ManagedImportReceipt.id)
    return [receipt_id for receipt_id, _, facts, intended in waiting(opened, (managed_upload.UNUSABLE,), only, undecided(), never)
            if intended.role == "live_still" and facts == {"kind": UNAVAILABLE} and not moved_away(opened, receipt_id) and not person_decided(opened, receipt_id)]


def moved_away(opened: Session, receipt_id: int) -> bool:
    receipt = ManagedImportReceipt
    person_id, sha1 = opened.execute(select(ManagedImportIntent.person_id, receipt.source_sha1).join(receipt, receipt.intent_id == ManagedImportIntent.id)
                                     .where(receipt.id == receipt_id)).one()
    return transfer_ledger.transferred(opened, person_id, sha1)


def record(opened: Session, now: float) -> int:
    recorded = 0
    decisions, rechecks, other_videos = due(opened), rechecks_due(opened), other_videos_due(opened)
    opened.rollback()
    for receipt_id in decisions:
        recorded += record_held(opened, receipt_id, now)
    for receipt_id in rechecks:
        recorded += record_held(opened, receipt_id, now, recheck_one)
    for receipt_id in other_videos:
        recorded += record_held(opened, receipt_id, now, recheck_other_video)
    return recorded


def record_held(opened: Session, receipt_id: int, now: float, one: Callable[[Session, int, float], int] | None = None) -> int:
    with tick_steps.ITEMS.one_at_a_time(tick_steps.RECEIPT, receipt_id):
        try:
            recorded = (one or record_one)(opened, receipt_id, now)
            opened.commit()
        except (hold_resolutions.Refused, hold_resolutions.Conflict, hold_resolutions.NoSuchHold):
            opened.rollback()
            return 0
    return recorded


def recheck_one(opened: Session, receipt_id: int, now: float) -> int:
    db.write_lock(opened)
    return recheck_noted(opened, receipt_id, now, RECHECKED_EVENT) if rechecks_due(opened, receipt_id) else 0


def recheck_other_video(opened: Session, receipt_id: int, now: float) -> int:
    db.write_lock(opened)
    return recheck_noted(opened, receipt_id, now, OTHER_VIDEO_EVENT) if other_videos_due(opened, receipt_id) else 0


def recheck_noted(opened: Session, receipt_id: int, now: float, event: str) -> int:
    row = hold_resolutions.chosen_without_a_person(opened, receipt_id, RECHECK, now)
    events.record(opened, now, event, f"receipt {receipt_id}", f"{row.hold} {RECHECK}")
    return 1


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

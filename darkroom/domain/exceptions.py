from __future__ import annotations

import json
from typing import Final, cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from darkroom.domain import hold_automatic, hold_resolutions, holds, managed_ingest
from darkroom.storage.models import Event, ManagedEnrichmentGap, ManagedHoldResolution, ManagedImportIntent, ManagedImportReceipt

KINDS: Final = ("hold", "review", "backfill", "pixel", "part_entry")
STATES: Final = ("needs_you", "on_it")
FINISHED: Final = "finished"
DECISION: Final = "decision"
READ_BACK: Final = "readback"
EVENT_LIMIT: Final = 500
DECLINED: Final = managed_ingest.DECLINED
DECLINED_CAUSE: Final = "Immich's copy of this photo is in its trash, so Darkroom does not send it again."
DECISION_CAUSE: Final = "A decision was saved for this photo, and Darkroom is carrying it out."
READ_BACK_CAUSE: Final = "A decision was saved for this photo, and Darkroom is reading Immich's copy back to check it."
STEPS: Final = {
    "apply": "Darkroom applies the decision in the import tick's hold steps.",
    "send": "Darkroom sends the photo with the decision, then reads Immich's copy back.",
    "read_back": "Darkroom reads Immich's copy back in the import tick's hold steps.",
}
RECEIPT_FIELDS: Final = ("state", "upload_outcome", "send_attempts", "send_lease_until", "bytes_verified_at", "metadata_verified_at", "committed_at", "updated_at")
NO_STEP: Final = {"last_step": None, "outcome": None, "tries": None, "last_try_at": None, "next_try_at": None}


class NoSuchException(LookupError):
    pass


def in_flight_type(action: str) -> str:
    return READ_BACK if action in hold_resolutions.POST_UPLOAD else DECISION


def step_of(row: ManagedHoldResolution) -> str:
    if row.action in hold_resolutions.POST_UPLOAD:
        return "read_back"
    return "send" if row.state == "applied" else "apply"


def next_of(row: ManagedHoldResolution | None) -> dict[str, object] | None:
    if row is None:
        return None
    step = step_of(row)
    return {"step": step, "sentence": STEPS[step], "due_at": None}


def cause_of(hold: str, facts: dict[str, object] | None) -> str:
    if hold == DECLINED:
        return DECLINED_CAUSE
    return holds.NO_CLOCK_CAUSE if holds.no_clock(hold, facts) else holds.CAUSES.get(hold, holds.CAUSES["unusable"])


def wrong_of(hold: str, facts: dict[str, object] | None, in_flight: ManagedHoldResolution | None) -> str:
    if in_flight is None:
        return cause_of(hold, facts)
    return READ_BACK_CAUSE if in_flight_type(in_flight.action) == READ_BACK else DECISION_CAUSE


def made_by(row: ManagedHoldResolution, automatic: set[float]) -> str:
    if row.decided_by_person_id is not None:
        return "person"
    return "darkroom" if row.hold == hold_automatic.HOLD and row.action in hold_automatic.DECISIONS and row.decided_at in automatic else "unknown"


def decision_view(row: ManagedHoldResolution, receipt: ManagedImportReceipt, automatic: set[float]) -> dict[str, object]:
    return {**hold_resolutions.view(row, receipt), "made_by": made_by(row, automatic)}


def timeline(opened: Session, subject: str) -> list[dict[str, object]]:
    newest = opened.execute(select(Event.id, Event.time, Event.type, Event.detail).where(Event.subject == subject)
                            .order_by(Event.time.desc(), Event.id.desc()).limit(EVENT_LIMIT)).all()
    return [{"id": number, "time": time, "type": kind, "detail": detail} for number, time, kind, detail in reversed(newest)]


def gap_of(opened: Session, receipt_id: int) -> dict[str, object] | None:
    gap = opened.execute(select(ManagedEnrichmentGap).where(ManagedEnrichmentGap.receipt_id == receipt_id)).scalar_one_or_none()
    if gap is None:
        return None
    try:
        found = json.loads(gap.differs)
    except ValueError:
        found = None
    fields = [field for field in found if isinstance(field, str) and field in hold_resolutions.ENRICHABLE] if isinstance(found, list) else []
    return {"differs": fields, "recorded_at": gap.recorded_at, "filled_at": gap.filled_at}


def hold_actions(opened: Session, receipt: ManagedImportReceipt, hold: str, facts: dict[str, object] | None, now: float) -> list[str]:
    listed: list[dict[str, object]] = [{"id": receipt.id, "actions": holds.allowed(hold, facts, now)}]
    hold_resolutions.attach(opened, listed, now)
    return [str(action) for action in cast(list[str], listed[0]["actions"])]


def hold_detail(opened: Session, receipt_id: int, now: float) -> dict[str, object]:
    found = opened.execute(select(ManagedImportReceipt, ManagedImportIntent).join(ManagedImportIntent, ManagedImportIntent.id == ManagedImportReceipt.intent_id)
                           .where(ManagedImportReceipt.id == receipt_id, ManagedImportIntent.kind != "transfer")).first()
    if found is None:
        raise NoSuchException(receipt_id)
    receipt, intent = found
    source = holds.source_of(receipt.resource_key)
    rows = list(opened.scalars(select(ManagedHoldResolution).where(ManagedHoldResolution.receipt_id == receipt_id).order_by(ManagedHoldResolution.id)))
    current = receipt.metadata_hold
    if source is None or (current not in holds.ACTIONS and current != DECLINED and not rows):
        raise NoSuchException(receipt_id)
    subject = f"receipt {receipt_id}"
    automatic = set(opened.scalars(select(Event.time).where(Event.subject == subject, Event.type == hold_automatic.RECORDED_EVENT)))
    unfinished = receipt.state != "committed"
    in_flight = next((row for row in rows if row.state in hold_resolutions.OPEN), None) if unfinished else None
    state = "on_it" if in_flight is not None else "needs_you" if unfinished and current in holds.ACTIONS else FINISHED
    hold = str(current) if current in holds.ACTIONS or current == DECLINED or not rows else rows[-1].hold
    facts = holds.facts_of(receipt.hold_facts)
    actions = hold_actions(opened, receipt, hold, facts, now) if state == "needs_you" else []
    if in_flight is not None and hold_resolutions.undoable(receipt, in_flight):
        actions = ["undo"]
    return {"kind": "hold", "id": receipt_id, "type": hold if in_flight is None else in_flight_type(in_flight.action), "state": state, "person_id": intent.person_id,
            "source": source, "export_id": intent.export_id, "name": holds.name_of(opened, source, receipt.resource_key),
            "since": receipt.updated_at if in_flight is None else in_flight.decided_at, "wrong": wrong_of(hold, facts, in_flight),
            "next": next_of(in_flight), "retried": state == "on_it", "actions": actions, "last_run": None,
            "hold": {"hold": hold, "facts": facts, "receipt": {"id": receipt.id, **{field: getattr(receipt, field) for field in RECEIPT_FIELDS}},
                     "decisions": [decision_view(row, receipt, automatic) for row in rows], "enrichment_gap": gap_of(opened, receipt_id)},
            "step": dict(NO_STEP), "events": timeline(opened, subject)}


def detail(opened: Session, kind: str, item_id: int, now: float) -> dict[str, object]:
    if kind != "hold":
        raise NoSuchException(item_id)
    return hold_detail(opened, item_id, now)

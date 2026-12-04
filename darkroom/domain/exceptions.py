from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final, cast

from sqlalchemy import ColumnElement, RowMapping, Select, String, Subquery, and_, case, func, literal, or_, select, union_all
from sqlalchemy.orm import Session, aliased

from darkroom.domain import hold_automatic, hold_resolutions, holds, managed_ingest, review
from darkroom.storage.models import (DedupeDecision, Event, ManagedEnrichmentGap, ManagedHoldResolution, ManagedImportIntent, ManagedImportReceipt, MediaItem, ReviewItem,
                                     TakeoutEntry)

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


OpenResolution = aliased(ManagedHoldResolution, name="open_resolution")
GROUP_SIZE: Final = 3
GROUP_IDS: Final = 100
PAGE_SIZE: Final = 100
SOURCES: Final = ("import", "kept", "backfill", "pixel")
POSSIBLE_DUPLICATE: Final = "possible_duplicate"
REVIEW_CAUSE: Final = "It looks like a photo already in the library, so both files are kept aside. Nothing is removed until you decide."
DECISIONS_NEXT: Final = "Darkroom carries out the saved decisions in the import tick's hold steps."
TYPES: Final = {**dict.fromkeys(holds.ACTIONS, "hold"), DECISION: "hold", READ_BACK: "hold", POSSIBLE_DUPLICATE: "review"}
FACETS: Final = ("state", "type", "person", "source")
Item = Select[str, int, str, str, int | None, str, float]


@dataclass(frozen=True)
class Wanted:
    state: str
    type: str | None = None
    person: int | None = None
    unmatched: bool = False
    source: str | None = None


def text(value: str) -> ColumnElement[str]:
    return literal(value, String)


def hold_items() -> Item:
    source = holds.source_column()
    kind = case((OpenResolution.id.is_(None), ManagedImportReceipt.metadata_hold), (OpenResolution.action.in_(hold_resolutions.POST_UPLOAD), text(READ_BACK)),
                else_=text(DECISION))
    state = case((OpenResolution.id.is_(None), text("needs_you")), else_=text("on_it"))
    since = func.coalesce(OpenResolution.decided_at, ManagedImportReceipt.updated_at)
    return (select(text("hold").label("kind"), ManagedImportReceipt.id.label("id"), kind.label("type"), state.label("state"), ManagedImportIntent.person_id.label("person_id"),
                   source.label("source"), since.label("since"))
            .select_from(ManagedImportReceipt).join(ManagedImportIntent, ManagedImportIntent.id == ManagedImportReceipt.intent_id)
            .outerjoin(OpenResolution, and_(OpenResolution.receipt_id == ManagedImportReceipt.id, OpenResolution.state.in_(hold_resolutions.OPEN)))
            .where(ManagedImportReceipt.state != "committed", ManagedImportIntent.kind != "transfer", source.is_not(None),
                   or_(OpenResolution.id.is_not(None), ManagedImportReceipt.metadata_hold.in_(tuple(holds.ACTIONS)))))


def review_items() -> Item:
    return (select(text("review").label("kind"), ReviewItem.id.label("id"), text(POSSIBLE_DUPLICATE).label("type"), text("needs_you").label("state"),
                   DedupeDecision.person_id.label("person_id"), text("import").label("source"), DedupeDecision.decided_at.label("since"))
            .select_from(ReviewItem).join(DedupeDecision, DedupeDecision.id == ReviewItem.decision_id).where(ReviewItem.status == "pending"))


def everything() -> Subquery:
    return union_all(*(items() for items in ITEMS)).subquery("exception_items")


def filters(items: Subquery, wanted: Wanted) -> list[ColumnElement[bool]]:
    found: list[ColumnElement[bool]] = [items.c.state == wanted.state]
    if wanted.type is not None:
        found.append(items.c.type == wanted.type)
    if wanted.unmatched:
        found.append(items.c.person_id.is_(None))
    if wanted.person is not None:
        found.append(items.c.person_id == wanted.person)
    if wanted.source is not None:
        found.append(items.c.source == wanted.source)
    return found


def person_key(person_id: int | None) -> str:
    return "none" if person_id is None else str(person_id)


def counted(opened: Session, items: Subquery, wanted: Wanted) -> tuple[dict[str, dict[str, int]], int]:
    groups = opened.execute(select(items.c.state, items.c.type, items.c.person_id, items.c.source, func.count())
                            .group_by(items.c.state, items.c.type, items.c.person_id, items.c.source)).all()
    found = [({"state": str(state), "type": str(kind), "person": person_key(person), "source": str(source)}, int(number)) for state, kind, person, source, number in groups]
    chosen = {"state": wanted.state, "type": wanted.type, "person": "none" if wanted.unmatched else None if wanted.person is None else str(wanted.person),
              "source": wanted.source}
    total = sum(number for values, number in found if all(chosen[facet] is None or values[facet] == chosen[facet] for facet in FACETS))
    return holds.faceted(found, chosen), total


def wrong_for(kind: str) -> str:
    if kind == POSSIBLE_DUPLICATE:
        return REVIEW_CAUSE
    if kind in (DECISION, READ_BACK):
        return READ_BACK_CAUSE if kind == READ_BACK else DECISION_CAUSE
    return holds.CAUSES[kind]


def group_next(kind: str) -> dict[str, object] | None:
    if kind == READ_BACK:
        return {"step": "read_back", "sentence": STEPS["read_back"], "due_at": None}
    return {"step": "hold_steps", "sentence": DECISIONS_NEXT, "due_at": None} if kind == DECISION else None


def group_row(kind: str, members: list[RowMapping]) -> dict[str, object]:
    first = members[0]
    return {"kind": str(first["kind"]), "id": None, "type": kind, "state": str(first["state"]), "person_id": first["person_id"], "source": str(first["source"]),
            "export_id": None, "name": None, "since": float(first["first"]), "wrong": wrong_for(kind), "next": group_next(kind), "retried": first["state"] == "on_it",
            "actions": [], "last_run": None, "count": int(first["size"]), "ids": [int(row["id"]) for row in members]}


def names_of_holds(opened: Session, receipts: list[ManagedImportReceipt]) -> dict[int, str | None]:
    prefixes = {"import": "takeout-entry:", "kept": managed_ingest.KEPT}
    numbers: dict[str, dict[int, int]] = {"import": {}, "kept": {}, "backfill": {}}
    for receipt in receipts:
        source = holds.source_of(receipt.resource_key)
        number = None if source is None else holds.backfill_item(receipt.resource_key) if source == "backfill" else holds.number_after(receipt.resource_key, prefixes[source])
        if source is not None and number is not None:
            numbers[source][receipt.id] = number
    queries = {"import": select(TakeoutEntry.id, TakeoutEntry.name).where(TakeoutEntry.id.in_(set(numbers["import"].values()))),
               "kept": select(ReviewItem.id, DedupeDecision.source_path).join(DedupeDecision, DedupeDecision.id == ReviewItem.decision_id)
               .where(ReviewItem.id.in_(set(numbers["kept"].values()))),
               "backfill": select(MediaItem.id, MediaItem.path).where(MediaItem.id.in_(set(numbers["backfill"].values())))}
    paths: dict[str, dict[int, str | None]] = {source: dict(opened.execute(query).all()) if numbers[source] else {} for source, query in queries.items()}
    return {receipt_id: review.name_of(paths[source].get(number)) for source, found in numbers.items() for receipt_id, number in found.items()}


def hold_rows(opened: Session, ids: list[int], now: float) -> dict[int, dict[str, object]]:
    found = opened.execute(select(ManagedImportReceipt, ManagedImportIntent, OpenResolution)
                           .join(ManagedImportIntent, ManagedImportIntent.id == ManagedImportReceipt.intent_id)
                           .outerjoin(OpenResolution, and_(OpenResolution.receipt_id == ManagedImportReceipt.id, OpenResolution.state.in_(hold_resolutions.OPEN)))
                           .where(ManagedImportReceipt.id.in_(ids))).all()
    names = names_of_holds(opened, [receipt for receipt, _, _ in found])
    waiting: list[dict[str, object]] = [{"id": receipt.id, "actions": holds.allowed(str(receipt.metadata_hold), holds.facts_of(receipt.hold_facts), now)}
                                        for receipt, _, in_flight in found if in_flight is None]
    hold_resolutions.attach(opened, waiting, now)
    offered = {int(str(row["id"])): [str(action) for action in cast(list[str], row["actions"])] for row in waiting}
    rows: dict[int, dict[str, object]] = {}
    for receipt, intent, in_flight in found:
        hold = str(receipt.metadata_hold) if in_flight is None else in_flight.hold
        actions = offered.get(receipt.id, []) if in_flight is None else ["undo"] if hold_resolutions.undoable(receipt, in_flight) else []
        rows[receipt.id] = {"kind": "hold", "id": receipt.id, "type": hold if in_flight is None else in_flight_type(in_flight.action),
                            "state": "needs_you" if in_flight is None else "on_it", "person_id": intent.person_id, "source": holds.source_of(receipt.resource_key),
                            "export_id": intent.export_id, "name": names.get(receipt.id), "since": receipt.updated_at if in_flight is None else in_flight.decided_at,
                            "wrong": wrong_of(hold, holds.facts_of(receipt.hold_facts), in_flight), "next": next_of(in_flight), "retried": in_flight is not None,
                            "actions": actions, "last_run": None, "count": 1, "ids": [receipt.id]}
    return rows


def review_rows(opened: Session, ids: list[int], now: float) -> dict[int, dict[str, object]]:
    found = opened.execute(select(ReviewItem.id, DedupeDecision.person_id, DedupeDecision.export_id, DedupeDecision.source_path, DedupeDecision.decided_at)
                           .join(DedupeDecision, DedupeDecision.id == ReviewItem.decision_id).where(ReviewItem.id.in_(ids))).all()
    return {number: {"kind": "review", "id": number, "type": POSSIBLE_DUPLICATE, "state": "needs_you", "person_id": person_id, "source": "import", "export_id": export_id,
                     "name": review.name_of(path), "since": since, "wrong": REVIEW_CAUSE, "next": None, "retried": False, "actions": list(review.ACTIONS),
                     "last_run": None, "count": 1, "ids": [number]}
            for number, person_id, export_id, path, since in found}


ITEMS: Final[tuple[Callable[[], Item], ...]] = (hold_items, review_items)
ROWS: Final[dict[str, Callable[[Session, list[int], float], dict[int, dict[str, object]]]]] = {"hold": hold_rows, "review": review_rows}


def rows_of(opened: Session, wanted: list[tuple[str, int]], now: float) -> list[dict[str, object]]:
    built: dict[tuple[str, int], dict[str, object]] = {}
    for kind, build in ROWS.items():
        ids = [number for found, number in wanted if found == kind]
        if ids:
            built.update({(kind, number): row for number, row in build(opened, ids, now).items()})
    return [built[key] for key in wanted if key in built]


def page_of(opened: Session, chosen: Subquery, page: int, now: float) -> list[dict[str, object]]:
    found = opened.execute(select(chosen.c.kind, chosen.c.id).order_by(chosen.c.since, chosen.c.kind, chosen.c.id).limit(PAGE_SIZE).offset(page * PAGE_SIZE)).all()
    return rows_of(opened, [(str(kind), int(number)) for kind, number in found], now)


def grouped_rows(opened: Session, chosen: Subquery, now: float) -> list[dict[str, object]]:
    partition = (chosen.c.type, chosen.c.person_id, chosen.c.source)
    ranked = select(chosen, func.row_number().over(partition_by=partition, order_by=(chosen.c.since, chosen.c.kind, chosen.c.id)).label("rank"),
                    func.count().over(partition_by=partition).label("size"), func.min(chosen.c.since).over(partition_by=partition).label("first")).subquery("ranked")
    found = opened.execute(select(ranked).where(ranked.c.rank <= GROUP_IDS)
                           .order_by(ranked.c.first, ranked.c.type, ranked.c.person_id.nulls_first(), ranked.c.source, ranked.c.rank)).mappings().all()
    groups: dict[tuple[object, ...], list[RowMapping]] = {}
    for row in found:
        groups.setdefault((row["type"], row["person_id"], row["source"]), []).append(row)
    single = [(str(row["kind"]), int(row["id"])) for members in groups.values() if int(members[0]["size"]) <= GROUP_SIZE for row in members]
    built = {(str(row["kind"]), cast(int, row["id"])): row for row in rows_of(opened, single, now)}
    rows: list[dict[str, object]] = []
    for (kind, _, _), members in groups.items():
        if int(members[0]["size"]) > GROUP_SIZE:
            rows.append(group_row(str(kind), members))
            continue
        rows.extend(built[key] for key in ((str(row["kind"]), int(row["id"])) for row in members) if key in built)
    return rows


def listing(opened: Session, wanted: Wanted, grouped: bool, page: int, now: float) -> dict[str, object]:
    items = everything()
    counts, total = counted(opened, items, wanted)
    chosen = select(items).where(*filters(items, wanted)).subquery("chosen")
    rows = grouped_rows(opened, chosen, now) if grouped else page_of(opened, chosen, page, now)
    return {"state": wanted.state, "rows": rows, "counts": counts, "total": total, "grouped": grouped, "page": page, "page_size": PAGE_SIZE}

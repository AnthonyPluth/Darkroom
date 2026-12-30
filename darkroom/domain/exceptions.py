from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Final, cast

from sqlalchemy import ColumnElement, RowMapping, Select, String, Subquery, and_, case, exists, func, literal, or_, select, union_all
from sqlalchemy import cast as sql_cast
from sqlalchemy.orm import Session, aliased

from darkroom.domain import (backfill, backfill_decisions, exports, hold_automatic, hold_resolutions, holds, immich_catalogue, managed_ingest, review, run_requests,
                             takeout_copies, transfer_ledger)
from darkroom.domain.ingest import hold_apply, offset_release, same_shot_apply, tick_steps
from darkroom.storage import db
from darkroom.storage.models import (DedupeDecision, Event, Export, GoogleAccount, ImmichAsset, ManagedBackfillDecision, ManagedBackfillItem, ManagedEnrichmentGap, ManagedHoldResolution, ManagedImportIntent,
                                     ManagedImportReceipt, MediaItem, PixelCopy, PixelPerson, ReviewItem, TakeoutEntry,
                                     TickAttempt)
from darkroom.storage.paths import Photos

KINDS: Final = ("hold", "review", "backfill", "pixel", "part_entry")
STATES: Final = ("needs_you", "on_it")
FINISHED: Final = "finished"
DECISION: Final = "decision"
READ_BACK: Final = "readback"
SKIPPED: Final = "skipped"
SKIP: Final = "skip"
EVENT_LIMIT: Final = 500
DECLINED: Final = managed_ingest.DECLINED
DECLINED_CAUSE: Final = "Immich's copy of this photo is in its trash, so Darkroom does not send it again."
DECISION_CAUSE: Final = "A decision was saved for this photo, and Darkroom is carrying it out."
READ_BACK_CAUSE: Final = "A decision was saved for this photo, and Darkroom is reading Immich's copy back to check it."
SKIPPED_CAUSE: Final = "You skipped this photo, so Darkroom keeps its copy and doesn't send it to Immich."
STEPS: Final = {
    "apply": "Darkroom applies the decision in the import tick's hold steps.",
    "send": "Darkroom sends the photo with the decision, then reads Immich's copy back.",
    "read_back": "Darkroom reads Immich's copy back in the import tick's hold steps.",
    "kept": "Nothing until you undo the skip: Darkroom keeps the copy as it is.",
}
RECEIPT_FIELDS: Final = ("state", "upload_outcome", "send_attempts", "send_lease_until", "bytes_verified_at", "metadata_verified_at", "committed_at", "updated_at")
NO_STEP: Final = {"last_step": None, "outcome": None, "tries": None, "last_try_at": None, "next_try_at": None, "tick_started_at": None, "step_started_at": None}
RECEIPT_RESTS: Final = (offset_release.HELD_REST, offset_release.UNSENT_REST, same_shot_apply.REST, managed_ingest.KEPT_REST)
BOUNDED_READS: Final = "recheck"


class NoSuchException(LookupError):
    pass


class NotRunnable(LookupError):
    pass


class NoSuchRun(LookupError):
    pass


def in_flight_type(action: str) -> str:
    if action == SKIP:
        return SKIPPED
    return READ_BACK if action in hold_resolutions.POST_UPLOAD else DECISION


def step_of(row: ManagedHoldResolution) -> str:
    if row.action == SKIP:
        return "kept"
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
    return wrong_for(in_flight_type(in_flight.action))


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


def step_memory(opened: Session, receipt_id: int, resolution_ids: list[int]) -> dict[str, object]:
    about = or_(and_(TickAttempt.kind.in_(RECEIPT_RESTS), TickAttempt.number == receipt_id),
                and_(TickAttempt.kind == hold_apply.REST, TickAttempt.number.in_(resolution_ids)))
    latest = opened.scalars(select(TickAttempt).where(about).order_by(TickAttempt.step_started_at.desc().nulls_last(), TickAttempt.last_try_at.desc().nulls_last(),
                                                                       TickAttempt.kind, TickAttempt.number.desc()).limit(1)).first()
    if latest is None:
        return dict(NO_STEP)
    return {"last_step": latest.step, "outcome": latest.outcome, "tries": latest.tries, "last_try_at": latest.last_try_at, "next_try_at": latest.next_try_at,
            "tick_started_at": latest.tick_started_at, "step_started_at": latest.step_started_at}


def reads_of(opened: Session, in_flight: ManagedHoldResolution | None) -> dict[str, int] | None:
    if in_flight is None or in_flight.action != BOUNDED_READS:
        return None
    tries = opened.scalar(select(TickAttempt.tries).where(TickAttempt.kind == hold_apply.REST, TickAttempt.number == in_flight.id))
    return {"done": tries or 0, "of": tick_steps.POLLS_ACROSS_TICKS}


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
    actions = hold_actions(opened, receipt, hold, facts, now) if state == "needs_you" and listed(opened, "hold", receipt_id) else []
    if in_flight is not None and hold_resolutions.undoable(receipt, in_flight):
        actions = ["undo"]
    return {"kind": "hold", "id": receipt_id, "type": hold if in_flight is None else in_flight_type(in_flight.action), "state": state, "person_id": intent.person_id,
            "source": source, "export_id": intent.export_id, "name": holds.name_of(opened, source, receipt.resource_key),
            "since": receipt.updated_at if in_flight is None else in_flight.decided_at, "wrong": wrong_of(hold, facts, in_flight),
            "next": next_of(in_flight), "retried": state == "on_it", "actions": actions, "last_run": run_requests.latest(opened, "hold", [receipt_id]).get(receipt_id),
            "runs": run_requests.of_item(opened, "hold", receipt_id),
            "hold": {"hold": hold, "facts": facts, "receipt": {"id": receipt.id, **{field: getattr(receipt, field) for field in RECEIPT_FIELDS}},
                     "decisions": [decision_view(row, receipt, automatic) for row in rows], "enrichment_gap": gap_of(opened, receipt_id),
                     "reads": reads_of(opened, in_flight)},
            "step": step_memory(opened, receipt_id, [row.id for row in rows]), "events": timeline(opened, subject)}


def detail(opened: Session, kind: str, item_id: int, now: float) -> dict[str, object]:
    if kind == "backfill":
        return backfill_detail(opened, item_id, now)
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
BACKFILL: Final = "backfill_"
PIXEL: Final = "pixel_"
BACKFILL_NEXT: Final = "Darkroom tries it again on the next backfill run."
CHECK_AGAIN: Final = "check_again"
LEAVE_OUT: Final = backfill_decisions.LEAVE_OUT
UNDO: Final = "undo"
SEND_AS_IS: Final = backfill_decisions.SEND_AS_IS
CAPTURE_TIME: Final = backfill_decisions.CAPTURE_TIME
SAFE_NAME: Final = backfill_decisions.SAFE_NAME
BACKFILL_FINISHED: Final = {
    "mapped": "Immich holds this photo now, so it needs nothing more.",
    backfill.COVERED: "This video is the one inside its Live Photo's still, which Immich holds, so it is not sent on its own.",
    DECLINED: DECLINED_CAUSE,
    backfill.OWNER_DECLINED: "You chose to leave this photo out of Immich, so Darkroom does not send it. Undo puts it back where it was.",
}
PIXEL_NEXT: Final = "Darkroom tries again on the next sweep of the Pixel backlog."
PIXEL_LATER: Final = "Darkroom reads it from Immich again a day after the last try."
PIXEL_CAUSES: Final = {
    "transferred": "This photo was moved to another person, so it is not copied to this person's Pixels.",
    "not_an_original": "Immich's photo is no longer matched to an original Darkroom keeps, so it is not copied to the Pixels.",
    "other_bytes": "Immich's photo has other bytes than the original Darkroom keeps, so it is not copied to the Pixels.",
    "not_custody": "Immich's photo is not this person's own, or Immich would not show it, so it is not copied to the Pixels.",
    "changed": "Immich's copy no longer matches its checksum, so it is not copied to the Pixels.",
    "immich_unavailable": "Immich could not be reached when Darkroom tried to copy this photo to the Pixels.",
    "version_unusable": "The Immich version recorded for this photo can't be used for the Pixels yet.",
    "removal_pending": "A duplicate of this photo is being removed, so it waits before going to the Pixels.",
    "not_managed": "This photo has no Immich version Darkroom manages yet, so it can't be copied to the Pixels.",
    "pixel_skipped": "One of this person's Pixels did not take a copy of this photo.",
}
PART_ENTRY: Final = {
    exports.WAITING_SIDECAR: ("Its Google metadata file is in a part of the export that hasn't been imported yet.",
                              "Darkroom imports it with the part that holds its metadata file."),
    exports.WAITING_EXPORT: ("It waits for the rest of its export before Darkroom can finish it.", "Darkroom finishes it once every part of its export is imported."),
}
TYPES: Final = {**dict.fromkeys(holds.ACTIONS, "hold"), DECISION: "hold", READ_BACK: "hold", SKIPPED: "hold", POSSIBLE_DUPLICATE: "review",
                **{BACKFILL + reason: "backfill" for reason in backfill.REASONS}, **{PIXEL + reason: "pixel" for reason in immich_catalogue.REFUSALS},
                **dict.fromkeys(PART_ENTRY, "part_entry")}
FACETS: Final = ("state", "type", "person", "source")
Item = Select[str, int, str, str, int | None, str, float, int | None]


@dataclass(frozen=True)
class Wanted:
    state: str
    type: str | None = None
    person: int | None = None
    unmatched: bool = False
    source: str | None = None
    export: int | None = None


def text(value: str) -> ColumnElement[str]:
    return literal(value, String)


def hold_listed(opened_decision: ColumnElement[bool]) -> tuple[ColumnElement[bool], ...]:
    return (ManagedImportReceipt.state != "committed", ManagedImportIntent.kind != "transfer", holds.source_column().is_not(None),
            or_(opened_decision, ManagedImportReceipt.metadata_hold.in_(tuple(holds.ACTIONS))))


def kept_apart(moved: ColumnElement[bool], wanted: bool) -> ColumnElement[bool]:
    return moved if wanted else ~moved


def hold_items(moved: bool = False) -> Item:
    source = holds.source_column()
    kind = case((OpenResolution.id.is_(None), ManagedImportReceipt.metadata_hold), (OpenResolution.action == SKIP, text(SKIPPED)),
                (OpenResolution.action.in_(hold_resolutions.POST_UPLOAD), text(READ_BACK)), else_=text(DECISION))
    state = case((OpenResolution.id.is_(None), text("needs_you")), else_=text("on_it"))
    since = func.coalesce(OpenResolution.decided_at, ManagedImportReceipt.updated_at)
    return (select(text("hold").label("kind"), ManagedImportReceipt.id.label("id"), kind.label("type"), state.label("state"), ManagedImportIntent.person_id.label("person_id"),
                   source.label("source"), since.label("since"), ManagedImportIntent.export_id.label("export_id"))
            .select_from(ManagedImportReceipt).join(ManagedImportIntent, ManagedImportIntent.id == ManagedImportReceipt.intent_id)
            .outerjoin(OpenResolution, and_(OpenResolution.receipt_id == ManagedImportReceipt.id, OpenResolution.state.in_(hold_resolutions.OPEN)))
            .where(*hold_listed(OpenResolution.id.is_not(None)), kept_apart(transfer_ledger.moved_receipt(), moved)))


def review_items() -> Item:
    return (select(text("review").label("kind"), ReviewItem.id.label("id"), text(POSSIBLE_DUPLICATE).label("type"), text("needs_you").label("state"),
                   DedupeDecision.person_id.label("person_id"), text("import").label("source"), DedupeDecision.decided_at.label("since"),
                   DedupeDecision.export_id.label("export_id"))
            .select_from(ReviewItem).join(DedupeDecision, DedupeDecision.id == ReviewItem.decision_id).where(ReviewItem.status == "pending"))


def backfill_retried() -> ColumnElement[bool]:
    return backfill.retried()


def backfill_state() -> ColumnElement[str]:
    return case((backfill_retried(), text("on_it")), else_=text("needs_you"))


def backfill_items(moved: bool = False) -> Item:
    row = ManagedBackfillItem
    item_id = sql_cast(row.item_id, String)
    opened_decision = exists().where(ManagedHoldResolution.receipt_id == ManagedImportReceipt.id, ManagedHoldResolution.state.in_(hold_resolutions.OPEN))
    shown_as_hold = exists().where(ManagedImportIntent.id == ManagedImportReceipt.intent_id,
                                   or_(ManagedImportReceipt.id == row.receipt_id,
                                       ManagedImportReceipt.resource_key.in_((text(holds.BACKFILL_SINGLE) + item_id, text(holds.BACKFILL_HALF) + item_id))),
                                   *hold_listed(opened_decision))
    return (select(text("backfill").label("kind"), row.id.label("id"), (text(BACKFILL) + row.reason).label("type"), backfill_state().label("state"),
                   row.person_id.label("person_id"), text("backfill").label("source"), row.since.label("since"), MediaItem.export_id.label("export_id"))
            .select_from(row).join(MediaItem, MediaItem.id == row.item_id).outerjoin(Export, Export.id == MediaItem.export_id)
            .where(row.reason.is_not(None), ~shown_as_hold, kept_apart(transfer_ledger.moved(row.person_id), moved)))


def not_on_every_pixel() -> ColumnElement[bool]:
    copy = select(PixelCopy.id).where(PixelCopy.pixel_id == PixelPerson.pixel_id, PixelCopy.item_id == ImmichAsset.original_item_id).correlate(PixelPerson, ImmichAsset)
    return select(PixelPerson.pixel_id).where(PixelPerson.person_id == ImmichAsset.person_id, ~copy.exists()).correlate(ImmichAsset).exists()


def pixel_items(moved: bool = False) -> Item:
    asset = ImmichAsset
    away = or_(transfer_ledger.covers(asset.person_id, asset.sha1), transfer_ledger.covers(asset.person_id, MediaItem.sha1))
    return (select(text("pixel").label("kind"), asset.id.label("id"), (text(PIXEL) + asset.pixel_refusal).label("type"), text("on_it").label("state"),
                   asset.person_id.label("person_id"), text("pixel").label("source"), func.coalesce(asset.pixel_checked_at, asset.seen_at).label("since"),
                   MediaItem.export_id.label("export_id"))
            .select_from(asset).join(MediaItem, MediaItem.id == asset.original_item_id).where(asset.pixel_refusal.is_not(None), asset.status.in_((immich_catalogue.CATALOGED, "stored")), asset.original_item_id.is_not(None),
                                      not_on_every_pixel(), kept_apart(away, moved)))


def part_entry_items() -> Item:
    entry = TakeoutEntry
    return (select(text("part_entry").label("kind"), entry.id.label("id"), entry.outcome.label("type"), text("on_it").label("state"),
                   Export.owner_person_id.label("person_id"), text("import").label("source"), entry.listed_at.label("since"), entry.export_id.label("export_id"))
            .select_from(entry).join(Export, Export.id == entry.export_id)
            .where(entry.kind == "media", entry.outcome.in_(tuple(PART_ENTRY)), Export.status.not_in(backfill.ENDED)))


def everything(export: int | None = None) -> Subquery:
    found = union_all(*(items() for items in ITEMS)).subquery("exception_items")
    return found if export is None else select(found).where(found.c.export_id == export).subquery("export_items")


def moved_items() -> Subquery:
    return union_all(hold_items(moved=True), backfill_items(moved=True), pixel_items(moved=True)).subquery("moved_items")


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
    if kind in (DECISION, READ_BACK, SKIPPED):
        return {DECISION: DECISION_CAUSE, READ_BACK: READ_BACK_CAUSE, SKIPPED: SKIPPED_CAUSE}[kind]
    if kind.startswith(BACKFILL):
        found = backfill.REASONS[kind.removeprefix(BACKFILL)]
        return f"{found[:1].upper()}{found[1:]}."
    if kind.startswith(PIXEL):
        return PIXEL_CAUSES[kind.removeprefix(PIXEL)]
    if kind in PART_ENTRY:
        return PART_ENTRY[kind][0]
    return holds.CAUSES[kind]


def pixel_next(refusal: str, checked_at: float | None) -> dict[str, object]:
    later = refusal in immich_catalogue.READ_AGAIN_LATER
    return {"step": "pixel_sweep", "sentence": PIXEL_LATER if later else PIXEL_NEXT,
            "due_at": checked_at + immich_catalogue.RECHECK_SECONDS if later and checked_at is not None else None}


def group_next(kind: str, state: str) -> dict[str, object] | None:
    if kind == READ_BACK:
        return {"step": "read_back", "sentence": STEPS["read_back"], "due_at": None}
    if kind == DECISION:
        return {"step": "hold_steps", "sentence": DECISIONS_NEXT, "due_at": None}
    if kind == SKIPPED:
        return {"step": "kept", "sentence": STEPS["kept"], "due_at": None}
    if kind.startswith(BACKFILL):
        return {"step": "backfill", "sentence": BACKFILL_NEXT, "due_at": None} if state == "on_it" else None
    if kind.startswith(PIXEL):
        return pixel_next(kind.removeprefix(PIXEL), None)
    return {"step": "part_ingest", "sentence": PART_ENTRY[kind][1], "due_at": None} if kind in PART_ENTRY else None


def group_row(kind: str, members: list[RowMapping]) -> dict[str, object]:
    first = members[0]
    state = str(first["state"])
    return {"kind": str(first["kind"]), "id": None, "type": kind, "state": state, "person_id": first["person_id"], "source": str(first["source"]),
            "export_id": None, "name": None, "since": float(first["first"]), "wrong": wrong_for(kind), "next": group_next(kind, state), "retried": state == "on_it",
            "actions": [], "last_run": None, "count": int(first["size"]), "ids": [int(row["id"]) for row in members]}


def plain_row(kind: str, number: int, found: str, state: str, person_id: int | None, source: str, export_id: int | None, path: str | None, since: float,
              then: dict[str, object] | None) -> dict[str, object]:
    return {"kind": kind, "id": number, "type": found, "state": state, "person_id": person_id, "source": source, "export_id": export_id, "name": review.name_of(path),
            "since": since, "wrong": wrong_for(found), "next": then, "retried": state == "on_it", "actions": [], "last_run": None, "count": 1, "ids": [number]}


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


def backfill_actions(reason: str | None, state: str, source: str | None = None, motion: str | None = None, path: str | None = None, chosen: bool = False,
                     copied: bool = False, removing: bool = False, alone: bool = True, live: Sequence[str] = (), more: Sequence[str] = (),
                     whole: bool = False) -> list[str]:
    if state != "needs_you" or reason is None:
        return []
    sends = [SEND_AS_IS] if whole else [] if copied else [action for action, wanted in backfill_decisions.OFFERED_FOR.items()
                                                          if reason == wanted and backfill_decisions.sendable(source, motion, path, action, chosen, removing, alone)]
    checkable = (*backfill.CHECK_AGAIN, backfill_decisions.OFFERED_FOR[backfill_decisions.SAFE_NAME]) if chosen else backfill.CHECK_AGAIN
    return [*live, *more, *sends] + [action for action, offered in ((CHECK_AGAIN, checkable), (LEAVE_OUT, () if copied else backfill.LEAVE_OUT)) if reason in offered]


def whole_live(opened: Session, row_ids: list[int]) -> set[int]:
    return {number for number, whole in backfill_decisions.wholes_of(opened, row_ids).items() if whole.refusal is None}


def backfill_rows(opened: Session, ids: list[int], now: float) -> dict[int, dict[str, object]]:
    row = ManagedBackfillItem
    found = opened.execute(select(row.id, row.reason, backfill_state(), row.person_id, MediaItem.export_id, MediaItem.path, row.since, MediaItem.source, row.motion,
                                  backfill_decisions.chosen(), row.item_id)
                           .join(MediaItem, MediaItem.id == row.item_id).outerjoin(Export, Export.id == MediaItem.export_id).where(row.id.in_(ids))).all()
    rows = {number: plain_row("backfill", number, BACKFILL + str(reason), str(state), person_id, "backfill", export_id, path, since,
                              group_next(BACKFILL + str(reason), str(state)))
            for number, reason, state, person_id, export_id, path, since, *_ in found}
    copied = backfill.copied_of(opened, [listed_row.item_id for listed_row in found if listed_row.reason in backfill.LEAVE_OUT])
    removing = takeout_copies.removing(opened, [listed_row.item_id for listed_row in found if listed_row.reason == backfill_decisions.OFFERED_FOR[backfill_decisions.SEND_AS_IS]])
    alone = backfill_decisions.alone_of(opened, [listed_row.id for listed_row in found
                                                 if listed_row.reason in backfill_decisions.OFFERED_FOR.values() and listed_row.source == "takeout" and listed_row.motion is None])
    whole = whole_live(opened, [listed_row.id for listed_row in found
                                if listed_row.reason == backfill_decisions.OFFERED_FOR[backfill_decisions.SEND_AS_IS] and listed_row.id not in alone])
    live = backfill_decisions.live_offers_of(opened, [listed_row[0] for listed_row in found if str(listed_row[2]) == "needs_you"])
    more = backfill_decisions.more_offers_of(opened, [listed_row[0] for listed_row in found if str(listed_row[2]) == "needs_you"])
    for number, reason, state, _person, _export, path, _since, source, motion, chosen, item_id in found:
        rows[number]["actions"] = backfill_actions(reason, str(state), source, motion, path, bool(chosen), item_id in copied, item_id in removing, number in alone,
                                                   live.get(number, []), more.get(number, []), number in whole)
    return rows


def pixel_rows(opened: Session, ids: list[int], now: float) -> dict[int, dict[str, object]]:
    asset = ImmichAsset
    found = opened.execute(select(asset.id, asset.pixel_refusal, asset.person_id, MediaItem.export_id, MediaItem.path, asset.pixel_checked_at, asset.seen_at)
                           .join(MediaItem, MediaItem.id == asset.original_item_id).where(asset.id.in_(ids))).all()
    return {number: plain_row("pixel", number, PIXEL + str(refusal), "on_it", person_id, "pixel", export_id, path, seen_at if checked_at is None else checked_at,
                              pixel_next(str(refusal), checked_at))
            for number, refusal, person_id, export_id, path, checked_at, seen_at in found}


def part_entry_rows(opened: Session, ids: list[int], now: float) -> dict[int, dict[str, object]]:
    entry = TakeoutEntry
    found = opened.execute(select(entry.id, entry.outcome, Export.owner_person_id, entry.export_id, entry.name, entry.listed_at)
                           .join(Export, Export.id == entry.export_id).where(entry.id.in_(ids))).all()
    return {number: plain_row("part_entry", number, outcome, "on_it", person_id, "import", export_id, name, since, group_next(outcome, "on_it"))
            for number, outcome, person_id, export_id, name, since in found}


ITEMS_OF: Final[dict[str, Callable[[], Item]]] = {"hold": hold_items, "review": review_items, "backfill": backfill_items, "pixel": pixel_items,
                                                   "part_entry": part_entry_items}
ITEMS: Final = tuple(ITEMS_OF.values())
ROWS: Final[dict[str, Callable[[Session, list[int], float], dict[int, dict[str, object]]]]] = {
    "hold": hold_rows, "review": review_rows, "backfill": backfill_rows, "pixel": pixel_rows, "part_entry": part_entry_rows}


def rows_of(opened: Session, wanted: list[tuple[str, int]], now: float) -> list[dict[str, object]]:
    built: dict[tuple[str, int], dict[str, object]] = {}
    for kind, build in ROWS.items():
        ids = [number for found, number in wanted if found == kind]
        if ids:
            built.update({(kind, number): row for number, row in build(opened, ids, now).items()})
        if ids and kind in run_requests.KINDS:
            for number, last in run_requests.latest(opened, kind, ids).items():
                if (kind, number) in built:
                    built[(kind, number)]["last_run"] = last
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


def past_the_end(page: int, total: int) -> bool:
    return page * PAGE_SIZE >= total


def listing(opened: Session, wanted: Wanted, grouped: bool, page: int, now: float) -> dict[str, object]:
    items = everything(wanted.export)
    counts, total = counted(opened, items, wanted)
    chosen = select(items).where(*filters(items, wanted)).subquery("chosen")
    rows = grouped_rows(opened, chosen, now) if grouped else [] if past_the_end(page, total) else page_of(opened, chosen, page, now)
    return {"state": wanted.state, "rows": rows, "counts": counts, "total": total, "grouped": grouped, "page": page, "page_size": PAGE_SIZE}


def listed(opened: Session, kind: str, item_id: int) -> bool:
    found = ITEMS_OF[kind]().subquery("listed")
    return opened.execute(select(found.c.id).where(found.c.id == item_id).limit(1)).first() is not None


def runnable(opened: Session, kind: str, item_id: int) -> None:
    if kind not in KINDS:
        raise NoSuchException(item_id)
    if kind not in run_requests.KINDS:
        raise NotRunnable(kind)
    if not listed(opened, kind, item_id):
        raise NoSuchException(item_id)


def ask(opened: Session, kind: str, item_id: int, person_id: int | None, now: float) -> dict[str, object]:
    runnable(opened, kind, item_id)
    row, _ = run_requests.queue(opened, kind, item_id, person_id, now)
    return run_requests.view(row)


def on_it_in_order(opened: Session) -> list[tuple[str, int]]:
    found = ITEMS_OF["hold"]().subquery("held")
    held = select(found.c.id).where(found.c.state == "on_it")
    waits = exists().where(TickAttempt.kind == hold_apply.REST, TickAttempt.number == ManagedHoldResolution.id, TickAttempt.signature.is_not(None))
    resolutions = opened.execute(select(ManagedHoldResolution.receipt_id).where(ManagedHoldResolution.state.in_(hold_resolutions.OPEN),
                                                                               ManagedHoldResolution.receipt_id.in_(held))
                                 .order_by(waits, ManagedHoldResolution.id)).scalars().all()
    ordered = [("hold", int(number)) for number in dict.fromkeys(resolutions)]
    retried = ITEMS_OF["backfill"]().subquery("retried")
    rows = opened.execute(select(retried.c.id).join(ManagedBackfillItem, ManagedBackfillItem.id == retried.c.id).where(retried.c.state == "on_it")
                          .order_by(ManagedBackfillItem.person_id, ManagedBackfillItem.checked_at, ManagedBackfillItem.item_id)).scalars().all()
    return ordered + [("backfill", int(number)) for number in rows]


def ask_all(opened: Session, person_id: int | None, now: float) -> tuple[list[int], set[int], set[int]]:
    ordered = on_it_in_order(opened)
    ids = [run_requests.queue(opened, kind, item_id, person_id, now)[0].id for kind, item_id in ordered]
    rows = [item_id for kind, item_id in ordered if kind == "backfill"]
    handed = {request_id for request_id, (kind, _) in zip(ids, ordered, strict=True) if kind == "backfill"}
    people = set(opened.scalars(select(ManagedBackfillItem.person_id).where(ManagedBackfillItem.id.in_(rows)))) if rows else set()
    return ids, people, handed


def run_view(opened: Session, request_id: int) -> dict[str, object]:
    row = run_requests.one(opened, request_id)
    if row is None or not ever_runnable(opened, row.kind, row.item_id):
        raise NoSuchRun(request_id)
    return run_requests.view(row)


def ever_runnable(opened: Session, kind: str, item_id: int) -> bool:
    if kind == "hold":
        found = (select(ManagedImportReceipt.id).join(ManagedImportIntent, ManagedImportIntent.id == ManagedImportReceipt.intent_id)
                 .where(ManagedImportReceipt.id == item_id, ManagedImportIntent.kind != "transfer", holds.source_column().is_not(None)))
        return opened.execute(found.limit(1)).first() is not None
    if kind == "backfill":
        return opened.get(ManagedBackfillItem, item_id) is not None
    return False


def live_offers(opened: Session, row_id: int, reason: str | None, state: str) -> list[str]:
    if state != "needs_you" or reason not in backfill_decisions.LIVE_FOR.values():
        return []
    return backfill_decisions.live_offers(opened, row_id)


def companion_names(opened: Session, decisions: Sequence[ManagedBackfillDecision]) -> dict[int, str]:
    wanted = {decision.companion_id for decision in decisions if decision.companion_id is not None}
    if not wanted:
        return {}
    found = opened.execute(select(ManagedBackfillItem.id, MediaItem.path).join(MediaItem, MediaItem.id == ManagedBackfillItem.item_id)
                           .where(ManagedBackfillItem.id.in_(wanted))).all()
    return {number: PurePosixPath(path).name for number, path in found}


def account_emails(opened: Session, decisions: Sequence[ManagedBackfillDecision]) -> dict[int, str]:
    wanted = {decision.account_id for decision in decisions if decision.account_id is not None}
    if not wanted:
        return {}
    return {number: email for number, email in opened.execute(select(GoogleAccount.id, GoogleAccount.email).where(GoogleAccount.id.in_(wanted))).all()}


def pictured(opened: Session, kind: str, item_id: int) -> bool:
    if listed(opened, kind, item_id):
        return True
    if kind != "backfill" or opened.get(ManagedBackfillItem, item_id) is None:
        return False
    return bool(backfill_decisions.of_item(opened, item_id) or run_requests.of_item(opened, "backfill", item_id))


def backfill_detail(opened: Session, row_id: int, now: float) -> dict[str, object]:
    row = ManagedBackfillItem
    found = opened.execute(select(row, backfill_state(), MediaItem.export_id, MediaItem.path, MediaItem.source).join(MediaItem, MediaItem.id == row.item_id)
                           .outerjoin(Export, Export.id == MediaItem.export_id).where(row.id == row_id).execution_options(populate_existing=True)).first()
    if found is None:
        raise NoSuchException(row_id)
    item, retried_state, export_id, path, source = found
    shown = listed(opened, "backfill", row_id)
    decisions = backfill_decisions.of_item(opened, row_id)
    if item.reason is not None:
        state, kind, wrong = str(retried_state), BACKFILL + item.reason, wrong_for(BACKFILL + item.reason)
    else:
        state, kind, wrong = FINISHED, BACKFILL + item.outcome, BACKFILL_FINISHED.get(item.outcome, BACKFILL_FINISHED["mapped"])
    live = live_offers(opened, row_id, item.reason, state) if shown else []
    more = backfill_decisions.more_offers(opened, row_id) if shown and state == "needs_you" else []
    alone = item.reason not in backfill_decisions.OFFERED_FOR.values() or bool(backfill_decisions.alone_of(opened, [row_id]))
    actions = backfill_actions(item.reason, state, source, item.motion, path, backfill_decisions.chosen_for(opened, row_id),
                               item.reason in backfill.LEAVE_OUT and backfill.copied(opened, item.item_id),
                               bool(takeout_copies.removing(opened, [item.item_id])),
                               alone, live, more, not alone and bool(whole_live(opened, [row_id]))) if shown else []
    names, emails = companion_names(opened, decisions), account_emails(opened, decisions)
    if state == FINISHED and item.outcome == "mapped" and backfill.off_pixels(opened, item.item_id):
        wrong = backfill_decisions.OFF_TEXT
    if item.outcome == backfill.OWNER_DECLINED and any(decision.undone_at is None for decision in decisions):
        actions = [UNDO]
    return {"kind": "backfill", "id": row_id, "type": kind, "state": state, "person_id": item.person_id, "source": "backfill", "export_id": export_id,
            "name": review.name_of(path), "since": item.since, "wrong": wrong, "next": group_next(kind, state) if state != FINISHED else None,
            "retried": state == "on_it", "actions": actions, "last_run": run_requests.latest(opened, "backfill", [row_id]).get(row_id),
            "runs": run_requests.of_item(opened, "backfill", row_id),
            "backfill": {"outcome": item.outcome, "reason": item.reason, "checked_at": item.checked_at, "listed": shown,
                         "decisions": [backfill_decisions.view(decision) | {"companion": names.get(decision.companion_id or 0), "account": emails.get(decision.account_id or 0)}
                                       for decision in decisions],
                         "companions": backfill_decisions.companions_of(opened, row_id) if backfill_decisions.COMPANION in live else [],
                         "accounts": backfill_decisions.account_choices(opened, item.person_id) if backfill_decisions.SOURCE_ACCOUNT in more else []},
            "step": dict(NO_STEP), "events": timeline(opened, backfill_decisions.subject_of(row_id))}


def leave_out(opened: Session, row_id: int, person_id: int | None, now: float) -> dict[str, object]:
    db.write_lock(opened)
    if not listed(opened, "backfill", row_id):
        raise NoSuchException(row_id)
    backfill_decisions.leave_out(opened, row_id, person_id, now)
    return backfill_detail(opened, row_id, now)


def owner_sends(opened: Session, row_id: int, decide: Callable[[], backfill_decisions.Decided], now: float) -> dict[str, object]:
    db.write_lock(opened)
    if not listed(opened, "backfill", row_id):
        raise NoSuchException(row_id)
    _decision, run = decide()
    return {"exception": backfill_detail(opened, row_id, now), "run": run_requests.view(run)}


def file_now(opened: Session, photos: Photos, row_id: int) -> backfill_decisions.Seen:
    if not listed(opened, "backfill", row_id):
        raise NoSuchException(row_id)
    return backfill_decisions.file_now(opened, photos, row_id)


def send_as_is(opened: Session, row_id: int, seen: backfill_decisions.Seen, person_id: int | None, now: float) -> dict[str, object]:
    return owner_sends(opened, row_id, lambda: backfill_decisions.send_as_is(opened, row_id, seen, person_id, now), now)


def capture_time(opened: Session, row_id: int, offset_minutes: object, taken_local: object, person_id: int | None, now: float) -> dict[str, object]:
    return owner_sends(opened, row_id, lambda: backfill_decisions.capture_time(opened, row_id, offset_minutes, taken_local, person_id, now), now)


def safe_name(opened: Session, row_id: int, person_id: int | None, now: float) -> dict[str, object]:
    return owner_sends(opened, row_id, lambda: backfill_decisions.safe_name_for(opened, row_id, person_id, now), now)


def companion(opened: Session, row_id: int, companion_id: int, person_id: int | None, now: float) -> dict[str, object]:
    return owner_sends(opened, row_id, lambda: backfill_decisions.companion(opened, row_id, companion_id, person_id, now), now)


def split(opened: Session, row_id: int, person_id: int | None, now: float) -> dict[str, object]:
    return owner_sends(opened, row_id, lambda: backfill_decisions.split(opened, row_id, person_id, now), now)


def half_alone(opened: Session, row_id: int, person_id: int | None, now: float) -> dict[str, object]:
    return owner_sends(opened, row_id, lambda: backfill_decisions.half_alone(opened, row_id, person_id, now), now)


def accept_parts(opened: Session, row_id: int, person_id: int | None, now: float) -> dict[str, object]:
    return owner_sends(opened, row_id, lambda: backfill_decisions.accept_parts(opened, row_id, person_id, now), now)


def new_live(opened: Session, row_id: int, person_id: int | None, now: float) -> dict[str, object]:
    return owner_sends(opened, row_id, lambda: backfill_decisions.new_live(opened, row_id, person_id, now), now)


def send_new(opened: Session, row_id: int, person_id: int | None, now: float) -> dict[str, object]:
    return owner_sends(opened, row_id, lambda: backfill_decisions.send_new(opened, row_id, person_id, now), now)


def send_to_immich(opened: Session, row_id: int, person_id: int | None, now: float) -> dict[str, object]:
    return owner_sends(opened, row_id, lambda: backfill_decisions.send_to_immich(opened, row_id, person_id, now), now)


def retry_pixels(opened: Session, row_id: int, person_id: int | None, now: float) -> dict[str, object]:
    return owner_sends(opened, row_id, lambda: backfill_decisions.retry_pixels(opened, row_id, person_id, now), now)


def send_alone(opened: Session, row_id: int, person_id: int | None, now: float) -> dict[str, object]:
    return owner_sends(opened, row_id, lambda: backfill_decisions.send_alone(opened, row_id, person_id, now), now)


def source_account(opened: Session, row_id: int, account_id: int, person_id: int | None, now: float) -> dict[str, object]:
    return owner_sends(opened, row_id, lambda: backfill_decisions.source_account(opened, row_id, account_id, person_id, now), now)


def off_pixels(opened: Session, row_id: int, person_id: int | None, now: float) -> dict[str, object]:
    db.write_lock(opened)
    if not listed(opened, "backfill", row_id):
        raise NoSuchException(row_id)
    backfill_decisions.off_pixels(opened, row_id, person_id, now)
    return backfill_detail(opened, row_id, now)


def undo_leave_out(opened: Session, row_id: int, person_id: int | None, now: float) -> dict[str, object]:
    db.write_lock(opened)
    if opened.get(ManagedBackfillItem, row_id) is None:
        raise NoSuchException(row_id)
    backfill_decisions.undo(opened, row_id, person_id, now)
    return backfill_detail(opened, row_id, now)

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime
from typing import Final

from sqlalchemy import ColumnElement, case, exists, func, or_, select
from sqlalchemy.orm import Session

from darkroom import dates
from darkroom.domain import hold_states, managed_ingest, managed_metadata, review, transfer_ledger
from darkroom.domain.ingest import metadata as ingest_metadata
from darkroom.storage.models import HOLD_ACTIONS, HOLD_RESOLUTION_OFFSET_ACTIONS, DedupeDecision, ManagedHoldResolution, ManagedImportIntent, ManagedImportReceipt, MediaItem, ReviewItem, TakeoutEntry

SOURCES: Final = ("import", "kept", "backfill")
LIST_LIMIT: Final = 100
FACT_KEYS: Final = ("wall_clock", "file_utc", "google_utc", "place_known", "description_length", "description_unwritable", "kind", "link", "differs",
                    "immich_taken", "immich_offset", "intended_taken", "intended_offset")
CAUSES: Final = {
    "unknown_offset": "The photo says what time it was on the clock, but not which time zone, and Google's time and the place don't settle it.",
    "no_instant": "Nothing in the photo or from Google says when it was taken.",
    "unwritable": "Google's description has characters that can't go into the file Immich reads, so nothing was sent.",
    "not_enriched": "Immich already had this photo, so it kept its own copy, which lacks something Google knows (a time, an offset, a place or a description). "
                    "Darkroom can't add it to Immich's copy.",
    "not_settled": "Immich read the photo, but for a day it showed different metadata than Darkroom sent.",
    "unusable": "Immich's copy is in the trash, offline, in an external library or someone else's, so Darkroom can't count it.",
}
NO_CLOCK_CAUSE: Final = "The photo has no clock of its own, and Google's time for it is missing or can't be used, so nothing says when it was taken."
ACTIONS: Final = HOLD_ACTIONS


BACKFILL_SINGLE: Final = "backfill:media-item:"
BACKFILL_HALF: Final = "media-item:"


def source_of(resource_key: str) -> str | None:
    if resource_key.startswith("takeout-entry:"):
        return "import"
    if resource_key.startswith(managed_ingest.KEPT):
        return "kept"
    return "backfill" if resource_key.startswith((BACKFILL_SINGLE, BACKFILL_HALF)) else None


def backfill_item(resource_key: str) -> int | None:
    for prefix in (BACKFILL_SINGLE, BACKFILL_HALF):
        if resource_key.startswith(prefix):
            return number_after(resource_key, prefix)
    return None


def facts_of(raw: str | None) -> dict[str, object] | None:
    try:
        found = None if raw is None else json.loads(raw)
    except ValueError:
        return None
    if not isinstance(found, dict):
        return None
    return {key: found[key] for key in FACT_KEYS if key in found}


def no_clock(hold: str, facts: dict[str, object] | None) -> bool:
    google = None if facts is None else facts.get("google_utc")
    return (hold == "unknown_offset" and facts is not None and "wall_clock" in facts and facts["wall_clock"] is None and facts.get("file_utc") is None
            and isinstance(google, int | float) and not isinstance(google, bool) and facts.get("place_known") is False)


def number_after(resource_key: str, prefix: str) -> int | None:
    tail = resource_key.removeprefix(prefix)
    return int(tail) if tail.isdigit() else None


def name_of(opened: Session, source: str, resource_key: str) -> str | None:
    if source == "import":
        entry_id = number_after(resource_key, "takeout-entry:")
        entry = None if entry_id is None else opened.get(TakeoutEntry, entry_id)
        return None if entry is None else review.name_of(entry.name)
    if source == "kept":
        review_id = number_after(resource_key, managed_ingest.KEPT)
        item = None if review_id is None else opened.get(ReviewItem, review_id)
        decision = None if item is None else opened.get(DedupeDecision, item.decision_id)
        return None if decision is None else review.name_of(decision.source_path)
    item_id = backfill_item(resource_key)
    media_item = None if item_id is None else opened.get(MediaItem, item_id)
    return None if media_item is None else review.name_of(media_item.path)


def usable_google_instant(value: object, now: float) -> float | None:
    return managed_metadata.usable_google_instant(value, now)


def offers_google_time(facts: dict[str, object] | None, now: float) -> bool:
    if facts is None:
        return False
    google = usable_google_instant(facts.get("google_utc"), now)
    if google is None:
        return False
    wall = facts.get("wall_clock")
    file_utc = managed_metadata.number_of(facts.get("file_utc"))
    try:
        moment = datetime.fromtimestamp(google, UTC)
        if isinstance(wall, str):
            return ingest_metadata.zone_offset(wall, moment, managed_metadata.AGREED_UNDER_SECONDS) is None
    except (OverflowError, OSError, ValueError):
        return False
    return file_utc is None or not managed_metadata.same_moment(file_utc, google)


def allowed(hold: str, facts: dict[str, object] | None, now: float | None = None) -> list[str]:
    at = dates.utc_now().timestamp() if now is None else now
    differs = None if facts is None else facts.get("differs")
    return [action for action in ACTIONS[hold] if (action != "record_offset" or (isinstance(differs, list) and "offset" in differs))
            and (action != "use_google" or offers_google_time(facts, at))]


OPEN_RESOLUTION_STATES: Final = hold_states.OPEN_RESOLUTION_STATES


SOURCE_PREFIXES: Final = {"import": ("takeout-entry:",), "kept": (managed_ingest.KEPT,), "backfill": (BACKFILL_SINGLE, BACKFILL_HALF)}


def source_column() -> ColumnElement[str | None]:
    key = ManagedImportReceipt.resource_key
    return case(*((or_(*(key.startswith(prefix) for prefix in prefixes)), source) for source, prefixes in SOURCE_PREFIXES.items()), else_=None)


def held(person_id: int | None, source: str | None, hold: str | None = None) -> list[ColumnElement[bool]]:
    where: list[ColumnElement[bool]] = [ManagedImportReceipt.metadata_hold.in_(tuple(ACTIONS)), ManagedImportReceipt.state != "committed", ManagedImportIntent.kind != "transfer",
                                  ~transfer_ledger.moved_receipt(),
                                  ~exists().where(ManagedHoldResolution.receipt_id == ManagedImportReceipt.id, ManagedHoldResolution.state.in_(OPEN_RESOLUTION_STATES),
                                                  ManagedHoldResolution.action.in_(HOLD_RESOLUTION_OFFSET_ACTIONS))]
    if person_id is not None:
        where.append(ManagedImportIntent.person_id == person_id)
    if source is not None:
        where.append(or_(*(ManagedImportReceipt.resource_key.startswith(prefix) for prefix in SOURCE_PREFIXES[source])))
    if hold is not None:
        where.append(ManagedImportReceipt.metadata_hold == hold)
    return where


def listing(opened: Session, person_id: int | None, source: str | None, after: int | None, now: float | None = None,
            hold: str | None = None) -> tuple[list[dict[str, object]], int]:
    base = select(ManagedImportReceipt, ManagedImportIntent).join(ManagedImportIntent, ManagedImportIntent.id == ManagedImportReceipt.intent_id)
    where = held(person_id, source, hold)
    total = int(opened.execute(select(func.count(ManagedImportReceipt.id)).join(ManagedImportIntent, ManagedImportIntent.id == ManagedImportReceipt.intent_id)
                               .where(*where)).scalar_one())
    if after is not None:
        where.append(ManagedImportReceipt.id < after)
    found = []
    for receipt, intent in opened.execute(base.where(*where).order_by(ManagedImportReceipt.id.desc()).limit(LIST_LIMIT)).all():
        kind, found_hold = source_of(receipt.resource_key), str(receipt.metadata_hold)
        if kind is None or found_hold not in ACTIONS:
            continue
        facts = facts_of(receipt.hold_facts)
        found.append({"id": receipt.id, "source": kind, "person_id": intent.person_id, "export_id": intent.export_id,
                      "name": name_of(opened, kind, receipt.resource_key), "hold": found_hold, "reason": NO_CLOCK_CAUSE if no_clock(found_hold, facts) else CAUSES[found_hold],
                      "facts": facts, "actions": allowed(found_hold, facts, now), "bytes_verified_at": receipt.bytes_verified_at, "updated_at": receipt.updated_at})
    return found, total


def counts(opened: Session, person_id: int | None, source: str | None, hold: str | None) -> dict[str, dict[str, int]]:
    source_of_row = source_column()
    rows = (select(ManagedImportReceipt.metadata_hold.label("hold"), ManagedImportIntent.person_id.label("person_id"), source_of_row.label("source"))
            .join(ManagedImportIntent, ManagedImportIntent.id == ManagedImportReceipt.intent_id).where(*held(None, None), source_of_row.is_not(None)).subquery("held"))
    query = select(rows.c.hold, rows.c.person_id, rows.c.source, func.count()).group_by(rows.c.hold, rows.c.person_id, rows.c.source)
    wanted = {"hold": hold, "person": None if person_id is None else str(person_id), "source": source}
    found = [({"hold": str(found_hold), "person": str(found_person), "source": str(found_source)}, int(number))
             for found_hold, found_person, found_source, number in opened.execute(query).all()]
    return faceted(found, wanted)


def faceted(found: list[tuple[dict[str, str], int]], wanted: dict[str, str | None]) -> dict[str, dict[str, int]]:
    tallies: dict[str, Counter[str]] = {facet: Counter() for facet in wanted}
    for values, number in found:
        for facet in wanted:
            if all(wanted[other] is None or values[other] == wanted[other] for other in wanted if other != facet):
                tallies[facet][values[facet]] += number
    return {facet: dict(sorted(tally.items())) for facet, tally in tallies.items()}

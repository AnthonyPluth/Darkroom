from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, Final, Literal

from sqlalchemy import ColumnElement, Select, and_, exists, func, or_, select
from sqlalchemy.orm import InstrumentedAttribute, Session

from darkroom import config
from darkroom.domain import enrich_gate, events, hold_states, managed_metadata, media, xmp
from darkroom.providers import immich
from darkroom.storage import db, secretbox
from darkroom.storage.models import (ENRICHMENT_STATES, ManagedEnrichment, ManagedEnrichmentReceipt, ManagedHoldResolution, ManagedImportIntent,
                                     ManagedImportReceipt, Person)

type Plan = dict[str, dict[str, Any]]
Code = Literal["missing", "fallback", "matches", "differs", "ambiguous_date", "not_shown"]
NOT_ENRICHED: Final = "not_enriched"
NOT_SETTLED: Final = "not_settled"
HOLD_OUTCOMES: Final = {NOT_ENRICHED: "duplicate", NOT_SETTLED: "created"}
ENRICH_FIELDS: Final = frozenset({"capture_time", "description", "offset", "place"})
SETTLED_FIELDS: Final = ("capture_time", "place")
PROVEN_OFFSET_SOURCES: Final = ("media", "sidecar", "sidecar_offset", "owner")
TO_SEND: Final = ("missing", "fallback")
READS_PER_RUN: Final = 20
SAME_INSTANT_SECONDS: Final = managed_metadata.SAME_INSTANT_SECONDS
SAME_PLACE_DEGREES: Final = managed_metadata.SAME_PLACE_DEGREES
PLANNED: Final = "planned"
CANCELLED: Final = "cancelled"
NOTHING_TO_FILL: Final = "nothing_to_fill"
REFUSED: Final = "refused"
PLANNED_EVENT: Final = "enrichment_planned"
REFUSED_EVENT: Final = "enrichment_refused"
NOT_AUTHORIZED: Final = "not_authorized"
RECEIPT_CHANGED: Final = "receipt_changed"
SEEN_EXIF: Final = ("dateTimeOriginal", "timeZone", "latitude", "longitude", "description", "rating")
SEEN_ASSET: Final = ("ownerId", "libraryId", "type", "visibility", "livePhotoVideoId", "isTrashed", "isOffline", "isFavorite", "localDateTime",
                     "fileCreatedAt", "updatedAt")
SENDS_NOTHING: Final = "Darkroom plans what an opted-in person's Immich photos lack, but sends nothing to Immich yet: sending is a later part of the enrichment work."


@dataclass
class Report:
    cancelled: int = 0
    planned: int = 0
    linked: int = 0
    nothing_to_fill: int = 0
    refused: int = 0
    unreachable: int = 0
    reads: int = 0

    def notable(self) -> bool:
        return any((self.cancelled, self.planned, self.linked, self.nothing_to_fill, self.refused, self.unreachable))


@dataclass(frozen=True)
class Candidate:
    receipt_id: int
    hold: str
    asset_id: str
    sha1: str
    resource_key: str
    expected_metadata: str = field(repr=False)
    updated_at: float = field(repr=False)


def offset_proven(intended: managed_metadata.Intended) -> bool:
    if intended.taken_from in PROVEN_OFFSET_SOURCES:
        return True
    if intended.taken_utc is None or intended.latitude is None or intended.longitude is None:
        return False
    return media.wall_clock_at(intended.taken_utc, intended.latitude, intended.longitude)[1] == intended.offset


def planned_taken(intended: managed_metadata.Intended) -> str | None:
    if intended.taken_utc is None or intended.offset is None or not offset_proven(intended):
        return None
    try:
        text = datetime.fromtimestamp(intended.taken_utc, timezone(timedelta(minutes=intended.offset))).replace(microsecond=0).isoformat()
        immich.taken_to_fill(text)
    except (OverflowError, OSError, ValueError, immich.ImmichFailed):
        return None
    return text


def capture_tag_of(intended: managed_metadata.Intended) -> str:
    return "unknown" if intended.capture_tag is None else "present" if intended.capture_tag else "absent"


def entry_of(intended: managed_metadata.Intended, name: str) -> dict[str, Any] | None:
    if name == "description":
        text = intended.description
        if text is None or not text.strip() or "\x00" in text or not all(xmp.xml_char(char) for char in text):
            return None
        return {"text": text, "from": intended.description_from}
    if name == "place":
        lat, lon = intended.latitude, intended.longitude
        if lat is None or lon is None or (lat == 0 and lon == 0) or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return None
        return {"latitude": lat, "longitude": lon, "from": intended.place_from}
    taken = planned_taken(intended)
    if taken is None or (name == "offset" and intended.taken_from != "sidecar_offset"):
        return None
    return {"taken": taken, "from": intended.taken_from} | ({"capture_tag": capture_tag_of(intended)} if name == "capture_time" else {})


def eligible(intended: managed_metadata.Intended, hold: str) -> tuple[str, ...]:
    if intended.hold is not None or intended.role != "single":
        return ()
    names = (intended.fills or ()) if hold == NOT_ENRICHED else SETTLED_FIELDS if hold == NOT_SETTLED else ()
    return tuple(sorted(name for name in set(names) if name in ENRICH_FIELDS))


def plan_of(intended: managed_metadata.Intended, hold: str) -> Plan:
    return {name: entry for name in eligible(intended, hold) if (entry := entry_of(intended, name)) is not None}


def plan_key(plan: Plan) -> str:
    return hashlib.sha256(json.dumps(plan, sort_keys=True).encode("ascii")).hexdigest()


def shown_instant(value: object) -> datetime | None:
    return immich.instant_shown(value)


def same_place(entry: dict[str, Any], latitude: object, longitude: object) -> bool:
    lat, lon = managed_metadata.number_of(latitude), managed_metadata.number_of(longitude)
    return lat is not None and lon is not None and abs(lat - entry["latitude"]) < SAME_PLACE_DEGREES and abs(lon - entry["longitude"]) < SAME_PLACE_DEGREES


def date_code(name: str, entry: dict[str, Any], info: dict[str, Any], created: object) -> Code:
    if "dateTimeOriginal" not in info or "timeZone" not in info:
        return "not_shown"
    taken = datetime.fromisoformat(entry["taken"])
    shown, zone = info["dateTimeOriginal"], info["timeZone"]
    if zone is not None:
        moment = shown_instant(shown)
        offset = taken.utcoffset()
        same = (moment is not None and offset is not None and abs((moment - taken).total_seconds()) < SAME_INSTANT_SECONDS
                and managed_metadata.zone_offset(zone if isinstance(zone, str) else None, moment.timestamp()) == int(offset.total_seconds() // 60))
        return "matches" if same else "differs"
    if shown is None:
        return "missing"
    moment = shown_instant(shown)
    if moment is None:
        return "ambiguous_date"
    if moment.astimezone(UTC).replace(tzinfo=None) == taken.replace(tzinfo=None):
        return "missing"
    fallback = shown_instant(created)
    if name == "capture_time" and entry.get("capture_tag") == "absent" and fallback is not None and abs((moment - fallback).total_seconds()) < SAME_INSTANT_SECONDS:
        return "fallback"
    return "ambiguous_date"


def code_of(name: str, entry: dict[str, Any], found: dict[str, Any]) -> Code:
    info = found.get("exifInfo")
    if not isinstance(info, dict):
        return "not_shown"
    if name == "description":
        if "description" not in info:
            return "not_shown"
        present = info["description"]
        if present is None or (isinstance(present, str) and not present.strip()):
            return "missing"
        same = isinstance(present, str) and managed_metadata.normalized(present) == managed_metadata.normalized(entry["text"])
        return "matches" if same else "differs"
    if name == "place":
        if "latitude" not in info or "longitude" not in info:
            return "not_shown"
        if immich.no_place(info["latitude"], info["longitude"]):
            return "missing"
        return "matches" if same_place(entry, info["latitude"], info["longitude"]) else "differs"
    return date_code(name, entry, info, found.get("fileCreatedAt"))


def decide(plan: Plan, found: dict[str, Any]) -> dict[str, Code]:
    return {name: code_of(name, entry, found) for name, entry in sorted(plan.items())}


def seen_of(found: dict[str, Any], sha1: str) -> str:
    info = found.get("exifInfo")
    exif = {name: info[name] for name in SEEN_EXIF if name in info} if isinstance(info, dict) else None
    return json.dumps({name: found[name] for name in SEEN_ASSET if name in found} | {"exif": exif, "sha1": sha1}, sort_keys=True)


def refusal_of(found: dict[str, Any], candidate: Candidate, intended: managed_metadata.Intended) -> str | None:
    try:
        sha1 = immich.sha1_of_checksum(found.get("checksum"))
    except immich.ImmichFailed:
        return "unusable"
    if sha1 != candidate.sha1:
        return "other_bytes"
    if "livePhotoVideoId" not in found or found["livePhotoVideoId"] is not None or found.get("visibility") != "timeline":
        return "compound"
    return None if found.get("type") == intended.kind else "unusable"


def authorized(person: Person | None, owner_id: str) -> bool:
    return (person is not None and enrich_gate.is_opted_in(person) and person.immich_key_form == enrich_gate.ALL_FORM
            and person.immich_user_id == owner_id)


def receipts_of(person: Person) -> Select[ManagedImportReceipt]:
    receipt, intent, resolution = ManagedImportReceipt, ManagedImportIntent, ManagedHoldResolution
    deciding = exists().where(resolution.receipt_id == receipt.id, resolution.state.in_(hold_states.OPEN_RESOLUTION_STATES))
    held = or_(*(and_(receipt.metadata_hold == hold, receipt.upload_outcome == outcome) for hold, outcome in HOLD_OUTCOMES.items()))
    return (select(receipt).join(intent, intent.id == receipt.intent_id)
            .where(intent.person_id == person.id, intent.owner_id == person.immich_user_id, receipt.state == "bytes_verified", receipt.asset_id.is_not(None),
                   receipt.verified_sha1.is_not(None), receipt.resource_key == receipt.compound_key, held, ~deciding))


def linked_kept(receipt_id: int | ColumnElement[int] | InstrumentedAttribute[int]) -> Any:
    link, row = ManagedEnrichmentReceipt, ManagedEnrichment
    return exists().where(link.receipt_id == receipt_id, link.enrichment_id == row.id, row.state != CANCELLED)


def still_held(opened: Session, person: Person, candidate: Candidate) -> bool:
    receipt = ManagedImportReceipt
    query = receipts_of(person).where(receipt.id == candidate.receipt_id, receipt.updated_at == candidate.updated_at, receipt.metadata_hold == candidate.hold,
                                      receipt.asset_id == candidate.asset_id, receipt.verified_sha1 == candidate.sha1,
                                      receipt.expected_metadata == candidate.expected_metadata, ~linked_kept(candidate.receipt_id))
    return opened.execute(query.with_only_columns(receipt.id)).first() is not None


def kept_row(opened: Session, person: Person, candidate: Candidate, key: str) -> ManagedEnrichment | None:
    row = ManagedEnrichment
    return opened.execute(select(row).where(row.person_id == person.id, row.owner_id == person.immich_user_id, row.asset_id == candidate.asset_id,
                                            row.sha1 == candidate.sha1, row.plan_key == key, row.state != CANCELLED)).scalar_one_or_none()


def open_row(opened: Session, person: Person, candidate: Candidate) -> bool:
    row = ManagedEnrichment
    return opened.execute(select(row.id).where(row.person_id == person.id, row.owner_id == person.immich_user_id, row.asset_id == candidate.asset_id,
                                               row.sha1 == candidate.sha1, row.state.in_((PLANNED, "outcome_unknown", "written")))).first() is not None


def link(opened: Session, enrichment_id: int, receipt_id: int, now: float) -> None:
    opened.add(ManagedEnrichmentReceipt(enrichment_id=enrichment_id, receipt_id=receipt_id, linked_at=now))
    opened.flush()


def link_to_kept(opened: Session, person_id: int, candidate: Candidate, key: str, now: float) -> bool:
    db.write_lock(opened)
    person = opened.get(Person, person_id, populate_existing=True)
    if person is None or not authorized(person, str(person.immich_user_id)) or not still_held(opened, person, candidate):
        opened.rollback()
        return False
    found = kept_row(opened, person, candidate, key)
    if found is None:
        opened.rollback()
        return False
    link(opened, found.id, candidate.receipt_id, now)
    opened.commit()
    return True


def record(opened: Session, person_id: int, candidate: Candidate, plan: Plan, key: str, seen: tuple[str, dict[str, Code] | str], now: float) -> str | None:
    db.write_lock(opened)
    person = opened.get(Person, person_id, populate_existing=True)
    if (person is None or not authorized(person, str(person.immich_user_id)) or not still_held(opened, person, candidate)
            or kept_row(opened, person, candidate, key) is not None or open_row(opened, person, candidate)):
        opened.rollback()
        return None
    snapshot, outcome = seen
    sending = [] if isinstance(outcome, str) else [name for name, code in sorted(outcome.items()) if code in TO_SEND]
    state = REFUSED if isinstance(outcome, str) else PLANNED if sending else NOTHING_TO_FILL
    result = {"row": outcome} if isinstance(outcome, str) else {"fields": outcome}
    row = ManagedEnrichment(person_id=person.id, owner_id=person.immich_user_id, asset_id=candidate.asset_id, sha1=candidate.sha1, source_kind="receipt",
                            receipt_id=candidate.receipt_id, source_key=candidate.resource_key, hold=candidate.hold, plan=json.dumps(plan, sort_keys=True),
                            plan_key=key, state=state, seen_snapshot=snapshot or None, result=json.dumps(result, sort_keys=True), planned_at=now, updated_at=now)
    opened.add(row)
    opened.flush()
    link(opened, row.id, candidate.receipt_id, now)
    if state == PLANNED:
        events.record(opened, now, PLANNED_EVENT, f"enrichment {row.id}", ",".join(sending))
    elif isinstance(outcome, str):
        events.record(opened, now, REFUSED_EVENT, f"enrichment {row.id}", outcome)
    opened.commit()
    return state


def settle(opened: Session, now: float) -> int:
    db.write_lock(opened)
    cancelled = 0
    for row in opened.execute(select(ManagedEnrichment).where(ManagedEnrichment.state == PLANNED).order_by(ManagedEnrichment.id)).scalars().all():
        person = opened.get(Person, row.person_id)
        reason = None
        if person is None or not authorized(person, row.owner_id):
            reason = NOT_AUTHORIZED
        elif not any(still_linked(opened, person, row, receipt_id) for receipt_id in linked_receipts(opened, row.id)):
            reason = RECEIPT_CHANGED
        if reason is not None:
            row.state, row.result, row.updated_at = CANCELLED, json.dumps({"row": reason}), now
            cancelled += 1
    opened.commit()
    return cancelled


def linked_receipts(opened: Session, enrichment_id: int) -> list[int]:
    link = ManagedEnrichmentReceipt
    return list(opened.execute(select(link.receipt_id).where(link.enrichment_id == enrichment_id).order_by(link.receipt_id)).scalars())


def still_linked(opened: Session, person: Person, row: ManagedEnrichment, receipt_id: int) -> bool:
    receipt = ManagedImportReceipt
    query = receipts_of(person).where(receipt.id == receipt_id, receipt.asset_id == row.asset_id, receipt.verified_sha1 == row.sha1, receipt.metadata_hold == row.hold)
    return opened.execute(query.with_only_columns(receipt.id)).first() is not None


def candidates_of(opened: Session, person: Person) -> list[Candidate]:
    receipt = ManagedImportReceipt
    query = receipts_of(person).where(~linked_kept(receipt.id)).order_by(receipt.id)
    return [Candidate(row.id, str(row.metadata_hold), str(row.asset_id), str(row.verified_sha1), row.resource_key, row.expected_metadata, row.updated_at)
            for row in opened.execute(query).scalars()]


def reader_of(settings: config.Settings, person: Person, client: immich.Client, now: float) -> immich.ManagedReader | None:
    if person.managed_enrichment != enrich_gate.ON or person.immich_key_form != enrich_gate.ALL_FORM or not immich.is_canonical_id(person.immich_user_id):
        return None
    try:
        usable = enrich_gate.usable_key(settings, person, now)
    except (enrich_gate.KeyEnded, secretbox.Unreadable):
        return None
    if usable.form != enrich_gate.ALL_FORM:
        return None
    try:
        return immich.ManagedReader(client, usable.key, str(person.immich_user_id), access="read")
    except immich.ImmichFailed:
        return None


def look(reader: immich.ManagedReader, candidate: Candidate, intended: managed_metadata.Intended, plan: Plan) -> tuple[str, dict[str, Code] | str]:
    if not immich.is_canonical_id(candidate.asset_id):
        return "", "unusable"
    try:
        found = reader.custody(candidate.asset_id)
    except immich.NotCustody as refused:
        return "", refused.kind
    except immich.ImmichFailed as failed:
        if failed.status == 404:
            return "", "unavailable"
        raise
    refusal = refusal_of(found, candidate, intended)
    return seen_of(found, candidate.sha1), refusal if refusal is not None else decide(plan, found)


def plan_person(opened: Session, settings: config.Settings, person_id: int, client: immich.Client, now: float, budget: int, report: Report) -> None:
    person = opened.get(Person, person_id, populate_existing=True)
    reader = None if person is None else reader_of(settings, person, client, now)
    found = [] if person is None or reader is None else candidates_of(opened, person)
    opened.rollback()
    if reader is None:
        return
    for candidate in found:
        if report.reads >= budget:
            return
        intended = managed_metadata.intended_of(candidate.expected_metadata)
        plan = {} if intended is None else plan_of(intended, candidate.hold)
        if intended is None or not plan:
            continue
        key = plan_key(plan)
        if link_to_kept(opened, person_id, candidate, key, now):
            report.linked += 1
            continue
        report.reads += 1
        try:
            seen = look(reader, candidate, intended, plan)
        except immich.ImmichFailed:
            report.unreachable += 1
            return
        state = record(opened, person_id, candidate, plan, key, seen, now)
        if state == PLANNED:
            report.planned += 1
        elif state == NOTHING_TO_FILL:
            report.nothing_to_fill += 1
        elif state == REFUSED:
            report.refused += 1


def plan_all(opened: Session, settings: config.Settings, client: immich.Client, now: float, report: Report, budget: int = READS_PER_RUN) -> None:
    people = list(opened.execute(select(Person.id).where(Person.managed_enrichment == enrich_gate.ON, Person.immich_key_form == enrich_gate.ALL_FORM)
                                 .order_by(Person.id)).scalars())
    opened.rollback()
    for person_id in people:
        plan_person(opened, settings, person_id, client, now, budget, report)


def run(opened: Session, settings: config.Settings, now: float, client: immich.Client | None) -> Report:
    report = Report(cancelled=settle(opened, now))
    if client is not None:
        plan_all(opened, settings, client, now, report)
    return report


def status_lines(opened: Session) -> tuple[str, ...]:
    row = ManagedEnrichment
    states = dict(opened.execute(select(row.state, func.count(row.id)).group_by(row.state)).tuples().all())
    fields: Counter[str] = Counter()
    for raw in opened.execute(select(row.result).where(row.state == PLANNED)).scalars():
        found = json.loads(raw or "{}").get("fields", {})
        fields.update(name for name, code in found.items() if code in TO_SEND)
    lines = ["Enrichment plans: " + ", ".join(f"{state} {states.get(state, 0)}" for state in ENRICHMENT_STATES)]
    lines.append("Fields planned to fill: " + ", ".join(f"{name} {fields.get(name, 0)}" for name in sorted(ENRICH_FIELDS)))
    lines.append(SENDS_NOTHING)
    return tuple(lines)

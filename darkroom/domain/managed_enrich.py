from __future__ import annotations

import hashlib
import json
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, Final, Literal

from sqlalchemy import ColumnElement, Select, and_, case, exists, func, literal, not_, or_, select, update
from sqlalchemy.orm import InstrumentedAttribute, Session

from darkroom import config
from darkroom.domain import alerts, enrich_gate, events, hold_resolutions, hold_states, managed_metadata, media, run_requests, xmp
from darkroom.providers import immich
from darkroom.storage import db, secretbox
from darkroom.storage.models import (ENRICHMENT_STATES, ManagedEnrichment, ManagedEnrichmentReceipt, ManagedHoldResolution, ManagedImportIntent,
                                     ManagedImportReceipt, Person)

type Plan = dict[str, dict[str, Any]]
Code = Literal["missing", "fallback", "matches", "differs", "ambiguous_date", "not_shown"]
NOT_ENRICHED: Final = "not_enriched"
NOT_SETTLED: Final = "not_settled"
HOLD_OUTCOMES: Final = {NOT_ENRICHED: ("duplicate",), NOT_SETTLED: ("created", "duplicate")}
ENRICH_FIELDS: Final = frozenset({"capture_time", "offset", "place"})
SETTLED_FIELDS: Final = ("capture_time", "place")
PROVEN_OFFSET_SOURCES: Final = ("media", "sidecar", "sidecar_offset", "owner")
TO_SEND: Final = ("missing", "fallback")
SEND_FIELDS: Final = ENRICH_FIELDS
READS_PER_RUN: Final = 20
SAME_INSTANT_SECONDS: Final = managed_metadata.SAME_INSTANT_SECONDS
SAME_PLACE_DEGREES: Final = managed_metadata.SAME_PLACE_DEGREES
SENDS_PER_RUN: Final = 20
MAX_SENDS: Final = 3
LEASE_SECONDS: Final = 600.0
BASELINE_FRESH_SECONDS: Final = 2.0
RETRY_SECONDS: Final = 300.0
READ_BACK_POLLS: Final = 3
READ_BACK_SECONDS: Final = 2.0
BREAKER: Final = 3
KEY_STATUSES: Final = (401, 403)
PLANNED: Final = "planned"
OUTCOME_UNKNOWN: Final = "outcome_unknown"
WRITTEN: Final = "written"
VERIFIED: Final = "verified"
MISMATCH: Final = "mismatch"
CONFLICT: Final = "conflict"
CANCELLED: Final = "cancelled"
NOTHING_TO_FILL: Final = "nothing_to_fill"
REFUSED: Final = "refused"
OPEN_STATES: Final = (PLANNED, OUTCOME_UNKNOWN, WRITTEN)
ENDED_BADLY: Final = (MISMATCH, CONFLICT, REFUSED)
PLANNED_EVENT: Final = "enrichment_planned"
REFUSED_EVENT: Final = "enrichment_refused"
WRITTEN_EVENT: Final = "enrichment_written"
VERIFIED_EVENT: Final = "enrichment_verified"
MISMATCH_EVENT: Final = "enrichment_mismatch"
CONFLICT_EVENT: Final = "enrichment_conflict"
HANDED_BACK_EVENT: Final = "enrichment_handed_back"
PAUSED_EVENT: Final = "enrichment_paused"
RESUMED_EVENT: Final = "enrichment_resumed"
PAUSED_KIND: Final = "enrich_paused"
PERSON_OFF: Final = "person_off"
PERSON_PAUSED: Final = "person_paused"
IMMICH_NOT_SET_UP: Final = "immich_not_set_up"
NO_USABLE_KEY: Final = "no_usable_key"
KEY_MAY_NOT_EDIT: Final = "key_may_not_edit"
OTHER_IMMICH_OWNER: Final = "other_immich_owner"
NOT_BYTES_VERIFIED: Final = "not_bytes_verified"
LIVE_PHOTO_HALF: Final = "live_photo_half"
OPEN_DECISION: Final = "open_decision"
OUTCOME_NOT_FILLED: Final = "outcome_not_filled"
UNREADABLE_METADATA: Final = "unreadable_metadata"
NOTHING_TO_PLAN: Final = "nothing_to_plan"
ALREADY_PLANNED: Final = "already_planned"
WOULD_BE_PLANNED: Final = "would_be_planned"
FILL_REASONS: Final = (PERSON_OFF, PERSON_PAUSED, IMMICH_NOT_SET_UP, NO_USABLE_KEY, KEY_MAY_NOT_EDIT, OTHER_IMMICH_OWNER, NOT_BYTES_VERIFIED, LIVE_PHOTO_HALF,
                       OPEN_DECISION, OUTCOME_NOT_FILLED, UNREADABLE_METADATA, NOTHING_TO_PLAN, ALREADY_PLANNED, WOULD_BE_PLANNED)
NOT_AUTHORIZED: Final = "not_authorized"
RECEIPT_CHANGED: Final = "receipt_changed"
NOT_SENT_FIELD: Final = "not_sent_field"
TOO_MANY_SENDS: Final = "too_many_sends"
COLLATERAL: Final = "collateral"
UNREAD: Final = "read_back_failed"
KEY_REFUSED: Final = "key_refused"
REPEATED: Final = "repeated_failures"
PAUSES: Final = {
    MISMATCH: "Immich did not show what Darkroom sent when it read the photo back",
    COLLATERAL: "something Darkroom did not send changed on a photo it filled",
    UNREAD: "Darkroom could not read a filled photo back from Immich",
    KEY_REFUSED: "Immich refused the person's key",
    REPEATED: f"{BREAKER} fills in a row did not succeed",
}
CHECKED_ASSET: Final = ("ownerId", "libraryId", "type", "visibility", "livePhotoVideoId", "isTrashed", "isOffline", "isFavorite")
CHECKED_EXIF: Final = ("rating", "description")
FIELD_EXIF: Final = {"capture_time": ("dateTimeOriginal", "timeZone"), "offset": ("dateTimeOriginal", "timeZone"), "place": ("latitude", "longitude")}
SEEN_EXIF: Final = ("dateTimeOriginal", "timeZone", "latitude", "longitude", "description", "rating")
SEEN_ASSET: Final = ("ownerId", "libraryId", "type", "visibility", "livePhotoVideoId", "isTrashed", "isOffline", "isFavorite", "localDateTime",
                     "fileCreatedAt", "updatedAt")
WHAT_IT_SENDS: Final = ("Darkroom fills only a capture time with its offset and a place that a person's Immich photo lacks, one photo at a time, "
                        "never over a value Immich shows, and reads each photo back before its hold is checked again.")


@dataclass
class Report:
    cancelled: int = 0
    planned: int = 0
    linked: int = 0
    nothing_to_fill: int = 0
    refused: int = 0
    unreachable: int = 0
    not_permitted: int = 0
    permission_alerts: int = 0
    reads: int = 0
    sent: int = 0
    verified: int = 0
    failed: int = 0
    abandoned: int = 0
    unknown: int = 0
    recovered: int = 0
    handed_back: int = 0
    paused: int = 0

    def notable(self) -> bool:
        return any((self.cancelled, self.planned, self.linked, self.nothing_to_fill, self.refused, self.unreachable, self.permission_alerts, self.sent, self.verified,
                    self.failed, self.abandoned, self.unknown, self.recovered, self.handed_back, self.paused))


class NotSent(Exception):
    def __init__(self, stale: bool) -> None:
        super().__init__("the fill was not sent")
        self.stale = stale


@dataclass(frozen=True)
class Row:
    id: int
    person_id: int
    asset_id: str
    sha1: str
    plan: Plan
    kind: str | None
    written_fields: tuple[str, ...]
    before: dict[str, Any] | None
    send_attempts: int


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


def sha1_shown(found: dict[str, Any]) -> str | None:
    try:
        return immich.sha1_of_checksum(found.get("checksum"))
    except immich.ImmichFailed:
        return None


def refusal_of(found: dict[str, Any], sha1: str, kind: str) -> str | None:
    shown = sha1_shown(found)
    if shown is None:
        return "unusable"
    if shown != sha1:
        return "other_bytes"
    if "livePhotoVideoId" not in found or found["livePhotoVideoId"] is not None or found.get("visibility") != "timeline":
        return "compound"
    return None if found.get("type") == kind else "unusable"


def authorized(person: Person | None, owner_id: str) -> bool:
    return person is not None and not enrich_gate.is_off(person) and person.immich_user_id == owner_id


def receipt_gates(person: Person) -> tuple[tuple[str, ColumnElement[bool]], ...]:
    receipt, intent, resolution = ManagedImportReceipt, ManagedImportIntent, ManagedHoldResolution
    deciding = exists().where(resolution.receipt_id == receipt.id, resolution.state.in_(hold_states.OPEN_RESOLUTION_STATES))
    filled = or_(*(and_(receipt.metadata_hold == hold, receipt.upload_outcome.in_(outcomes)) for hold, outcomes in HOLD_OUTCOMES.items()))
    return ((OTHER_IMMICH_OWNER, intent.owner_id == person.immich_user_id),
            (NOT_BYTES_VERIFIED, and_(receipt.state == "bytes_verified", receipt.asset_id.is_not(None), receipt.verified_sha1.is_not(None))),
            (LIVE_PHOTO_HALF, receipt.resource_key == receipt.compound_key),
            (OPEN_DECISION, ~deciding),
            (OUTCOME_NOT_FILLED, filled))


def held_by(person: Person) -> tuple[ColumnElement[bool], ...]:
    return ManagedImportIntent.person_id == person.id, ManagedImportReceipt.metadata_hold.in_(tuple(HOLD_OUTCOMES))


def receipts_of(person: Person) -> Select[ManagedImportReceipt]:
    receipt, intent = ManagedImportReceipt, ManagedImportIntent
    return (select(receipt).join(intent, intent.id == receipt.intent_id)
            .where(*held_by(person), *(passes for _, passes in receipt_gates(person))))


def kept_link(receipt_id: int | ColumnElement[int] | InstrumentedAttribute[int]) -> tuple[ColumnElement[bool], ...]:
    link, row = ManagedEnrichmentReceipt, ManagedEnrichment
    return link.receipt_id == receipt_id, link.enrichment_id == row.id, row.state != CANCELLED


def linked_kept(receipt_id: int | ColumnElement[int] | InstrumentedAttribute[int]) -> Any:
    return exists().where(*kept_link(receipt_id))


@dataclass(frozen=True)
class Standing:
    hold: str
    outcome: str | None
    reason: str
    state: str | None = None


def person_gate(opened: Session, settings: config.Settings, person: Person) -> str | None:
    if enrich_gate.is_off(person):
        return PERSON_OFF
    if not enrich_gate.is_on(person):
        return PERSON_PAUSED
    try:
        client = immich.Client.at(settings)
    except immich.NotConfigured:
        return IMMICH_NOT_SET_UP
    if reader_of(settings, person, client) is None:
        return NO_USABLE_KEY
    return KEY_MAY_NOT_EDIT if enrich_gate.told_of_permission(opened, person.id) else None


def standings_of(opened: Session, settings: config.Settings, person: Person) -> list[Standing]:
    receipt, intent, row = ManagedImportReceipt, ManagedImportIntent, ManagedEnrichment
    gate = person_gate(opened, settings, person)
    stopped = case(*((not_(passes), literal(reason)) for reason, passes in receipt_gates(person)), else_=None)
    kept = select(row.state).where(*kept_link(receipt.id)).order_by(row.id.desc()).limit(1).correlate(receipt).scalar_subquery()
    query = (select(receipt.metadata_hold, receipt.upload_outcome, receipt.expected_metadata, stopped, kept).join(intent, intent.id == receipt.intent_id)
             .where(*held_by(person)).order_by(receipt.id))
    found = []
    for hold, outcome, snapshot, reason, state in opened.execute(query).tuples():
        why = gate or reason or unplanned(*planned_from(snapshot, str(hold))) or (WOULD_BE_PLANNED if state is None else ALREADY_PLANNED)
        found.append(Standing(str(hold), outcome, why, state if why == ALREADY_PLANNED else None))
    return found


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
                                               row.sha1 == candidate.sha1, row.state.in_(OPEN_STATES))).first() is not None


def blocked(opened: Session, person_id: int, candidate: Candidate) -> bool:
    row = ManagedEnrichment
    found = opened.execute(select(row.id).where(row.person_id == person_id, row.asset_id == candidate.asset_id, row.sha1 == candidate.sha1,
                                                row.state.in_(OPEN_STATES)).limit(1)).first() is not None
    opened.rollback()
    return found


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


def key_of(settings: config.Settings, person: Person, sending: bool) -> str | None:
    if not (enrich_gate.may_fill(person) if sending else enrich_gate.has_key(person)):
        return None
    try:
        return enrich_gate.usable_key(settings, person)
    except secretbox.Unreadable:
        return None


def reader_of(settings: config.Settings, person: Person, client: immich.Client, sending: bool = True) -> immich.ManagedReader | None:
    key = key_of(settings, person, sending)
    if key is None:
        return None
    try:
        return immich.ManagedReader(client, key, str(person.immich_user_id), access="read_or_import")
    except immich.ImmichFailed:
        return None


def enricher_of(settings: config.Settings, person: Person, client: immich.Client) -> immich.EnrichReader | None:
    key = key_of(settings, person, True)
    if key is None:
        return None
    try:
        return immich.EnrichReader(client, key, str(person.immich_user_id))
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
    refusal = refusal_of(found, candidate.sha1, intended.kind)
    return seen_of(found, candidate.sha1), refusal if refusal is not None else decide(plan, found)


def planned_from(snapshot: str, hold: str) -> tuple[managed_metadata.Intended | None, Plan]:
    intended = managed_metadata.intended_of(snapshot)
    return intended, {} if intended is None else plan_of(intended, hold)


def planned_for(candidate: Candidate) -> tuple[managed_metadata.Intended | None, Plan]:
    return planned_from(candidate.expected_metadata, candidate.hold)


def unplanned(intended: managed_metadata.Intended | None, plan: Plan) -> str | None:
    if intended is None:
        return UNREADABLE_METADATA
    if plan:
        return None
    return NOTHING_TO_PLAN if intended.role == "single" else LIVE_PHOTO_HALF


def has_work(opened: Session, person: Person) -> bool:
    row = ManagedEnrichment
    if opened.execute(select(row.id).where(row.person_id == person.id, row.state == PLANNED).limit(1)).first() is not None:
        return True
    return any(planned_for(candidate)[1] for candidate in candidates_of(opened, person))


def fillable(opened: Session, settings: config.Settings, client: immich.Client, now: float, report: Report) -> list[int]:
    people = list(opened.execute(select(Person.id).order_by(Person.id)).scalars())
    opened.rollback()
    return [person_id for person_id in people if key_may_fill(opened, settings, person_id, client, now, report)]


def key_may_fill(opened: Session, settings: config.Settings, person_id: int, client: immich.Client, now: float, report: Report) -> bool:
    person = opened.get(Person, person_id, populate_existing=True)
    if person is None:
        opened.rollback()
        return False
    enricher = enricher_of(settings, person, client)
    told, keyless = enrich_gate.told_of_permission(opened, person_id), not enrich_gate.has_key(person)
    work = enricher is not None and has_work(opened, person)
    opened.rollback()
    if told and keyless:
        enrich_gate.permission_settled(opened, person_id, now)
    if enricher is None or not (work or told):
        return False
    try:
        allowed = enricher.may_update()
    except immich.ImmichFailed as failed:
        if work:
            not_read(opened, settings, person_id, failed, now, report)
        return False
    if allowed and told:
        enrich_gate.permission_settled(opened, person_id, now)
    elif not allowed and not told:
        report.permission_alerts += enrich_gate.tell_of_permission(opened, settings, person_id, now)
    report.not_permitted += not allowed
    return allowed and work


def plan_person(opened: Session, settings: config.Settings, person_id: int, client: immich.Client, now: float, budget: int, report: Report) -> None:
    person = opened.get(Person, person_id, populate_existing=True)
    reader = None if person is None else reader_of(settings, person, client)
    found = [] if person is None or reader is None else candidates_of(opened, person)
    opened.rollback()
    if reader is None:
        return
    for candidate in found:
        if report.reads >= budget:
            return
        intended, plan = planned_for(candidate)
        if intended is None or not plan:
            continue
        key = plan_key(plan)
        if link_to_kept(opened, person_id, candidate, key, now):
            report.linked += 1
            continue
        if blocked(opened, person_id, candidate):
            continue
        report.reads += 1
        try:
            seen = look(reader, candidate, intended, plan)
        except immich.ImmichFailed as failed:
            not_read(opened, settings, person_id, failed, now, report)
            return
        state = record(opened, person_id, candidate, plan, key, seen, now)
        if state == PLANNED:
            report.planned += 1
        elif state == NOTHING_TO_FILL:
            report.nothing_to_fill += 1
        elif state == REFUSED:
            report.refused += 1


def plan_all(opened: Session, settings: config.Settings, people: Sequence[int], client: immich.Client, now: float, report: Report,
             budget: int = READS_PER_RUN) -> None:
    for person_id in people:
        plan_person(opened, settings, person_id, client, now, budget, report)


def run(opened: Session, settings: config.Settings, now: float, client: immich.Client | None, pause: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic) -> Report:
    report = Report(cancelled=settle(opened, now))
    if client is not None:
        finish_all(opened, settings, client, now, report, pause)
        people = fillable(opened, settings, client, now, report)
        plan_all(opened, settings, people, client, now, report)
        send_all(opened, settings, people, client, now, report, pause, clock)
    return report


def status_lines(opened: Session) -> tuple[str, ...]:
    row = ManagedEnrichment
    states = dict(opened.execute(select(row.state, func.count(row.id)).group_by(row.state)).tuples().all())
    fields: Counter[str] = Counter()
    for raw in opened.execute(select(row.result).where(row.state == PLANNED)).scalars():
        found = json.loads(raw or "{}").get("fields", {})
        fields.update(name for name, code in found.items() if code in TO_SEND)
    sent = opened.scalar(select(func.count(row.id)).where(row.send_attempts > 0)) or 0
    lines = ["Enrichment plans: " + ", ".join(f"{state} {states.get(state, 0)}" for state in ENRICHMENT_STATES)]
    lines.append("Fields planned to fill: " + ", ".join(f"{name} {fields.get(name, 0)}" for name in sorted(ENRICH_FIELDS)))
    lines.append(f"Enrichment fills: planned {states.get(PLANNED, 0)}, sent {sent}, verified {states.get(VERIFIED, 0)}, refused {states.get(REFUSED, 0)}, "
                 f"failed {states.get(MISMATCH, 0) + states.get(CONFLICT, 0)}, waiting for a read {states.get(OUTCOME_UNKNOWN, 0) + states.get(WRITTEN, 0)}")
    lines.append(WHAT_IT_SENDS)
    return tuple(lines)


def row_of(opened: Session, row_id: int, *states: str) -> Row | None:
    row = opened.get(ManagedEnrichment, row_id, populate_existing=True)
    if row is None or row.state not in states:
        return None
    receipt = opened.get(ManagedImportReceipt, row.receipt_id)
    intended = None if receipt is None else managed_metadata.intended_of(receipt.expected_metadata)
    return Row(row.id, row.person_id, row.asset_id, row.sha1, json.loads(row.plan), None if intended is None else intended.kind,
               tuple(json.loads(row.written_fields or "[]")), None if row.before_snapshot is None else json.loads(row.before_snapshot), row.send_attempts)


def move(opened: Session, row_id: int, states: Sequence[str], now: float, **values: Any) -> bool:
    db.write_lock(opened)
    query = update(ManagedEnrichment).where(ManagedEnrichment.id == row_id, ManagedEnrichment.state.in_(tuple(states))).values(updated_at=now, **values)
    return opened.connection().execute(query).rowcount == 1


def body_of(fields: Sequence[str], plan: Plan) -> dict[str, immich.EnrichValue]:
    body: dict[str, immich.EnrichValue] = {}
    for name in fields:
        if name not in SEND_FIELDS or name not in plan:
            raise ValueError("only a planned capture time or place is sent")
        entry = plan[name]
        if name == "place":
            body["latitude"], body["longitude"] = float(entry["latitude"]), float(entry["longitude"])
        else:
            body["dateTimeOriginal"] = str(entry["taken"])
    return body


def unchanged(fields: Sequence[str], before: dict[str, Any], found: dict[str, Any]) -> bool:
    shown, was = found.get("exifInfo"), before.get("exif")
    if not isinstance(shown, dict) or not isinstance(was, dict):
        return False
    return all(name in shown and name in was and shown[name] == was[name] for field_name in fields for name in FIELD_EXIF[field_name])


def judge(loaded: Row, found: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    before = loaded.before or {}
    seen = json.loads(seen_of(found, loaded.sha1))
    changed = [name for name in CHECKED_ASSET if seen.get(name) != before.get(name)]
    sent = {name for field_name in loaded.written_fields for name in FIELD_EXIF[field_name]}
    shown, was = seen.get("exif") or {}, before.get("exif") or {}
    changed += [name for name in (*CHECKED_EXIF, "dateTimeOriginal", "timeZone", "latitude", "longitude") if name not in sent and shown.get(name) != was.get(name)]
    if sha1_shown(found) != loaded.sha1:
        changed.append("checksum")
    codes = {name: code_of(name, loaded.plan[name], found) for name in loaded.written_fields}
    if changed:
        return COLLATERAL, {"changed": sorted(changed), "fields": codes}
    return (VERIFIED if all(code == "matches" for code in codes.values()) else MISMATCH), {"fields": codes}


def open_breaker(opened: Session, settings: config.Settings, person_id: int, reason: str, now: float, report: Report) -> bool:
    db.write_lock(opened)
    person = opened.get(Person, person_id, populate_existing=True)
    if person is None or not enrich_gate.is_on(person):
        opened.rollback()
        return False
    person.managed_enrichment = enrich_gate.PAUSED
    events.record(opened, now, PAUSED_EVENT, person.slug, reason)
    wording = alerts.Wording(alerts.TITLES[PAUSED_KIND], f"Darkroom stopped filling {person.name}'s Immich photos because {PAUSES[reason]}. Nothing more is "
                             f"sent for them until someone checks the photo in Immich and runs python run.py enrichment resume --person {person.slug}.")
    alerts.open_alert(opened, settings, enrich_gate.paused_alert(person.id), PAUSED_KIND, person.slug, wording, None, now, about=alerts.person(person.id))
    opened.commit()
    report.paused += 1
    return True


def key_refused(failed: immich.ImmichFailed) -> bool:
    return failed.status in KEY_STATUSES or failed.not_accepted


def not_read(opened: Session, settings: config.Settings, person_id: int, failed: immich.ImmichFailed, now: float, report: Report) -> None:
    if key_refused(failed):
        open_breaker(opened, settings, person_id, KEY_REFUSED, now, report)
    else:
        report.unreachable += 1


def after_failure(opened: Session, settings: config.Settings, person_id: int, now: float, report: Report) -> None:
    row = ManagedEnrichment
    recent = list(opened.execute(select(row.state).where(row.person_id == person_id, row.send_attempts > 0, row.state.in_((VERIFIED, *ENDED_BADLY)))
                                 .order_by(row.updated_at.desc(), row.id.desc()).limit(BREAKER)).scalars())
    opened.rollback()
    if len(recent) == BREAKER and all(state in ENDED_BADLY for state in recent):
        open_breaker(opened, settings, person_id, REPEATED, now, report)


def handable(row: ManagedEnrichment) -> bool:
    if row.state == VERIFIED:
        return True
    codes = json.loads(row.result or "{}").get("fields")
    return row.state == NOTHING_TO_FILL and isinstance(codes, dict) and bool(codes) and all(code == "matches" for code in codes.values())


def hand_back(opened: Session, row_id: int, now: float, report: Report) -> int:
    db.write_lock(opened)
    row = opened.get(ManagedEnrichment, row_id, populate_existing=True)
    if row is None or not handable(row):
        opened.rollback()
        return 0
    handed = 0
    link_model = ManagedEnrichmentReceipt
    for link_row in opened.execute(select(link_model).where(link_model.enrichment_id == row.id, link_model.handed_back_at.is_(None))
                                   .order_by(link_model.receipt_id)).scalars().all():
        receipt = opened.get(ManagedImportReceipt, link_row.receipt_id, populate_existing=True)
        if (receipt is not None and receipt.state == "bytes_verified" and receipt.metadata_hold == row.hold and receipt.asset_id == row.asset_id
                and receipt.verified_sha1 == row.sha1):
            try:
                hold_resolutions.chosen_without_a_person(opened, receipt.id, "recheck", now)
            except (hold_resolutions.Refused, hold_resolutions.Conflict, hold_resolutions.NoSuchHold):
                pass
            else:
                run_requests.queue(opened, run_requests.HOLD, receipt.id, None, now)
                events.record(opened, now, HANDED_BACK_EVENT, f"receipt {receipt.id}", f"enrichment {row.id}")
                handed += 1
        link_row.handed_back_at = now
    opened.commit()
    report.handed_back += handed
    return handed


def finish(opened: Session, settings: config.Settings, loaded: Row, outcome: str, result: dict[str, Any], after: str | None, now: float, report: Report) -> None:
    state = {VERIFIED: VERIFIED, MISMATCH: MISMATCH}.get(outcome, CONFLICT)
    values: dict[str, Any] = {"state": state, "after_snapshot": after, "result": json.dumps({"row": outcome, **result}, sort_keys=True)}
    if state == VERIFIED:
        values["verified_at"] = now
    if not move(opened, loaded.id, (WRITTEN,), now, **values):
        opened.rollback()
        return
    kind = {VERIFIED: VERIFIED_EVENT, MISMATCH: MISMATCH_EVENT}.get(state, CONFLICT_EVENT)
    events.record(opened, now, kind, f"enrichment {loaded.id}", ",".join(loaded.written_fields) if state != CONFLICT else outcome)
    opened.commit()
    if state == VERIFIED:
        report.verified += 1
        hand_back(opened, loaded.id, now, report)
        return
    report.failed += 1
    open_breaker(opened, settings, loaded.person_id, MISMATCH if state == MISMATCH else COLLATERAL, now, report)


def read_back(opened: Session, settings: config.Settings, row_id: int, reader: immich.ManagedReader, now: float, report: Report,
              pause: Callable[[float], None]) -> None:
    loaded = row_of(opened, row_id, WRITTEN)
    opened.rollback()
    if loaded is None:
        return
    outcome: str | None = None
    result: dict[str, Any] = {}
    after = None
    unread = UNREAD
    for attempt in range(READ_BACK_POLLS):
        if attempt:
            pause(READ_BACK_SECONDS)
        try:
            found = reader.custody(loaded.asset_id)
        except immich.NotCustody as refused:
            outcome, result = COLLATERAL, {"changed": [refused.kind]}
            break
        except immich.ImmichFailed as failed:
            if failed.status == 404:
                outcome, result = COLLATERAL, {"changed": ["unavailable"]}
                break
            if key_refused(failed):
                unread = KEY_REFUSED
                break
            continue
        outcome, result = judge(loaded, found)
        after = seen_of(found, sha1_shown(found) or "")
        if outcome != MISMATCH:
            break
    if outcome is None:
        open_breaker(opened, settings, loaded.person_id, unread, now, report)
        return
    finish(opened, settings, loaded, outcome, result, after, now, report)


def recover(opened: Session, settings: config.Settings, row_id: int, reader: immich.ManagedReader, now: float, report: Report,
            pause: Callable[[float], None]) -> None:
    loaded = row_of(opened, row_id, OUTCOME_UNKNOWN)
    opened.rollback()
    if loaded is None or loaded.before is None:
        return
    try:
        found = reader.custody(loaded.asset_id)
    except immich.NotCustody as refused:
        conflict(opened, settings, loaded, {"changed": [refused.kind]}, now, report)
        return
    except immich.ImmichFailed as failed:
        if failed.status == 404:
            conflict(opened, settings, loaded, {"changed": ["unavailable"]}, now, report)
        elif key_refused(failed):
            open_breaker(opened, settings, loaded.person_id, KEY_REFUSED, now, report)
        return
    codes = {name: code_of(name, loaded.plan[name], found) for name in loaded.written_fields}
    if codes and all(code == "matches" for code in codes.values()):
        if move(opened, loaded.id, (OUTCOME_UNKNOWN,), now, state=WRITTEN, written_at=now, send_lease_until=None):
            events.record(opened, now, WRITTEN_EVENT, f"enrichment {loaded.id}", ",".join(loaded.written_fields))
            opened.commit()
            report.recovered += 1
            read_back(opened, settings, loaded.id, reader, now, report, pause)
        else:
            opened.rollback()
        return
    if not unchanged(loaded.written_fields, loaded.before, found):
        conflict(opened, settings, loaded, {"fields": codes}, now, report)
        return
    db.write_lock(opened)
    person = opened.get(Person, loaded.person_id, populate_existing=True)
    row = opened.get(ManagedEnrichment, loaded.id, populate_existing=True)
    if person is None or row is None or not authorized(person, row.owner_id):
        values: dict[str, Any] = {"state": CANCELLED, "result": json.dumps({"row": NOT_AUTHORIZED})}
    elif loaded.send_attempts >= MAX_SENDS:
        values = {"state": REFUSED, "result": json.dumps({"row": TOO_MANY_SENDS})}
    else:
        values = {"state": PLANNED, "before_snapshot": None, "written_fields": None, "retry_after": now}
    if move(opened, loaded.id, (OUTCOME_UNKNOWN,), now, send_lease_until=None, **values):
        opened.commit()
        report.recovered += 1
    else:
        opened.rollback()


def conflict(opened: Session, settings: config.Settings, loaded: Row, result: dict[str, Any], now: float, report: Report) -> None:
    if not move(opened, loaded.id, (OUTCOME_UNKNOWN,), now, state=CONFLICT, send_lease_until=None, result=json.dumps({"row": CONFLICT, **result}, sort_keys=True)):
        opened.rollback()
        return
    events.record(opened, now, CONFLICT_EVENT, f"enrichment {loaded.id}", CONFLICT)
    opened.commit()
    report.failed += 1
    after_failure(opened, settings, loaded.person_id, now, report)


def unfinished(opened: Session, now: float) -> list[tuple[int, int, str]]:
    row, link_model = ManagedEnrichment, ManagedEnrichmentReceipt
    unhanded = exists().where(link_model.enrichment_id == row.id, link_model.handed_back_at.is_(None))
    lease_out = and_(row.state == OUTCOME_UNKNOWN, or_(row.send_lease_until.is_(None), row.send_lease_until <= now))
    query = (select(row.id, row.person_id, row.state).where(or_(lease_out, row.state == WRITTEN, and_(row.state.in_((VERIFIED, NOTHING_TO_FILL)), unhanded)))
             .order_by(row.person_id, row.id))
    return [(row_id, person_id, state) for row_id, person_id, state in opened.execute(query).tuples()]


def owner_changed(opened: Session, row_id: int, now: float) -> bool:
    db.write_lock(opened)
    row = opened.get(ManagedEnrichment, row_id, populate_existing=True)
    person = None if row is None else opened.get(Person, row.person_id, populate_existing=True)
    if row is None or person is None or person.immich_user_id == row.owner_id:
        opened.rollback()
        return False
    move(opened, row_id, (OUTCOME_UNKNOWN, WRITTEN), now, state=CANCELLED, send_lease_until=None, result=json.dumps({"row": NOT_AUTHORIZED}))
    opened.commit()
    return True


def finish_all(opened: Session, settings: config.Settings, client: immich.Client, now: float, report: Report, pause: Callable[[float], None]) -> None:
    found = unfinished(opened, now)
    opened.rollback()
    readers: dict[int, immich.ManagedReader | None] = {}
    for row_id, person_id, state in found:
        if state in (VERIFIED, NOTHING_TO_FILL):
            row = opened.get(ManagedEnrichment, row_id, populate_existing=True)
            due = row is not None and handable(row)
            opened.rollback()
            if due:
                hand_back(opened, row_id, now, report)
            continue
        if owner_changed(opened, row_id, now):
            continue
        if person_id not in readers:
            person = opened.get(Person, person_id, populate_existing=True)
            readers[person_id] = None if person is None else reader_of(settings, person, client, sending=False)
            opened.rollback()
        reader = readers[person_id]
        if reader is None:
            continue
        if state == WRITTEN:
            read_back(opened, settings, row_id, reader, now, report, pause)
        else:
            recover(opened, settings, row_id, reader, now, report, pause)


def claim(opened: Session, loaded: Row, before: str, fields: Sequence[str], now: float) -> bool:
    db.write_lock(opened)
    person = opened.get(Person, loaded.person_id, populate_existing=True)
    row = opened.get(ManagedEnrichment, loaded.id, populate_existing=True)
    if (person is None or row is None or not enrich_gate.may_fill(person) or person.immich_user_id != row.owner_id
            or not any(still_linked(opened, person, row, receipt_id) for receipt_id in linked_receipts(opened, row.id))):
        opened.rollback()
        return False
    model = ManagedEnrichment
    query = (update(model).where(model.id == loaded.id, model.state == PLANNED, model.send_attempts < MAX_SENDS,
                                 or_(model.retry_after.is_(None), model.retry_after <= now))
             .values(state=OUTCOME_UNKNOWN, send_attempts=model.send_attempts + 1, send_lease_until=now + LEASE_SECONDS, before_snapshot=before,
                     written_fields=json.dumps(list(fields)), retry_after=None, updated_at=now))
    if opened.connection().execute(query).rowcount != 1:
        opened.rollback()
        return False
    opened.commit()
    return True


def unclaim(opened: Session, row_id: int, now: float) -> None:
    model = ManagedEnrichment
    if move(opened, row_id, (OUTCOME_UNKNOWN,), now, state=PLANNED, send_attempts=model.send_attempts - 1, send_lease_until=None, before_snapshot=None,
            written_fields=None, retry_after=now + RETRY_SECONDS):
        opened.commit()
    else:
        opened.rollback()


def abandon(opened: Session, row_id: int, now: float) -> None:
    if move(opened, row_id, (PLANNED,), now, retry_after=now + RETRY_SECONDS):
        opened.commit()
    else:
        opened.rollback()


def close_planned(opened: Session, loaded: Row, state: str, result: dict[str, Any], now: float, report: Report) -> None:
    if not move(opened, loaded.id, (PLANNED,), now, state=state, result=json.dumps(result, sort_keys=True)):
        opened.rollback()
        return
    if state == REFUSED:
        events.record(opened, now, REFUSED_EVENT, f"enrichment {loaded.id}", str(result["row"]))
        report.refused += 1
    else:
        report.nothing_to_fill += 1
    opened.commit()
    if state == NOTHING_TO_FILL:
        hand_back(opened, loaded.id, now, report)


def refused_sent(opened: Session, settings: config.Settings, loaded: Row, status: int, now: float, report: Report) -> None:
    if not move(opened, loaded.id, (OUTCOME_UNKNOWN,), now, state=REFUSED, send_lease_until=None, result=json.dumps({"row": f"refused:{status}"})):
        opened.rollback()
        return
    events.record(opened, now, REFUSED_EVENT, f"enrichment {loaded.id}", f"refused:{status}")
    opened.commit()
    report.failed += 1
    if status in KEY_STATUSES:
        open_breaker(opened, settings, loaded.person_id, KEY_REFUSED, now, report)
    else:
        after_failure(opened, settings, loaded.person_id, now, report)


def written(opened: Session, loaded: Row, now: float) -> None:
    if move(opened, loaded.id, (OUTCOME_UNKNOWN,), now, state=WRITTEN, written_at=now, send_lease_until=None):
        events.record(opened, now, WRITTEN_EVENT, f"enrichment {loaded.id}", ",".join(loaded.written_fields))
        opened.commit()
    else:
        opened.rollback()


def send_one(opened: Session, settings: config.Settings, row_id: int, reader: immich.ManagedReader, enricher: immich.EnrichReader, now: float,
             report: Report, pause: Callable[[float], None], clock: Callable[[], float]) -> bool:
    loaded = row_of(opened, row_id, PLANNED)
    opened.rollback()
    if loaded is None:
        return True
    if loaded.kind is None:
        close_planned(opened, loaded, REFUSED, {"row": "unusable"}, now, report)
        return True
    started = clock()
    try:
        found = reader.custody(loaded.asset_id)
    except immich.NotCustody as refused:
        close_planned(opened, loaded, REFUSED, {"row": refused.kind}, now, report)
        return True
    except immich.ImmichFailed as failed:
        if failed.status == 404:
            close_planned(opened, loaded, REFUSED, {"row": "unavailable"}, now, report)
            return True
        not_read(opened, settings, loaded.person_id, failed, now, report)
        return False
    refusal = refusal_of(found, loaded.sha1, loaded.kind)
    if refusal is not None:
        close_planned(opened, loaded, REFUSED, {"row": refusal}, now, report)
        return True
    codes = decide(loaded.plan, found)
    sending = tuple(name for name, code in codes.items() if code in TO_SEND and name in SEND_FIELDS)
    if not sending:
        unsent = any(code in TO_SEND for code in codes.values())
        close_planned(opened, loaded, REFUSED if unsent else NOTHING_TO_FILL, {"row": NOT_SENT_FIELD} if unsent else {"fields": codes}, now, report)
        return True
    sent = replace_fields(loaded, sending, json.loads(seen_of(found, loaded.sha1)))
    claimed: list[bool] = []

    def claiming() -> None:
        if clock() - started > BASELINE_FRESH_SECONDS:
            raise NotSent(stale=True)
        if not claim(opened, loaded, json.dumps(sent.before, sort_keys=True), sending, now):
            raise NotSent(stale=False)
        claimed.append(True)
        if clock() - started > BASELINE_FRESH_SECONDS:
            unclaim(opened, loaded.id, now)
            claimed.clear()
            raise NotSent(stale=True)

    try:
        enricher.fill(loaded.asset_id, body_of(sending, loaded.plan), claiming, no_capture_tag=codes.get("capture_time") == "fallback")
    except NotSent as unsent_now:
        if unsent_now.stale:
            abandon(opened, loaded.id, now)
            report.abandoned += 1
        return True
    except immich.NotCustody as refused:
        if not claimed:
            close_planned(opened, loaded, REFUSED, {"row": refused.kind}, now, report)
        return True
    except immich.NotMissing:
        return True
    except immich.ImmichFailed as failed:
        if not claimed:
            not_read(opened, settings, loaded.person_id, failed, now, report)
            return False
        if failed.status is not None and 400 <= failed.status < 500:
            refused_sent(opened, settings, sent, failed.status, now, report)
            return still_sending(opened, loaded.person_id)
        report.unknown += 1
        return False
    report.sent += 1
    written(opened, sent, now)
    read_back(opened, settings, loaded.id, reader, now, report, pause)
    return still_sending(opened, loaded.person_id)


def replace_fields(loaded: Row, fields: Sequence[str], before: dict[str, Any]) -> Row:
    return Row(loaded.id, loaded.person_id, loaded.asset_id, loaded.sha1, loaded.plan, loaded.kind, tuple(fields), before, loaded.send_attempts + 1)


def still_sending(opened: Session, person_id: int) -> bool:
    person = opened.get(Person, person_id, populate_existing=True)
    going = person is not None and enrich_gate.is_on(person)
    opened.rollback()
    return going


def planned_rows(opened: Session, person_id: int, now: float) -> list[int]:
    row = ManagedEnrichment
    query = (select(row.id).where(row.person_id == person_id, row.state == PLANNED, row.send_attempts < MAX_SENDS,
                                  or_(row.retry_after.is_(None), row.retry_after <= now)).order_by(row.id))
    return list(opened.execute(query).scalars())


def send_all(opened: Session, settings: config.Settings, people: Sequence[int], client: immich.Client, now: float, report: Report, pause: Callable[[float], None],
             clock: Callable[[], float], budget: int = SENDS_PER_RUN) -> None:
    tried = 0
    for person_id in people:
        person = opened.get(Person, person_id, populate_existing=True)
        reader = None if person is None else reader_of(settings, person, client)
        enricher = None if person is None else enricher_of(settings, person, client)
        waiting = planned_rows(opened, person_id, now)
        opened.rollback()
        if reader is None or enricher is None or not waiting:
            continue
        try:
            enricher.check_access()
        except immich.ImmichFailed as failed:
            not_read(opened, settings, person_id, failed, now, report)
            continue
        for row_id in waiting:
            if tried >= budget:
                return
            tried += 1
            if not send_one(opened, settings, row_id, reader, enricher, now, report, pause, clock):
                break


def resume(opened: Session, person: Person, now: float) -> bool:
    db.write_lock(opened)
    opened.refresh(person)
    if person.managed_enrichment != enrich_gate.PAUSED:
        opened.rollback()
        return False
    person.managed_enrichment = None
    events.record(opened, now, RESUMED_EVENT, person.slug)
    alerts.close(opened, enrich_gate.paused_alert(person.id), now)
    opened.commit()
    return True

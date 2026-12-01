from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Final

from sqlalchemy import ColumnElement, Select, String, and_, cast, exists, func, or_, select
from sqlalchemy.orm import Session

from darkroom.domain import backfill, backfill_live, managed_compound, managed_metadata, managed_upload, same_shot, same_shot_resolution, transfer_ledger
from darkroom.providers import immich
from darkroom.storage.models import (DedupeDecision, Export, ManagedAssetOrigin, ManagedAssetVersion, ManagedBackfillItem, ManagedCompound, ManagedCompoundMember, ManagedHoldResolution,
                                     ManagedImportIntent, ManagedImportReceipt, ManagedSameShotHold, MediaItem, Person, ReviewItem, TakeoutEntry, known_contents)

BATCH: Final = 100
MEMBER_CHUNK: Final = 500
SAMPLE: Final = 10
ORDER: Final = ("r", "v", "c")
TOKEN: Final = re.compile(r"([rvc])([0-9]{1,18})")
VERIFIED: Final = "bytes_verified"
RECEIPT_COMMITTED: Final = "committed"
NOT_SENT: Final = "in_progress"
UNKNOWN_HOLD: Final = "a hold this version of Darkroom does not know"
MISMATCHES: Final[dict[str, str]] = {
    "not_verified": "Darkroom recorded the asset but never verified its bytes",
    "gone": "Immich has no asset with the recorded ID that this person can read",
    "trashed": "the asset is in Immich's trash",
    "offline": "the asset is offline in Immich",
    "external": "the asset is in an external library, not in Immich's own storage",
    "other_owner": "the asset belongs to another Immich user than the one recorded for this person",
    "unavailable": "Immich shows the asset as unavailable",
    "unreadable": "Immich's record for this asset could not be understood",
    "checksum_differs": "Immich's checksum is not the recorded one",
    "read_back_differs": "the original read back from Immich is not the recorded bytes",
    "type_differs": "Immich holds the asset as another type than recorded",
    "receipt_differs": "the recorded receipt and version do not agree on the asset's bytes",
    "no_origin": "no origin explains why this asset is in Immich",
    "link_broken": "the Live Photo's still is not linked to its hidden video",
    "compound_differs": "the compound's receipts are not exactly its members",
}
EXCEPTIONS: Final[dict[str, str]] = {
    "same_shot": ("held: the same shot as an asset already in Immich with other bytes; nothing is sent until the owner decides "
                  "(the Same-shot photos page, or python run.py same-shot list)"),
    "same_shot_edited": ("held: an edited copy of a shot already in Immich; nothing is sent until the owner decides "
                         "(the Same-shot photos page, or python run.py same-shot list)"),
    "resolution_recorded": "the owner decided a held photo's metadata, but the decision is not applied yet",
    "pending_enrichment": managed_metadata.REASONS["not_enriched"],
    "compound_held": "a Live Photo is held and has not been sent as one compound",
    "compound_open": "a Live Photo is frozen but not committed yet",
    NOT_SENT: "not committed yet: the import is still running or waiting for Immich",
    "review_pending": "a photo is in review: the owner has not chosen Keep both or Skip, so it is not in Immich and its inbox copy is held",
    "export_unfinished": "a managed Takeout export is not imported yet (it is still running, failed or expired), so its photos may not be in Immich",
    "entry_unsettled": "a photo of a managed Takeout export failed or is still waiting for its sidecar or the export, so it is not in Immich",
    "no_receipt": ("a photo of a managed Takeout export that should go to Immich has no receipt, so nothing was sent: it was held before sending "
                   "(an unreadable file, an empty file, a name Immich refuses or a Live Photo half) and exists only in the inbox"),
    "unmapped_unhashed": "a file in google-only/ or originals/immich/ has not been read yet, so Darkroom cannot say whether Immich holds it",
    "unmapped_google_only": "a file in google-only/ has no mapping to Immich and no recorded reason",
    "unmapped_phone": "a phone original in originals/immich/ has no mapping to Immich and no recorded reason",
}
STATE_MISMATCH: Final[dict[str, str]] = {"observed": "not_verified", "missing": "gone", "trashed": "trashed", "offline": "offline", "external": "external"}
KIND_OF_READ: Final[dict[str, str]] = {"other_owner": "other_owner", "external": "external", "trashed": "trashed", "offline": "offline"}
Reading = immich.Asset | str


@dataclass(frozen=True)
class Cursor:
    group: str
    last: int

    @classmethod
    def parse(cls, text: str) -> Cursor | None:
        found = TOKEN.fullmatch(text)
        return cls(found.group(1), int(found.group(2))) if found else None

    def token(self) -> str:
        return f"{self.group}{self.last}"

    def passed(self, group: str) -> int | None:
        if ORDER.index(group) < ORDER.index(self.group):
            return None
        return self.last if group == self.group else 0


@dataclass
class Report:
    checked: Counter[str] = field(default_factory=Counter)
    verified: Counter[str] = field(default_factory=Counter)
    mismatches: Counter[str] = field(default_factory=Counter)
    bad: dict[str, None] = field(default_factory=dict)
    samples: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    read_back: bool = True
    read_back_done: int = 0
    stopped: Cursor | None = None
    capped: Cursor | None = None
    limit: int | None = None

    def full(self) -> bool:
        return self.limit is not None and sum(self.checked.values()) >= self.limit

    def room(self) -> int:
        return BATCH if self.limit is None else max(1, min(BATCH, self.limit - sum(self.checked.values())))

    def cap(self, group: str, last: int) -> bool:
        if not self.full():
            return False
        self.capped = Cursor(group, last)
        return True

    def mismatch(self, code: str, token: str) -> None:
        self.mismatches[code] += 1
        self.bad[token] = None
        if len(self.samples[code]) < SAMPLE:
            self.samples[code].append(token)


@dataclass(frozen=True)
class Claim:
    token: str
    asset_id: str
    owner_id: str
    sha1: str
    size: int
    version: ManagedAssetVersion | None
    origins: int | None
    receipt_ok: bool = True
    linked: bool = False
    kind: str | None = None


@dataclass(frozen=True)
class Listed:
    group: str
    code: str
    count: int
    text: str


def understood(raw: object) -> Reading:
    try:
        return immich.asset_of(raw)
    except immich.ImmichFailed:
        return "unreadable"


def snapshot_kind(snapshot: str) -> str | None:
    try:
        found = json.loads(snapshot)
    except ValueError:
        return None
    kind = found.get("kind") if isinstance(found, dict) else None
    return kind if kind in ("IMAGE", "VIDEO") else None


def classify(reader: immich.ManagedReader, asset_id: str) -> Reading:
    try:
        return understood(reader.custody(asset_id))
    except immich.NotCustody as refusal:
        return KIND_OF_READ.get(refusal.kind, "unavailable")
    except immich.NotVisible:
        return "gone"
    except immich.ImmichFailed as failure:
        if failure.status == 404:
            return "gone"
        raise


def read_all(reader: immich.ManagedReader, asset_ids: Sequence[str]) -> dict[str, Reading]:
    wanted = sorted(set(asset_ids))
    found: dict[str, Reading] = {}
    reads = reader.custody_all(wanted)
    for asset_id, raw in reads.found.items():
        found[asset_id] = understood(raw)
    for asset_id in wanted:
        if asset_id not in found:
            found[asset_id] = classify(reader, asset_id)
    return found


def link_fault(reader: immich.ManagedReader, still: immich.Asset, video_id: str) -> str | None:
    if still.live_video_id != video_id:
        return "link_broken"
    video = classify(reader, video_id)
    if video == "unreadable":
        return "unreadable"
    return "link_broken" if not isinstance(video, immich.Asset) or video.kind != "VIDEO" or video.visibility != "hidden" else None


def judge(reader: immich.ManagedReader, claim: Claim, reading: Reading, owner_id: str, read_back: bool) -> tuple[list[str], bool]:
    codes: list[str] = []
    if claim.owner_id != owner_id:
        return ["other_owner"], False
    version = claim.version
    if version is not None and version.state != VERIFIED:
        return [STATE_MISMATCH.get(version.state, "not_verified"), *(["no_origin"] if claim.origins == 0 else [])], False
    if claim.origins == 0:
        codes.append("no_origin")
    if not claim.receipt_ok:
        codes.append("receipt_differs")
    if not isinstance(reading, immich.Asset):
        return [*codes, reading], False
    if reading.sha1 != claim.sha1:
        return [*codes, "checksum_differs"], False
    expected_kind = version.kind if version is not None else claim.kind
    if expected_kind is not None and expected_kind != reading.kind:
        codes.append("type_differs")
    elif version is not None and (version.sha1 != claim.sha1 or (version.bytes is not None and version.bytes != claim.size)):
        codes.append("receipt_differs")
    broken = link_fault(reader, reading, version.linked_video_asset_id) if (claim.origins is not None or claim.linked) and version is not None and version.linked_video_asset_id else None
    if broken is not None:
        codes.append(broken)
    done = False
    if read_back and not codes:
        try:
            reader.verify_original(claim.asset_id, claim.sha1, claim.size)
            done = True
        except immich.NotCustody as refusal:
            codes.append("checksum_differs" if refusal.kind == "other_bytes" else KIND_OF_READ.get(refusal.kind, "unavailable"))
        except immich.ChecksumMismatch:
            codes.append("read_back_differs")
        except immich.NotVisible:
            codes.append("gone")
        except immich.ImmichFailed as failure:
            if failure.status != 404:
                raise
            codes.append("gone")
    return codes, done


def settle(report: Report, reader: immich.ManagedReader, claims: Sequence[Claim], readings: dict[str, Reading], owner_id: str, group: str, before: int) -> bool:
    done = before
    for claim in claims:
        try:
            codes, read = judge(reader, claim, readings[claim.asset_id], owner_id, report.read_back)
        except immich.ImmichFailed:
            report.stopped = Cursor(group, done)
            return False
        report.checked[group] += 1
        report.read_back_done += read
        if not codes:
            report.verified[group] += 1
        for code in codes:
            report.mismatch(code, claim.token)
        done = int(claim.token[1:])
    return True


def check_receipts(opened: Session, person: Person, reader: immich.ManagedReader, report: Report, after: int) -> bool:
    owner_id = str(person.immich_user_id)
    last = after
    while True:
        rows = opened.execute(
            select(ManagedImportReceipt.id, ManagedImportReceipt.asset_id, ManagedImportIntent.owner_id.label("owner_id"), ManagedImportReceipt.source_sha1, ManagedImportReceipt.expected_bytes,
                   ManagedImportReceipt.verified_sha1, ManagedImportReceipt.verified_bytes, ManagedImportReceipt.compound_key, ManagedImportReceipt.resource_key,
                   ManagedImportReceipt.expected_metadata)
            .join(ManagedImportIntent, ManagedImportIntent.id == ManagedImportReceipt.intent_id)
            .where(ManagedImportIntent.person_id == person.id, ManagedImportReceipt.state == RECEIPT_COMMITTED, ManagedImportReceipt.id > last,
                   ~transfer_ledger.covers_asset(person.id, ManagedImportReceipt.asset_id))
            .order_by(ManagedImportReceipt.id).limit(report.room())).all()
        if not rows:
            return True
        if report.cap("r", last):
            return False
        versions = {(row.owner_id, row.asset_id, row.sha1): row for row in opened.scalars(
            select(ManagedAssetVersion).where(ManagedAssetVersion.person_id == person.id, ManagedAssetVersion.asset_id.in_([str(row.asset_id) for row in rows])))}
        claims = [Claim(f"r{row.id}", str(row.asset_id), row.owner_id, row.source_sha1, row.expected_bytes, versions.get((row.owner_id, row.asset_id, row.source_sha1)), None,
                        (row.verified_sha1, row.verified_bytes) == (row.source_sha1, row.expected_bytes), row.compound_key == row.resource_key, snapshot_kind(row.expected_metadata)) for row in rows]
        try:
            readings = read_all(reader, [claim.asset_id for claim in claims if claim.owner_id == owner_id])
        except immich.ImmichFailed:
            report.stopped = Cursor("r", last)
            return False
        readings |= {claim.asset_id: "gone" for claim in claims if claim.asset_id not in readings}
        if not settle(report, reader, claims, readings, owner_id, "r", last):
            return False
        last = rows[-1].id


def check_versions(opened: Session, person: Person, reader: immich.ManagedReader, report: Report, after: int) -> bool:
    owner_id = str(person.immich_user_id)
    last = after
    by_receipt = exists(select(ManagedAssetOrigin.id).where(ManagedAssetOrigin.version_id == ManagedAssetVersion.id, ManagedAssetOrigin.receipt_id.is_not(None)))
    while True:
        rows = opened.scalars(select(ManagedAssetVersion).where(ManagedAssetVersion.person_id == person.id, ManagedAssetVersion.state != "superseded",
                                                                ~by_receipt, ~transfer_ledger.covers_asset(person.id, ManagedAssetVersion.asset_id), ManagedAssetVersion.id > last).order_by(ManagedAssetVersion.id).limit(report.room())).all()
        if not rows:
            return True
        if report.cap("v", last):
            return False
        origins = dict(opened.execute(select(ManagedAssetOrigin.version_id, func.count(ManagedAssetOrigin.id))
                                      .where(ManagedAssetOrigin.version_id.in_([row.id for row in rows])).group_by(ManagedAssetOrigin.version_id)).all())
        claims = [Claim(f"v{row.id}", row.asset_id, row.owner_id, row.sha1, row.bytes or 0, row, origins.get(row.id, 0)) for row in rows]
        try:
            readings = read_all(reader, [claim.asset_id for claim in claims if claim.owner_id == owner_id and claim.version is not None and claim.version.state == VERIFIED])
        except immich.ImmichFailed:
            report.stopped = Cursor("v", last)
            return False
        for claim in claims:
            readings.setdefault(claim.asset_id, "gone")
        if not settle(report, reader, claims, readings, owner_id, "v", last):
            return False
        last = rows[-1].id


def check_compounds(opened: Session, person: Person, reader: immich.ManagedReader, report: Report, after: int) -> bool:
    last = after
    while True:
        rows = opened.execute(select(ManagedCompound.id, ManagedCompound.intent_id, ManagedCompound.compound_key, ManagedCompound.hold, ManagedCompound.committed_at)
                              .join(ManagedImportIntent, ManagedImportIntent.id == ManagedCompound.intent_id)
                              .where(ManagedImportIntent.person_id == person.id, ManagedCompound.id > last).order_by(ManagedCompound.id).limit(report.room())).all()
        if not rows:
            return True
        if report.cap("c", last):
            return False
        for compound_id, intent_id, compound_key, hold, committed_at in rows:
            if hold is None and committed_at is not None:
                moved = opened.execute(select(ManagedImportReceipt.id).where(ManagedImportReceipt.intent_id == intent_id, ManagedImportReceipt.compound_key == compound_key,
                                                                             transfer_ledger.covers_asset(person.id, ManagedImportReceipt.asset_id)).limit(1)).first()
                if moved is not None:
                    continue
                try:
                    code = compound_fault(opened, reader, compound_id, intent_id, compound_key)
                except immich.ImmichFailed:
                    report.stopped = Cursor("c", compound_id - 1)
                    return False
                report.checked["c"] += 1
                if code is None:
                    report.verified["c"] += 1
                else:
                    report.mismatch(code, f"c{compound_id}")
        last = rows[-1][0]


def compound_fault(opened: Session, reader: immich.ManagedReader, compound_id: int, intent_id: int, compound_key: str) -> str | None:
    members = opened.scalars(select(ManagedCompoundMember).where(ManagedCompoundMember.compound_id == compound_id)).all()
    receipts = opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.intent_id == intent_id, ManagedImportReceipt.compound_key == compound_key)).all()
    roles = {member.role: member for member in members}
    by_key = {(receipt.resource_key, receipt.source_sha1): receipt for receipt in receipts}
    if (set(roles) != {"live_still", "live_video"} or len(receipts) != len(members)
            or any((member.resource_key, member.source_sha1) not in by_key for member in members)
            or any(by_key[(member.resource_key, member.source_sha1)].expected_bytes != member.expected_bytes
                   or by_key[(member.resource_key, member.source_sha1)].state != RECEIPT_COMMITTED for member in members)):
        return "compound_differs"
    still = by_key[(roles["live_still"].resource_key, roles["live_still"].source_sha1)]
    video = by_key[(roles["live_video"].resource_key, roles["live_video"].source_sha1)]
    if still.asset_id is None or video.asset_id is None or still.asset_id == video.asset_id:
        return "compound_differs"
    seen = classify(reader, still.asset_id)
    if seen == "unreadable":
        return "unreadable"
    if not isinstance(seen, immich.Asset) or seen.kind != "IMAGE":
        return "link_broken"
    return link_fault(reader, seen, video.asset_id)


def run(opened: Session, person: Person, reader: immich.ManagedReader, start: Cursor | None = None, read_back: bool = True, limit: int | None = None) -> Report:
    report = Report(read_back=read_back, limit=limit)
    steps: dict[str, Callable[[Session, Person, immich.ManagedReader, Report, int], bool]] = {"r": check_receipts, "v": check_versions, "c": check_compounds}
    for group in ORDER:
        after = 0 if start is None else start.passed(group)
        if after is not None and not steps[group](opened, person, reader, report, after):
            break
    return report


def phone_originals(person: Person) -> ColumnElement[bool]:
    return and_(MediaItem.source == "phone", MediaItem.path.startswith(f"{person.slug}/originals/{backfill.IMMICH_FOLDER}/"))


def counted(opened: Session, statement: Select[int, int]) -> int:
    return opened.scalar(select(func.count()).select_from(statement.subquery())) or 0


def unsettled_entries(person: Person) -> Select[int, int]:
    return (select(TakeoutEntry.id, TakeoutEntry.export_id).join(ManagedImportIntent, ManagedImportIntent.export_id == TakeoutEntry.export_id)
            .where(ManagedImportIntent.person_id == person.id, ManagedImportIntent.kind == "import", TakeoutEntry.kind == "media",
                   TakeoutEntry.outcome.in_(("failed", "waiting_sidecar", "waiting_export"))))


def unsent_entries(person: Person) -> Select[int, int]:
    root = TakeoutEntry
    keyed = "takeout-entry:" + cast(root.id, String)
    sent = exists(select(ManagedImportReceipt.id).where(ManagedImportReceipt.intent_id == ManagedImportIntent.id, ManagedImportReceipt.resource_key == keyed))
    framed = exists(select(ManagedCompoundMember.id).where(ManagedCompoundMember.intent_id == ManagedImportIntent.id, ManagedCompoundMember.resource_key == keyed))
    return (select(root.id, root.export_id).join(ManagedImportIntent, ManagedImportIntent.export_id == root.export_id).join(DedupeDecision, DedupeDecision.id == root.decision_id)
            .where(ManagedImportIntent.person_id == person.id, ManagedImportIntent.kind == "import", root.kind == "media", root.outcome != "failed",
                   root.sha1.is_not(None), DedupeDecision.export_id == root.export_id, DedupeDecision.person_id == person.id, DedupeDecision.tier == 5,
                   DedupeDecision.decided_by == "auto", DedupeDecision.reversed_at.is_(None), DedupeDecision.takeout_item_id.is_(None), ~sent, ~framed))


Token = tuple[str | int, ...]


KEPT_KEY: Final = "review:"
RESOURCE_PREFIXES: Final[tuple[tuple[str, str], ...]] = (
    (managed_compound.TAKEOUT_ENTRY, "e"), (same_shot.BACKFILL_KEY, "m"), (backfill_live.MEDIA_KEY, "m"), (KEPT_KEY, "k"))


def resource_token(resource_key: str) -> Token:
    for prefix, kind in RESOURCE_PREFIXES:
        tail = resource_key.removeprefix(prefix)
        if tail != resource_key and tail.isascii() and tail.isdecimal() and len(tail) < 20:
            return kind, int(tail)
    return "u", resource_key


class Identities:
    def __init__(self) -> None:
        self.parent: dict[Token, Token] = {}
        self.counted: list[Token] = []
        self.exports: list[int] = []

    def find(self, token: Token) -> Token:
        self.parent.setdefault(token, token)
        while self.parent[token] != token:
            self.parent[token] = self.parent[self.parent[token]]
            token = self.parent[token]
        return token

    def link(self, first: Token, second: Token) -> None:
        self.parent[self.find(first)] = self.find(second)

    def receipt(self, receipt_id: int, resource_key: str, intent_id: int, compound_key: str, export_id: int | None) -> Token:
        token: Token = ("r", receipt_id)
        self.link(token, ("c", intent_id, compound_key))
        self.link(token, resource_token(resource_key))
        if export_id is not None:
            self.exports.append(export_id)
        return token

    def count(self, token: Token) -> None:
        self.counted.append(token)

    def total(self) -> int:
        return len({self.find(token) for token in self.counted})


RECEIPT_COLUMNS: Final = (ManagedImportReceipt.id, ManagedImportReceipt.resource_key, ManagedImportReceipt.intent_id, ManagedImportReceipt.compound_key, ManagedImportIntent.export_id)


def waiting_photos(opened: Session, person: Person, rows: Sequence[Listed]) -> int:
    found = Identities()
    in_person = ManagedImportIntent.person_id == person.id
    for item_id, receipt_id, resource_key, intent_id, compound_key, export_id in opened.execute(
            select(ManagedBackfillItem.item_id, ManagedBackfillItem.receipt_id, ManagedImportReceipt.resource_key, ManagedImportReceipt.intent_id, ManagedImportReceipt.compound_key,
                   ManagedImportIntent.export_id)
            .outerjoin(ManagedImportReceipt, ManagedImportReceipt.id == ManagedBackfillItem.receipt_id)
            .outerjoin(ManagedImportIntent, ManagedImportIntent.id == ManagedImportReceipt.intent_id)
            .where(ManagedBackfillItem.person_id == person.id, ManagedBackfillItem.reason.is_not(None))):
        token: Token = ("m", item_id)
        if receipt_id is not None and resource_key is not None and intent_id is not None and compound_key is not None:
            found.link(token, found.receipt(receipt_id, resource_key, intent_id, compound_key, export_id))
        found.count(token)
    receipts = select(*RECEIPT_COLUMNS).join(ManagedImportIntent, ManagedImportIntent.id == ManagedImportReceipt.intent_id).where(in_person)
    held = receipts.join(ManagedSameShotHold, ManagedSameShotHold.receipt_id == ManagedImportReceipt.id).where(ManagedSameShotHold.status == "pending")
    resolved = receipts.join(ManagedHoldResolution, ManagedHoldResolution.receipt_id == ManagedImportReceipt.id).where(ManagedHoldResolution.state == "recorded")
    open_ones = receipts.where(ManagedImportIntent.kind == "import", ManagedImportReceipt.state != RECEIPT_COMMITTED,
                               or_(ManagedImportReceipt.metadata_hold.is_(None), ManagedImportReceipt.metadata_hold != managed_upload.SAME_SHOT_HOLD))
    for receipts_query in (held, resolved, open_ones):
        for receipt_id, resource_key, intent_id, compound_key, export_id in opened.execute(receipts_query):
            found.count(found.receipt(receipt_id, resource_key, intent_id, compound_key, export_id))
    open_compounds = (select(ManagedCompound.id, ManagedCompound.intent_id, ManagedCompound.compound_key, ManagedImportIntent.export_id)
                      .join(ManagedImportIntent, ManagedImportIntent.id == ManagedCompound.intent_id).where(in_person, ManagedCompound.committed_at.is_(None)))
    tokens: dict[int, Token] = {}
    for compound_id, intent_id, compound_key, export_id in opened.execute(open_compounds):
        tokens[compound_id] = ("c", intent_id, compound_key)
        found.count(tokens[compound_id])
        if export_id is not None:
            found.exports.append(export_id)
    wanted = list(tokens)
    for start in range(0, len(wanted), MEMBER_CHUNK):
        for compound_id, member_key in opened.execute(select(ManagedCompoundMember.compound_id, ManagedCompoundMember.resource_key)
                                                      .where(ManagedCompoundMember.compound_id.in_(wanted[start:start + MEMBER_CHUNK]))):
            found.link(tokens[compound_id], resource_token(member_key))
    for decision_id, entry_id, export_id in opened.execute(select(ReviewItem.decision_id, TakeoutEntry.id, DedupeDecision.export_id)
                                                           .join(DedupeDecision, DedupeDecision.id == ReviewItem.decision_id)
                                                           .outerjoin(TakeoutEntry, TakeoutEntry.decision_id == ReviewItem.decision_id)
                                                           .where(DedupeDecision.person_id == person.id, ReviewItem.status == "pending")):
        token = ("d", decision_id)
        if entry_id is not None:
            found.link(token, ("e", entry_id))
        found.count(token)
        found.exports.append(export_id)
    for entries_query in (unsettled_entries(person), unsent_entries(person)):
        for entry_id, export_id in opened.execute(entries_query):
            found.count(("e", entry_id))
            found.exports.append(export_id)
    unfinished = set(opened.scalars(select(Export.id).join(ManagedImportIntent, ManagedImportIntent.export_id == Export.id)
                                    .where(in_person, ManagedImportIntent.kind == "import", Export.status != "imported")))
    return found.total() + len(unfinished - set(found.exports)) + sum(row.count for row in rows if row.group == "unmapped")


def listed(opened: Session, person: Person) -> tuple[Listed, ...]:
    rows: list[Listed] = []
    items = opened.execute(select(ManagedBackfillItem.reason, func.count(ManagedBackfillItem.id)).where(ManagedBackfillItem.person_id == person.id,
                                                                                                      ManagedBackfillItem.reason.is_not(None))
                           .group_by(ManagedBackfillItem.reason).order_by(ManagedBackfillItem.reason)).all()
    rows += [Listed("backfill", str(reason), found, backfill.REASONS.get(str(reason), UNKNOWN_HOLD)) for reason, found in items]
    pending = opened.execute(select(ManagedSameShotHold).where(ManagedSameShotHold.person_id == person.id, ManagedSameShotHold.status == "pending")).scalars()
    held = Counter("same_shot_edited" if same_shot_resolution.stored_of(hold).get("edited") is True else "same_shot" for hold in pending)
    rows += [Listed("same-shot", code, held[code], EXCEPTIONS[code]) for code in ("same_shot", "same_shot_edited") if held[code]]
    recorded = opened.scalar(select(func.count(ManagedHoldResolution.id)).join(ManagedImportReceipt, ManagedImportReceipt.id == ManagedHoldResolution.receipt_id)
                             .join(ManagedImportIntent, ManagedImportIntent.id == ManagedImportReceipt.intent_id)
                             .where(ManagedImportIntent.person_id == person.id, ManagedHoldResolution.state == "recorded")) or 0
    if recorded:
        rows.append(Listed("holds", "resolution_recorded", recorded, EXCEPTIONS["resolution_recorded"]))
    open_receipts = opened.execute(select(ManagedImportReceipt.metadata_hold, func.count(ManagedImportReceipt.id)).join(ManagedImportIntent,
                                                                                                                   ManagedImportIntent.id == ManagedImportReceipt.intent_id)
                                   .where(ManagedImportIntent.person_id == person.id, ManagedImportIntent.kind == "import", ManagedImportReceipt.state != RECEIPT_COMMITTED,
                                          or_(ManagedImportReceipt.metadata_hold.is_(None), ManagedImportReceipt.metadata_hold != managed_upload.SAME_SHOT_HOLD))
                                   .group_by(ManagedImportReceipt.metadata_hold).order_by(ManagedImportReceipt.metadata_hold)).all()
    for hold, found in open_receipts:
        if hold is None:
            rows.append(Listed("in progress", NOT_SENT, found, EXCEPTIONS[NOT_SENT]))
        elif hold == "not_enriched":
            rows.append(Listed("pending enrichment", "pending_enrichment", found, EXCEPTIONS["pending_enrichment"]))
        else:
            rows.append(Listed("held", str(hold), found, backfill.REASONS.get(str(hold)) or managed_metadata.REASONS.get(str(hold), UNKNOWN_HOLD)))
    compounds = opened.execute(select(ManagedCompound.hold, func.count(ManagedCompound.id)).join(ManagedImportIntent, ManagedImportIntent.id == ManagedCompound.intent_id)
                               .where(ManagedImportIntent.person_id == person.id, ManagedCompound.committed_at.is_(None)).group_by(ManagedCompound.hold)
                               .order_by(ManagedCompound.hold)).all()
    for hold, found in compounds:
        why = EXCEPTIONS["compound_open"] if hold is None else f"{EXCEPTIONS['compound_held']}: {backfill.REASONS.get(str(hold), UNKNOWN_HOLD)}"
        rows.append(Listed("compounds", "compound_open" if hold is None else f"compound_held:{hold}", found, why))
    reviews = opened.scalar(select(func.count(ReviewItem.id)).join(DedupeDecision, DedupeDecision.id == ReviewItem.decision_id)
                            .where(DedupeDecision.person_id == person.id, ReviewItem.status == "pending")) or 0
    if reviews:
        rows.append(Listed("review", "review_pending", reviews, EXCEPTIONS["review_pending"]))
    exports = opened.scalar(select(func.count(Export.id.distinct())).join(ManagedImportIntent, ManagedImportIntent.export_id == Export.id)
                            .where(ManagedImportIntent.person_id == person.id, ManagedImportIntent.kind == "import", Export.status != "imported")) or 0
    if exports:
        rows.append(Listed("exports", "export_unfinished", exports, EXCEPTIONS["export_unfinished"]))
    entries = counted(opened, unsettled_entries(person))
    if entries:
        rows.append(Listed("exports", "entry_unsettled", entries, EXCEPTIONS["entry_unsettled"]))
    unsent = counted(opened, unsent_entries(person))
    if unsent:
        rows.append(Listed("exports", "no_receipt", unsent, EXCEPTIONS["no_receipt"]))
    unmapped = ~exists(select(ManagedBackfillItem.id).where(ManagedBackfillItem.item_id == MediaItem.id))
    for code, where in (("unmapped_google_only", backfill.google_only(person)), ("unmapped_phone", phone_originals(person))):
        found = opened.scalar(select(func.count(MediaItem.id)).where(MediaItem.person_id == person.id, known_contents(), where, unmapped)) or 0
        if found:
            rows.append(Listed("unmapped", code, found, EXCEPTIONS[code]))
    unhashed = opened.scalar(select(func.count(MediaItem.id)).where(MediaItem.person_id == person.id, ~known_contents(), or_(backfill.google_only(person), phone_originals(person)))) or 0
    if unhashed:
        rows.append(Listed("unmapped", "unmapped_unhashed", unhashed, EXCEPTIONS["unmapped_unhashed"]))
    return tuple(rows)

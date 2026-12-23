from __future__ import annotations

import json
import time
from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from typing import Final

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from darkroom import config
from darkroom.domain import alerts, exports, immich_reconcile, managed_ingest, managed_metadata, media, pixel_source
from darkroom.domain.ingest import sidecar
from darkroom.providers import immich
from darkroom.storage.models import (
    DedupeDecision,
    Export,
    ExportPart,
    ImportRun,
    ManagedAssetOrigin,
    ManagedAssetVersion,
    ManagedBackfillItem,
    ManagedCompound,
    ManagedCompoundMember,
    ManagedImportIntent,
    ManagedImportReceipt,
    MediaItem,
    Person,
    ReviewItem,
    TakeoutEntry,
    TakeoutSidecar,
)

ReleaseUnit = ExportPart | TakeoutEntry | ReviewItem
IMPORT_NOT_FINISHED: Final = "import_not_finished"
RECEIPT_NOT_COMMITTED: Final = "receipt_not_committed"
KEEPER_NOT_MANAGED: Final = "keeper_not_managed"
HELD_FOR_REVIEW: Final = "held_for_review"
METADATA_NOT_IN_IMMICH: Final = "metadata_not_in_immich"
IMMICH_UNCONFIRMED: Final = "immich_unconfirmed"
RELEASE_PENDING: Final = "release_pending"
HOLD_COPY: Final = "held_copy_needed"
HOLD_REVIEW: Final = "review_hold"
READ_DEADLINE: Final = 30.0
REFUSAL_ORDER: Final = (IMPORT_NOT_FINISHED, RECEIPT_NOT_COMMITTED, KEEPER_NOT_MANAGED, HELD_FOR_REVIEW, METADATA_NOT_IN_IMMICH)
LEGACY_ALERT_KEYS: Final = ("retention:backup_failed", "retention:backup_stale")


@dataclass(frozen=True)
class Need:
    owner_id: str = field(repr=False)
    asset_id: str = field(repr=False)
    sha1: str = field(repr=False)
    kind: str | None = None
    live_video_id: str | None = field(default=None, repr=False)
    google_sidecar: str | None = field(default=None, repr=False)
    offset_minutes: int | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Release:
    person_id: int
    owner_id: str = field(repr=False)
    needs: frozenset[Need]
    unfinished: frozenset[int] = frozenset()


@dataclass(frozen=True)
class Confirmation:
    reason: str | None = None
    stop: bool = False
    slow_reads: int | None = None


@dataclass(frozen=True)
class Dependency:
    needs: tuple[Need, ...] = ()
    reason: str | None = None
    metadata_recorded: bool = True


def enclosing_export(opened: Session, unit: ReleaseUnit) -> Export | None:
    if isinstance(unit, ReviewItem):
        decision = opened.get(DedupeDecision, unit.decision_id)
        return None if decision is None else opened.get(Export, decision.export_id)
    return opened.get(Export, unit.export_id)


def import_finished(opened: Session, export: Export, unit: ReleaseUnit) -> bool:
    if export.status != "imported":
        return False
    if isinstance(unit, ReviewItem) and (unit.status == "pending" or unit.resolved_at is None):
        return False
    run = opened.execute(select(ImportRun).where(ImportRun.export_id == export.id).order_by(ImportRun.id.desc()).limit(1)).scalar_one_or_none()
    return run is not None and run.status == "done" and run.finished is not None

def receipt_need(opened: Session, intent: ManagedImportIntent, key: str, sha1: str | None, size: int | None = None) -> Dependency:
    receipt = opened.execute(select(ManagedImportReceipt).where(ManagedImportReceipt.intent_id == intent.id, ManagedImportReceipt.resource_key == key,
                                                               ManagedImportReceipt.source_sha1 == sha1)).scalar_one_or_none()
    if (receipt is None or receipt.state != "committed" or receipt.metadata_hold is not None or receipt.asset_id is None or receipt.committed_at is None
            or (size is not None and receipt.expected_bytes != size)):
        return Dependency(reason=RECEIPT_NOT_COMMITTED)
    if receipt.compound_key == key:
        return Dependency((Need(intent.owner_id, receipt.asset_id, receipt.source_sha1),))
    if managed_metadata.linked_elsewhere(opened, key):
        return Dependency(reason=KEEPER_NOT_MANAGED)
    members = opened.execute(select(ManagedCompoundMember.role, ManagedImportReceipt.asset_id, ManagedImportReceipt.source_sha1,
                                    ManagedImportReceipt.committed_at).join_from(ManagedImportReceipt,
        ManagedCompoundMember, (ManagedCompoundMember.intent_id == intent.id) & (ManagedCompoundMember.resource_key == ManagedImportReceipt.resource_key)
        & (ManagedCompoundMember.source_sha1 == ManagedImportReceipt.source_sha1) & (ManagedCompoundMember.expected_bytes == ManagedImportReceipt.expected_bytes))
        .join(ManagedCompound, ManagedCompound.id == ManagedCompoundMember.compound_id).where(
            ManagedCompound.intent_id == intent.id, ManagedCompound.compound_key == receipt.compound_key, ManagedCompound.committed_at.is_not(None),
            ManagedCompound.hold.is_(None), ManagedImportReceipt.intent_id == intent.id, ManagedImportReceipt.compound_key == receipt.compound_key,
            ManagedImportReceipt.state == "committed", ManagedImportReceipt.metadata_hold.is_(None))).all()
    roles = {role: (asset, digest, at) for role, asset, digest, at in members if asset is not None and at is not None}
    if len(members) != 2 or roles.keys() != {"live_still", "live_video"}:
        return Dependency(reason=RECEIPT_NOT_COMMITTED)
    still, video = roles["live_still"], roles["live_video"]
    if still[0] == video[0] or not any(asset == receipt.asset_id and digest == receipt.source_sha1 for asset, digest, _ in (still, video)):
        return Dependency(reason=RECEIPT_NOT_COMMITTED)
    return Dependency((Need(intent.owner_id, still[0], still[1], kind="IMAGE", live_video_id=video[0]), Need(intent.owner_id, video[0], video[1], kind="VIDEO")))


def metadata_shown(raw: str | None, offset_minutes: int | None, seen: object) -> bool:
    if raw is None:
        return True
    google = sidecar.parse(raw)
    if google is None:
        return False
    if not isinstance(seen, dict):
        return False
    if google.lat is not None and google.lon is not None:
        lat, lon = seen.get("latitude"), seen.get("longitude")
        if (not isinstance(lat, int | float) or not isinstance(lon, int | float) or not managed_metadata.number(lat) or not managed_metadata.number(lon)
                or abs(lat - google.lat) >= managed_metadata.SAME_PLACE_DEGREES or abs(lon - google.lon) >= managed_metadata.SAME_PLACE_DEGREES):
            return False
    if google.description is not None:
        described = seen.get("description")
        if not isinstance(described, str) or managed_metadata.normalized(described) != managed_metadata.normalized(google.description):
            return False
    if google.photo_taken_utc is None:
        return True
    taken, zone = seen.get("taken"), seen.get("zone")
    instant = managed_metadata.instant_of(taken if isinstance(taken, str) else None)
    if instant is None or abs(instant - google.photo_taken_utc) >= managed_metadata.SAME_INSTANT_SECONDS:
        return False
    offset = offset_minutes if google.lat is None else media.wall_clock_at(google.photo_taken_utc, google.lat, google.lon)[1]
    return offset is not None and managed_metadata.zone_offset(zone if isinstance(zone, str) else None, instant) == offset


def keeper_need(opened: Session, intent: ManagedImportIntent, decision: DedupeDecision, raw: str | None, metadata_pending: bool = False) -> Dependency:
    item = None if decision.matched_item_id is None else opened.get(MediaItem, decision.matched_item_id)
    if item is None or item.person_id != intent.person_id or managed_metadata.linked_elsewhere(opened, f"media-item:{item.id}"):
        return Dependency(reason=KEEPER_NOT_MANAGED)
    version = opened.execute(select(ManagedAssetVersion).join(ManagedBackfillItem, ManagedBackfillItem.version_id == ManagedAssetVersion.id).where(
        ManagedBackfillItem.item_id == item.id, ManagedBackfillItem.person_id == intent.person_id, ManagedBackfillItem.outcome == "mapped",
        ManagedAssetVersion.person_id == intent.person_id, ManagedAssetVersion.owner_id == intent.owner_id, ManagedAssetVersion.state == "bytes_verified",
        ManagedAssetVersion.library_id.is_(None), ManagedAssetVersion.sha1 == item.sha1, ManagedAssetVersion.bytes == item.bytes)).scalar_one_or_none()
    if version is None and pixel_source.catalogued(item.path):
        version = opened.execute(select(ManagedAssetVersion).join(ManagedAssetOrigin, ManagedAssetOrigin.version_id == ManagedAssetVersion.id).where(
            ManagedAssetOrigin.kind == "phone", ManagedAssetOrigin.source_key == f"media-item:{item.id}", ManagedAssetOrigin.person_id == intent.person_id,
            ManagedAssetVersion.person_id == intent.person_id, ManagedAssetVersion.owner_id == intent.owner_id, ManagedAssetVersion.state == "bytes_verified",
            ManagedAssetVersion.library_id.is_(None), ManagedAssetVersion.sha1 == item.sha1, ManagedAssetVersion.bytes == item.bytes)).scalars().first()
    if version is None or version.bytes_verified_at is None:
        return Dependency(reason=KEEPER_NOT_MANAGED)
    try:
        seen = json.loads(version.metadata_snapshot)
    except (ValueError, RecursionError):
        seen = None
    need = Need(version.owner_id, version.asset_id, version.sha1, version.kind, version.linked_video_asset_id, raw, item.offset_minutes)
    return Dependency((need,), METADATA_NOT_IN_IMMICH if metadata_pending else None, metadata_shown(raw, item.offset_minutes, seen))


def review_dependency(opened: Session, intent: ManagedImportIntent, decision: DedupeDecision, review: ReviewItem, sha1: str | None) -> Dependency:
    if review.hold_path is None or sha1 is None or review.hold_sha1 != sha1:
        return Dependency(reason=KEEPER_NOT_MANAGED)
    if review.status == "kept_both":
        return receipt_need(opened, intent, f"{managed_ingest.KEPT}{review.id}", sha1)
    if review.status == "skipped":
        return keeper_need(opened, intent, decision, review.sidecar_json)
    return Dependency(reason=HELD_FOR_REVIEW if review.status == "pending" else KEEPER_NOT_MANAGED)


def entry_dependency(opened: Session, intent: ManagedImportIntent, export: Export, entry: TakeoutEntry) -> Dependency:
    root = entry
    if entry.outcome == "copy":
        copied = None if entry.copy_of_id is None else opened.get(TakeoutEntry, entry.copy_of_id)
        if copied is None or copied.export_id != export.id or copied.sha1 != entry.sha1:
            return Dependency(reason=KEEPER_NOT_MANAGED)
        root = copied
    if (root.kind != "media" or root.outcome not in ("placed", "skipped", "review") or root.copy_of_id is not None or root.sha1 is None
            or root.decision_id is None):
        return Dependency(reason=KEEPER_NOT_MANAGED)
    decision = opened.get(DedupeDecision, root.decision_id)
    if (decision is None or decision.export_id != export.id or decision.account_id != export.account_id or decision.person_id != intent.person_id
            or decision.reversed_at is not None):
        return Dependency(reason=KEEPER_NOT_MANAGED)
    if root.outcome == "review":
        review = opened.execute(select(ReviewItem).where(ReviewItem.decision_id == decision.id)).scalar_one_or_none()
        return Dependency(reason=KEEPER_NOT_MANAGED) if review is None else review_dependency(opened, intent, decision, review, root.sha1)
    if root.outcome == "skipped" and decision.decided_by == "owner" and decision.matched_item_id is None:
        return Dependency()
    if root.outcome == "placed" and managed_ingest.wanted(opened, export, root):
        return receipt_need(opened, intent, managed_ingest.resource_key(root), root.sha1, root.bytes)
    if root.outcome == "skipped" and decision.decided_by == "auto" and decision.tier in (1, 2, 3):
        raw = opened.execute(select(TakeoutSidecar.text).where(TakeoutSidecar.export_id == export.id,
                                                              TakeoutSidecar.entry_id == root.sidecar_entry_id)).scalar_one_or_none()
        return keeper_need(opened, intent, decision, raw, root.metadata_pending or (root.sidecar_entry_id is not None and raw is None))
    return Dependency(reason=KEEPER_NOT_MANAGED)


def root_of(opened: Session, export: Export, entry: TakeoutEntry) -> TakeoutEntry | None:
    if entry.outcome != "copy":
        return entry
    copied = None if entry.copy_of_id is None else opened.get(TakeoutEntry, entry.copy_of_id)
    if copied is None or copied.export_id != export.id or copied.sha1 != entry.sha1:
        return None
    return copied


def kept_elsewhere(opened: Session, export: Export, root: TakeoutEntry) -> str | None:
    if root.kind != "media" or root.copy_of_id is not None or root.sha1 is None or root.export_id != export.id:
        return None
    if root.outcome in ("placed", "skipped"):
        return HOLD_COPY
    if root.outcome == "review" and root.decision_id is not None:
        review = opened.execute(select(ReviewItem).where(ReviewItem.decision_id == root.decision_id)).scalar_one_or_none()
        if review is not None and review.status in ("pending", "kept_both", "skipped") and review.hold_path is not None and review.hold_sha1 == root.sha1:
            return HOLD_REVIEW
    return None


def part_dependencies(opened: Session, export: Export, intent: ManagedImportIntent, unit: ExportPart) -> tuple[list[Dependency], frozenset[int]]:
    rows = opened.execute(select(TakeoutEntry).where(TakeoutEntry.export_id == export.id, TakeoutEntry.part_number == unit.number)).scalars().all()
    if unit.ingest_state != "ingested" or unit.entries is None or len(rows) != unit.entries:
        return [Dependency(reason=KEEPER_NOT_MANAGED)], frozenset()
    found: list[Dependency] = []
    unfinished: set[int] = set()
    for row in rows:
        if row.kind != "media":
            continue
        needed = entry_dependency(opened, intent, export, row)
        root = None if needed.reason is None else root_of(opened, export, row)
        how = None if root is None else kept_elsewhere(opened, export, root)
        if how is None:
            found.append(needed)
        elif how == HOLD_COPY and root is not None:
            unfinished.add(root.id)
    return found, frozenset(unfinished)


def dependencies(opened: Session, export: Export, intent: ManagedImportIntent, unit: TakeoutEntry | ReviewItem) -> list[Dependency]:
    if isinstance(unit, ReviewItem):
        decision = opened.get(DedupeDecision, unit.decision_id)
        if (decision is None or decision.account_id != export.account_id or decision.person_id != intent.person_id or decision.reversed_at is not None):
            return [Dependency(reason=KEEPER_NOT_MANAGED)]
        return [review_dependency(opened, intent, decision, unit, unit.hold_sha1)]
    return [entry_dependency(opened, intent, export, unit)]


def release_check(opened: Session, unit: ReleaseUnit, *, confirm_metadata_live: bool = False) -> Release | str:
    export = enclosing_export(opened, unit)
    if export is None or not import_finished(opened, export, unit):
        return IMPORT_NOT_FINISHED
    uncommitted = select(ManagedImportReceipt.id).join(ManagedImportIntent, ManagedImportIntent.id == ManagedImportReceipt.intent_id).where(
        ManagedImportIntent.export_id == export.id, ManagedImportIntent.kind == "import",
        (ManagedImportReceipt.state != "committed") | ManagedImportReceipt.metadata_hold.is_not(None)).limit(1)
    if not isinstance(unit, ExportPart) and opened.execute(uncommitted).first() is not None:
        return RECEIPT_NOT_COMMITTED
    intent = managed_ingest.intent_of(opened, export)
    person = exports.owner_of(opened, export)
    if person is None or intent is None or person.id != intent.person_id or person.immich_user_id != intent.owner_id:
        return KEEPER_NOT_MANAGED
    unfinished: frozenset[int] = frozenset()
    if isinstance(unit, ExportPart):
        required, unfinished = part_dependencies(opened, export, intent, unit)
    else:
        required = dependencies(opened, export, intent, unit)
    reasons = {found.reason for found in required}
    if not confirm_metadata_live and any(not found.metadata_recorded for found in required):
        reasons.add(METADATA_NOT_IN_IMMICH)
    for reason in (RECEIPT_NOT_COMMITTED, KEEPER_NOT_MANAGED, HELD_FOR_REVIEW, METADATA_NOT_IN_IMMICH):
        if reason in reasons:
            return reason
    return Release(person.id, intent.owner_id, frozenset(need for found in required for need in found.needs), unfinished)


def unit_refusal(opened: Session, unit: ReleaseUnit, *, confirm_metadata_live: bool = False) -> str | None:
    checked = release_check(opened, unit, confirm_metadata_live=confirm_metadata_live)
    return checked if isinstance(checked, str) else None


def key_of(settings: config.Settings, person: Person) -> str | None:
    try:
        return immich_reconcile.person_key(settings, person)
    except (immich_reconcile.NotReady, immich.ImmichFailed):
        return None


def confirm_release(settings: config.Settings, person: Person, release: Release) -> Confirmation:
    key = key_of(settings, person)
    if key is None:
        return Confirmation(IMMICH_UNCONFIRMED, stop=True)
    deadline = time.monotonic() + READ_DEADLINE
    try:
        reader = immich.ManagedReader(immich.Client.at(settings), key, release.owner_id, access="read_or_import")
        reads = reader.custody_all(sorted({need.asset_id for need in release.needs}), deadline)
    except immich.ImmichFailed:
        return Confirmation(IMMICH_UNCONFIRMED, stop=True, slow_reads=0 if time.monotonic() >= deadline else None)
    if time.monotonic() >= deadline:
        return Confirmation(IMMICH_UNCONFIRMED, stop=not reads.found, slow_reads=len(reads.found))
    if not reads.complete:
        return Confirmation(IMMICH_UNCONFIRMED, stop=True)
    if reads.refused:
        return Confirmation(IMMICH_UNCONFIRMED)
    for need in release.needs:
        found = reads.found.get(need.asset_id)
        if found is None:
            return Confirmation(IMMICH_UNCONFIRMED)
        try:
            asset = immich.asset_of(found)
        except immich.ImmichFailed:
            return Confirmation(IMMICH_UNCONFIRMED)
        if (asset.sha1 != need.sha1 or (need.kind is not None and asset.kind != need.kind)
                or (need.live_video_id is not None and asset.live_video_id != need.live_video_id)):
            return Confirmation(IMMICH_UNCONFIRMED)
        actual = immich.extracted_of(found.get("exifInfo")) if need.google_sidecar is not None else None
        if not metadata_shown(need.google_sidecar, need.offset_minutes, {} if actual is None else asdict(actual)):
            return Confirmation(METADATA_NOT_IN_IMMICH)
    if time.monotonic() >= deadline:
        return Confirmation(IMMICH_UNCONFIRMED, slow_reads=len(reads.found))
    return Confirmation()


def refusal(opened: Session, unit: ReleaseUnit) -> str | None:
    return unit_refusal(opened, unit)


def remaining_parts() -> Select[ExportPart]:
    return select(ExportPart).where(ExportPart.filename.is_not(None) | (ExportPart.free_state == "freeing"),
                                    ExportPart.free_state.is_distinct_from("freed") | ExportPart.freed_at.is_(None))


def remaining_held_copies() -> Select[TakeoutEntry]:
    return select(TakeoutEntry).where(TakeoutEntry.kind == "media",
                                     TakeoutEntry.held_path.is_not(None) | (TakeoutEntry.held_state == "freeing"),
                                     TakeoutEntry.held_state.is_distinct_from("freed") | TakeoutEntry.held_freed_at.is_(None))


def review_holds() -> Select[ReviewItem]:
    return select(ReviewItem).join(DedupeDecision, DedupeDecision.id == ReviewItem.decision_id).where(ReviewItem.hold_path.is_not(None))


def units(opened: Session, export_id: int) -> Iterable[ReleaseUnit]:
    yield from opened.scalars(remaining_parts().where(ExportPart.export_id == export_id))
    yield from opened.scalars(remaining_held_copies().where(TakeoutEntry.export_id == export_id))
    yield from opened.scalars(review_holds().where(DedupeDecision.export_id == export_id, ReviewItem.status != "pending"))


def export_refusals(opened: Session, export_id: int) -> Counter[str]:
    reasons: Counter[str] = Counter()
    for unit in units(opened, export_id):
        checked = release_check(opened, unit, confirm_metadata_live=True)
        if isinstance(checked, str):
            reasons[checked] += 1
            continue
        reasons[RELEASE_PENDING] += 1
        reasons[HOLD_COPY] += len(checked.unfinished)
    return reasons


def cleanup_detail(opened: Session, export_id: int) -> str | None:
    reasons = export_refusals(opened, export_id)
    return next((reason for reason in REFUSAL_ORDER[1:] if reasons[reason]), None)


REPORT_ORDER: Final = (*REFUSAL_ORDER, RELEASE_PENDING, HOLD_COPY)


@dataclass(frozen=True)
class WaitingExport:
    export_id: int
    created_at: float | None
    counts: tuple[tuple[str, int], ...]


def ordered(counts: Counter[str]) -> tuple[tuple[str, int], ...]:
    return tuple((reason, counts[reason]) for reason in REPORT_ORDER if counts[reason])


def waiting_report(opened: Session, person_id: int | None = None) -> list[WaitingExport]:
    found: list[WaitingExport] = []
    for export_id in waiting_exports(opened, person_id):
        counts = ordered(export_refusals(opened, export_id))
        if counts:
            found.append(WaitingExport(export_id, opened.get_one(Export, export_id).created_at, counts))
    return found


def report_totals(report: Iterable[WaitingExport]) -> tuple[tuple[str, int], ...]:
    totals: Counter[str] = Counter()
    for item in report:
        totals.update(dict(item.counts))
    return ordered(totals)


def release_status(opened: Session, person_id: int | None = None) -> list[str]:
    waiting = [f"  {reason}: {count}" for reason, count in report_totals(waiting_report(opened, person_id))]
    return ["Managed files waiting:", *(waiting or ["  none"])]


def waiting_exports(opened: Session, person_id: int | None = None) -> list[int]:
    done = select(ImportRun.export_id).where(ImportRun.status == "done").distinct()
    managed = select(ManagedImportIntent.export_id).where(ManagedImportIntent.kind == "import")
    has_files = (remaining_parts().where(ExportPart.export_id == Export.id).exists()
                 | remaining_held_copies().where(TakeoutEntry.export_id == Export.id).exists()
                 | review_holds().where(DedupeDecision.export_id == Export.id).exists())
    found = list(opened.execute(select(Export.id).where(Export.status == "imported", Export.id.in_(done), Export.id.in_(managed), has_files).order_by(Export.id)).scalars())
    if person_id is None:
        return found
    return [export_id for export_id in found if (owner := exports.owner_of(opened, opened.get_one(Export, export_id))) is not None and owner.id == person_id]


def close_legacy_alerts(opened: Session, now: float) -> int:
    return sum(alerts.close(opened, key, now) for key in LEGACY_ALERT_KEYS)

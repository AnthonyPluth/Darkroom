from __future__ import annotations

import contextlib
import dataclasses
import json
import math
import os
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Final, cast

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from darkroom import config, dates, monitoring
from darkroom.domain import accounts, backfill, events, immich_reconcile, same_shot, transfer_ledger
from darkroom.providers import immich
from darkroom.storage import db, paths, stored_settings
from darkroom.storage.models import (DedupeDecision, DuplicateRemoval, Export, ExportPart, ImmichAsset, ManagedAssetVersion, ManagedBackfillItem, ManagedEnrichmentGap,
                                     ManagedHoldResolution, ManagedImportReceipt, ManagedPixelSource, ManagedSameShotHold, MediaItem, Person, PixelCopy, ReviewItem,
                                     ThirdCopyCheck, ThirdCopyRemoval, TransferItem, known_contents, on_unraid)
from darkroom.storage.paths import Photos

DAY: Final = 86400.0
FOLDERS: Final = ("google-only", "originals/immich")
GROUP_MOST: Final = 4
CHECKS_PER_REMOVAL: Final = 10
LIVE_SECONDS: Final = backfill.LIVE_SECONDS
ON: Final = "on"
IMPORTED: Final = "imported"
FREED: Final = "freed"
VERIFIED: Final = "bytes_verified"
CUSTODY: Final[dict[str, str]] = {
    "other_bytes": "immich_other_bytes", "trashed": "immich_trashed", "offline": "immich_offline", "external": "immich_external",
    "other_owner": "immich_other_owner", "unavailable": "immich_missing",
}
REASONS: Final[dict[str, str]] = {
    "removal_off": "removal is off on the Settings page, or its stored switch cannot be read, so nothing is deleted",
    "managed_imports_off": "the person's Immich-managed imports are not on, so a later Takeout could still place beside the file",
    "no_immich_key": "the person's Immich user or key is missing or cannot be read, so Immich cannot be asked",
    "not_mapped": "the backfill has not mapped the file to a verified Immich asset",
    "version_not_verified": "the recorded Immich asset is not the person's own verified copy with these bytes",
    "covered_motion_video": "the file is part of a motion photo whose video is only covered by the still in Immich, never an asset of its own",
    "pair_unproven": "another half of its Live Photo or motion photo is not proven on both sides",
    "pair_too_large": "too many files look like halves of one Live Photo",
    "pair_link_differs": "Immich does not link the Live Photo's halves the way Darkroom recorded them",
    "google_unproven": "no unreversed automatic tier 1 or 2 match in a finished Takeout of an account serving the person shows Google Photos holds it",
    "too_recent": "a proof is younger than the minimum age on the Settings page",
    "pixel_copy_unplaced": "a Pixel copy of it is queued or placed and not yet confirmed and pruned",
    "pixel_copy_from_file": "a Pixel copy of it has no Immich source, so a re-queue would read this file",
    "duplicate_removal_pending": "a losing-copy removal involving it is pending",
    "review_open": "a review item still uses it (pending, or kept both and undoable)",
    "receipt_open": "an Immich receipt for it is not committed or is held",
    "hold_open": "a hold resolution or same-shot hold for it is still waiting",
    "enrichment_gap_open": "Immich's copy still lacks metadata that enrichment may need",
    "transfer_open": "a move of the photo to another person is planned or under way",
    "export_unfinished": "the export it came from is not imported",
    "export_zip_kept": "a part of the export it came from is not freed, and its proof may read this file",
    "sidecar_only_metadata": "an XMP sidecar beside it may hold the only copy of Google's metadata",
    "immich_unavailable": "Immich could not be read now",
    "immich_other_bytes": "Immich's asset holds other bytes",
    "immich_size_differs": "Immich reports another size, or none",
    "immich_trashed": "Immich's asset is in the trash",
    "immich_offline": "Immich's asset is offline",
    "immich_external": "Immich's asset is in an external library",
    "immich_other_owner": "Immich's asset belongs to someone else",
    "immich_missing": "Immich's asset is gone or cannot be read",
    "immich_user_changed": "the person's Immich user changed while the removal was under way",
    "file_missing": "the file is not at its name",
    "file_not_plain": "the file is a link, a folder, hard-linked or not a plain file, or a link is on the way",
    "file_changed": "the file on disk no longer has the SHA-1 and size that were proved",
    "not_checked": "not checked in this run (the run's limit was reached)",
    "folder_unavailable": "the folder could not be opened, so a recorded removal stays pending until it can be",
    "claim_kept": "a file set aside for a recorded removal could not be put back, so the removal stays pending",
}
FOUND_GONE: Final = "found_gone"
Readers = Callable[[Person], immich.ManagedReader]


class Refused(Exception):
    def __init__(self, reason: str, item_id: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.item_id = item_id


@dataclass(frozen=True)
class Planned:
    item_id: int
    asset_id: str
    folder: str
    tier: int


@dataclass
class Report:
    removed: int = 0
    gone: int = 0
    resumed: int = 0
    failed: int = 0
    candidates: int = 0
    planned: list[Planned] = field(default_factory=list)
    refused: Counter[str] = field(default_factory=Counter)

    def add(self, other: Report) -> None:
        self.removed += other.removed
        self.gone += other.gone
        self.resumed += other.resumed
        self.failed += other.failed
        self.candidates += other.candidates
        self.planned += other.planned
        self.refused.update(other.refused)


@dataclass
class Member:
    item: MediaItem
    version: ManagedAssetVersion
    google: DedupeDecision
    google_export: Export
    immich: dict[str, Any] = field(default_factory=dict)


def folder_of(person: Person, item: MediaItem) -> str | None:
    for folder in FOLDERS:
        if item.path.startswith(f"{person.slug}/{folder}/"):
            return folder
    return None


def library() -> Any:
    return or_(*(MediaItem.path.like(f"%/{folder}/%") for folder in FOLDERS))


def candidates(opened: Session, person: Person) -> list[int]:
    done = select(ThirdCopyRemoval.id).where(ThirdCopyRemoval.item_id == MediaItem.id, ThirdCopyRemoval.state.in_(("pending", "removed"))).exists()
    mapped = select(ManagedBackfillItem.id).where(ManagedBackfillItem.item_id == MediaItem.id, ManagedBackfillItem.person_id == person.id).exists()
    found = opened.execute(select(MediaItem.id, MediaItem.path).outerjoin(ThirdCopyCheck, ThirdCopyCheck.item_id == MediaItem.id)
                           .where(MediaItem.person_id == person.id, known_contents(), on_unraid(), library(), mapped, ~done)
                           .order_by(ThirdCopyCheck.checked_at.is_not(None), ThirdCopyCheck.checked_at, MediaItem.id)).all()
    return [item_id for item_id, path in found if any(path.startswith(f"{person.slug}/{folder}/") for folder in FOLDERS)]


def companions(item: MediaItem, other: MediaItem) -> bool:
    mine, theirs = backfill.keys(PurePosixPath(item.path)), backfill.keys(PurePosixPath(other.path))
    if mine is None or theirs is None or mine[0] == theirs[0]:
        return False
    if mine[1] & theirs[1]:
        return True
    return (item.captured_utc is not None and other.captured_utc is not None and math.isfinite(item.captured_utc) and math.isfinite(other.captured_utc)
            and abs(item.captured_utc - other.captured_utc) <= LIVE_SECONDS)


def beside(opened: Session, person: Person, item: MediaItem) -> list[MediaItem]:
    folder = str(PurePosixPath(item.path).parent)
    found = opened.scalars(select(MediaItem).where(MediaItem.person_id == person.id, MediaItem.id != item.id,
                                                   MediaItem.path.startswith(f"{folder}/", autoescape=True)).order_by(MediaItem.id)).all()
    return [other for other in found if str(PurePosixPath(other.path).parent) == folder]


def linked(opened: Session, person: Person, item: MediaItem) -> set[int]:
    found: set[int] = set()
    for row in opened.scalars(select(ImmichAsset).where(ImmichAsset.person_id == person.id, ImmichAsset.original_item_id == item.id)):
        partners = select(ImmichAsset.original_item_id).where(ImmichAsset.person_id == person.id, ImmichAsset.original_item_id.is_not(None),
                                                               or_(ImmichAsset.asset_id == row.linked_asset_id, ImmichAsset.linked_asset_id == row.asset_id))
        found.update(partner for partner in opened.scalars(partners) if partner is not None)
    for version in versions_of(opened, person, item):
        partners = (select(ManagedBackfillItem.item_id).join(ManagedAssetVersion, ManagedAssetVersion.id == ManagedBackfillItem.version_id)
                    .where(ManagedBackfillItem.person_id == person.id, or_(ManagedAssetVersion.asset_id == version.linked_video_asset_id,
                                                                            ManagedAssetVersion.linked_video_asset_id == version.asset_id)))
        found.update(opened.scalars(partners))
    for backfilled in opened.scalars(select(ManagedBackfillItem).where(or_(ManagedBackfillItem.item_id == item.id, ManagedBackfillItem.covered_by_item_id == item.id))):
        found.update(other for other in (backfilled.item_id, backfilled.covered_by_item_id) if other is not None)
    found.discard(item.id)
    return found


def versions_of(opened: Session, person: Person, item: MediaItem) -> list[ManagedAssetVersion]:
    return list(opened.scalars(select(ManagedAssetVersion).join(ManagedBackfillItem, ManagedBackfillItem.version_id == ManagedAssetVersion.id)
                               .where(ManagedBackfillItem.item_id == item.id, ManagedBackfillItem.person_id == person.id)))


def group_of(opened: Session, person: Person, item: MediaItem) -> list[MediaItem]:
    members = {item.id: item}
    waiting = [item]
    while waiting:
        current = waiting.pop()
        found = [other for other in beside(opened, person, current) if companions(current, other)]
        found += [other for other in (opened.get(MediaItem, partner) for partner in linked(opened, person, current)) if other is not None]
        for other in found:
            if other.id not in members:
                members[other.id] = other
                waiting.append(other)
        if len(members) > GROUP_MOST:
            raise Refused("pair_too_large", item.id)
    return [members[key] for key in sorted(members)]


def mapped_version(opened: Session, person: Person, item: MediaItem) -> ManagedAssetVersion:
    row = opened.scalars(select(ManagedBackfillItem).where(ManagedBackfillItem.item_id == item.id).execution_options(populate_existing=True)).one_or_none()
    if row is not None and row.outcome == backfill.COVERED:
        raise Refused("covered_motion_video", item.id)
    if row is None or row.person_id != person.id or row.outcome != "mapped" or row.version_id is None:
        raise Refused("not_mapped", item.id)
    version = opened.get(ManagedAssetVersion, row.version_id, populate_existing=True)
    if (version is None or version.person_id != person.id or version.owner_id != person.immich_user_id or version.state != VERIFIED
            or version.library_id is not None or version.sha1 != item.sha1 or version.bytes != item.bytes or not immich.is_canonical_id(version.asset_id)):
        raise Refused("version_not_verified", item.id)
    return version


def google_proof(opened: Session, person: Person, item: MediaItem) -> tuple[DedupeDecision, Export]:
    serving = accounts.accounts_serving(opened, person.id)
    query = (select(DedupeDecision, Export).join(Export, Export.id == DedupeDecision.export_id)
             .where(DedupeDecision.matched_item_id == item.id, DedupeDecision.person_id == person.id, DedupeDecision.reversed_at.is_(None),
                    DedupeDecision.decided_by == "auto", DedupeDecision.tier.in_(accounts.CONFIRMING_TIERS), DedupeDecision.account_id.in_(serving),
                    Export.status == IMPORTED, Export.account_id == DedupeDecision.account_id)
             .order_by(DedupeDecision.decided_at, DedupeDecision.id).execution_options(populate_existing=True))
    source = None if item.export_id is None else opened.get(Export, item.export_id, populate_existing=True)
    for decision, export in opened.execute(query).all():
        if item.source == "takeout" and (decision.tier != 1 or decision.export_id == item.export_id or not later(export, source)):
            continue
        return decision, export
    raise Refused("google_unproven", item.id)


def later(export: Export, source: Export | None) -> bool:
    if source is None or export.kind == "manual":
        return False
    confirming, placed = dates.instant_or_none(export.created_at), dates.instant_or_none(source.created_at)
    return confirming is not None and placed is not None and confirming > placed


def receipts_of(opened: Session, item: MediaItem) -> list[ManagedImportReceipt]:
    keys = (f"{same_shot.BACKFILL_KEY}{item.id}", f"{backfill.SOURCE}{item.id}")
    return list(opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.resource_key.in_(keys))
                               .execution_options(populate_existing=True)))


def dependency(opened: Session, person: Person, item: MediaItem, version: ManagedAssetVersion) -> str | None:
    copies = list(opened.scalars(select(PixelCopy).where(PixelCopy.item_id == item.id).execution_options(populate_existing=True)))
    if any(copy.state != "pruned" for copy in copies):
        return "pixel_copy_unplaced"
    sourced = set(opened.scalars(select(ManagedPixelSource.copy_id).where(ManagedPixelSource.item_id == item.id)))
    if any(copy.id not in sourced for copy in copies):
        return "pixel_copy_from_file"
    removal = select(DuplicateRemoval.id).where(DuplicateRemoval.state == "pending",
                                                or_(DuplicateRemoval.kept_item_id == item.id, DuplicateRemoval.removed_item_id == item.id))
    if opened.execute(removal.limit(1)).first() is not None:
        return "duplicate_removal_pending"
    review = (select(ReviewItem.id).join(DedupeDecision, DedupeDecision.id == ReviewItem.decision_id)
              .where(ReviewItem.status.in_(("pending", "kept_both")), or_(DedupeDecision.matched_item_id == item.id, DedupeDecision.takeout_item_id == item.id)))
    if opened.execute(review.limit(1)).first() is not None:
        return "review_open"
    receipts = receipts_of(opened, item)
    backfilled = opened.scalars(select(ManagedBackfillItem.receipt_id).where(ManagedBackfillItem.item_id == item.id)).one_or_none()
    if backfilled is not None and backfilled not in {receipt.id for receipt in receipts}:
        receipt = opened.get(ManagedImportReceipt, backfilled, populate_existing=True)
        receipts += [] if receipt is None else [receipt]
    if any(receipt.state != "committed" or receipt.metadata_hold is not None for receipt in receipts):
        return "receipt_open"
    ids = [receipt.id for receipt in receipts]
    if ids and (opened.execute(select(ManagedHoldResolution.id).where(ManagedHoldResolution.receipt_id.in_(ids), ManagedHoldResolution.state == "recorded").limit(1)).first()
                or opened.execute(select(ManagedSameShotHold.id).where(ManagedSameShotHold.receipt_id.in_(ids), ManagedSameShotHold.status == "pending").limit(1)).first()):
        return "hold_open"
    gap = select(ManagedEnrichmentGap.id).where(ManagedEnrichmentGap.person_id == person.id, ManagedEnrichmentGap.asset_id == version.asset_id,
                                                ManagedEnrichmentGap.filled_at.is_(None))
    if opened.execute(gap.limit(1)).first() is not None:
        return "enrichment_gap_open"
    moving = select(TransferItem.id).where(TransferItem.source_person_id == person.id, or_(TransferItem.source_asset_id == version.asset_id,
                                                                                         TransferItem.video_asset_id == version.asset_id,
                                                                                         TransferItem.source_sha1 == item.sha1, TransferItem.video_sha1 == item.sha1))
    if opened.execute(moving.limit(1)).first() is not None or transfer_ledger.transferred(opened, person.id, item.sha1):
        return "transfer_open"
    if item.export_id is not None:
        export = opened.get(Export, item.export_id, populate_existing=True)
        if export is None or export.status != IMPORTED:
            return "export_unfinished"
        kept = select(ExportPart.id).where(ExportPart.export_id == export.id, or_(ExportPart.free_state.is_(None), ExportPart.free_state != FREED))
        if opened.execute(kept.limit(1)).first() is not None:
            return "export_zip_kept"
    elif item.source == "takeout":
        return "export_unfinished"
    return None


def database_refusal(opened: Session, person: Person, settings: config.Settings, group: list[MediaItem], now: float) -> list[Member]:
    members: list[Member] = []
    for listed in group:
        item = opened.get(MediaItem, listed.id, populate_existing=True)
        if item is None or item.person_id != person.id or item.path != listed.path or item.sha1 != listed.sha1 or item.bytes != listed.bytes:
            raise Refused("file_changed", listed.id)
        if folder_of(person, item) is None or item.sha1 == "" or item.bytes <= 0:
            raise Refused("file_not_plain", item.id)
        version = mapped_version(opened, person, item)
        decision, export = google_proof(opened, person, item)
        reason = dependency(opened, person, item, version)
        if reason is not None:
            raise Refused(reason, item.id)
        proved = max(decision.decided_at, version.bytes_verified_at or version.seen_at)
        if now - proved < config.third_copy_min_age_days(settings) * DAY:
            raise Refused("too_recent", item.id)
        members.append(Member(item, version, decision, export))
    videos = {member.version.asset_id for member in members if member.version.kind == "VIDEO"}
    for member in members:
        wanted = member.version.linked_video_asset_id
        if len(members) > 1 and member.version.kind == "IMAGE" and wanted is not None and videos and wanted not in videos:
            raise Refused("pair_link_differs", member.item.id)
    return members


def immich_refusal(reader: immich.ManagedReader, members: list[Member]) -> None:
    for member in members:
        try:
            found = reader.verify_stored(member.version.asset_id, member.item.sha1, member.item.bytes)
        except immich.NotCustody as error:
            raise Refused(CUSTODY.get(error.kind, "immich_missing"), member.item.id) from None
        except (immich.ChecksumMismatch, immich.SizeNotReported):
            raise Refused("immich_size_differs", member.item.id) from None
        except immich.NotVisible:
            raise Refused("immich_missing", member.item.id) from None
        except immich.ImmichFailed as error:
            raise Refused("immich_missing" if error.status in (400, 404) else "immich_unavailable", member.item.id) from None
        if found.get("type") != member.version.kind:
            raise Refused("version_not_verified", member.item.id)
        member.immich = {"asset_id": member.version.asset_id, "owner_id": member.version.owner_id, "type": found.get("type"),
                         "live_video_id": found.get("livePhotoVideoId"), "sha1": member.item.sha1, "bytes": member.item.bytes}
    videos = {member.version.asset_id for member in members if member.version.kind == "VIDEO"}
    for member in members:
        if len(members) > 1 and member.version.kind == "IMAGE" and videos and member.immich["live_video_id"] not in videos:
            raise Refused("pair_link_differs", member.item.id)


def disk_refusal(photos: Photos, person: Person, members: list[Member]) -> None:
    for member in members:
        try:
            found = paths.third_copy_contents(photos, person.slug, member.item.path)
            sidecar = paths.third_copy_sidecar(photos, person.slug, member.item.path)
        except (paths.NotAThirdCopy, paths.OutsideRoot):
            raise Refused("file_not_plain", member.item.id) from None
        except OSError:
            raise Refused("file_missing", member.item.id) from None
        if found is None:
            raise Refused("file_missing", member.item.id)
        if found != (member.item.sha1, member.item.bytes):
            raise Refused("file_changed", member.item.id)
        if sidecar and member.item.sidecar_json is None:
            raise Refused("sidecar_only_metadata", member.item.id)


def check(opened: Session, settings: config.Settings, photos: Photos, person: Person, reader: immich.ManagedReader, group: list[MediaItem], now: float,
          on_disk: set[int] | None = None) -> list[Member]:
    members = database_refusal(opened, person, settings, group, now)
    immich_refusal(reader, members)
    disk_refusal(photos, person, [member for member in members if on_disk is None or member.item.id in on_disk])
    return members


def google_evidence(member: Member) -> str:
    decision = member.google
    return json.dumps({"decision_id": decision.id, "export_id": decision.export_id, "account_id": decision.account_id, "tier": decision.tier,
                       "decided_at": decision.decided_at, "export_status": member.google_export.status}, sort_keys=True)


def group_key(members: Sequence[Member]) -> str:
    return "+".join(str(member.item.id) for member in members)


def record(opened: Session, person: Person, members: list[Member], now: float) -> list[ThirdCopyRemoval]:
    key = group_key(members)
    rows = [ThirdCopyRemoval(person_id=person.id, item_id=member.item.id, group_key=key, path=member.item.path, sha1=member.item.sha1, bytes=member.item.bytes,
                             version_id=member.version.id, owner_id=member.version.owner_id, asset_id=member.version.asset_id,
                             immich_evidence=json.dumps(member.immich, sort_keys=True), google_decision_id=member.google.id, google_tier=member.google.tier,
                             google_evidence=google_evidence(member), state="pending", created_at=now) for member in members]
    opened.add_all(rows)
    opened.flush()
    return rows


def stored_now(opened: Session, settings: config.Settings) -> config.Settings:
    values = stored_settings.tunable_values(stored_settings.stored_tunables(opened))
    return dataclasses.replace(settings, third_copy_removal=values["third_copy_removal"] is True, third_copy_min_age_days=cast(int, values["third_copy_min_age_days"]))


def lock(opened: Session, person: Person) -> None:
    opened.commit()
    db.write_lock(opened)
    opened.execute(update(Person).where(Person.id == person.id).values(id=Person.id))
    opened.refresh(person)


def still_proved(members: list[Member], rows: list[ThirdCopyRemoval]) -> bool:
    found = {member.item.id: member for member in members}
    for row in rows:
        member = found.get(row.item_id) if row.item_id is not None else None
        if (member is None or (member.item.path, member.item.sha1, member.item.bytes) != (row.path, row.sha1, row.bytes)
                or (member.version.id, member.version.asset_id) != (row.version_id, row.asset_id) or member.google.id != row.google_decision_id):
            return False
    return True


def note_checked(opened: Session, person: Person, group: list[MediaItem], reason: str | None, now: float) -> None:
    for item in group:
        found = opened.get(ThirdCopyCheck, item.id)
        if found is None:
            opened.add(ThirdCopyCheck(item_id=item.id, person_id=person.id, checked_at=now, reason=reason))
        else:
            found.checked_at, found.reason = now, reason
    opened.commit()


def restored(photos: Photos, person: Person, row: ThirdCopyRemoval) -> bool:
    try:
        return paths.restore_third_copy(photos, person.slug, row.path, row.sha1)
    except (paths.NotAThirdCopy, paths.OutsideRoot, OSError):
        return False


def refuse_rows(opened: Session, photos: Photos, person: Person, rows: list[ThirdCopyRemoval], reason: str, now: float, report: Report) -> None:
    refused = 0
    for row in rows:
        if not restored(photos, person, row):
            report.refused["claim_kept"] += 1
            continue
        row.state, row.reason = "refused", reason
        report.refused[reason] += 1
        refused += 1
    if refused:
        events.record(opened, now, "third_copy_refused", person.slug, f"{refused} file(s): {reason}")
    opened.commit()


def claim(opened: Session, photos: Photos, person: Person, rows: list[ThirdCopyRemoval], now: float,
          report: Report) -> list[tuple[ThirdCopyRemoval, os.stat_result]] | None:
    claimed: list[tuple[ThirdCopyRemoval, os.stat_result]] = []
    try:
        for row in rows:
            found = paths.claim_third_copy(photos, person.slug, row.path, row.sha1, row.bytes)
            if found is None:
                refuse_rows(opened, photos, person, rows, "file_missing", now, report)
                return None
            claimed.append((row, found))
    except (paths.NotAThirdCopy, paths.OutsideRoot):
        refuse_rows(opened, photos, person, rows, "file_changed", now, report)
        return None
    except OSError as error:
        for row in rows:
            restored(photos, person, row)
        report.failed += len(rows)
        events.record(opened, now, "third_copy_failed", person.slug, f"{len(rows)} file(s): {type(error).__name__}")
        opened.commit()
        return None
    return claimed


def remove(opened: Session, settings: config.Settings, photos: Photos, person: Person, reader: immich.ManagedReader, rows: list[ThirdCopyRemoval],
           group: list[MediaItem], now: float, report: Report) -> None:
    claimed = claim(opened, photos, person, rows, now, report)
    if claimed is None:
        return
    try:
        immich_refusal(reader, database_refusal(opened, person, settings, group, now))
        lock(opened, person)
        current = stored_now(opened, settings)
        if current.third_copy_removal is not True:
            raise Refused("removal_off")
        if person.immich_user_id != reader.owner_id:
            raise Refused("immich_user_changed")
        members = database_refusal(opened, person, current, group, now)
        if not still_proved(members, rows):
            raise Refused("file_changed")
        immich_refusal(reader, members)
        if not still_pending(opened, rows):
            raise Refused("file_changed")
    except Refused as refused:
        opened.rollback()
        refuse_rows(opened, photos, person, rows, refused.reason, now, report)
        return
    removed = []
    for row, found in claimed:
        item = None if row.item_id is None else opened.get(MediaItem, row.item_id)
        try:
            paths.drop_third_copy(photos, person.slug, row.path, row.sha1, found, item is not None and item.sidecar_json is not None)
        except (paths.NotAThirdCopy, paths.OutsideRoot, OSError) as error:
            report.failed += 1
            events.record(opened, now, "third_copy_failed", person.slug, f"one file: {type(error).__name__}")
            continue
        row.state, row.removed_at = "removed", now
        report.removed += 1
        removed.append(row)
        events.record(opened, now, "third_copy_removed", person.slug, f"{folder_kind(row.path)} copy, Google tier {row.google_tier}")
    opened.commit()
    for row in removed:
        monitoring.log("third copy removed", removal=row.id, tier=row.google_tier)


def folder_kind(path: str) -> str:
    parts = path.split("/")
    return "google-only" if parts[1:2] == ["google-only"] else "/".join(parts[1:3])


@dataclass
class Budget:
    removals: int | None
    checks: int | None

    def spend(self, removed: int) -> None:
        if self.removals is not None:
            self.removals -= removed

    def can_check(self) -> bool:
        return (self.checks is None or self.checks > 0) and (self.removals is None or self.removals > 0)

    def check(self) -> None:
        if self.checks is not None:
            self.checks -= 1


def finish_pending(opened: Session, settings: config.Settings, photos: Photos, person: Person, reader: immich.ManagedReader | None, now: float,
                   report: Report, budget: Budget) -> None:
    pending = list(opened.scalars(select(ThirdCopyRemoval).where(ThirdCopyRemoval.person_id == person.id, ThirdCopyRemoval.state == "pending")
                                  .order_by(ThirdCopyRemoval.id)))
    groups: dict[str, list[ThirdCopyRemoval]] = {}
    for row in pending:
        groups.setdefault(row.group_key, []).append(row)
    for rows in groups.values():
        if report.refused["removal_off"]:
            return
        if budget.removals is not None and len(rows) > budget.removals:
            report.refused["not_checked"] += len(rows)
            continue
        before = report.removed
        report.resumed += len(rows)
        resume(opened, settings, photos, person, reader, rows, now, report)
        budget.spend(report.removed - before)


def still_pending(opened: Session, rows: list[ThirdCopyRemoval]) -> bool:
    return all(opened.get(ThirdCopyRemoval, row.id, populate_existing=True) is not None and row.state == "pending" for row in rows)


def resume(opened: Session, settings: config.Settings, photos: Photos, person: Person, reader: immich.ManagedReader | None, rows: list[ThirdCopyRemoval],
           now: float, report: Report) -> None:
    states = []
    for row in rows:
        try:
            states.append(paths.third_copy_state(photos, person.slug, row.path, row.sha1))
        except (paths.NotAThirdCopy, paths.OutsideRoot, OSError):
            report.refused["folder_unavailable"] += len(rows)
            return
    present = [row for row, (at_name, claimed, _) in zip(rows, states, strict=True) if at_name or claimed]
    if len(present) < len(rows):
        lock(opened, person)
        if stored_now(opened, settings).third_copy_removal is not True:
            opened.rollback()
            report.refused["removal_off"] += len(rows) - len(present)
            if present:
                refuse_rows(opened, photos, person, present, "removal_off", now, report)
            return
        if not still_pending(opened, rows):
            opened.rollback()
            return
    for row, (at_name, claimed, sidecar_aside) in zip(rows, states, strict=True):
        if at_name or claimed:
            continue
        item = None if row.item_id is None else opened.get(MediaItem, row.item_id)
        with contextlib.suppress(paths.NotAThirdCopy, paths.OutsideRoot, OSError):
            paths.drop_third_copy(photos, person.slug, row.path, row.sha1, None, item is not None and item.sidecar_json is not None)
        row.state, row.removed_at = "removed", now
        if sidecar_aside:
            report.removed += 1
            events.record(opened, now, "third_copy_removed", person.slug, f"{folder_kind(row.path)} copy, Google tier {row.google_tier}, finished after a restart")
        else:
            row.reason = FOUND_GONE
            report.gone += 1
            events.record(opened, now, "third_copy_found_gone", person.slug,
                          f"{folder_kind(row.path)} copy, Google tier {row.google_tier}: not at its name or set aside after a restart, so Darkroom may not have deleted it")
    opened.commit()
    if not present:
        return
    if not all(restored(photos, person, row) for row in present):
        report.refused["claim_kept"] += len(present)
        return
    items = [opened.get(MediaItem, row.item_id) for row in rows if row.item_id is not None]
    group = [item for item in items if item is not None]
    if reader is None or len(group) != len(rows):
        refuse_rows(opened, photos, person, present, "no_immich_key" if reader is None else "file_changed", now, report)
        return
    try:
        members = check(opened, settings, photos, person, reader, group, now, {row.item_id for row in present if row.item_id is not None})
        if not still_proved(members, rows):
            raise Refused("file_changed")
    except Refused as refused:
        refuse_rows(opened, photos, person, present, refused.reason, now, report)
        return
    remove(opened, settings, photos, person, reader, present, group, now, report)


def put_back(opened: Session, photos: Photos, person: Person, now: float, report: Report) -> None:
    pending = opened.scalars(select(ThirdCopyRemoval).where(ThirdCopyRemoval.person_id == person.id, ThirdCopyRemoval.state == "pending")
                             .order_by(ThirdCopyRemoval.id))
    held = []
    for row in list(pending):
        try:
            at_name, claimed, _ = paths.third_copy_state(photos, person.slug, row.path, row.sha1)
        except (paths.NotAThirdCopy, paths.OutsideRoot, OSError):
            report.refused["folder_unavailable"] += 1
            continue
        if at_name or claimed:
            held.append(row)
    if held:
        refuse_rows(opened, photos, person, held, "removal_off", now, report)


def reader_for(settings: config.Settings) -> Readers:
    def build(person: Person) -> immich.ManagedReader:
        key = immich_reconcile.person_key(settings, person)
        return immich.ManagedReader(immich.Client.at(settings), key, str(person.immich_user_id), access="read_or_import")
    return build


def person_reader(settings: config.Settings, person: Person, readers: Readers) -> immich.ManagedReader | None:
    if not immich.is_canonical_id(person.immich_user_id):
        return None
    try:
        reader = readers(person)
        reader.check_access()
    except (immich_reconcile.NotReady, immich.ImmichFailed):
        return None
    return reader


def budget_for(settings: config.Settings, dry_run: bool, checks: int | None) -> Budget:
    if dry_run:
        return Budget(None, checks)
    cap = config.third_copy_per_run(settings)
    return Budget(cap, cap * CHECKS_PER_REMOVAL if checks is None else checks)


def run_person(opened: Session, settings: config.Settings, photos: Photos, person: Person, now: float, readers: Readers, dry_run: bool,
               checks: int | None = None, budget: Budget | None = None) -> Report:
    report = Report()
    if not dry_run and not (settings.third_copy_removal and stored_now(opened, settings).third_copy_removal is True):
        report.refused["removal_off"] += len(candidates(opened, person))
        put_back(opened, photos, person, now, report)
        return report
    budget = budget or budget_for(settings, dry_run, checks)
    reader = person_reader(settings, person, readers)
    if not dry_run:
        finish_pending(opened, settings, photos, person, reader, now, report, budget)
        if report.refused["removal_off"]:
            put_back(opened, photos, person, now, report)
            return report
    waiting = candidates(opened, person)
    report.candidates = len(waiting)
    if person.managed_imports != ON:
        report.refused["managed_imports_off"] += len(waiting)
        return report
    if reader is None:
        report.refused["no_immich_key"] += len(waiting)
        return report
    seen: set[int] = set()
    for position, item_id in enumerate(waiting):
        if item_id in seen:
            continue
        if not budget.can_check():
            report.refused["not_checked"] += sum(1 for left in waiting[position:] if left not in seen)
            break
        item = opened.get(MediaItem, item_id)
        if item is None:
            continue
        budget.check()
        before = report.removed
        seen.update(attempt(opened, settings, photos, person, reader, item, now, dry_run, report, budget.removals))
        budget.spend(report.removed - before)
        if report.refused["removal_off"]:
            report.refused["removal_off"] += sum(1 for left in waiting[position + 1:] if left not in seen)
            break
    opened.rollback()
    return report


def attempt(opened: Session, settings: config.Settings, photos: Photos, person: Person, reader: immich.ManagedReader, item: MediaItem, now: float, dry_run: bool,
            report: Report, room: int | None = None) -> set[int]:
    try:
        group = group_of(opened, person, item)
    except Refused as refused:
        report.refused[refused.reason] += 1
        if not dry_run:
            note_checked(opened, person, [item], refused.reason, now)
        return {item.id}
    ids = {member.id for member in group}
    if room is not None and len(group) > room:
        report.refused["not_checked"] += len(group)
        return ids
    try:
        members = check(opened, settings, photos, person, reader, group, now)
    except Refused as refused:
        count(report, group, refused)
        if not dry_run:
            opened.rollback()
            note_checked(opened, person, group, refused.reason, now)
        return ids
    if dry_run:
        report.planned += [Planned(member.item.id, member.version.asset_id, folder_kind(member.item.path), member.google.tier) for member in members]
        return ids
    rows = record(opened, person, members, now)
    note_checked(opened, person, group, None, now)
    remove(opened, settings, photos, person, reader, rows, group, now, report)
    return ids


def count(report: Report, group: list[MediaItem], refused: Refused) -> None:
    for member in group:
        report.refused[refused.reason if member.id == refused.item_id or refused.item_id is None else "pair_unproven"] += 1


def run_all(opened: Session, settings: config.Settings, photos: Photos, now: float, readers: Readers | None = None, dry_run: bool = False,
            slug: str | None = None, checks: int | None = None) -> Report:
    report = Report()
    readers = readers or reader_for(settings)
    budget = budget_for(settings, dry_run, checks)
    last = select(func.max(ThirdCopyCheck.checked_at)).where(ThirdCopyCheck.person_id == Person.id).scalar_subquery()
    query = select(Person).order_by(last.is_not(None), last, Person.id)
    if slug is not None:
        query = query.where(Person.slug == slug)
    for person in list(opened.scalars(query)):
        report.add(run_person(opened, settings, photos, person, now, readers, dry_run, budget=budget))
    return report


def status_lines(opened: Session, settings: config.Settings) -> list[str]:
    counted = Counter(opened.scalars(select(ThirdCopyRemoval.state)))
    gone = opened.scalar(select(func.count(ThirdCopyRemoval.id)).where(ThirdCopyRemoval.state == "removed", ThirdCopyRemoval.reason == FOUND_GONE)) or 0
    switch = "on" if settings.third_copy_removal else "off (turn it on on the Settings page)"
    return [f"third-copy removal: {switch}", f"minimum age of both proofs: {config.third_copy_min_age_days(settings)} days",
            f"most files removed per run: {config.third_copy_per_run(settings)}",
            f"recorded: {counted['removed']} removed (of which {gone} found gone after a restart), {counted['pending']} pending, {counted['refused']} refused at removal time"]


def report_lines(report: Report, dry_run: bool) -> list[str]:
    lines = [f"files in the library folders still to consider: {report.candidates}"]
    if dry_run:
        lines.append(f"would remove: {len(report.planned)}")
        lines += [f"  item {planned.item_id} ({planned.folder}): Immich asset {planned.asset_id}, Google tier {planned.tier}" for planned in report.planned]
    else:
        lines.append(f"removed: {report.removed}, found gone after a restart: {report.gone}, failed: {report.failed}, recorded removals taken up again: {report.resumed}")
    lines.append(f"kept: {sum(report.refused.values())}")
    lines += [f"  {count} kept: {REASONS[reason]}" for reason, count in sorted(report.refused.items())]
    return lines

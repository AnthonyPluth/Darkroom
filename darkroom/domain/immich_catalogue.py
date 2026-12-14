from __future__ import annotations

import json
import re
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Final, Literal, get_args

from sqlalchemy import ColumnElement, and_, exists, func, or_, select
from sqlalchemy.orm import Session

from darkroom import config, monitoring
from darkroom.domain import backfill, immich_reconcile, index, media, pixel_folder, pixel_source, transfer_ledger
from darkroom.providers import immich
from darkroom.storage import db, paths
from darkroom.storage.models import UNKNOWN_SHA1, DuplicateRemoval, ImmichAsset, ManagedAssetVersion, MediaItem, Person, PixelCopy, PixelPerson

FOLDER: Final = pixel_source.CATALOGUE_FOLDER
SUFFIX: Final = re.compile(r"\.[a-z0-9]{1,10}")
SAFE_ID: Final = re.compile(r"[A-Za-z0-9_-]{1,64}")
CATALOGED: Final = "cataloged"
KINDS: Final = ("IMAGE", "VIDEO")
SWEEP_CAP: Final = 500
SWEEP_SECONDS: Final = 300.0
RECHECK_SECONDS: Final = 24 * 3600.0
Refusal = Literal["transferred", "not_an_original", "other_bytes", "not_custody", "changed", "immich_unavailable", "version_unusable", "removal_pending",
                  "not_managed", "pixel_skipped"]
REFUSALS: Final[tuple[str, ...]] = get_args(Refusal)
READ_AGAIN_LATER: Final = ("not_an_original", "other_bytes", "not_custody", "changed")


class NotReadNow(immich_reconcile.CopyMismatch):
    pass


class Unreachable(RuntimeError):
    pass


def clock() -> float:
    return time.monotonic()


@dataclass
class Sweep:
    queued: int = 0
    held_back: int = 0
    already: int = 0
    waiting: int = 0
    refused: Counter[str] = field(default_factory=Counter)


def served_by_every_pixel(person_id: int) -> ColumnElement[bool]:
    copy = select(PixelCopy.id).where(PixelCopy.pixel_id == PixelPerson.pixel_id, PixelCopy.item_id == ImmichAsset.original_item_id).correlate(PixelPerson, ImmichAsset)
    missing = select(PixelPerson.pixel_id).where(PixelPerson.person_id == person_id, ~copy.exists()).correlate(ImmichAsset)
    return ~missing.exists()


def held_in_immich(person_id: int) -> tuple[ColumnElement[bool], ...]:
    return ImmichAsset.person_id == person_id, ImmichAsset.status.in_((CATALOGED, "stored")), ImmichAsset.original_item_id.is_not(None)


@dataclass(frozen=True)
class Original:
    sha1: str
    size: int
    print_: media.Fingerprint | None


class CatalogueRun(immich_reconcile.Run):
    done = ("stored", CATALOGED)
    retried = ("waiting", "failed")
    backoff = 3600.0

    def __init__(self, opened: Session, settings: config.Settings, person: Person, client: immich.Client, key: str, queue: immich_reconcile.PixelQueue, now: float,
                 read: index.Reader) -> None:
        super().__init__(opened, settings, person, client, key, queue, now, read)
        self.settings = settings
        self.reader = immich.ManagedReader(client, key, str(person.immich_user_id), access="read_or_import")
        self.arrived: set[str] = set()
        self.sweep = Sweep()
        paths.clear_catalogue_scratch(settings.data_dir, person.slug)

    def suffix_of(self, half: immich.Asset) -> str:
        suffix = PurePath(half.file_name).suffix.lower()
        return suffix if SUFFIX.fullmatch(suffix) else ""

    def read_original(self, half: immich.Asset) -> Original:
        root = paths.open_catalogue_scratch(self.settings.data_dir, self.person.slug)
        with tempfile.TemporaryDirectory(prefix="run-", dir=root) as folder:
            target = Path(folder) / f"original{self.suffix_of(half)}"
            with target.open("wb") as handle:
                for chunk in self.reader.original_chunks(half.id, half.sha1):
                    handle.write(chunk)
            tags = index.read_all(self.read, [target])
            if target in tags.deferred:
                raise NotReadNow("the original's metadata could not be read now")
            try:
                found = media.fingerprint(target, index.usable(tags.found.get(target)))
            except media.UNDECODABLE:
                digest, size = media.sha1_of(target)
                return Original(digest, size, None)
            return Original(found.sha1, found.bytes, found)

    def path_of(self, half: immich.Asset) -> str:
        if not SAFE_ID.fullmatch(half.id):
            raise immich_reconcile.CopyMismatch("the Immich asset has no id Darkroom can record")
        return f"{self.person.slug}/{FOLDER}/{half.id}{self.suffix_of(half)}"

    def item_of(self, half: immich.Asset, original: Original) -> MediaItem:
        path = self.path_of(half)
        query = select(MediaItem).where(MediaItem.person_id == self.person.id, MediaItem.path == path).execution_options(populate_existing=True)
        found = self.opened.execute(query).scalar_one_or_none()
        if found is None:
            found = MediaItem(person_id=self.person.id, source="phone", path=path, sha1=half.sha1, bytes=original.size, indexed_at=self.now)
            if original.print_ is not None:
                index.apply(found, original.print_, 0.0, self.now)
                found.mtime = None
            self.opened.add(found)
            self.opened.flush()
        elif (found.sha1, found.bytes) != (half.sha1, original.size):
            raise immich_reconcile.CopyMismatch("the catalogued item holds other bytes than the Immich asset")
        if found.immich_taken_utc is None:
            found.immich_taken_utc = half.taken
        return found

    def snapshot(self, asset: immich.Asset) -> str:
        return json.dumps({"origin": "phone", "live_video_id": asset.live_video_id} if asset.live_video_id else {"origin": "phone"}, sort_keys=True)

    def keep(self, asset: immich.Asset, halves: list[tuple[immich.Asset, str, str | None]]) -> None:
        snapshot = self.snapshot(asset)
        try:
            originals = [None if self.present(half.sha1) is not None else self.read_original(half) for half, _, _ in halves]
            db.write_lock(self.opened)
            for (half, kind, linked), original in zip(halves, originals, strict=True):
                real = self.present(half.sha1, fresh=True)
                if real is not None:
                    self.mark(half, kind, "stored", linked).original_item_id = real.id
                    self.arrived.add(half.id)
                    self.report.stored += 1
                    self.report.already_there += 1
                    continue
                if half.kind not in KINDS:
                    raise immich_reconcile.CopyMismatch("the Immich asset is neither a photo nor a video")
                if original is None:
                    raise immich_reconcile.CopyMismatch("the original this asset matched is gone")
                item = self.item_of(half, original)
                version = backfill.version_of(self.opened, self.person, half.id, half.sha1, original.size, half.kind, half.live_video_id, snapshot, self.now)
                backfill.origin(self.opened, version, "phone", item, None, self.now)
                self.mark(half, kind, CATALOGED, linked).original_item_id = item.id
                self.arrived.add(half.id)
                self.report.cataloged += 1
        except (immich.ImmichFailed, immich_reconcile.CopyMismatch, OSError) as error:
            if isinstance(error, immich.ImmichFailed) and error.status in (401, 403):
                raise
            self.opened.rollback()
            self.fail(asset, "photo", type(error).__name__)
            return
        self.opened.commit()

    def version_for(self, row: ImmichAsset, item: MediaItem) -> ManagedAssetVersion | None:
        return self.opened.execute(select(ManagedAssetVersion).where(
            ManagedAssetVersion.person_id == self.person.id, ManagedAssetVersion.owner_id == str(self.person.immich_user_id),
            ManagedAssetVersion.asset_id == row.asset_id, ManagedAssetVersion.sha1 == item.sha1)
            .execution_options(populate_existing=True)).scalar_one_or_none()

    def an_original(self, item: MediaItem) -> bool:
        slug = self.person.slug
        return (item.person_id == self.person.id and item.source == "phone" and item.sha1 != UNKNOWN_SHA1 and item.bytes > 0
                and (item.path.startswith(f"{slug}/originals/") or item.path.startswith(f"{slug}/{FOLDER}/")))

    def prove(self, row: ImmichAsset, item: MediaItem) -> ManagedAssetVersion | Refusal:
        if not self.an_original(item):
            return "not_an_original"
        if item.sha1 != row.sha1:
            return "other_bytes"
        if not immich.is_canonical_id(row.asset_id):
            return "not_custody"
        asset_id, sha1, size, item_id = row.asset_id, item.sha1, item.bytes, item.id
        self.opened.commit()
        try:
            asset = self.reader.get_asset(asset_id)
            if asset.sha1 != sha1:
                return "other_bytes"
            self.reader.verify_original(asset_id, sha1, size)
        except (immich.NotCustody, immich.NotVisible):
            return "not_custody"
        except immich.ChecksumMismatch:
            return "changed"
        except immich.ImmichFailed as error:
            if error.status == 404:
                return "not_custody"
            raise Unreachable("Immich could not be read") from None
        db.write_lock(self.opened)
        current = self.opened.get(MediaItem, item_id, populate_existing=True)
        if current is None or (current.sha1, current.bytes) != (sha1, size) or not self.an_original(current):
            return "other_bytes"
        try:
            version = backfill.version_of(self.opened, self.person, asset_id, sha1, size, asset.kind, asset.live_video_id, self.snapshot(asset), self.now)
        except immich.NotCustody:
            self.opened.rollback()
            return "not_custody"
        backfill.origin(self.opened, version, "phone", current, None, self.now)
        return version

    def unserved(self, item_id: int) -> bool:
        return self.opened.execute(select(PixelPerson.pixel_id).where(
            PixelPerson.person_id == self.person.id, ~exists().where(PixelCopy.pixel_id == PixelPerson.pixel_id, PixelCopy.item_id == item_id))
            .limit(1)).first() is not None

    def refusal_of_queue(self, item_id: int) -> Refusal:
        pending = self.opened.execute(select(DuplicateRemoval.id).where(DuplicateRemoval.removed_item_id == item_id, DuplicateRemoval.state == "pending")
                                      .limit(1)).first()
        return "removal_pending" if pending is not None else "not_managed"

    def attempt(self, row: ImmichAsset) -> int | Refusal:
        item = None if row.original_item_id is None else self.opened.get(MediaItem, row.original_item_id, populate_existing=True)
        if item is None:
            return "not_an_original"
        if transfer_ledger.transferred(self.opened, self.person.id, row.sha1):
            return "transferred"
        version = self.version_for(row, item)
        if version is None:
            found = self.prove(row, item)
            if isinstance(found, str):
                return found
            version = found
            if row.asset_id not in self.arrived:
                row.pixel_proved_at = self.now
            self.opened.commit()
        elif not pixel_source.usable(self.opened, version, self.person.id, item.sha1, item.bytes):
            return "version_unusable"
        item_id = item.id
        try:
            queued = pixel_folder.queue_managed(self.opened, item, version.id, self.now, always_send=False if row.pixel_proved_at is not None else None)
        except pixel_source.NotManaged:
            self.opened.rollback()
            return self.refusal_of_queue(item_id)
        if self.unserved(item_id):
            self.opened.commit()
            return "pixel_skipped"
        return queued

    def queue_row(self, row: ImmichAsset) -> None:
        row_id = row.id
        try:
            outcome = self.attempt(row)
        except Unreachable:
            self.opened.rollback()
            self.refuse(row_id, "immich_unavailable")
            raise
        if isinstance(outcome, str):
            self.refuse(row_id, outcome)
            return
        row.queued_at, row.pixel_refusal, row.pixel_checked_at = self.now, None, self.now
        self.report.queued += outcome
        if outcome:
            self.sweep.queued += 1
        else:
            self.sweep.held_back += 1
        self.opened.commit()

    def refuse(self, row_id: int, reason: Refusal) -> None:
        self.opened.rollback()
        db.write_lock(self.opened)
        current = self.opened.get(ImmichAsset, row_id, populate_existing=True)
        if current is not None:
            current.pixel_refusal, current.pixel_checked_at = reason, self.now
        self.opened.commit()

    def candidates(self) -> list[int]:
        due = or_(ImmichAsset.pixel_refusal.is_(None), ImmichAsset.pixel_refusal.not_in(READ_AGAIN_LATER), ImmichAsset.pixel_checked_at <= self.now - RECHECK_SECONDS)
        return list(self.opened.execute(
            select(ImmichAsset.id).where(*held_in_immich(self.person.id), ~served_by_every_pixel(self.person.id),
                                         ImmichAsset.pixel_refusal.is_(None) if self.fresh_only else due)
            .order_by(ImmichAsset.pixel_checked_at.is_not(None), ImmichAsset.pixel_checked_at, ImmichAsset.id)
        ).scalars())

    def settle(self) -> None:
        self.sweep = Sweep()
        self.opened.commit()
        served = select(func.count(ImmichAsset.id)).where(*held_in_immich(self.person.id), served_by_every_pixel(self.person.id))
        self.sweep.already = int(self.opened.execute(served).scalar_one())
        waiting = self.candidates()
        started = clock()
        for position, row_id in enumerate(waiting):
            if position >= SWEEP_CAP or clock() - started >= SWEEP_SECONDS:
                self.sweep.waiting = len(waiting) - position
                self.report.sweep_unfinished = self.sweep.queued > 0
                break
            row = self.opened.get(ImmichAsset, row_id, populate_existing=True)
            if row is None:
                continue
            try:
                self.queue_row(row)
            except Unreachable:
                self.sweep.waiting = len(waiting) - position - 1
                break
        self.opened.commit()
        self.log_sweep()

    def log_sweep(self) -> None:
        refused = and_(*held_in_immich(self.person.id), ~served_by_every_pixel(self.person.id), ImmichAsset.pixel_refusal.is_not(None))
        counted = Counter({str(reason): int(count) for reason, count in self.opened.execute(
            select(ImmichAsset.pixel_refusal, func.count(ImmichAsset.id)).where(refused).group_by(ImmichAsset.pixel_refusal)).all()})
        self.opened.commit()
        self.sweep.refused = counted
        monitoring.log("pixel backlog swept", person=self.person.id, queued=self.sweep.queued, held_back=self.sweep.held_back, already=self.sweep.already,
                       waiting=self.sweep.waiting, not_queueable=sum(counted.values()),
                       **{f"not_queueable_{reason}": counted.get(reason, 0) for reason in REFUSALS})

    def summary(self) -> str:
        report = self.report
        return (f"{report.listed} listed, {report.cataloged} cataloged, {report.stored} already stored, {report.ignored} ignored, {report.waiting} waiting, "
                f"{report.failed} failed, {report.queued} queued for the Pixels, {sum(self.sweep.refused.values())} not queueable")

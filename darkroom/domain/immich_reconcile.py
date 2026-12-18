from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePath
from typing import Protocol

from sqlalchemy import exists, or_, select
from sqlalchemy.orm import Session

from darkroom import config, dates, monitoring
from darkroom.domain import alerts, enrich_gate, events, index, legacy, media, pixel_folder, pixel_source, takeout_copies, transfer_ledger
from darkroom.providers import exiftool, immich
from darkroom.storage import db, locks, paths, secretbox
from darkroom.storage.schema import metadata
from darkroom.storage.models import Event, ImmichAsset, MediaItem, Person, PixelCopy, PixelPerson
from darkroom.storage.paths import Photos

IMMICH_FOLDER = takeout_copies.IMMICH_FOLDER
OVERLAP_SECONDS = 300.0
MARGIN_SECONDS = 60.0
STEM_LIMIT = 100
SHA_PREFIX = 8
RETRIED = ("waiting", "failed", "cataloged")


class NotReady(RuntimeError):
    pass


class Busy(RuntimeError):
    pass


class CopyMismatch(RuntimeError):
    pass


class SetAside(CopyMismatch):
    pass


class PixelQueue(Protocol):
    def offer(self, opened: Session, person: Person, original: MediaItem, now: float) -> bool: ...


class NoQueue:
    def offer(self, opened: Session, person: Person, original: MediaItem, now: float) -> bool:
        return False


class PixelFolderQueue:
    def offer(self, opened: Session, person: Person, original: MediaItem, now: float) -> bool:
        if transfer_ledger.transferred(opened, person.id, original.sha1) or not pixel_folder.pixels_serving(opened, person.id):
            return False
        try:
            pixel_folder.queue(opened, original, now, always_send=True)
        except pixel_folder.NotInOriginals:
            return False
        return True


@dataclass
class Report:
    listed: int = 0
    stored: int = 0
    copied: int = 0
    already_there: int = 0
    queued: int = 0
    already_seen: int = 0
    ignored: int = 0
    waiting: int = 0
    failed: int = 0
    duplicates_removed: int = 0
    duplicates_refused: int = 0
    duplicates_failed: int = 0
    cataloged: int = 0
    paused: bool = False
    sweep_unfinished: bool = False


def stamp(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def copy_name(asset: immich.Asset) -> str:
    path = PurePath(asset.file_name)
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", path.stem)[:STEM_LIMIT] or "asset"
    suffix = path.suffix.lower() if re.fullmatch(r"\.[a-z0-9]{1,6}", path.suffix.lower()) else ""
    return f"{stem}-{asset.sha1[:SHA_PREFIX]}{suffix}"


def person_key(settings: config.Settings, person: Person) -> str:
    if not person.immich_user_id or not person.immich_api_key_sealed:
        raise NotReady("this person has no Immich user and key")
    if not settings.secret_key:
        raise immich.ImmichFailed("Darkroom has no DARKROOM_SECRET_KEY, so it cannot read the Immich key")
    try:
        return enrich_gate.usable_key(settings, person, dates.utc_now().timestamp()).key
    except secretbox.Unreadable:
        raise immich.ImmichFailed("the stored Immich key cannot be read with DARKROOM_SECRET_KEY") from None
    except enrich_gate.KeyEnded as ended:
        raise NotReady(str(ended)) from None


def require_earlier_imports(opened: Session, person: Person) -> None:
    try:
        legacy.require_takeout(opened, person)
    except legacy.NotReady:
        raise NotReady("the Immich reconcile runs only after this person's Takeout is imported") from None
    if person.legacy_path:
        done = opened.execute(select(Event.id).where(Event.type == "legacy_imported", Event.subject == person.slug).limit(1)).first()
        if done is None:
            raise NotReady("the Immich reconcile runs only after this person's legacy library is imported")


@contextmanager
def person_lock(settings: config.Settings, person: Person) -> Iterator[None]:
    try:
        with locks.exclusive(settings.data_dir / "locks" / f"immich-reconcile-{person.slug}.lock"):
            yield
    except locks.Held as error:
        raise Busy("an Immich reconcile is already running for this person") from error


class Run:
    done: tuple[str, ...] = ("stored",)
    retried: tuple[str, ...] = RETRIED
    backoff = 0.0
    fresh_only = False

    def __init__(self, opened: Session, settings: config.Settings, person: Person, client: immich.Client, key: str, queue: PixelQueue, now: float,
                 read: index.Reader) -> None:
        self.opened, self.person, self.client, self.key, self.queue, self.now, self.read = opened, person, client, key, queue, now, read
        self.photos = Photos(settings.photos_root)
        self.report = Report()
        self.handled: set[str] = set()

    def row(self, asset_id: str) -> ImmichAsset | None:
        return self.opened.execute(select(ImmichAsset).where(ImmichAsset.person_id == self.person.id, ImmichAsset.asset_id == asset_id)).scalar_one_or_none()

    def mark(self, asset: immich.Asset, kind: str, status: str, linked: str | None = None) -> ImmichAsset:
        row = self.row(asset.id)
        if row is None:
            row = ImmichAsset(person_id=self.person.id, asset_id=asset.id, kind=kind, status=status, sha1=asset.sha1, seen_at=self.now)
            self.opened.add(row)
        row.kind, row.status, row.sha1, row.linked_asset_id, row.seen_at = kind, status, asset.sha1, linked, self.now
        if status != "stored":
            row.original_item_id = row.queued_at = row.pixel_refusal = row.pixel_checked_at = row.pixel_proved_at = None
        self.opened.flush()
        return row

    def present(self, sha1: str, fresh: bool = False) -> MediaItem | None:
        query = (select(MediaItem).where(MediaItem.person_id == self.person.id, MediaItem.source == "phone", MediaItem.sha1 == sha1,
                                         MediaItem.path.startswith(f"{self.person.slug}/originals/")).order_by(MediaItem.id).limit(1))
        return self.opened.execute(query.execution_options(populate_existing=fresh)).scalar_one_or_none()

    def fetch(self, asset: immich.Asset) -> Path | None:
        if self.present(asset.sha1) is not None:
            return None
        destination = self.photos.originals(self.person.slug) / IMMICH_FOLDER / copy_name(asset)
        with suppress(paths.AlreadyExists):
            paths.write_once(destination, self.client.original_chunks(self.key, asset))
        if media.sha1_of(destination)[0] != asset.sha1:
            raise CopyMismatch("a different file is already at the copy's name")
        return destination

    def referenced(self, item: MediaItem) -> bool:
        for table in metadata.tables.values():
            if table.name == "immich_assets":
                continue
            for key in table.foreign_keys:
                if key.column.table.name == "media_items" and key.column.name == "id":
                    found = self.opened.execute(select(table.c[key.parent.name]).where(key.parent == item.id).limit(1)).first()
                    if found is not None:
                        return True
        return False

    def carry(self, earlier: MediaItem, item: MediaItem) -> None:
        taken = {copy.pixel_id: copy for copy in self.opened.execute(select(PixelCopy).where(PixelCopy.item_id == item.id)).scalars()}
        for copy in self.opened.execute(select(PixelCopy).where(PixelCopy.item_id == earlier.id).order_by(PixelCopy.id)).scalars().all():
            if (copy.sha1, copy.bytes) != (item.sha1, item.bytes):
                continue
            if copy.pixel_id in taken:
                self.settle_pair(copy, taken[copy.pixel_id], item)
                continue
            pixel_source.move_to_item(self.opened, copy, item)
            taken[copy.pixel_id] = copy
        self.opened.flush()

    def settle_pair(self, catalogue_copy: PixelCopy, own: PixelCopy, item: MediaItem) -> None:
        self.opened.refresh(catalogue_copy)
        self.opened.refresh(own)
        try:
            if not pixel_source.sent(catalogue_copy):
                pixel_source.drop_unsent(self.opened, catalogue_copy)
                return
            if not pixel_source.sent(own):
                pixel_source.drop_unsent(self.opened, own)
                pixel_source.move_to_item(self.opened, catalogue_copy, item)
                return
        except pixel_source.NotManaged:
            self.opened.refresh(catalogue_copy)
            self.opened.refresh(own)
        self.note_duplicate(catalogue_copy, own)

    def note_duplicate(self, catalogue_copy: PixelCopy, own: PixelCopy) -> None:
        subject, detail = f"pixel {catalogue_copy.pixel_id}", f"copies {catalogue_copy.id} and {own.id} hold the same photo"
        found = self.opened.execute(select(Event.id).where(Event.type == "pixel_copy_duplicate_kept", Event.subject == subject, Event.detail == detail).limit(1)).first()
        if found is None:
            events.record(self.opened, self.now, "pixel_copy_duplicate_kept", subject, detail)
            monitoring.log("pixel holds two copies of one photo", pixel=catalogue_copy.pixel_id)

    def merged(self, asset: immich.Asset, item: MediaItem) -> MediaItem:
        folder = f"{self.person.slug}/{pixel_source.CATALOGUE_FOLDER}/"
        query = select(MediaItem).where(MediaItem.person_id == self.person.id, MediaItem.source == "phone", MediaItem.sha1 == asset.sha1,
                                        MediaItem.path.startswith(f"{folder}{asset.id}")).execution_options(populate_existing=True)
        earlier = self.opened.execute(query).scalars().first()
        if earlier is None or earlier.id == item.id:
            return item
        if self.referenced(item):
            self.carry(earlier, item)
            return item
        target = item.path
        self.opened.delete(item)
        self.opened.flush()
        earlier.path, earlier.mtime = target, None
        self.opened.flush()
        return earlier

    def store(self, assets: list[immich.Asset]) -> list[tuple[MediaItem, bool]]:
        fetched = [self.fetch(asset) for asset in assets]
        copies = [destination for destination in fetched if destination is not None]
        report = index.index_paths(self.opened, self.photos, self.person, copies, self.now, self.read) if copies else index.IndexReport()
        if report.skipped or report.set_aside:
            raise SetAside("the index set the copy in originals aside; it is tried again in a day")
        db.write_lock(self.opened)
        stored: list[tuple[MediaItem, bool]] = []
        for asset, destination in zip(assets, fetched, strict=True):
            if destination is None:
                item = self.present(asset.sha1, fresh=True)
            else:
                query = select(MediaItem).where(MediaItem.person_id == self.person.id, MediaItem.path == index.relative(self.photos, destination))
                item = self.opened.execute(query.execution_options(populate_existing=True)).scalar_one_or_none()
            if item is None or report.failed or item.sha1 != asset.sha1:
                raise CopyMismatch("the copy in originals could not be checked against the Immich asset")
            item = self.merged(asset, item)
            if item.immich_taken_utc is None:
                item.immich_taken_utc = asset.taken
            stored.append((item, destination is not None))
        return stored

    def offer(self, row: ImmichAsset) -> None:
        item = None if row.original_item_id is None else self.opened.get(MediaItem, row.original_item_id)
        if item is not None and self.queue.offer(self.opened, self.person, item, self.now):
            row.queued_at = self.now
            self.report.queued += 1

    def halves(self, asset: immich.Asset) -> list[tuple[immich.Asset, str, str | None]] | None:
        self.handled.add(asset.id)
        halves = [(asset, "photo", asset.live_video_id)]
        if asset.live_video_id:
            try:
                video = self.client.get_asset(self.key, asset.live_video_id)
            except immich.ImmichFailed as error:
                if error.status != 404 and not isinstance(error, immich.NotVisible):
                    raise
                self.mark(asset, "photo", "waiting", asset.live_video_id)
                self.opened.commit()
                return None
            if video.owner_id != asset.owner_id:
                self.fail(asset, "photo", "LiveVideoOwner")
                return None
            halves.append((video, "live_video", asset.id))
            self.handled.add(video.id)
        return halves

    def photo(self, asset: immich.Asset) -> None:
        if transfer_ledger.transferred(self.opened, self.person.id, asset.sha1):
            self.mark(asset, "photo", "ignored")
            self.report.ignored += 1
            return
        halves = self.halves(asset)
        if halves is not None:
            self.keep(asset, halves)

    def keep(self, asset: immich.Asset, halves: list[tuple[immich.Asset, str, str | None]]) -> None:
        try:
            results = self.store([half for half, _, _ in halves])
            stored = [(half, kind, linked, item, copied) for (half, kind, linked), (item, copied) in zip(halves, results, strict=True)]
        except SetAside:
            self.opened.commit()
            self.fail(asset, "photo", SetAside.__name__)
            return
        except (immich.ImmichFailed, CopyMismatch, OSError) as error:
            if isinstance(error, immich.ImmichFailed) and error.status in (401, 403):
                raise
            self.opened.rollback()
            self.fail(asset, "photo", type(error).__name__)
            return
        for half, kind, linked, item, copied in stored:
            row = self.mark(half, kind, "stored", linked)
            row.original_item_id = item.id
            self.report.stored += 1
            self.report.copied += copied
            self.report.already_there += not copied
        self.opened.commit()

    def fail(self, asset: immich.Asset, kind: str, reason: str) -> None:
        self.mark(asset, kind, "failed")
        self.report.failed += 1
        events.record(self.opened, self.now, "immich_asset_failed", self.person.slug, reason)
        self.opened.commit()

    def listed(self, asset: immich.Asset) -> None:
        row = self.row(asset.id)
        if row is not None and row.status in self.done:
            self.report.already_seen += 1
        elif (row is not None and self.fresh_only and row.status == "failed") or asset.owner_id != self.person.immich_user_id:
            return
        elif asset.library_id or asset.trashed or asset.offline or transfer_ledger.transferred(self.opened, self.person.id, asset.sha1):
            self.mark(asset, "photo", "ignored")
            self.report.ignored += 1
        elif asset.visibility == "hidden" and asset.kind == "VIDEO":
            if row is None:
                self.mark(asset, "live_video", "waiting")
        elif immich.PHONE_KEY not in self.client.metadata_keys(self.key, asset.id):
            self.mark(asset, "photo", "ignored")
            self.report.ignored += 1
        else:
            self.photo(asset)
        self.opened.commit()

    def retry(self) -> None:
        waiting = self.opened.execute(
            select(ImmichAsset.asset_id).where(ImmichAsset.person_id == self.person.id, ImmichAsset.kind == "photo",
                                    ImmichAsset.status.in_(("waiting",) if self.fresh_only else self.retried),
                                    or_(ImmichAsset.status != "failed", ImmichAsset.seen_at <= self.now - self.backoff)).order_by(ImmichAsset.id)
        ).scalars().all()
        for asset_id in waiting:
            if asset_id in self.handled:
                continue
            try:
                self.photo(self.client.get_asset(self.key, asset_id))
            except immich.ImmichFailed as error:
                if error.status in (401, 403):
                    raise

    def summary(self) -> str:
        report = self.report
        return (f"{report.listed} listed, {report.stored} stored, {report.ignored} ignored, {report.waiting} waiting, {report.failed} failed, "
                f"{report.duplicates_removed} duplicates removed, {report.duplicates_refused} refused, {report.duplicates_failed} failed to remove")

    def settle(self) -> None:
        resolved = takeout_copies.resolve_person(self.opened, self.photos, self.person, self.now, takeout_copies.Tools(read=self.read))
        self.report.duplicates_removed, self.report.duplicates_refused, self.report.duplicates_failed = resolved.removed, resolved.refused, resolved.failed
        missing = exists().where(PixelPerson.person_id == self.person.id, ~exists().where(PixelCopy.pixel_id == PixelPerson.pixel_id, PixelCopy.item_id == ImmichAsset.original_item_id))
        unqueued = self.opened.execute(
            select(ImmichAsset).where(ImmichAsset.person_id == self.person.id, ImmichAsset.status == "stored", ImmichAsset.original_item_id.is_not(None), missing).order_by(ImmichAsset.id)
        ).scalars().all()
        for row in unqueued:
            self.offer(row)
        self.opened.commit()


def paused_run(opened: Session, settings: config.Settings, person: Person, now: float, read: index.Reader) -> Report:
    from darkroom.domain import managed_switch

    resolved = takeout_copies.finish_pending(opened, Photos(settings.photos_root), person, now, takeout_copies.Tools(read=read))
    report = Report(duplicates_removed=resolved.removed, duplicates_refused=resolved.refused, duplicates_failed=resolved.failed, paused=True)
    managed_switch.note_reconcile_paused(opened, person, now)
    opened.commit()
    monitoring.log("immich reconcile paused", person=person.slug, duplicates_removed=report.duplicates_removed, duplicates_refused=report.duplicates_refused,
                   duplicates_failed=report.duplicates_failed)
    return report


def reconcile_person(opened: Session, settings: config.Settings, person: Person, now: float, client: immich.Client | None = None,
                     queue: PixelQueue | None = None, read: index.Reader = exiftool.read, fresh_only: bool = False) -> Report:
    key = person_key(settings, person)
    require_earlier_imports(opened, person)
    until = now - MARGIN_SECONDS
    since = None if person.immich_reconciled_until is None else person.immich_reconciled_until - OVERLAP_SECONDS
    with person_lock(settings, person):
        from darkroom.domain import immich_catalogue, managed_switch

        opened.commit()
        mode = managed_switch.reconcile_mode(opened, person)
        if mode == "paused":
            return paused_run(opened, settings, person, now, read)
        opened.commit()
        kind = immich_catalogue.CatalogueRun if mode == "catalogue" else Run
        run = kind(opened, settings, person, client or immich.Client.at(settings), key, queue or NoQueue(), now, read)
        run.fresh_only = fresh_only
        if run.client.user_id(key) != person.immich_user_id:
            raise immich.ImmichFailed("the Immich key belongs to a different user than the person's")
        listing = run.client.search_stable(key, None if since is None else stamp(since), stamp(until))
        run.report.listed = len(listing)
        try:
            for asset in listing:
                run.listed(asset)
            run.retry()
        except Exception:
            opened.rollback()
            run.settle()
            raise
        run.settle()
        run.report.waiting = opened.query(ImmichAsset).filter(ImmichAsset.person_id == person.id, ImmichAsset.status == "waiting").count()
        person.immich_reconciled_until = max(until, person.immich_reconciled_until or 0.0)
        report = run.report
        if (not fresh_only or report.stored or report.cataloged or report.queued or report.ignored or report.failed or report.duplicates_removed
                or report.duplicates_refused or report.duplicates_failed):
            events.record(opened, now, "immich_reconciled", person.slug, run.summary())
        opened.commit()
    monitoring.log("immich reconciled", person=person.slug, listed=report.listed, stored=report.stored, cataloged=report.cataloged, ignored=report.ignored,
                   waiting=report.waiting, failed=report.failed, duplicates_removed=report.duplicates_removed, duplicates_refused=report.duplicates_refused,
                   duplicates_failed=report.duplicates_failed)
    return report


def reconcile_all(opened: Session, settings: config.Settings, now: float, client: immich.Client | None = None, queue: PixelQueue | None = None,
                  read: index.Reader = exiftool.read, people: set[int] | None = None, fresh_only: bool = False) -> dict[str, Report]:
    done: dict[str, Report] = {}
    keyed = select(Person).where(Person.immich_api_key_sealed.is_not(None)).order_by(Person.id)
    if people is not None:
        keyed = keyed.where(Person.id.in_(people))
    for person in opened.execute(keyed).scalars().all():
        try:
            done[person.slug] = reconcile_person(opened, settings, person, now, client, queue, read, fresh_only)
        except (NotReady, Busy):
            opened.rollback()
        except immich.ImmichFailed as error:
            opened.rollback()
            latest = opened.execute(
                select(Event.type).where(Event.subject == person.slug, Event.type.in_(("immich_reconciled", "immich_reconcile_failed"))).order_by(Event.id.desc()).limit(1)
            ).scalar_one_or_none()
            events.record(opened, now, "immich_reconcile_failed", person.slug, str(error)[:200])
            if latest != "immich_reconcile_failed":
                alerts.open_alert(opened, settings, f"immich:reconcile:{person.id}", "failure", person.slug,
                                  alerts.failure(f"The Immich reconcile of {person.name}'s phone uploads"), None, now, about=alerts.person(person.id))
            opened.commit()
    return done

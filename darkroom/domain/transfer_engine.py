from __future__ import annotations

import contextlib
import dataclasses
import os
import shutil
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Literal

from sqlalchemy import Engine as Database, case, exists, select, update
from sqlalchemy.orm import Session

from darkroom import config, monitoring
from darkroom.domain import events, immich_reconcile, managed_compound, managed_manifest, managed_metadata, managed_upload, transfer_library, xmp
from darkroom.providers import exiftool, immich
from darkroom.storage import db
from darkroom.storage.models import ManagedAssetVersion, ManagedImportIntent, ManagedImportReceipt, ManagedPixelSource, Person, PixelCopy, Transfer, TransferCameraMove, TransferItem

SPOOL_FOLDER = "transfer-spool"
RUN_BUDGET_SECONDS = 30.0
MOST_STEPS = 3
WORKERS = 4
WORKER_PREFIX = "transfer-worker"
KEY = "transfer-item:"
LIVE_KEY = "transfer-live:"
TERMINAL = ("trashed", "refused")
NOT_ADMIN = immich.TRASH_REFUSAL
SAME_INSTANT_SECONDS = 1.0
SAME_PLACE_DEGREES = 1e-5
MAX_ATTEMPTS = 20
QUICK_ATTEMPTS = 3
MAX_EXPONENT = 10
LONGEST_WAIT = 3600.0
POLL_SECONDS = 3600.0
PIXEL_HOLD = "a Pixel still holds a copy that is checked against this photo in Immich; it moves once that copy is gone"
GAVE_UP = "gave up after {tries} tries: {reason}"
LISTING_HOLD = "one of your camera moves is still finding its photos; this photo moves once it has finished"


Role = Literal["single", "live_still", "live_video"]


@dataclass(frozen=True)
class Half:
    asset: immich.Asset
    role: Role
    resource_key: str
    bytes: int
    intended: managed_metadata.Intended


class Refused(RuntimeError):
    pass


class NotConfirmed(RuntimeError):
    pass


class Drifted(NotConfirmed):
    pass


DRIFTED = ("the photo's date, place, description or time zone changed in Immich after it was copied, so nothing was moved out of the library; "
           "it can be planned again once the original and the copy match again")
SAME_OWNER = "the two people are the same Immich user now, so nothing is copied or moved"
BOUND_CHANGED = "a person's Immich user or key changed while the transfer was running, so nothing is copied or moved in this run; the next run goes on with the settings as they are then"
COPY_IS_ORIGINAL = "the copy in the other library is the original itself"
COPY_IN_SOURCE_LIBRARY = "the copy is in the library it was taken from"
DRIFTED_AFTER_A_HALF = "the date, place or description of the second half of a Live Photo changed after the first half was moved; the second half stays in the library"


@dataclass(frozen=True)
class Tools:
    read: xmp.Reader = exiftool.read
    pause: Callable[[float], None] = time.sleep


@dataclass
class Summary:
    advanced: int = 0
    trashed: int = 0
    refused: int = 0
    waiting: int = 0
    reasons: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Readers:
    source: immich.ManagedReader
    target: immich.ManagedReader


def wait_after(attempts: int) -> float:
    return 0.0 if attempts < QUICK_ATTEMPTS else min(60.0 * 2 ** min(attempts - QUICK_ATTEMPTS, MAX_EXPONENT), LONGEST_WAIT)


BACKOFF_STEPS = next(attempts for attempts in range(MAX_EXPONENT + QUICK_ATTEMPTS + 1) if wait_after(attempts) >= LONGEST_WAIT)


def due_items(opened: Session, transfer_id: int, now: float, limit: int | None = None) -> list[int]:
    wait = case((TransferItem.reason == PIXEL_HOLD, POLL_SECONDS), *((TransferItem.attempts == attempts, wait_after(attempts)) for attempts in range(BACKOFF_STEPS)), else_=LONGEST_WAIT)
    query = select(TransferItem.id).where(TransferItem.transfer_id == transfer_id, TransferItem.state.not_in(TERMINAL), TransferItem.updated_at + wait <= now).order_by(TransferItem.updated_at, TransferItem.id)
    return list(opened.execute(query.limit(limit)).scalars())


def ready_reason(person: Person) -> str | None:
    if not immich.is_canonical_id(person.immich_user_id) or not person.immich_api_key_sealed:
        return f"{person.name} has no Immich user and key saved in Darkroom"
    return None


def readers_of(settings: config.Settings, source: Person, target: Person, client: immich.Client | None) -> Readers:
    shared = client or immich.Client.at(settings)
    return Readers(immich.ManagedReader(shared, immich_reconcile.person_key(settings, source), str(source.immich_user_id), access="read_or_import"),
                   immich.ManagedReader(shared, immich_reconcile.person_key(settings, target), str(target.immich_user_id), access="import"))


@dataclass(frozen=True)
class Plan:
    transfer: Transfer | None
    planned: int
    reopened: int
    refused: int
    skipped: int

    @property
    def moves(self) -> int:
        return self.planned + self.reopened


def plan(opened: Session, source: Person, target: Person, asset_ids: list[str], readers: Readers, now: float, into: int | None = None,
         before_commit: Callable[[Transfer | None], None] | None = None) -> Plan:
    if source.id == target.id:
        raise Refused("a transfer needs two different people")
    for person in (source, target):
        if (reason := ready_reason(person)) is not None:
            raise Refused(reason)
    if source.immich_user_id == target.immich_user_id:
        raise Refused("both people are the same Immich user")
    if not readers.source.can_trash():
        raise Refused(NOT_ADMIN)
    chosen: list[tuple[str, str, str | None, str | None, str | None]] = []
    for asset_id in dict.fromkeys(asset_ids):
        sha1, video_id, video_sha1, refusal = "0" * 40, None, None, None
        try:
            still = readers.source.get_asset(asset_id)
            if still.kind != "IMAGE" or still.visibility == "hidden":
                raise Refused("only a photo that is not a hidden Live Photo video is moved")
            sha1 = still.sha1
            if still.live_video_id is not None:
                video = readers.source.get_asset(still.live_video_id)
                if video.kind != "VIDEO" or video.visibility != "hidden":
                    raise Refused("the Live Photo's video is not a hidden video of this person")
                video_id, video_sha1 = video.id, video.sha1
        except (immich.NotCustody, immich.NotVisible, Refused) as error:
            refusal = str(error) if isinstance(error, Refused) else "not an available photo of this person"
        chosen.append((asset_id, sha1, video_id, video_sha1, refusal))
    db.write_lock(opened)
    existing = {row.source_asset_id: row for row in opened.execute(select(TransferItem).where(
        TransferItem.source_person_id == source.id, TransferItem.source_asset_id.in_([entry[0] for entry in chosen])).execution_options(populate_existing=True)).scalars()}
    wanted = [entry for entry in chosen if entry[0] not in existing or existing[entry[0]].state == "refused"]
    skipped = len(chosen) - len(wanted)
    if not wanted:
        if before_commit is not None:
            before_commit(None)
        opened.commit()
        return Plan(None, 0, 0, 0, skipped)
    if into is None:
        moved = Transfer(source_person_id=source.id, target_person_id=target.id, created_at=now, updated_at=now)
        opened.add(moved)
    else:
        found = opened.get(Transfer, into, populate_existing=True)
        if found is None or found.source_person_id != source.id or found.target_person_id != target.id:
            raise Refused("this move belongs to other people")
        moved = found
        moved.state, moved.updated_at = "active", now
    opened.flush()
    planned = reopened = refused = 0
    for asset_id, sha1, video_id, video_sha1, refusal in wanted:
        state, reason = ("refused", refusal) if refusal else ("planned", None)
        row = existing.get(asset_id)
        if row is None:
            opened.add(TransferItem(transfer_id=moved.id, source_person_id=source.id, source_asset_id=asset_id, source_sha1=sha1, video_asset_id=video_id, video_sha1=video_sha1,
                                    state=state, reason=reason, created_at=now, updated_at=now))
            planned += state == "planned"
        else:
            row.transfer_id, row.source_sha1, row.video_asset_id, row.video_sha1 = moved.id, sha1, video_id, video_sha1
            row.state, row.reason, row.attempts, row.updated_at = state, reason, 0, now
            row.still_receipt_id = row.video_receipt_id = None
            reopened += state == "planned"
        refused += state == "refused"
    opened.flush()
    events.record(opened, now, "transfer_planned", source.slug, f"{planned + reopened} photos to {target.slug}, {refused} refused, {skipped} left as they were")
    if before_commit is not None:
        before_commit(moved)
    opened.commit()
    return Plan(moved, planned, reopened, refused, skipped)


def spool_directory(settings: config.Settings) -> Path:
    directory = settings.data_dir / SPOOL_FOLDER
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def clear_spool(settings: config.Settings) -> None:
    shutil.rmtree(settings.data_dir / SPOOL_FOLDER, ignore_errors=True)
    spool_directory(settings)


@contextlib.contextmanager
def spooled(settings: config.Settings, reader: immich.ManagedReader, asset: immich.Asset, size: int) -> Iterator[tuple[Path, int]]:
    handle, name = tempfile.mkstemp(dir=spool_directory(settings), prefix="original-")
    path = Path(name)
    try:
        total = 0
        with os.fdopen(handle, "wb") as out:
            for chunk in reader.original_chunks(asset.id, asset.sha1):
                total += len(chunk)
                out.write(chunk)
        if total != size or total <= 0:
            raise Refused("the downloaded original's size differs from the size Immich reports")
        yield path, total
    finally:
        with contextlib.suppress(OSError):
            path.unlink()


def source_size(found: dict[str, Any]) -> int:
    size = immich.stored_size(found.get("exifInfo"))
    if size is None:
        raise Refused("Immich has not reported the original's size")
    return size


def intent_for(opened: Session, target: Person, now: float) -> ManagedImportIntent:
    query = select(ManagedImportIntent).where(ManagedImportIntent.person_id == target.id, ManagedImportIntent.owner_id == str(target.immich_user_id),
                                              ManagedImportIntent.kind == "transfer", ManagedImportIntent.export_id.is_(None)).order_by(ManagedImportIntent.id).limit(1)
    found = opened.execute(query).scalar_one_or_none()
    if found is None:
        db.write_lock(opened)
        found = opened.execute(query).scalar_one_or_none()
        if found is None:
            found = ManagedImportIntent(person_id=target.id, owner_id=str(target.immich_user_id), kind="transfer", resource_manifest=managed_manifest.MEDIA_ITEM,
                                        created_at=now)
            opened.add(found)
            opened.flush()
        opened.commit()
    return found


def google_like(seen: immich.Extracted | None) -> xmp.GoogleMetadata:
    if seen is None:
        return xmp.GoogleMetadata(None, None, None, None)
    return xmp.GoogleMetadata(seen.latitude, seen.longitude, managed_metadata.instant_of(seen.taken), seen.description)


def owner_values(seen: immich.Extracted | None) -> managed_metadata.OwnerValues:
    if seen is None:
        return managed_metadata.OwnerValues()
    instant = managed_metadata.instant_of(seen.taken)
    offset = None if instant is None else managed_metadata.zone_offset(seen.zone, instant)
    return managed_metadata.OwnerValues() if instant is None or offset is None else managed_metadata.OwnerValues(offset=offset, instant=instant)


def carried(intended: managed_metadata.Intended, seen: immich.Extracted | None) -> managed_metadata.Intended:
    if seen is None:
        return intended
    fields = dict(intended.sidecar)
    found = intended
    if (seen.latitude is not None and seen.longitude is not None and not (seen.latitude == 0 and seen.longitude == 0)
            and (intended.latitude is None or intended.longitude is None or abs(seen.latitude - intended.latitude) >= SAME_PLACE_DEGREES
                 or abs(seen.longitude - intended.longitude) >= SAME_PLACE_DEGREES)):
        fields[xmp.LATITUDE], fields[xmp.LONGITUDE] = f"{seen.latitude:.7f}", f"{seen.longitude:.7f}"
        found = dataclasses.replace(found, latitude=seen.latitude, longitude=seen.longitude, place_from="sidecar")
    if seen.description is not None and managed_metadata.normalized(seen.description) != managed_metadata.normalized(intended.description):
        fields[xmp.DESCRIPTION] = seen.description
        found = dataclasses.replace(found, description=managed_metadata.normalized(seen.description), description_from="sidecar")
    if found is intended:
        return intended
    try:
        xmp.upload_sidecar(fields)
    except ValueError:
        return intended
    return dataclasses.replace(found, sidecar=tuple(sorted(fields.items())))


def matches_source(source: immich.Extracted | None, copy: immich.Extracted | None) -> bool:
    if source is None or copy is None:
        return source is copy or (source is None and copy is not None and copy.taken is None)
    first, second = managed_metadata.instant_of(source.taken), managed_metadata.instant_of(copy.taken)
    if first is None or second is None:
        if first is not second:
            return False
    elif abs(first - second) >= SAME_INSTANT_SECONDS:
        return False
    if first is not None and second is not None and managed_metadata.zone_offset(source.zone, first) != managed_metadata.zone_offset(copy.zone, second):
        return False
    here = source.latitude is not None and source.longitude is not None and not (source.latitude == 0 and source.longitude == 0)
    there = copy.latitude is not None and copy.longitude is not None and not (copy.latitude == 0 and copy.longitude == 0)
    if here != there:
        return False
    if here and source.latitude is not None and source.longitude is not None and copy.latitude is not None and copy.longitude is not None and (
            abs(source.latitude - copy.latitude) >= SAME_PLACE_DEGREES or abs(source.longitude - copy.longitude) >= SAME_PLACE_DEGREES):
        return False
    return managed_metadata.normalized(source.description) == managed_metadata.normalized(copy.description)


class Engine:
    def __init__(self, opened: Session, settings: config.Settings, readers: Readers, source: Person, target: Person, now: float, tools: Tools) -> None:
        self.opened, self.settings, self.readers, self.source, self.target, self.now, self.tools = opened, settings, readers, source, target, now, tools

    def item(self, item_id: int) -> TransferItem:
        row = self.opened.get(TransferItem, item_id, populate_existing=True)
        if row is None:
            raise LookupError("no such transfer item")
        return row

    def move(self, item_id: int, before: tuple[str, ...], **values: object) -> bool:
        if "state" in values:
            values["attempts"] = 0
        self.opened.commit()
        db.write_lock(self.opened)
        changed = self.opened.connection().execute(update(TransferItem).where(TransferItem.id == item_id, TransferItem.state.in_(before))
                                                   .values(updated_at=self.now, **values)).rowcount == 1
        self.opened.commit()
        return changed

    def refuse(self, item_id: int, reason: str) -> None:
        self.move(item_id, ("planned", "verified"), state="refused", reason=reason)

    def note(self, item_id: int, reason: str) -> None:
        self.opened.commit()
        db.write_lock(self.opened)
        self.opened.connection().execute(update(TransferItem).where(TransferItem.id == item_id, TransferItem.state.not_in(TERMINAL))
                                         .values(reason=reason, attempts=TransferItem.attempts + 1, updated_at=self.now))
        self.opened.commit()
        found = self.opened.execute(select(TransferItem.state, TransferItem.attempts).where(TransferItem.id == item_id).execution_options(populate_existing=True)).one()
        if found.state in ("planned", "verified") and found.attempts >= MAX_ATTEMPTS:
            self.refuse(item_id, GAVE_UP.format(tries=MAX_ATTEMPTS, reason=reason))
            events.record(self.opened, self.now, "transfer_item_gave_up", self.source.slug, f"to {self.target.slug}")
            self.opened.commit()

    def park(self, item_id: int, reason: str) -> None:
        self.opened.commit()
        db.write_lock(self.opened)
        self.opened.connection().execute(update(TransferItem).where(TransferItem.id == item_id, TransferItem.state.not_in(TERMINAL)).values(reason=reason, updated_at=self.now))
        self.opened.commit()

    def listing_holds(self, item: TransferItem) -> bool:
        self.opened.commit()
        db.write_lock(self.opened)
        self.opened.connection().execute(update(TransferItem).where(TransferItem.id == item.id, TransferItem.state.not_in(TERMINAL)).values(updated_at=self.now))
        listing = self.opened.execute(select(TransferCameraMove.id).where(TransferCameraMove.source_person_id == self.source.id, TransferCameraMove.state == "resolving").limit(1)).first()
        self.opened.commit()
        return listing is not None

    def bound(self) -> str | None:
        source = self.opened.get(Person, self.source.id, populate_existing=True)
        target = self.opened.get(Person, self.target.id, populate_existing=True)
        if source is None or target is None or not source.immich_user_id or not target.immich_user_id:
            return BOUND_CHANGED
        if source.immich_user_id == target.immich_user_id:
            return SAME_OWNER
        if (self.readers.source.owner_id, self.readers.target.owner_id) != (source.immich_user_id, target.immich_user_id):
            return BOUND_CHANGED
        if self.readers.source.owner_id == self.readers.target.owner_id:
            return SAME_OWNER
        return None

    def advance(self, item_id: int) -> str:
        refusal = self.bound()
        if refusal is not None:
            self.park(item_id, refusal)
            return self.item(item_id).state
        item = self.item(item_id)
        self.opened.expunge(item)
        if item.state == "planned":
            self.copy_over(item)
        elif item.state == "verified":
            self.request(item)
        elif item.state == "trash_requested":
            self.trash(item)
        return self.item(item_id).state

    def carry(self, item_id: int, steps: int = MOST_STEPS) -> str:
        state = self.item(item_id).state
        for _ in range(steps):
            reached = self.advance(item_id)
            if reached == state or reached in TERMINAL:
                return reached
            state = reached
        return state

    def custody(self, item: TransferItem) -> tuple[immich.Asset, immich.Asset | None]:
        still, video = self.chosen(item)
        return immich.asset_of(still), None if video is None else immich.asset_of(video)

    def chosen(self, item: TransferItem) -> tuple[dict[str, Any], dict[str, Any] | None]:
        found = self.readers.source.custody(item.source_asset_id)
        other = None if item.video_asset_id is None else self.readers.source.custody(item.video_asset_id)
        still, video = immich.asset_of(found), None if other is None else immich.asset_of(other)
        if (still.sha1 != item.source_sha1 or still.kind != "IMAGE" or still.live_video_id != item.video_asset_id
                or (video is not None and (video.sha1 != item.video_sha1 or video.kind != "VIDEO" or video.visibility != "hidden"))):
            raise Refused("the photo in the library is no longer the one that was chosen")
        return found, other

    def receipts(self, item: TransferItem) -> list[ManagedImportReceipt]:
        ids = [found for found in (item.still_receipt_id, item.video_receipt_id) if found is not None]
        if not ids:
            return []
        rows = list(self.opened.execute(select(ManagedImportReceipt).where(ManagedImportReceipt.id.in_(ids)).order_by(ManagedImportReceipt.id)
                                        .execution_options(populate_existing=True)).scalars())
        self.opened.expunge_all()
        return rows

    def copy_over(self, item: TransferItem) -> None:
        try:
            found, other = self.chosen(item)
        except (immich.NotCustody, immich.NotVisible):
            self.refuse(item.id, "the photo is no longer an available photo in the library")
            return
        except Refused as error:
            self.refuse(item.id, str(error))
            return
        still, video = immich.asset_of(found), None if other is None else immich.asset_of(other)
        read = {still.id: found} | ({} if video is None or other is None else {video.id: other})
        rows = self.receipts(item)
        if rows and len(rows) == (1 if video is None else 2) and all(row.state == "committed" for row in rows):
            self.confirm(item, still, video, rows)
            return
        held = next((row.metadata_hold for row in rows if row.metadata_hold is not None), None)
        if held is not None:
            self.refuse(item.id, self.held_reason(held))
            return
        with contextlib.ExitStack() as stack:
            handles: list[BinaryIO] = []
            names: dict[str, tuple[Path, int]] = {}
            for half in (still, video):
                if half is not None:
                    names[half.id] = stack.enter_context(spooled(self.settings, self.readers.source, half, source_size(read[half.id])))
            seen = {asset_id: immich.extracted_of(entry.get("exifInfo")) for asset_id, entry in read.items()}
            resources = self.resources(item, still, video, names, seen, handles)
            stack.callback(lambda: [handle.close() for handle in handles])
            if resources is None:
                return
            report = self.send(resources, video is not None)
        if report.outcome in ("held", "unusable"):
            self.refuse(item.id, f"{report.reason}; nothing was moved out of the library")
            return
        if report.outcome != "verified":
            self.note(item.id, report.reason)
            return
        rows = self.receipts(self.item(item.id))
        if len(rows) != len(resources) or any(row.state != "committed" for row in rows):
            self.note(item.id, "the receipts are not all committed yet")
            return
        self.confirm(item, still, video, rows)

    def held_reason(self, hold: str) -> str:
        return f"{managed_metadata.REASONS.get(hold, hold)}; nothing was moved out of the library"

    def resources(self, item: TransferItem, still: immich.Asset, video: immich.Asset | None, names: dict[str, tuple[Path, int]],
                  extracted: dict[str, immich.Extracted | None], handles: list[BinaryIO]) -> list[managed_metadata.Resource] | None:
        planned: list[Half] = []
        halves: list[tuple[immich.Asset, Role]] = [(still, "live_still" if video is not None else "single")]
        if video is not None:
            halves.append((video, "live_video"))
        for half, role in halves:
            path, size = names[half.id]
            tags = self.tools.read([path]).get(path)
            if tags is None or "Error" in tags:
                self.note(item.id, "the original could not be read for its metadata; it is tried again later")
                return None
            seen = extracted[half.id]
            kind: managed_metadata.Kind = "VIDEO" if half.kind == "VIDEO" else "IMAGE"
            intended = carried(managed_metadata.intend(tags, google_like(seen), kind, role, corrects=False, owner=owner_values(seen), google_clock=False), seen)
            planned.append(Half(half, role, f"{KEY}{item.id}.{item.transfer_id}:{role}" if video is not None else f"{KEY}{item.id}.{item.transfer_id}", size, intended))
        held = next((entry.intended.hold for entry in planned if entry.intended.hold in managed_metadata.HELD_BEFORE_UPLOAD), None)
        if held is not None:
            self.refuse(item.id, self.held_reason(held))
            return None
        intent = intent_for(self.opened, self.target, self.now)
        key = f"{LIVE_KEY}{item.id}.{item.transfer_id}" if video is not None else f"{KEY}{item.id}.{item.transfer_id}"
        db.write_lock(self.opened)
        known = {row.resource_key: row for row in self.opened.execute(select(ManagedImportReceipt).where(ManagedImportReceipt.intent_id == intent.id,
                                                                                                         ManagedImportReceipt.compound_key == key)).scalars()}
        if not known:
            if video is not None:
                try:
                    pair = [managed_compound.Planned(entry.resource_key, "live_video" if entry.role == "live_video" else "live_still", entry.asset.sha1, entry.bytes,
                                                     entry.intended) for entry in planned]
                    managed_compound.freeze_locked(self.opened, intent.id, key, pair, self.now, lambda: True)
                except managed_compound.Refused as error:
                    self.opened.rollback()
                    self.refuse(item.id, str(error))
                    return None
            else:
                only = planned[0]
                self.opened.add(ManagedImportReceipt(intent_id=intent.id, resource_key=only.resource_key, compound_key=key, source_sha1=only.asset.sha1, expected_bytes=only.bytes,
                                                     expected_metadata=managed_metadata.snapshot(only.intended), updated_at=self.now))
            self.opened.flush()
            known = {row.resource_key: row for row in self.opened.execute(select(ManagedImportReceipt).where(ManagedImportReceipt.intent_id == intent.id,
                                                                                                             ManagedImportReceipt.compound_key == key)).scalars()}
        by_role = {entry.role: known[entry.resource_key] for entry in planned}
        self.opened.connection().execute(update(TransferItem).where(TransferItem.id == item.id, TransferItem.state == "planned").values(
            still_receipt_id=by_role["single" if video is None else "live_still"].id, video_receipt_id=None if video is None else by_role["live_video"].id))
        self.opened.commit()
        found: list[managed_metadata.Resource] = []
        for half, role in halves:
            path, size = names[half.id]
            handle = path.open("rb")
            handles.append(handle)
            row = by_role[role]
            source = immich.UploadSource(handle, size, half.sha1)
            found.append(managed_metadata.Resource(row.id, self.opener(source), immich.upload_filename(half.file_name)[0].decode()))
        return found

    def opener(self, source: immich.UploadSource) -> Callable[[], immich.UploadSource]:
        def original() -> immich.UploadSource:
            source.reader.seek(0)
            return source
        return original

    def send(self, resources: list[managed_metadata.Resource], pair: bool) -> managed_upload.Report:
        try:
            if pair:
                by_role = {managed_metadata.role_of(self.receipts_of(resource.receipt_id)): resource for resource in resources}
                return managed_metadata.complete_live_photo(self.opened, self.readers.target, by_role["live_video"], by_role["live_still"], self.now, self.tools.pause)
            first = managed_metadata.complete_receipt(self.opened, self.readers.target, resources[0], self.now, self.tools.pause)
            if first.outcome != "verified":
                return first
            row = self.receipts_of(resources[0].receipt_id)
            return managed_metadata.commit_compound(self.opened, self.readers.target, row.intent_id, row.compound_key, self.now)
        except (immich.ImmichFailed, OSError) as error:
            return managed_upload.Report("pending", f"the upload could not be completed ({type(error).__name__})")

    def receipts_of(self, receipt_id: int) -> ManagedImportReceipt:
        return managed_upload.fresh(self.opened, receipt_id)

    def confirm(self, item: TransferItem, still: immich.Asset, video: immich.Asset | None, rows: list[ManagedImportReceipt]) -> None:
        by_sha1 = {row.source_sha1: row for row in rows}
        halves = [(still, by_sha1.get(still.sha1)), *([(video, by_sha1.get(video.sha1))] if video is not None else [])]
        for half, row in halves:
            if row is None or row.state != "committed" or row.asset_id is None:
                self.note(item.id, "a receipt of the photo is not committed")
                return
            if row.asset_id == half.id:
                self.note(item.id, COPY_IS_ORIGINAL)
                return
            copy, seen_copy = self.readers.target.extracted(row.asset_id)
            _, seen_source = self.readers.source.extracted(half.id)
            if copy.sha1 != half.sha1 or copy.kind != half.kind:
                self.refuse(item.id, "the copy in the other library holds other bytes than the original")
                return
            if not matches_source(seen_source, seen_copy):
                self.refuse(item.id, "the copy's date, place or description differs from the original's")
                return
        self.move(item.id, ("planned",), state="verified", reason=None)

    def confirmed_pair(self, item: TransferItem) -> list[tuple[str, str, str, int]]:
        rows = self.receipts(item)
        by_id = {row.id: row for row in rows}
        found: list[tuple[str, str, str, int]] = []
        for asset_id, sha1, receipt_id in ((item.source_asset_id, item.source_sha1, item.still_receipt_id), (item.video_asset_id, item.video_sha1, item.video_receipt_id)):
            if asset_id is None:
                continue
            row = by_id.get(receipt_id) if receipt_id is not None else None
            if row is None or row.state != "committed" or row.asset_id is None or row.source_sha1 != sha1:
                raise NotConfirmed("a copy in the other library is not committed")
            found.append((asset_id, sha1, row.asset_id, row.expected_bytes))
        if not found:
            raise NotConfirmed("the photo has no copy in the other library")
        if {copy for _, _, copy, _ in found} & {original for original, _, _, _ in found}:
            raise NotConfirmed(COPY_IS_ORIGINAL)
        return found

    def copies_intact(self, halves: list[tuple[str, str, str, int]]) -> None:
        copies: list[dict[str, Any]] = []
        for _, sha1, target_id, size in halves:
            copies.append(self.readers.target.verify_stored(target_id, sha1, size))
            try:
                self.readers.source.get_asset(target_id)
            except (immich.NotCustody, immich.NotVisible):
                continue
            raise NotConfirmed(COPY_IN_SOURCE_LIBRARY)
        assets = [immich.asset_of(copy) for copy in copies]
        if len(assets) == 2 and not (assets[0].live_video_id == assets[1].id and assets[1].visibility == "hidden" and assets[0].kind == "IMAGE" and assets[1].kind == "VIDEO"):
            raise NotConfirmed("the copies of the Live Photo are not linked in the other library")
        for (asset_id, _, _, _), copy in zip(halves, copies, strict=True):
            source = self.readers.source.unless_trashed(asset_id)
            if source is None:
                continue
            if not matches_source(immich.extracted_of(source.get("exifInfo")), immich.extracted_of(copy.get("exifInfo"))):
                raise Drifted(DRIFTED)

    def drifted(self, item: TransferItem, halves: list[tuple[str, str, str, int]]) -> None:
        if any(self.readers.source.is_in_trash(asset_id) for asset_id, _, _, _ in halves):
            self.note(item.id, DRIFTED_AFTER_A_HALF)
            events.record(self.opened, self.now, "transfer_item_drifted", self.source.slug, f"to {self.target.slug}, one half already in the trash")
        elif self.move(item.id, ("verified", "trash_requested"), state="refused", reason=DRIFTED):
            events.record(self.opened, self.now, "transfer_item_drifted", self.source.slug, f"to {self.target.slug}")
        self.opened.commit()

    def pixel_dependents(self, item: TransferItem) -> bool:
        assets = [found for found in (item.source_asset_id, item.video_asset_id) if found is not None]
        query = (select(ManagedPixelSource.id).join(PixelCopy, PixelCopy.id == ManagedPixelSource.copy_id)
                 .where(ManagedPixelSource.person_id == self.source.id, ManagedPixelSource.asset_id.in_(assets), PixelCopy.state.in_(("queued", "placed"))).limit(1))
        return self.opened.execute(query).first() is not None

    def request(self, item: TransferItem) -> None:
        halves: list[tuple[str, str, str, int]] = []
        try:
            halves = self.confirmed_pair(item)
            if self.pixel_dependents(item):
                self.park(item.id, PIXEL_HOLD)
                return
            self.copies_intact(halves)
            self.custody(item)
        except Drifted:
            self.drifted(item, halves)
            return
        except immich.Unavailable:
            raise
        except (NotConfirmed, Refused, immich.ImmichFailed) as error:
            self.note(item.id, str(error))
            return
        self.move(item.id, ("verified",), state="trash_requested", trash_requested_at=self.now, reason=None)

    def source_unchanged(self, item: TransferItem, asset_id: str, sha1: str) -> None:
        self.unchanged(item, asset_id, sha1, self.readers.source.get_asset(asset_id))

    def unchanged(self, item: TransferItem, asset_id: str, sha1: str, current: immich.Asset) -> None:
        is_still = asset_id == item.source_asset_id
        if current.sha1 != sha1 or current.kind != ("IMAGE" if is_still else "VIDEO"):
            raise NotConfirmed("the photo in the library changed since it was verified")
        if (is_still and (current.visibility == "hidden" or current.live_video_id != item.video_asset_id)) or (not is_still and current.visibility != "hidden"):
            raise NotConfirmed("the photo in the library is not shown the way it was when it was verified")

    def trash(self, item: TransferItem) -> None:
        halves: list[tuple[str, str, str, int]] = []
        try:
            halves = self.confirmed_pair(item)
            if self.pixel_dependents(item):
                self.park(item.id, PIXEL_HOLD)
                return
            in_trash: set[str] = set()
            for asset_id, sha1, _, _ in halves:
                current = self.readers.source.unless_trashed(asset_id)
                if current is None:
                    in_trash.add(asset_id)
                else:
                    self.unchanged(item, asset_id, sha1, immich.asset_of(current))
            sent = False
            for asset_id, sha1, _, _ in halves:
                if self.readers.source.is_in_trash(asset_id) if sent else asset_id in in_trash:
                    in_trash.add(asset_id)
                    continue
                self.copies_intact(halves)
                self.source_unchanged(item, asset_id, sha1)
                if self.listing_holds(item):
                    self.park(item.id, LISTING_HOLD)
                    return
                self.readers.source.transfer_trash(asset_id)
                sent = True
                if not self.readers.source.is_in_trash(asset_id):
                    raise NotConfirmed("Immich did not report the photo as moved to its trash")
                in_trash = {asset_id}
            if not all(asset_id in in_trash or self.readers.source.is_in_trash(asset_id) for asset_id, _, _, _ in halves):
                raise NotConfirmed("a half of the photo is not in Immich's trash")
        except Drifted:
            self.drifted(item, halves)
            return
        except NotConfirmed as error:
            self.note(item.id, str(error))
            return
        except (immich.NotCustody, immich.NotVisible):
            self.note(item.id, "the photo is not an available photo in the library")
            return
        if self.move(item.id, ("trash_requested",), state="trashed", trashed_at=self.now, reason=None):
            self.supersede(item)
            events.record(self.opened, self.now, "transfer_item_trashed", self.source.slug, f"to {self.target.slug}")
            self.opened.commit()

    def supersede(self, item: TransferItem) -> None:
        db.write_lock(self.opened)
        ids = [found for found in (item.source_asset_id, item.video_asset_id) if found is not None]
        self.opened.connection().execute(update(ManagedAssetVersion).where(ManagedAssetVersion.person_id == self.source.id, ManagedAssetVersion.asset_id.in_(ids))
                                         .values(state="superseded"))
        self.opened.commit()


@dataclass(frozen=True)
class Pace:
    deadline: float
    clock: Callable[[], float]
    steps: int = MOST_STEPS
    workers: int = WORKERS
    stopping: Callable[[], bool] = bool


@dataclass
class Turns:
    waiting: deque[int]
    pace: Pace
    summary: Summary
    guard: threading.Lock = field(default_factory=threading.Lock)
    halted: threading.Event = field(default_factory=threading.Event)
    started: int = 0

    def take(self) -> int | None:
        with self.guard:
            if self.halted.is_set() or self.pace.stopping() or not self.waiting or (self.started > 0 and self.pace.clock() >= self.pace.deadline):
                return None
            self.started += 1
            return self.waiting.popleft()

    def tally(self, before: str | None, after: str | None) -> None:
        with self.guard:
            if after is None:
                self.summary.waiting += 1
                return
            self.summary.advanced += before != after
            self.summary.trashed += after == "trashed"
            self.summary.refused += after == "refused"


def carry_one(engine: Engine, item_id: int, steps: int) -> tuple[str | None, str | None, bool]:
    try:
        before = engine.item(item_id).state
        return before, engine.carry(item_id, steps), True
    except immich.Unavailable:
        engine.opened.rollback()
        engine.note(item_id, "Immich could not be reached")
        return None, None, False
    except (immich.ImmichFailed, Refused, OSError, NotConfirmed) as error:
        engine.opened.rollback()
        engine.note(item_id, str(error))
        return None, None, True


def labour(engine: Engine, turns: Turns) -> None:
    while (item_id := turns.take()) is not None:
        before, after, onward = carry_one(engine, item_id, turns.pace.steps)
        turns.tally(before, after)
        if not onward:
            turns.halted.set()


def labour_apart(first: Engine, database: Database, turns: Turns) -> None:
    try:
        with db.session(database) as own:
            labour(Engine(own, first.settings, first.readers, first.source, first.target, first.now, first.tools), turns)
    except BaseException:
        turns.halted.set()
        raise


def work(engine: Engine, turns: Turns) -> None:
    hands = min(turns.pace.workers, len(turns.waiting))
    database = engine.opened.get_bind()
    if hands <= 1 or not isinstance(database, Database):
        labour(engine, turns)
        return
    intent_for(engine.opened, engine.target, engine.now)
    engine.opened.commit()
    with ThreadPoolExecutor(max_workers=hands, thread_name_prefix=WORKER_PREFIX) as pool:
        running = [pool.submit(labour_apart, engine, database, turns) for _ in range(hands)]
    failures = [found for found in (done.exception() for done in running) if found is not None]
    if failures:
        if len(failures) > 1:
            monitoring.log("transfer workers failed", workers=len(failures), errors=",".join(sorted({type(found).__name__ for found in failures})))
        raise failures[0]


def run_transfer(opened: Session, settings: config.Settings, transfer_id: int, now: float, client: immich.Client | None, tools: Tools, pace: Pace) -> Summary:
    summary = Summary()
    transfer = opened.get(Transfer, transfer_id, populate_existing=True)
    if transfer is None or transfer.state != "active":
        return summary
    if opened.execute(select(TransferCameraMove.id).where(TransferCameraMove.source_person_id == transfer.source_person_id, TransferCameraMove.state == "resolving").limit(1)).first() is not None:
        summary.waiting += 1
        return summary
    source, target = opened.get(Person, transfer.source_person_id), opened.get(Person, transfer.target_person_id)
    if source is None or target is None or ready_reason(source) or ready_reason(target) or source.immich_user_id == target.immich_user_id:
        if source is not None and target is not None and not ready_reason(source) and not ready_reason(target) and source.immich_user_id == target.immich_user_id:
            opened.connection().execute(update(TransferItem).where(TransferItem.transfer_id == transfer_id, TransferItem.state.not_in(TERMINAL)).values(reason=SAME_OWNER))
            opened.commit()
        summary.waiting += 1
        return summary
    waiting = due_items(opened, transfer_id, now)
    if waiting:
        try:
            engine = Engine(opened, settings, readers_of(settings, source, target, client), source, target, now, tools)
        except (immich.ImmichFailed, immich_reconcile.NotReady) as error:
            summary.waiting += 1
            summary.reasons.append(type(error).__name__)
            return summary
        try:
            work(engine, Turns(deque(waiting), pace, summary))
        except BaseException:
            if summary.trashed:
                transfer_library.invalidate_library(source.id)
                transfer_library.invalidate_library(target.id)
            raise
    db.write_lock(opened)
    left = exists().where(TransferItem.transfer_id == transfer_id, TransferItem.state.not_in(TERMINAL))
    opened.connection().execute(update(Transfer).where(Transfer.id == transfer_id, Transfer.state == "active", ~left).values(state="finished", updated_at=now))
    opened.commit()
    if finished_with_a_move(opened, transfer_id):
        transfer_library.invalidate_library(source.id)
        transfer_library.invalidate_library(target.id)
    return summary


def finished_with_a_move(opened: Session, transfer_id: int) -> bool:
    moved = exists().where(TransferItem.transfer_id == transfer_id, TransferItem.state == "trashed")
    return opened.execute(select(Transfer.id).where(Transfer.id == transfer_id, Transfer.state == "finished", moved)).first() is not None


def any_active(opened: Session) -> bool:
    return opened.execute(select(Transfer.id).where(Transfer.state == "active").limit(1)).first() is not None


def run_all(opened: Session, settings: config.Settings, now: float, client: immich.Client | None = None, tools: Tools | None = None,
            budget: float = RUN_BUDGET_SECONDS, clock: Callable[[], float] | None = None, steps: int = MOST_STEPS, workers: int = WORKERS,
            stopping: Callable[[], bool] = bool) -> Summary:
    clock = clock or time.monotonic
    total = Summary()
    active = opened.execute(select(Transfer.id).where(Transfer.state == "active").order_by(Transfer.id)).scalars().all()
    if not active:
        return total
    due = any(due_items(opened, transfer_id, now, 1) for transfer_id in active)
    if due:
        clear_spool(settings)
    started = clock()
    for position, transfer_id in enumerate(active):
        share = max(budget - (clock() - started), 0.0) / (len(active) - position)
        found = run_transfer(opened, settings, transfer_id, now, client, tools or Tools(), Pace(clock() + share, clock, steps, workers, stopping))
        total.advanced, total.trashed, total.refused, total.waiting = (total.advanced + found.advanced, total.trashed + found.trashed,
                                                                      total.refused + found.refused, total.waiting + found.waiting)
    if due:
        monitoring.log("transfers ran", advanced=total.advanced, trashed=total.trashed, refused=total.refused, waiting=total.waiting)
    return total

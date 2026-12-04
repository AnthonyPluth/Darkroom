from __future__ import annotations

import dataclasses
from pathlib import Path, PurePosixPath
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from darkroom.domain import holds, managed_metadata, xmp
from darkroom.domain.ingest import pairing
from darkroom.storage.models import ManagedImportIntent, ManagedImportReceipt, MediaItem, TakeoutEntry

HOLDS: Final = ("unknown_offset", "no_instant")
ROLES: Final = ("single", "live_still")
SOURCE: Final = "original"


def names_of(path: PurePosixPath) -> set[str]:
    found = {pairing.original_name(Path(path.as_posix())), pairing.original_name(Path(path.as_posix()), frozenset())}
    return {name for name in found if name is not None}


def same_file(path: PurePosixPath, folder: PurePosixPath, names: set[str]) -> bool:
    return path.parent == folder and any(PurePosixPath(name).stem == path.stem and PurePosixPath(name).suffix.casefold() == path.suffix.casefold()
                                         for name in names)


def wanted(path: PurePosixPath, names: set[str]) -> list[str]:
    return sorted({str(path.with_name(name)).casefold() for name in names})


def import_keys(opened: Session, receipt: ManagedImportReceipt) -> list[str] | None:
    entry_id = holds.number_after(receipt.resource_key, "takeout-entry:")
    entry = None if entry_id is None else opened.get(TakeoutEntry, entry_id)
    if entry is None:
        return None
    path = PurePosixPath(entry.name)
    names = names_of(path)
    if not names:
        return None
    rows = opened.execute(select(TakeoutEntry.id, TakeoutEntry.name).where(TakeoutEntry.export_id == entry.export_id, TakeoutEntry.id != entry.id,
                                                                           func.lower(TakeoutEntry.name).in_(wanted(path, names)))).all()
    return [f"takeout-entry:{row_id}" for row_id, name in rows if same_file(PurePosixPath(name), path.parent, names)]


def backfill_keys(opened: Session, receipt: ManagedImportReceipt) -> list[str] | None:
    item_id = holds.backfill_item(receipt.resource_key)
    item = None if item_id is None else opened.get(MediaItem, item_id)
    if item is None or item.export_id is None:
        return None
    path = PurePosixPath(item.path)
    names = names_of(path)
    if not names:
        return None
    rows = opened.execute(select(MediaItem.id, MediaItem.path).where(MediaItem.id != item.id, MediaItem.source == item.source, MediaItem.export_id == item.export_id,
                                                                     func.lower(MediaItem.path).in_(wanted(path, names)))).all()
    return [f"{prefix}{row_id}" for row_id, found in rows if same_file(PurePosixPath(found), path.parent, names)
            for prefix in (holds.BACKFILL_SINGLE, holds.BACKFILL_HALF)]


def time_of(opened: Session, receipt: ManagedImportReceipt) -> tuple[float, int] | None:
    source = holds.source_of(receipt.resource_key)
    keys = import_keys(opened, receipt) if source == "import" else backfill_keys(opened, receipt) if source == "backfill" else None
    if not keys or len({key.rsplit(":", 1)[-1] for key in keys}) != 1:
        return None
    person = select(ManagedImportIntent.person_id).where(ManagedImportIntent.id == receipt.intent_id).scalar_subquery()
    intents = select(ManagedImportIntent.id).where(ManagedImportIntent.person_id == person)
    if source == "import":
        intents = intents.where(ManagedImportIntent.id == receipt.intent_id)
    rows = opened.execute(select(ManagedImportReceipt.expected_metadata, ManagedImportReceipt.metadata_hold)
                          .where(ManagedImportReceipt.resource_key.in_(keys), ManagedImportReceipt.intent_id.in_(intents))).all()
    found = {(intended.taken_utc, intended.offset) for snapshot, hold in rows if hold not in managed_metadata.HELD_BEFORE_UPLOAD
             and (intended := managed_metadata.intended_of(snapshot)) is not None and intended.hold is None and intended.role in ROLES
             and intended.taken_utc is not None and intended.offset is not None}
    if len(found) != 1 or len(rows) != 1:
        return None
    taken, offset = found.pop()
    return (taken, offset) if taken is not None and offset is not None else None


def intended(tags: dict[str, object], google: xmp.GoogleMetadata, kind: managed_metadata.Kind, original: tuple[float, int]) -> managed_metadata.Intended:
    found = managed_metadata.intend(tags, google, kind, owner=managed_metadata.OwnerValues(original[1], None, original[0]))
    return dataclasses.replace(found, taken_from=SOURCE) if found.hold is None and found.taken_from == "owner" else found

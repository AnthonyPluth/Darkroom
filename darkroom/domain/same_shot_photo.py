from __future__ import annotations

from pathlib import Path

from sqlalchemy.orm import Session

from darkroom.domain import holds, review, same_shot_resolution, thumbs
from darkroom.domain.ingest import unpack
from darkroom.providers import exiftool
from darkroom.storage import paths
from darkroom.storage.models import Export, ManagedSameShotHold, MediaItem, Person, TakeoutEntry
from darkroom.storage.paths import Photos

BACKFILL_KEY = "backfill:media-item:"
ENTRY_KEY = "takeout-entry:"


def file_of(opened: Session, photos: Photos, person: Person, hold: ManagedSameShotHold) -> tuple[str, Path]:
    receipt = same_shot_resolution.receipt_of(opened, hold)
    if receipt.resource_key.startswith(BACKFILL_KEY):
        item_id = holds.number_after(receipt.resource_key, BACKFILL_KEY)
        item = None if item_id is None else opened.get(MediaItem, item_id)
        if item is None or item.person_id != person.id:
            raise thumbs.NotAPhoto("no such photo")
        return review.library_file(opened, photos, item)
    entry_id = holds.number_after(receipt.resource_key, ENTRY_KEY)
    entry = None if entry_id is None else opened.get(TakeoutEntry, entry_id)
    export = None if entry is None else opened.get(Export, entry.export_id)
    if entry is None or export is None or entry.held_path is None or entry.held_path.split("/")[1:2] != [person.slug]:
        raise thumbs.NotAPhoto("Darkroom holds no copy of this photo to show")
    try:
        found = paths.held_copy_at(photos, entry.held_path, unpack.staging_name(export))
    except (paths.NotAHeldCopy, paths.OutsideRoot):
        raise thumbs.NotAPhoto("Darkroom holds no copy of this photo to show") from None
    return entry.held_path.split("/")[1], found


def thumbnail(opened: Session, photos: Photos, person: Person, hold: ManagedSameShotHold, preview: thumbs.Preview = exiftool.embedded_preview) -> bytes:
    slug, found = file_of(opened, photos, person, hold)
    return thumbs.thumbnail(photos, slug, found, preview)

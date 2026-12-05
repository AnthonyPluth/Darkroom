from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from darkroom.domain import exceptions, holds, managed_ingest, review, thumbs
from darkroom.domain.ingest import cleanup, unpack
from darkroom.providers import exiftool
from darkroom.storage import paths
from darkroom.storage.models import Export, ImmichAsset, ManagedBackfillItem, ManagedImportIntent, ManagedImportReceipt, MediaItem, ReviewItem, TakeoutEntry
from darkroom.storage.paths import Photos

NO_PICTURE: Final = (thumbs.NotAPhoto, review.NoSuchReview, paths.OutsideRoot, paths.NotAHeldCopy, OSError)
Picture = Callable[[thumbs.Preview], bytes]


def inbox_slug(photos: Photos, path: Path) -> str:
    parts = path.relative_to(photos.root).parts
    if len(parts) < 2 or parts[0] != paths.INBOX:
        raise thumbs.NotAPhoto("the copy is not in the inbox")
    return parts[1]


def entry_picture(opened: Session, photos: Photos, entry_id: int | None, preview: thumbs.Preview) -> bytes:
    entry = None if entry_id is None else opened.get(TakeoutEntry, entry_id)
    export = None if entry is None else opened.get(Export, entry.export_id)
    if entry is None or export is None:
        raise thumbs.NotAPhoto("no such entry")
    if entry.held_path is not None:
        found: Path | None = paths.held_copy_at(photos, entry.held_path, unpack.staging_name(export))
    else:
        found = cleanup.staged_copy(opened, photos, export, entry.name)
    if found is None:
        raise thumbs.NotAPhoto("the entry is only in its part")
    return thumbs.thumbnail(photos, inbox_slug(photos, found), found, preview)


def item_picture(opened: Session, photos: Photos, item_id: int | None, preview: thumbs.Preview) -> bytes:
    item = None if item_id is None else opened.get(MediaItem, item_id)
    if item is None:
        raise thumbs.NotAPhoto("no such photo")
    slug, path = review.library_file(opened, photos, item)
    return thumbs.thumbnail(photos, slug, path, preview)


def held_picture(opened: Session, photos: Photos, review_id: int | None, preview: thumbs.Preview) -> bytes:
    if review_id is None:
        raise thumbs.NotAPhoto("no such review item")
    return review.thumb(opened, photos, review_id, "export", preview)


def hold_picture(opened: Session, photos: Photos, receipt_id: int) -> Picture:
    key = opened.execute(select(ManagedImportReceipt.resource_key).join(ManagedImportIntent, ManagedImportIntent.id == ManagedImportReceipt.intent_id)
                         .where(ManagedImportReceipt.id == receipt_id, ManagedImportIntent.kind != "transfer")).scalar_one_or_none()
    source = None if key is None else holds.source_of(key)
    if key is None or source is None:
        raise exceptions.NoSuchException(receipt_id)
    if source == "import":
        return lambda preview: entry_picture(opened, photos, holds.number_after(key, "takeout-entry:"), preview)
    if source == "kept":
        return lambda preview: held_picture(opened, photos, holds.number_after(key, managed_ingest.KEPT), preview)
    return lambda preview: item_picture(opened, photos, holds.backfill_item(key), preview)


def backfill_picture(opened: Session, photos: Photos, row_id: int) -> Picture:
    item_id = opened.execute(select(ManagedBackfillItem.item_id).where(ManagedBackfillItem.id == row_id)).scalar_one()
    return lambda preview: item_picture(opened, photos, item_id, preview)


def pixel_picture(opened: Session, photos: Photos, asset_id: int) -> Picture:
    item_id = opened.execute(select(ImmichAsset.original_item_id).where(ImmichAsset.id == asset_id)).scalar_one()
    return lambda preview: item_picture(opened, photos, item_id, preview)


def part_entry_picture(opened: Session, photos: Photos, entry_id: int) -> Picture:
    return lambda preview: entry_picture(opened, photos, entry_id, preview)


LISTED: Final[dict[str, Callable[[Session, Photos, int], Picture]]] = {"backfill": backfill_picture, "pixel": pixel_picture, "part_entry": part_entry_picture}


def picture_of(opened: Session, photos: Photos, kind: str, item_id: int) -> Picture:
    if kind == "hold":
        return hold_picture(opened, photos, item_id)
    if kind == "review" and opened.get(ReviewItem, item_id) is not None:
        return lambda preview: held_picture(opened, photos, item_id, preview)
    if kind in LISTED and exceptions.pictured(opened, kind, item_id):
        return LISTED[kind](opened, photos, item_id)
    raise exceptions.NoSuchException(item_id)


def thumb(opened: Session, photos: Photos, kind: str, item_id: int, preview: thumbs.Preview = exiftool.embedded_preview) -> bytes:
    picture = picture_of(opened, photos, kind, item_id)
    try:
        return picture(preview)
    except NO_PICTURE:
        return thumbs.placeholder()

from __future__ import annotations

import json
import re
from pathlib import PurePosixPath

from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import Select, and_, delete, select
from sqlalchemy.orm import Session

from darkroom.storage import models, paths
from darkroom.storage.models import (Export, GoogleAccount, ManagedAssetOrigin, ManagedAssetVersion, ManagedBackfillDecision, ManagedBackfillItem, ManagedImportIntent,
                                     ManagedPixelSource, MediaItem, Person, Pixel, PixelCopy, made_for)
from darkroom.storage.paths import Photos

if TYPE_CHECKING:
    from sqlalchemy import CursorResult

VERIFIED = "bytes_verified"
SUFFIX = re.compile(r"\.[a-z0-9]{1,10}")
CATALOGUE_FOLDER = models.CATALOGUE_FOLDER


class NotManaged(ValueError):
    pass


def move_to_item(opened: Session, copy: PixelCopy, item: MediaItem) -> None:
    kept = [{column.name: getattr(source, column.name) for column in ManagedPixelSource.__table__.columns if column.name != "id"}
            for source in opened.execute(select(ManagedPixelSource).where(ManagedPixelSource.copy_id == copy.id).order_by(ManagedPixelSource.id)).scalars().all()]
    opened.execute(delete(ManagedPixelSource).where(ManagedPixelSource.copy_id == copy.id))
    copy.item_id = item.id
    opened.flush()
    for values in kept:
        opened.add(ManagedPixelSource(**{**values, "item_id": item.id}))
    opened.flush()


def sent(copy: PixelCopy) -> bool:
    return copy.placed_at is not None or copy.state == "placed"


def drop_unsent(opened: Session, copy: PixelCopy) -> None:
    unsent = and_(PixelCopy.id == copy.id, PixelCopy.placed_at.is_(None), PixelCopy.state.in_(("queued", "pruned")))
    with opened.begin_nested():
        opened.execute(delete(ManagedPixelSource).where(ManagedPixelSource.copy_id.in_(select(PixelCopy.id).where(unsent))))
        dropped = cast("CursorResult[Any]", opened.execute(delete(PixelCopy).where(unsent))).rowcount
        if dropped != 1:
            raise NotManaged("a copy that was sent to a Pixel is never dropped")


def catalogued(path: str) -> bool:
    return PurePosixPath(path).parts[1:2] == (CATALOGUE_FOLDER,)


def retire(opened: Session, copies: Select[int]) -> None:
    opened.execute(delete(ManagedPixelSource).where(ManagedPixelSource.copy_id.in_(copies)))


def stranded(opened: Session, account_id: int) -> bool:
    elsewhere = select(ManagedPixelSource.copy_id).where(ManagedPixelSource.google_account_id != account_id)
    return opened.execute(select(ManagedPixelSource.id).where(ManagedPixelSource.google_account_id == account_id, ManagedPixelSource.copy_id.not_in(elsewhere))
                          .limit(1)).first() is not None


def retire_account(opened: Session, account_id: int) -> None:
    opened.execute(delete(ManagedPixelSource).where(ManagedPixelSource.google_account_id == account_id))


def referenced(opened: Session, item_id: int) -> bool:
    return opened.execute(select(ManagedPixelSource.id).where(ManagedPixelSource.item_id == item_id).limit(1)).first() is not None


def still_sending(opened: Session, item_id: int) -> bool:
    return opened.execute(select(PixelCopy.id).join(ManagedPixelSource, ManagedPixelSource.copy_id == PixelCopy.id)
                          .where(PixelCopy.item_id == item_id, PixelCopy.state.in_(("queued", "placed"))).limit(1)).first() is not None


def converted(opened: Session, copy_id: int) -> bool:
    return opened.execute(select(ManagedPixelSource.id).where(ManagedPixelSource.copy_id == copy_id).limit(1)).first() is not None


def in_custody(version: ManagedAssetVersion | None, person: Person | None, person_id: int, sha1: str, size: int) -> bool:
    return (version is not None and person is not None and version.person_id == person_id and person.immich_user_id == version.owner_id
            and version.state == VERIFIED and version.library_id is None and version.sha1 == sha1 and version.bytes == size)


def usable(opened: Session, version: ManagedAssetVersion | None, person_id: int, sha1: str, size: int) -> bool:
    return in_custody(version, opened.get(Person, person_id, populate_existing=True), person_id, sha1, size)


def phone_origin(opened: Session, version_id: int) -> bool:
    return opened.execute(select(ManagedAssetOrigin.id).where(ManagedAssetOrigin.version_id == version_id, ManagedAssetOrigin.kind == "phone")
                          .limit(1)).first() is not None


def exported_origins() -> Select[int, int]:
    return (select(ManagedAssetOrigin.version_id, Export.account_id).select_from(ManagedAssetOrigin)
            .join(ManagedImportIntent, ManagedImportIntent.id == ManagedAssetOrigin.intent_id)
            .join(Export, Export.id == ManagedImportIntent.export_id).where(ManagedAssetOrigin.kind == "takeout"))


def chosen_origins() -> Select[int, int | None]:
    return (select(ManagedAssetVersion.id, ManagedBackfillDecision.account_id).select_from(ManagedBackfillDecision)
            .join(ManagedBackfillItem, ManagedBackfillItem.id == ManagedBackfillDecision.backfill_item_id)
            .join(ManagedAssetVersion, ManagedAssetVersion.id == ManagedBackfillItem.version_id)
            .where(ManagedBackfillDecision.action == "source_account", ManagedBackfillDecision.account_id.is_not(None),
                   made_for(ManagedAssetVersion.sha1, ManagedAssetVersion.bytes)))


def takeout_accounts(opened: Session, version_id: int) -> set[int]:
    exported = opened.execute(exported_origins().where(ManagedAssetOrigin.version_id == version_id)).all()
    chosen = opened.execute(chosen_origins().where(ManagedAssetVersion.id == version_id)).all()
    return {account for _version, account in exported} | {int(account) for _version, account in chosen if account is not None}


def returns_home(opened: Session, version_id: int, account_id: int) -> bool:
    return account_id in takeout_accounts(opened, version_id) and not phone_origin(opened, version_id)


def latest(opened: Session, copy_id: int) -> ManagedPixelSource | None:
    return opened.execute(select(ManagedPixelSource).where(ManagedPixelSource.copy_id == copy_id)
                          .order_by(ManagedPixelSource.generation.desc(), ManagedPixelSource.id.desc()).limit(1)
                          .execution_options(populate_existing=True)).scalar_one_or_none()


def sent_home(opened: Session, row: PixelCopy, account_id: int) -> bool:
    found = latest(opened, row.id)
    return found is not None and returns_home(opened, found.version_id, account_id)


def recorded(opened: Session, row: PixelCopy, account_id: int) -> ManagedPixelSource | None:
    return opened.execute(select(ManagedPixelSource).where(ManagedPixelSource.copy_id == row.id, ManagedPixelSource.generation == row.requeued,
                                                           ManagedPixelSource.google_account_id == account_id)
                          .execution_options(populate_existing=True)).scalar_one_or_none()


def of_the_copy(row: PixelCopy, source: ManagedPixelSource, item: MediaItem) -> bool:
    return (source.sha1, source.bytes) == (row.sha1, row.bytes) and (item.sha1, item.bytes) == (row.sha1, row.bytes)


def current(opened: Session, row: PixelCopy, pixel: Pixel) -> ManagedPixelSource | None:
    source = recorded(opened, row, pixel.google_account_id)
    item = opened.get(MediaItem, row.item_id, populate_existing=True)
    if source is None or item is None or row.pixel_id != pixel.id or not of_the_copy(row, source, item):
        return None
    version = opened.get(ManagedAssetVersion, source.version_id, populate_existing=True)
    if not usable(opened, version, row.person_id, row.sha1, row.bytes) or returns_home(opened, source.version_id, pixel.google_account_id):
        return None
    return source


def snapshot(row: PixelCopy) -> str:
    return json.dumps({"state": row.state, "requeued": row.requeued, "always_send": row.always_send, "queued_at": row.queued_at,
                       "placed_at": row.placed_at, "pruned_at": row.pruned_at}, sort_keys=True)


def bind(opened: Session, row: PixelCopy, pixel: Pixel, version: ManagedAssetVersion | None, now: float) -> ManagedPixelSource | None:
    account = opened.get(GoogleAccount, pixel.google_account_id, populate_existing=True)
    if (version is None or account is None or row.pixel_id != pixel.id or recorded(opened, row, account.id) is not None
            or not usable(opened, version, row.person_id, row.sha1, row.bytes) or returns_home(opened, version.id, account.id)):
        return None
    opened.add(ManagedPixelSource(copy_id=row.id, pixel_id=row.pixel_id, item_id=row.item_id, person_id=row.person_id, version_id=version.id,
                                  owner_id=version.owner_id, asset_id=version.asset_id, sha1=version.sha1, bytes=row.bytes, generation=row.requeued,
                                  google_account_id=account.id, destination_email=account.email, copy_snapshot=snapshot(row), recorded_at=now))
    opened.flush()
    return current(opened, row, pixel)


def carried(opened: Session, row: PixelCopy, pixel: Pixel, now: float) -> ManagedPixelSource | None:
    if recorded(opened, row, pixel.google_account_id) is not None:
        return current(opened, row, pixel)
    earlier = latest(opened, row.id)
    if earlier is None or (earlier.sha1, earlier.bytes) != (row.sha1, row.bytes):
        return None
    return bind(opened, row, pixel, opened.get(ManagedAssetVersion, earlier.version_id, populate_existing=True), now)


def copy_name(photos: Photos, slug: str, item_path: str, asset_id: str) -> str:
    try:
        return paths.pixel_copy_name(photos, slug, item_path)
    except (paths.OutsideRoot, ValueError):
        suffix = PurePosixPath(item_path).suffix.lower()
        return f"immich/{asset_id}{suffix if SUFFIX.fullmatch(suffix) else ''}"

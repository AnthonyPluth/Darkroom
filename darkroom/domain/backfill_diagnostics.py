from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from darkroom.domain import transfer_ledger
from darkroom.providers import immich
from darkroom.storage.models import ManagedBackfillItem, MediaItem

PHOTOS: Final = {"jpg": "jpeg", "jpeg": "jpeg", "jfif": "jpeg", "heic": "heic", "heif": "heic", "hif": "heic", "png": "png", "gif": "gif", "webp": "webp",
                 "avif": "avif", "tif": "tiff", "tiff": "tiff", "bmp": "bmp", "dng": "raw", "cr2": "raw", "cr3": "raw", "nef": "raw", "arw": "raw", "orf": "raw",
                 "rw2": "raw", "raf": "raw", "raw": "raw"}
VIDEOS: Final = {"mp4": "mp4", "m4v": "m4v", "mov": "mov", "qt": "mov", "3gp": "3gp", "3g2": "3g2", "mp": "mp", "mv": "mv", "avi": "avi", "mkv": "mkv",
                 "webm": "webm", "mts": "mts", "m2ts": "mts", "mpg": "mpeg", "mpeg": "mpeg", "wmv": "wmv"}
KINDS: Final = {suffix: f"photo_{kind}" for suffix, kind in PHOTOS.items()} | {suffix: f"video_{kind}" for suffix, kind in VIDEOS.items()}
OTHER: Final = "other"
MIB: Final = 1 << 20
SIZES: Final = ((MIB, "under_1mib"), (10 * MIB, "under_10mib"), (100 * MIB, "under_100mib"), (1024 * MIB, "under_1gib"), (4096 * MIB, "under_4gib"))
EMPTY: Final = "empty"
LARGEST: Final = "4gib_or_more"
HOUR: Final = 3600.0
AGES: Final = ((HOUR, "under_1h"), (6 * HOUR, "under_6h"), (24 * HOUR, "under_1d"), (72 * HOUR, "under_3d"), (168 * HOUR, "under_7d"))
OLDEST_AGE: Final = "7d_or_more"
PENDING: Final = "pending"
VERSION: Final = re.compile(r"v?\d{1,4}\.\d{1,4}\.\d{1,4}")
SEPARATOR: Final = "__"


@dataclass(frozen=True)
class Stalled:
    cause: str
    kind: str
    bytes: int


def kind_of(name: str) -> str:
    return KINDS.get(PurePosixPath(name).suffix.lower().removeprefix("."), OTHER)


def size_of(count: int) -> str:
    if count <= 0:
        return EMPTY
    return next((name for limit, name in SIZES if count < limit), LARGEST)


def age_of(seconds: float) -> str:
    return next((name for limit, name in AGES if seconds < limit), OLDEST_AGE)


def stalled(cause: str, name: str, count: int) -> Stalled:
    return Stalled(cause, kind_of(name), count)


def by_kind(found: Mapping[int, Stalled]) -> dict[str, int]:
    return dict(sorted(Counter(f"{one.cause}{SEPARATOR}{one.kind}" for one in found.values()).items()))


def by_size(found: Mapping[int, Stalled]) -> dict[str, int]:
    return dict(sorted(Counter(f"{one.cause}{SEPARATOR}{size_of(one.bytes)}" for one in found.values()).items()))


def bytes_by_cause(found: Mapping[int, Stalled]) -> dict[str, int]:
    totals: Counter[str] = Counter()
    for one in found.values():
        totals[one.cause] += max(one.bytes, 0)
    return dict(sorted(totals.items()))


def pending_ages(opened: Session, person_id: int, now: float) -> dict[str, int]:
    rows = opened.execute(select(ManagedBackfillItem.since, ManagedBackfillItem.checked_at).join(MediaItem, MediaItem.id == ManagedBackfillItem.item_id)
                          .where(ManagedBackfillItem.person_id == person_id, ManagedBackfillItem.outcome == "exception",
                                 ManagedBackfillItem.reason == PENDING, ~transfer_ledger.moved(person_id))).tuples().all()
    if not rows:
        return {}
    ages = Counter(age_of(max(now - since, 0.0)) for since, _checked in rows)
    oldest = max(max(now - since, 0.0) for since, _checked in rows)
    again = sum(1 for since, checked in rows if checked > since)
    return {"items": len(rows), "checked_again": again, "oldest_hours": int(oldest // HOUR), **dict(sorted(ages.items()))}


def version_of(value: str | None) -> str:
    return value if value is not None and VERSION.fullmatch(value) else "unknown"


def failure_of(error: immich.ImmichFailed) -> str:
    if isinstance(error, immich.NotOwner):
        return "not_owner"
    if isinstance(error.status, int) and not isinstance(error.status, bool):
        return f"failed_http_{error.status}"
    return "unreachable" if isinstance(error, immich.Unavailable) else "failed"


def account_fields(reader: immich.ManagedReader, pending_bytes: int) -> dict[str, int | str | bool]:
    try:
        found = reader.account()
    except immich.ImmichFailed as error:
        return {"read": failure_of(error)}
    fields: dict[str, int | str | bool] = {"read": "ok", "version": version_of(found.version), "pending_bytes": pending_bytes}
    if found.used_bytes is not None:
        fields["used_bytes"] = found.used_bytes
    if found.quota_bytes is None:
        return fields | {"quota": "unlimited"}
    if isinstance(found.quota_bytes, str):
        return fields | {"quota": immich.QUOTA_ABSENT}
    fields |= {"quota": "limited", "quota_bytes": found.quota_bytes}
    if found.used_bytes is not None:
        fields |= {"free_bytes": found.quota_bytes - found.used_bytes, "over_quota": found.used_bytes >= found.quota_bytes}
    return fields

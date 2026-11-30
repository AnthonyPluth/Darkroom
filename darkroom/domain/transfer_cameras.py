from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from darkroom.providers.immich import Nearby

UNKNOWN_LABEL = "Unknown camera"
UNKNOWN_ID = "unknown"
SAMPLES = 3


@dataclass(frozen=True)
class Camera:
    id: str
    label: str
    count: int
    samples: tuple[str, ...]
    first: str
    last: str
    approximate: bool


@dataclass(frozen=True)
class Photo:
    id: str
    name: str
    taken: str


def clean(value: str | None) -> str:
    return " ".join((value or "").split())


def camera_label(make: str | None, model: str | None) -> str:
    made, modelled = clean(make), clean(model)
    if not made and not modelled:
        return UNKNOWN_LABEL
    if not made or (modelled and modelled.casefold().startswith(made.casefold())):
        return modelled
    return made if not modelled else f"{made} {modelled}"


def camera_id(make: str | None, model: str | None) -> str:
    made, modelled = clean(make).casefold(), clean(model).casefold()
    if not made and not modelled:
        return UNKNOWN_ID
    return hashlib.sha256(f"{made}\0{modelled}".encode()).hexdigest()[:16]


FIXED_ZONE = re.compile(r"UTC(?:([+-])(\d{1,2})(?::?(\d{2}))?)?")


def zone_of(name: str | None) -> tzinfo | None:
    if name is None:
        return None
    fixed = FIXED_ZONE.fullmatch(name.strip())
    if fixed is not None:
        if fixed.group(1) is None:
            return UTC
        hours, minutes = int(fixed.group(2)), int(fixed.group(3) or 0)
        if hours > 14 or minutes > 59:
            return None
        sign = -1 if fixed.group(1) == "-" else 1
        return timezone(sign * timedelta(hours=hours, minutes=minutes))
    try:
        return ZoneInfo(name.strip())
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def local_day(shot: Nearby) -> tuple[date, bool]:
    zone = zone_of(shot.zone)
    if zone is None:
        return shot.taken.astimezone(UTC).date(), False
    return shot.taken.astimezone(zone).date(), True


def day_of(shot: Nearby) -> str:
    return local_day(shot)[0].isoformat()


def group(shots: Sequence[Nearby]) -> list[Camera]:
    grouped: dict[str, list[Nearby]] = {}
    labels: dict[str, str] = {}
    for shot in shots:
        key = camera_id(shot.make, shot.model)
        grouped.setdefault(key, []).append(shot)
        labels.setdefault(key, camera_label(shot.make, shot.model))
    cameras = []
    for key, found in grouped.items():
        newest = sorted(found, key=lambda shot: (shot.taken, shot.asset.id), reverse=True)
        days = sorted(local_day(shot)[0] for shot in found)
        cameras.append(Camera(key, labels[key], len(found), tuple(shot.asset.id for shot in newest[:SAMPLES]), days[0].isoformat(), days[-1].isoformat(),
                              any(not local_day(shot)[1] for shot in found)))
    return sorted(cameras, key=lambda camera: (-camera.count, camera.label.casefold(), camera.id))


def photos_of(shots: Sequence[Nearby], camera: str, since: date | None, until: date | None) -> list[Photo]:
    chosen = [shot for shot in shots if camera_id(shot.make, shot.model) == camera
              and (since is None or local_day(shot)[0] >= since) and (until is None or local_day(shot)[0] <= until)]
    chosen.sort(key=lambda shot: (shot.taken, shot.asset.id), reverse=True)
    return [Photo(shot.asset.id, shot.asset.file_name, shot.taken.isoformat().replace("+00:00", "Z")) for shot in chosen]

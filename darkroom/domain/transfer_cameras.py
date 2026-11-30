from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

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


def day_of(shot: Nearby) -> str:
    return shot.taken.date().isoformat()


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
        cameras.append(Camera(key, labels[key], len(found), tuple(shot.asset.id for shot in newest[:SAMPLES]), day_of(newest[-1]), day_of(newest[0])))
    return sorted(cameras, key=lambda camera: (-camera.count, camera.label.casefold(), camera.id))


def photos_of(shots: Sequence[Nearby], camera: str, since: date | None, until: date | None) -> list[Photo]:
    chosen = [shot for shot in shots if camera_id(shot.make, shot.model) == camera
              and (since is None or shot.taken.date() >= since) and (until is None or shot.taken.date() <= until)]
    chosen.sort(key=lambda shot: (shot.taken, shot.asset.id), reverse=True)
    return [Photo(shot.asset.id, shot.asset.file_name, shot.taken.isoformat().replace("+00:00", "Z")) for shot in chosen]

from __future__ import annotations

import hashlib
import random
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import NamedTuple
from datetime import UTC, date, timedelta

from darkroom.domain import managed_metadata
from darkroom.providers.immich import CAMERA_PAGE, CameraSearch, ManagedReader, Nearby

UNKNOWN_LABEL = "Unknown camera"
UNKNOWN_ID = "unknown"
SAMPLES = 3
PREVIEW = 24
PAGE = CAMERA_PAGE
PARTIAL_PAGE = 100
UNKNOWN_SAMPLE = 1000
PROBE = 100
MOST_WALKED_PAGES = 20
SURVEY_AT_ONCE = 4
CAMERA_ID_LENGTH = 16
HEX = frozenset("0123456789abcdef")
TOO_WIDE = "that camera has too many photos to count one date range here; narrow the dates or move without dates"


class RangeTooWide(RuntimeError):
    pass
Term = tuple[int, CameraSearch]


@dataclass(frozen=True)
class Variant:
    make: str | None
    model: str | None
    terms: tuple[Term, ...]

    def matches(self, shot: Nearby) -> bool:
        return (clean(shot.make) or None) == (clean(self.make) or None) and (clean(shot.model) or None) == (clean(self.model) or None)

    @property
    def search(self) -> CameraSearch:
        return CameraSearch(self.make, self.model)

    @property
    def exact(self) -> bool:
        return self.make is not None and self.model is not None


@dataclass(frozen=True)
class Camera:
    id: str
    label: str
    count: int
    samples: tuple[str, ...]
    first: str
    last: str
    approximate: bool
    variants: tuple[Variant, ...]
    estimate: bool = False


@dataclass(frozen=True)
class Photo:
    id: str
    name: str
    taken: str


@dataclass(frozen=True)
class Preview:
    photos: tuple[Photo, ...]
    total: int
    estimate: bool = False


@dataclass(frozen=True)
class IdPage:
    ids: tuple[str, ...]
    following: str | None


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
    return hashlib.sha256(f"{made}\0{modelled}".encode()).hexdigest()[:CAMERA_ID_LENGTH]


def well_formed(wanted: str) -> bool:
    return wanted == UNKNOWN_ID or (len(wanted) == CAMERA_ID_LENGTH and all(letter in HEX for letter in wanted))


def local_day(shot: Nearby) -> tuple[date, bool]:
    try:
        minutes = managed_metadata.zone_offset(shot.zone, shot.taken.timestamp()) if shot.zone else None
        if minutes is not None:
            return (shot.taken + timedelta(minutes=minutes)).date(), True
    except (OverflowError, OSError, ValueError):
        pass
    return shot.taken.astimezone(UTC).date(), False


def day_of(shot: Nearby) -> str:
    return local_day(shot)[0].isoformat()


class Counter:
    def __init__(self, reader: ManagedReader) -> None:
        self.reader = reader
        self.known: dict[CameraSearch, int] = {}

    def of(self, search: CameraSearch) -> int:
        if search not in self.known:
            self.known[search] = self.reader.camera_count(search)
        return self.known[search]

    def variant(self, variant: Variant) -> int:
        return max(0, sum(sign * self.of(search) for sign, search in variant.terms))


def at_once[T, R](work: Callable[[T], R], items: Sequence[T]) -> list[R]:
    if len(items) < 2:
        return [work(item) for item in items]
    with ThreadPoolExecutor(max_workers=min(SURVEY_AT_ONCE, len(items)), thread_name_prefix="camera-survey") as pool:
        return list(pool.map(work, items))


def variants_of(reader: ManagedReader) -> list[Variant]:
    found: list[Variant] = []
    pairs: list[tuple[str, str]] = []
    models_of: dict[str, list[str]] = {}
    makes_of: dict[str, list[str]] = {}
    makes = reader.camera_names(None, False)
    *listed, every_model = at_once(lambda make: reader.camera_names(make, True), [*makes, None])
    for make, models in zip(makes, listed, strict=True):
        models_of[make] = models
        for model in models:
            pairs.append((make, model))
            makes_of.setdefault(model, []).append(make)
    for make, model in pairs:
        found.append(Variant(make, model, ((1, CameraSearch(make, model)),)))
    for make, models in models_of.items():
        found.append(Variant(make, None, ((1, CameraSearch(make)), *((-1, CameraSearch(make, model)) for model in models))))
    loose: list[Variant] = []
    for model in sorted(set(every_model) | set(makes_of)):
        loose.append(Variant(None, model, ((1, CameraSearch(None, model)), *((-1, CameraSearch(make, model)) for make in makes_of.get(model, [])))))
    found.extend(loose)
    found.append(Variant(None, None, ((1, CameraSearch()), *((-1, CameraSearch(make)) for make in models_of),
                                      *((-sign, search) for variant in loose for sign, search in variant.terms))))
    return found


def partial_page(reader: ManagedReader, variant: Variant, page: int, newest_first: bool) -> tuple[list[Nearby], int | None]:
    narrowed = CameraSearch(variant.make, variant.model)
    size = SAMPLES if variant.exact else PARTIAL_PAGE
    found = reader.camera_page(narrowed, page, size, newest_first)
    return [shot for shot in found.found if variant.matches(shot)], found.following


def newest_and_first(reader: ManagedReader, variant: Variant) -> tuple[list[Nearby], Nearby | None]:
    if variant.make is None and variant.model is None:
        shots = sorted((shot for shot in reader.camera_random(CameraSearch(), UNKNOWN_SAMPLE) if variant.matches(shot)), key=lambda shot: (shot.taken, shot.asset.id))
        return shots[::-1][:SAMPLES], (shots[0] if shots else None)
    newest, _ = partial_page(reader, variant, 1, True)
    oldest, _ = partial_page(reader, variant, 1, False)
    return newest[:SAMPLES], (oldest[0] if oldest else None)


def local_in(shot: Nearby, since: date | None, until: date | None) -> bool:
    day = local_day(shot)[0]
    return (since is None or day >= since) and (until is None or day <= until)


def walk_all(reader: ManagedReader, variant: Variant, since: date | None, until: date | None, most: int | None = None) -> list[Nearby]:
    found: list[Nearby] = []
    page = 1
    while True:
        if most is not None and page > most:
            raise RangeTooWide(TOO_WIDE)
        shots = reader.camera_page(CameraSearch(variant.make, variant.model, since, until), page, CAMERA_PAGE, True)
        found.extend(shot for shot in shots.found if variant.matches(shot) and local_in(shot, since, until))
        if shots.following is None:
            return found
        page = shots.following


class Counted(NamedTuple):
    total: int
    exact: bool


def counted_variant(reader: ManagedReader, counter: Counter, variant: Variant) -> Counted:
    counted = counter.variant(variant)
    if counted == 0:
        return Counted(0, True)
    if reader.camera_shared(CameraSearch(variant.make, variant.model), PROBE):
        try:
            return Counted(len(walk_all(reader, variant, None, None, MOST_WALKED_PAGES)), True)
        except RangeTooWide:
            return Counted(counted, False)
    return Counted(counted, True)


def counted_all(reader: ManagedReader, variants: Sequence[Variant]) -> Counter:
    counter = Counter(reader)
    searches = list(dict.fromkeys(search for variant in variants for _, search in variant.terms))
    counter.known.update(zip(searches, at_once(reader.camera_count, searches), strict=True))
    return counter


def survey(reader: ManagedReader) -> list[Camera]:
    variants = variants_of(reader)
    counter = counted_all(reader, variants)
    counted = zip(variants, at_once(lambda variant: counted_variant(reader, counter, variant), variants), strict=True)
    grouped: dict[str, list[tuple[Variant, Counted]]] = {}
    for variant, found in counted:
        if found.total > 0:
            grouped.setdefault(camera_id(variant.make, variant.model), []).append((variant, found))
    present = [variant for members in grouped.values() for variant, _ in members]
    ends = dict(zip(present, at_once(lambda variant: newest_and_first(reader, variant), present), strict=True))
    cameras = []
    for key, members in grouped.items():
        newest: list[Nearby] = []
        firsts: list[Nearby] = []
        for variant, _ in members:
            latest, earliest = ends[variant]
            newest.extend(latest)
            if earliest is not None:
                firsts.append(earliest)
        newest.sort(key=lambda shot: (shot.taken, shot.asset.id), reverse=True)
        edges = newest + firsts
        days = sorted(local_day(shot)[0] for shot in edges)
        head = members[0][0]
        cameras.append(Camera(key, camera_label(head.make, head.model), sum(found.total for _, found in members), tuple(shot.asset.id for shot in newest[:SAMPLES]),
                              days[0].isoformat() if days else "", days[-1].isoformat() if days else "", any(not local_day(shot)[1] for shot in edges),
                              tuple(variant for variant, _ in members), any(not found.exact for _, found in members)))
    return sorted(cameras, key=lambda camera: (-camera.count, camera.label.casefold(), camera.id))


def photo_of(shot: Nearby) -> Photo:
    return Photo(shot.asset.id, shot.asset.file_name, shot.taken.isoformat().replace("+00:00", "Z"))


def total_of(reader: ManagedReader, camera: Camera) -> Counted:
    counter = Counter(reader)
    found = [counted_variant(reader, counter, variant) for variant in camera.variants]
    return Counted(sum(each.total for each in found), all(each.exact for each in found))


def preview(reader: ManagedReader, camera: Camera, since: date | None, until: date | None, size: int = PREVIEW) -> Preview:
    chosen: dict[str, Nearby] = {}
    if since is not None or until is not None:
        for variant in camera.variants:
            for shot in walk_all(reader, variant, since, until, MOST_WALKED_PAGES):
                chosen.setdefault(shot.asset.id, shot)
        total, exact = len(chosen), True
    else:
        for variant in camera.variants:
            asked = UNKNOWN_SAMPLE if not variant.exact else size
            for shot in reader.camera_random(CameraSearch(variant.make, variant.model), min(asked, 1000)):
                if variant.matches(shot):
                    chosen.setdefault(shot.asset.id, shot)
        total, exact = total_of(reader, camera)
    shown = random.sample(list(chosen.values()), min(size, len(chosen)))
    shown.sort(key=lambda shot: (shot.taken, shot.asset.id), reverse=True)
    return Preview(tuple(photo_of(shot) for shot in shown), total, not exact)


def id_page(reader: ManagedReader, variants: Sequence[Variant], since: date | None, until: date | None, cursor: str | None) -> IdPage:
    position, page = 0, 1
    if cursor is not None:
        head, _, tail = cursor.partition(":")
        if not head.isdigit() or not tail.isdigit() or int(tail) < 1 or int(head) >= len(variants):
            raise ValueError("not a place in this camera's photos")
        position, page = int(head), int(tail)
    variant = variants[position]
    found = reader.camera_page(CameraSearch(variant.make, variant.model, since, until), page, CAMERA_PAGE, True)
    ids = tuple(shot.asset.id for shot in found.found if variant.matches(shot) and local_in(shot, since, until))
    if found.following is not None:
        return IdPage(ids, f"{position}:{found.following}")
    if position + 1 < len(variants):
        return IdPage(ids, f"{position + 1}:1")
    return IdPage(ids, None)


def within(shot: Nearby, since: date | None, until: date | None) -> bool:
    return local_in(shot, since, until)


def cameras_from(shots: Sequence[Nearby]) -> list[Camera]:
    grouped: dict[str, list[Nearby]] = {}
    for shot in shots:
        grouped.setdefault(camera_id(shot.make, shot.model), []).append(shot)
    cameras = []
    for key, found in grouped.items():
        newest = sorted(found, key=lambda shot: (shot.taken, shot.asset.id), reverse=True)
        days = sorted(local_day(shot)[0] for shot in found)
        variants = tuple(Variant(make, model, ()) for make, model in dict.fromkeys((shot.make, shot.model) for shot in found))
        cameras.append(Camera(key, camera_label(found[0].make, found[0].model), len(found), tuple(shot.asset.id for shot in newest[:SAMPLES]), days[0].isoformat(), days[-1].isoformat(),
                              any(not local_day(shot)[1] for shot in found), variants))
    return sorted(cameras, key=lambda camera: (-camera.count, camera.label.casefold(), camera.id))


def chosen_from(shots: Sequence[Nearby], camera: Camera, since: date | None, until: date | None) -> list[Nearby]:
    return sorted((shot for shot in shots if camera_id(shot.make, shot.model) == camera.id and within(shot, since, until)),
                  key=lambda shot: (shot.taken, shot.asset.id), reverse=True)


def preview_from(shots: Sequence[Nearby], camera: Camera, since: date | None, until: date | None) -> Preview:
    chosen = chosen_from(shots, camera, since, until)
    shown = sorted(random.sample(chosen, min(PREVIEW, len(chosen))), key=lambda shot: (shot.taken, shot.asset.id), reverse=True)
    return Preview(tuple(photo_of(shot) for shot in shown), len(chosen))

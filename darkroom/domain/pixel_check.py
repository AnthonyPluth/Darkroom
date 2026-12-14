from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Protocol

from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from darkroom.domain import events, pixel_folder, share_check
from darkroom.storage import db, paths
from darkroom.storage.models import Event, MediaItem, Person, Pixel, PixelCopy, PixelTransport, StoredSetting
from darkroom.storage.settings_keys import SHARE_SENTINEL
from darkroom.storage.paths import Photos

UNACCOUNTED = "pixel_files_unaccounted"
RECHECK_SECONDS = 24 * 3600.0
PROGRESS_EVERY = 100

Listing = tuple[tuple[str, ...], ...]


@dataclass
class Checked:
    checked: int = 0
    intact: int = 0
    requeued: int = 0
    adopted: int = 0
    unaccounted: dict[int, int] = field(default_factory=dict)
    hashed: int = field(default=0, compare=False)
    total: int = field(default=0, compare=False)
    stopped: bool = field(default=False, compare=False)
    oldest: float | None = field(default=None, compare=False)


class Watcher(Protocol):
    def reporting(self, pixel_id: int) -> bool: ...

    def finished(self, pixel_id: int, unaccounted: int, listed: Listing) -> None: ...


def intact(photos: Photos, pixel_id: int, slug: str | None, name: str | None, sha1: str, size: int, single_name: bool = False) -> bool:
    if slug is None or name is None:
        return False
    try:
        return paths.pixel_copy_intact(photos, pixel_id, slug, name, sha1, size, single_name=single_name)
    except (paths.OutsideRoot, OSError):
        return False


def proof_of(photos: Photos, pixel_id: int, slug: str | None, name: str | None, sha1: str, size: int) -> os.stat_result | None:
    if slug is None or name is None:
        return None
    try:
        return paths.pixel_copy_proof(photos, pixel_id, slug, name, sha1, size)
    except (paths.OutsideRoot, OSError):
        return None


def identity_of(found: os.stat_result, sha1: str) -> str:
    return f"{found.st_dev}:{found.st_ino}:{found.st_size}:{found.st_mtime_ns}:{found.st_ctime_ns}:{sha1}"


def still_proven(photos: Photos, pixel_id: int, slug: str | None, hashed: tuple[str, str | None, str, int], proof: tuple[float | None, str | None],
                 trusted_since: float | None, now: float) -> bool:
    checked_at, identity = proof
    if trusted_since is None or checked_at is None or identity is None or not trusted_since <= checked_at <= now or slug is None or hashed[1] is None:
        return False
    try:
        found = paths.pixel_copy_identity(photos, pixel_id, slug, hashed[1])
    except (paths.OutsideRoot, OSError):
        return False
    return found is not None and found.st_size == hashed[3] and identity_of(found, hashed[2]) == identity


def mark_for_replacement(opened: Session, row: PixelCopy, now: float) -> None:
    row.state, row.checked_at, row.checked_identity = "queued", None, None
    events.record(opened, now, "pixel_copy_missing", f"pixel {row.pixel_id}", f"copy {row.id}")


def recorded(row: PixelCopy) -> tuple[str, str | None, str, int]:
    return row.state, row.name, row.sha1, row.bytes


def check_copy(opened: Session, photos: Photos, copy_id: int, now: float, trusted_since: float | None, accounted: set[tuple[int, str, str]],
               checked: Checked) -> None:
    row = opened.get(PixelCopy, copy_id, populate_existing=True)
    if row is None or row.state != "placed":
        opened.commit()
        return
    person = opened.get(Person, row.person_id)
    hashed, pixel_id, slug, proof = recorded(row), row.pixel_id, None if person is None else person.slug, (row.checked_at, row.checked_identity)
    opened.commit()
    if still_proven(photos, pixel_id, slug, hashed, proof, trusted_since, now) and slug is not None and hashed[1] is not None and proof[0] is not None:
        checked.checked += 1
        checked.intact += 1
        checked.oldest = proof[0] if checked.oldest is None else min(checked.oldest, proof[0])
        accounted.add((pixel_id, slug, hashed[1]))
        return
    found = proof_of(photos, pixel_id, slug, hashed[1], hashed[2], hashed[3])
    checked.hashed += 1
    pixel_folder.lock_copy(opened, copy_id)
    row = opened.get(PixelCopy, copy_id, populate_existing=True)
    if row is None or recorded(row) != hashed:
        opened.commit()
        return
    checked.checked += 1
    if found is not None and slug is not None and hashed[1] is not None:
        checked.intact += 1
        accounted.add((pixel_id, slug, hashed[1]))
        row.checked_at, row.checked_identity = now, identity_of(found, hashed[2])
    else:
        mark_for_replacement(opened, row, now)
        checked.requeued += 1
    opened.commit()


def note_progress(opened: Session, pixel_id: int, done: int, total: int, now: float) -> None:
    db.write_lock(opened)
    row = opened.get(PixelTransport, pixel_id, populate_existing=True)
    if row is None:
        if opened.get(Pixel, pixel_id) is None:
            opened.commit()
            return
        row = PixelTransport(pixel_id=pixel_id, updated=now)
        opened.add(row)
    if row.checking_since is None:
        row.checking_since = now
    row.checked_copies, row.copies_to_check = done, total
    opened.commit()


def note_proven(opened: Session, pixel_id: int) -> None:
    db.write_lock(opened)
    row = opened.get(PixelTransport, pixel_id, populate_existing=True)
    if row is not None:
        row.checking_since, row.checked_copies, row.copies_to_check = None, None, None
    opened.commit()


def check_pixel(opened: Session, photos: Photos, pixel_id: int, now: float, trusted_since: float | None, checked: Checked, watcher: Watcher | None) -> None:
    placed = list(opened.execute(select(PixelCopy.id).where(PixelCopy.pixel_id == pixel_id, PixelCopy.state == "placed").order_by(PixelCopy.id)).scalars())
    opened.commit()
    reporting = watcher is not None and watcher.reporting(pixel_id)
    listed = tuple(paths.pixel_folder_entries(photos, pixel_id))
    checked.total += len(placed)
    if reporting:
        note_progress(opened, pixel_id, 0, len(placed), now)
    accounted: set[tuple[int, str, str]] = set()
    for done, copy_id in enumerate(placed, 1):
        check_copy(opened, photos, copy_id, now, trusted_since, accounted, checked)
        if reporting and done % PROGRESS_EVERY == 0 and done < len(placed):
            note_progress(opened, pixel_id, done, len(placed), now)
    account_for_files(opened, photos, pixel_id, accounted, checked, now)
    if reporting:
        note_proven(opened, pixel_id)
    if watcher is not None:
        watcher.finished(pixel_id, checked.unaccounted.get(pixel_id, 0), listed)


def check(opened: Session, photos: Photos, now: float, only: frozenset[int] | None = None, trusted_since: float | None = None,
          watcher: Watcher | None = None) -> Checked:
    checked = Checked()
    pixel_rows = select(Pixel.id).order_by(Pixel.id)
    if only is not None:
        pixel_rows = pixel_rows.where(Pixel.id.in_(only))
    pixel_ids = list(opened.execute(pixel_rows).scalars())
    opened.commit()
    try:
        for pixel_id in pixel_ids:
            check_pixel(opened, photos, pixel_id, now, trusted_since, checked, watcher)
    except OperationalError as error:
        if not db.is_busy(error):
            raise
        opened.rollback()
        checked.stopped = True
    return checked


def expected_name(photos: Photos, slug: str, relative: str) -> str | None:
    try:
        return paths.pixel_copy_name(photos, slug, relative)
    except (paths.OutsideRoot, ValueError, OSError):
        return None


def adoptable(opened: Session, photos: Photos, pixel_id: int) -> dict[tuple[str, str], int]:
    found: dict[tuple[str, str], int] = {}
    rows = opened.execute(
        select(PixelCopy.id, Person.slug, MediaItem.path).join(Person, Person.id == PixelCopy.person_id).join(MediaItem, MediaItem.id == PixelCopy.item_id)
        .where(PixelCopy.pixel_id == pixel_id, PixelCopy.state == "queued", PixelCopy.placed_at.is_(None)).order_by(PixelCopy.id)
    ).all()
    for copy_id, slug, relative in rows:
        name = expected_name(photos, slug, relative)
        if name is not None:
            found.setdefault((slug, name), copy_id)
    return found


def still_adoptable(opened: Session, photos: Photos, row: PixelCopy, slug: str, name: str) -> bool:
    item, person = opened.get(MediaItem, row.item_id, populate_existing=True), opened.get(Person, row.person_id, populate_existing=True)
    if item is None or person is None or person.slug != slug or item.person_id != row.person_id or item.sha1 != row.sha1:
        return False
    return row.placed_at is None and pixel_folder.serves(opened, row.pixel_id, row.person_id) and expected_name(photos, slug, item.path) == name


def adopt(opened: Session, photos: Photos, copy_id: int, slug: str, name: str, now: float) -> bool:
    row = opened.get(PixelCopy, copy_id, populate_existing=True)
    if row is None or row.state != "queued":
        opened.commit()
        return False
    hashed, pixel_id = recorded(row), row.pixel_id
    opened.commit()
    if not intact(photos, pixel_id, slug, name, hashed[2], hashed[3], single_name=True):
        return False
    pixel_folder.lock_copy(opened, copy_id)
    row = opened.get(PixelCopy, copy_id, populate_existing=True)
    if row is None or recorded(row) != hashed or not still_adoptable(opened, photos, row, slug, name):
        opened.commit()
        return False
    row.state, row.name, row.placed_at, row.pruned_at = "placed", name, now, None
    events.record(opened, now, "pixel_copy_adopted", f"pixel {pixel_id}", f"copy {copy_id}")
    opened.commit()
    return True


def awaiting_replacement(opened: Session, pixel_id: int) -> set[tuple[str, str]]:
    rows = opened.execute(
        select(Person.slug, PixelCopy.name).join(Person, Person.id == PixelCopy.person_id)
        .where(PixelCopy.pixel_id == pixel_id, pixel_folder.replacing(), PixelCopy.name.is_not(None))
    ).all()
    return {(slug, name) for slug, name in rows if name is not None}


def account_for_files(opened: Session, photos: Photos, pixel_id: int, accounted: set[tuple[int, str, str]], checked: Checked, now: float) -> None:
    waiting, replacing = adoptable(opened, photos, pixel_id), awaiting_replacement(opened, pixel_id)
    opened.commit()
    unaccounted = 0
    for parts in paths.pixel_folder_entries(photos, pixel_id):
        if len(parts) > 1:
            slug, name = parts[0], "/".join(parts[1:])
            if (pixel_id, slug, name) in accounted or (slug, name) in replacing:
                continue
            copy_id = waiting.get((slug, name))
            if copy_id is not None and adopt(opened, photos, copy_id, slug, name, now):
                checked.adopted += 1
                continue
        unaccounted += 1
    if unaccounted:
        checked.unaccounted[pixel_id] = unaccounted
    report_unaccounted(opened, pixel_id, unaccounted, now)


def report_unaccounted(opened: Session, pixel_id: int, count: int, now: float) -> None:
    db.write_lock(opened)
    subject, detail = f"pixel {pixel_id}", f"files {count}"
    last = opened.execute(select(Event.detail).where(Event.type == UNACCOUNTED, Event.subject == subject).order_by(Event.id.desc()).limit(1)).scalar_one_or_none()
    if (last or "files 0") != detail:
        events.record(opened, now, UNACCOUNTED, subject, detail)
    opened.commit()


def replacing_pixels(opened: Session) -> list[int]:
    return list(opened.execute(select(PixelCopy.pixel_id).where(pixel_folder.replacing()).distinct().order_by(PixelCopy.pixel_id)).scalars())


def held(opened: Session, pixel_id: int, checked_since_start: bool) -> bool:
    if not checked_since_start:
        return True
    return opened.execute(select(PixelCopy.id).where(PixelCopy.pixel_id == pixel_id, pixel_folder.replacing()).limit(1)).first() is not None


def share_changed_at(opened: Session) -> float:
    bound = opened.execute(select(StoredSetting.updated).where(StoredSetting.name == SHARE_SENTINEL)).scalar_one_or_none()
    last = opened.execute(select(func.max(Event.time)).where(Event.type.in_((share_check.FAILED, share_check.BOUND)),
                                                             Event.subject == share_check.SUBJECT)).scalar_one_or_none()
    return max(bound or 0.0, last or 0.0)


def listing(photos: Photos, pixel_ids: Iterable[int]) -> dict[int, tuple[tuple[str, ...], ...]]:
    return {pixel_id: tuple(paths.pixel_folder_entries(photos, pixel_id)) for pixel_id in sorted(pixel_ids)}


@dataclass
class PlacedCopyCheck:
    ran: bool = False
    unaccounted: dict[int, int] = field(default_factory=dict)
    ran_at: float = 0.0
    listed: dict[int, Listing] = field(default_factory=dict)
    not_before: float = 0.0
    proven: set[int] = field(default_factory=set)
    started: float | None = None
    done: set[int] = field(default_factory=set)
    oldest: float | None = None

    def every_pixel_due(self, now: float) -> bool:
        return self.started is not None or not self.ran or not self.ran_at <= now < self.ran_at + RECHECK_SECONDS

    def unproven(self, opened: Session) -> set[int]:
        return set(opened.execute(select(Pixel.id)).scalars()) - self.proven

    def proven_pixels(self, opened: Session) -> set[int]:
        return set(opened.execute(select(Pixel.id)).scalars()) & self.proven

    def changed_unaccounted(self, photos: Photos) -> set[int]:
        found = listing(photos, self.unaccounted)
        return {pixel_id for pixel_id in self.unaccounted if found.get(pixel_id) != self.listed.get(pixel_id)}

    def scope(self, opened: Session, photos: Photos, now: float) -> frozenset[int] | None:
        if self.every_pixel_due(now):
            return None
        return frozenset(set(replacing_pixels(opened)) | self.changed_unaccounted(photos) | self.unproven(opened))

    def due(self, opened: Session, photos: Photos, now: float) -> bool:
        found = self.scope(opened, photos, now)
        return found is None or bool(found)

    def trusted_since(self, now: float) -> float:
        start = now if self.started is None else self.started
        return max(self.not_before, start if self.ran else start - RECHECK_SECONDS)

    def run(self, opened: Session, photos: Photos, now: float) -> Checked:
        only = self.scope(opened, photos, now) or None
        if only is None:
            if self.started is None:
                self.started, self.done, self.oldest = now, set(), None
            pixel_ids = frozenset(opened.execute(select(Pixel.id)).scalars()) - self.done
            trusted = self.trusted_since(now)
        else:
            pixel_ids, trusted = only, max(self.not_before, now - RECHECK_SECONDS)
        trusted = max(trusted, share_changed_at(opened))
        opened.commit()
        checked = check(opened, photos, now, pixel_ids, trusted, Pass(self, only is None))
        if only is None:
            self.passed(opened, checked)
        return checked

    def passed(self, opened: Session, checked: Checked) -> None:
        if checked.oldest is not None:
            self.oldest = checked.oldest if self.oldest is None else min(self.oldest, checked.oldest)
        if checked.stopped or self.started is None:
            return
        existing = set(opened.execute(select(Pixel.id)).scalars())
        opened.commit()
        self.unaccounted = {pixel_id: count for pixel_id, count in self.unaccounted.items() if pixel_id in existing}
        self.listed = {pixel_id: found for pixel_id, found in self.listed.items() if pixel_id in self.unaccounted}
        self.ran, self.ran_at = True, self.started if self.oldest is None else min(self.started, self.oldest)
        self.started, self.done, self.oldest = None, set(), None

    def finished(self, pixel_id: int, unaccounted: int, listed: Listing, full: bool) -> None:
        if unaccounted:
            self.unaccounted[pixel_id], self.listed[pixel_id] = unaccounted, listed
        else:
            self.unaccounted.pop(pixel_id, None)
            self.listed.pop(pixel_id, None)
        self.proven.add(pixel_id)
        if full:
            self.done.add(pixel_id)

    def checking(self, pixel_id: int) -> bool:
        return pixel_id not in self.proven

    def held(self, opened: Session, pixel_id: int) -> bool:
        return pixel_id in self.unaccounted or held(opened, pixel_id, pixel_id in self.proven)

    def held_pixels(self, opened: Session) -> list[int]:
        return sorted(set(replacing_pixels(opened)) | set(self.unaccounted))


@dataclass
class Pass:
    owner: PlacedCopyCheck
    full: bool

    def reporting(self, pixel_id: int) -> bool:
        return self.owner.checking(pixel_id)

    def finished(self, pixel_id: int, unaccounted: int, listed: Listing) -> None:
        self.owner.finished(pixel_id, unaccounted, listed, self.full)

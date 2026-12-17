from __future__ import annotations

import hashlib
import io
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Protocol

from PIL import Image, UnidentifiedImageError
from sqlalchemy import select
from sqlalchemy.orm import Session

from darkroom import config
from darkroom.domain import demo, immich_reconcile, thumbs, transfer_cameras
from darkroom.providers import immich
from darkroom.storage import thumb_cache
from darkroom.storage.models import Person

MAX_ORIGINAL = 64 * 1024 * 1024
NO_KEY = "Add your Immich key on the People page, then come back here."
NO_PERSON = "Darkroom does not know which person you are: your sign-in email must match a person's email on the People page."
NO_IMMICH = "Darkroom is not connected to Immich yet."
LISTING_TTL = 120.0
LISTING_ENTRIES = 32
DOWNLOADS_AT_ONCE = 3


class NotReady(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class NoSuchPhoto(LookupError):
    pass


class Source(Protocol):
    def cameras(self) -> list[transfer_cameras.Camera]: ...

    def preview(self, camera: transfer_cameras.Camera, since: date | None, until: date | None) -> transfer_cameras.Preview: ...

    def id_page(self, variants: Sequence[transfer_cameras.Variant], since: date | None, until: date | None, cursor: str | None) -> transfer_cameras.IdPage: ...

    def thumbnail(self, asset_id: str, known_tags: frozenset[str] = frozenset()) -> thumbs.Thumb: ...

    def holds(self, camera_id: str) -> bool: ...

    def kept(self, asset_id: str, sha1: str, known_tags: frozenset[str] = frozenset()) -> thumbs.Thumb: ...


@dataclass
class ListingEntry:
    stamp: float
    fingerprint: str
    cameras: list[transfer_cameras.Camera]


@dataclass
class Flight:
    done: threading.Event = field(default_factory=threading.Event)
    cameras: list[transfer_cameras.Camera] = field(default_factory=list)
    error: BaseException | None = None


@dataclass
class ListingCache:
    ttl: float = LISTING_TTL
    limit: int = LISTING_ENTRIES
    clock: Callable[[], float] = time.monotonic
    entries: OrderedDict[tuple[int, str], ListingEntry] = field(default_factory=OrderedDict)
    lock: threading.Lock = field(default_factory=threading.Lock)
    everyone: int = 0
    generations: dict[int, int] = field(default_factory=dict)
    flights: dict[tuple[int, str, str], Flight] = field(default_factory=dict)

    def generation(self, person_id: int) -> tuple[int, int]:
        return self.everyone, self.generations.get(person_id, 0)

    def held(self, person_id: int, owner_id: str, fingerprint: str) -> ListingEntry | None:
        self.drop_stale(self.clock())
        for other in [slot for slot in self.entries if slot[0] == person_id and slot[1] != owner_id]:
            del self.entries[other]
        found = self.entries.get((person_id, owner_id))
        if found is None or found.fingerprint != fingerprint:
            self.entries.pop((person_id, owner_id), None)
            return None
        self.entries.move_to_end((person_id, owner_id))
        return found

    def peek(self, person_id: int, owner_id: str, key: str) -> list[transfer_cameras.Camera] | None:
        with self.lock:
            found = self.held(person_id, owner_id, hashlib.sha256(key.encode("utf-8")).hexdigest())
            return None if found is None else found.cameras

    def get(self, person_id: int, owner_id: str, key: str, load: Callable[[], list[transfer_cameras.Camera]]) -> list[transfer_cameras.Camera]:
        fingerprint = hashlib.sha256(key.encode("utf-8")).hexdigest()
        flying = (person_id, owner_id, fingerprint)
        with self.lock:
            found = self.held(person_id, owner_id, fingerprint)
            if found is not None:
                return found.cameras
            flight = self.flights.get(flying)
            leading = flight is None
            if flight is None:
                flight = self.flights[flying] = Flight()
            seen = self.generation(person_id)
        if not leading:
            flight.done.wait()
            if flight.error is not None:
                raise flight.error
            return flight.cameras
        try:
            flight.cameras = load()
        except BaseException as error:
            flight.error = error
            raise
        finally:
            with self.lock:
                if self.flights.get(flying) is flight:
                    del self.flights[flying]
                if flight.error is None and self.generation(person_id) == seen:
                    self.entries[(person_id, owner_id)] = ListingEntry(self.clock(), fingerprint, flight.cameras)
                    while len(self.entries) > self.limit:
                        self.entries.popitem(last=False)
            flight.done.set()
        return flight.cameras

    def drop_stale(self, now: float) -> None:
        for slot in [slot for slot, entry in self.entries.items() if now - entry.stamp >= self.ttl]:
            del self.entries[slot]

    def drop_expired(self) -> None:
        with self.lock:
            self.drop_stale(self.clock())

    def invalidate(self, person_id: int | None = None) -> None:
        with self.lock:
            if person_id is None:
                self.everyone += 1
            else:
                self.generations[person_id] = self.generations.get(person_id, 0) + 1
            for slot in [slot for slot in self.entries if person_id is None or slot[0] == person_id]:
                del self.entries[slot]
            for flying in [flying for flying in self.flights if person_id is None or flying[0] == person_id]:
                del self.flights[flying]


LISTINGS = ListingCache()
DOWNLOADS = threading.BoundedSemaphore(DOWNLOADS_AT_ONCE)
THUMB_CACHES: dict[Path, thumb_cache.ThumbCache] = {}
THUMB_CACHES_LOCK = threading.Lock()


def invalidate_library(person_id: int | None = None) -> None:
    LISTINGS.invalidate(person_id)


def drop_expired_listings() -> None:
    LISTINGS.drop_expired()


def thumb_cache_of(data_dir: Path) -> thumb_cache.ThumbCache:
    with THUMB_CACHES_LOCK:
        found = THUMB_CACHES.get(data_dir)
        if found is None:
            found = THUMB_CACHES[data_dir] = thumb_cache.ThumbCache(data_dir)
        return found


def decodes(data: bytes) -> bool:
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
        return True
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        return False


@dataclass(frozen=True)
class ImmichSource:
    reader: immich.ManagedReader
    person_id: int = 0
    cache: thumb_cache.ThumbCache | None = None

    def cameras(self) -> list[transfer_cameras.Camera]:
        self.reader.check_access()
        return LISTINGS.get(self.person_id, self.reader.owner_id, self.reader.key, lambda: transfer_cameras.survey(self.reader))

    def holds(self, camera_id: str) -> bool:
        self.reader.check_access()
        listed = LISTINGS.peek(self.person_id, self.reader.owner_id, self.reader.key)
        if listed is None:
            return transfer_cameras.well_formed(camera_id)
        return any(camera.id == camera_id for camera in listed)

    def preview(self, camera: transfer_cameras.Camera, since: date | None, until: date | None) -> transfer_cameras.Preview:
        self.reader.check_access()
        return transfer_cameras.preview(self.reader, camera, since, until)

    def id_page(self, variants: Sequence[transfer_cameras.Variant], since: date | None, until: date | None, cursor: str | None) -> transfer_cameras.IdPage:
        self.reader.check_access()
        return transfer_cameras.id_page(self.reader, variants, since, until, cursor)

    def cached(self, asset_id: str, sha1: str) -> bytes | None:
        if self.cache is None:
            return None
        return self.cache.read(self.person_id, asset_id, sha1, decodes)

    def thumbnail(self, asset_id: str, known_tags: frozenset[str] = frozenset()) -> thumbs.Thumb:
        if not immich.is_canonical_id(asset_id):
            raise NoSuchPhoto("no such photo")
        try:
            asset = self.reader.get_asset(asset_id)
            if asset.kind != "IMAGE":
                raise NoSuchPhoto("no such photo")
            if asset.sha1 in known_tags:
                return thumbs.Thumb(asset.sha1, None)
            found = self.cached(asset_id, asset.sha1)
            if found is not None:
                return thumbs.Thumb(asset.sha1, found)
            with DOWNLOADS:
                found = self.cached(asset_id, asset.sha1)
                if found is not None:
                    return thumbs.Thumb(asset.sha1, found)
                data = self.download(asset)
        except (immich.NotCustody, immich.NotVisible):
            raise NoSuchPhoto("no such photo") from None
        except immich.ImmichFailed as failure:
            if failure.status == 404:
                raise NoSuchPhoto("no such photo") from None
            raise
        picture = self.scale(data)
        if picture is None:
            return thumbs.Thumb(None, thumbs.placeholder())
        if self.cache is not None:
            self.cache.write(self.person_id, asset_id, asset.sha1, picture)
        return thumbs.Thumb(asset.sha1, picture)

    def kept(self, asset_id: str, sha1: str, known_tags: frozenset[str] = frozenset()) -> thumbs.Thumb:
        if not immich.is_canonical_id(asset_id):
            raise NoSuchPhoto("no such photo")
        self.reader.check_access()
        found = self.cached(asset_id, sha1)
        if found is not None and sha1 in known_tags:
            return thumbs.Thumb(sha1, None)
        if found is None:
            return thumbs.Thumb(None, thumbs.placeholder())
        return thumbs.Thumb(sha1, found)

    def download(self, asset: immich.Asset) -> bytes | None:
        data = bytearray()
        for chunk in self.reader.original_chunks(asset.id, asset.sha1):
            data += chunk
            if len(data) > MAX_ORIGINAL:
                return None
        return bytes(data)

    def scale(self, data: bytes | None) -> bytes | None:
        if data is None:
            return None
        try:
            with Image.open(io.BytesIO(data)) as image:
                return thumbs.scaled(image)
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
            return None


@dataclass(frozen=True)
class Recipient:
    id: int
    name: str


def recipients(opened: Session, person: Person) -> list[Recipient]:
    found = opened.execute(select(Person).where(Person.id != person.id, Person.immich_user_id.is_not(None), Person.immich_api_key_sealed.is_not(None)).order_by(Person.name, Person.id)).scalars()
    return [Recipient(other.id, other.name) for other in found]


def open_source(settings: config.Settings, person: Person) -> Source:
    if not person.immich_user_id or not person.immich_api_key_sealed:
        raise NotReady("no_key", NO_KEY)
    if config.demo_allowed(settings):
        return demo.TransferSource()
    try:
        key = immich_reconcile.person_key(settings, person)
        client = immich.Client.at(settings)
        return ImmichSource(immich.ManagedReader(client, key, person.immich_user_id, access="browse"), person.id, thumb_cache_of(settings.data_dir))
    except immich.NotConfigured:
        raise NotReady("no_immich", NO_IMMICH) from None
    except immich_reconcile.NotReady:
        raise NotReady("no_key", NO_KEY) from None
    except immich.ImmichFailed as failure:
        raise NotReady("no_key", str(failure)) from None

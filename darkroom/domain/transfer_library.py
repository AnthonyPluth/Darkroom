from __future__ import annotations

import io
from dataclasses import dataclass
from typing import Protocol

from PIL import Image, UnidentifiedImageError
from sqlalchemy import select
from sqlalchemy.orm import Session

from darkroom import config
from darkroom.domain import demo, immich_reconcile, thumbs
from darkroom.providers import immich
from darkroom.storage.models import Person

MAX_ORIGINAL = 64 * 1024 * 1024
NO_KEY = "Add your Immich key on the People page, then come back here."
NO_PERSON = "Darkroom does not know which person you are: your sign-in email must match a person's email on the People page."
NO_IMMICH = "Darkroom is not connected to Immich yet."


class NotReady(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class NoSuchPhoto(LookupError):
    pass


class Source(Protocol):
    def shots(self) -> immich.LibraryShots: ...

    def thumbnail(self, asset_id: str) -> bytes: ...


@dataclass(frozen=True)
class ImmichSource:
    reader: immich.ManagedReader

    def shots(self) -> immich.LibraryShots:
        return self.reader.library_shots()

    def thumbnail(self, asset_id: str) -> bytes:
        if not immich.is_canonical_id(asset_id):
            raise NoSuchPhoto("no such photo")
        try:
            asset = self.reader.get_asset(asset_id)
            if asset.kind != "IMAGE":
                raise NoSuchPhoto("no such photo")
            data = bytearray()
            for chunk in self.reader.original_chunks(asset_id, asset.sha1):
                data += chunk
                if len(data) > MAX_ORIGINAL:
                    return thumbs.placeholder()
        except (immich.NotCustody, immich.NotVisible):
            raise NoSuchPhoto("no such photo") from None
        except immich.ImmichFailed as failure:
            if failure.status == 404:
                raise NoSuchPhoto("no such photo") from None
            raise
        try:
            with Image.open(io.BytesIO(data)) as image:
                return thumbs.scaled(image)
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
            return thumbs.placeholder()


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
        return ImmichSource(immich.ManagedReader(client, key, person.immich_user_id, access="read_or_import"))
    except immich.NotConfigured:
        raise NotReady("no_immich", NO_IMMICH) from None
    except immich.ImmichFailed as failure:
        raise NotReady("no_key", str(failure)) from None

from __future__ import annotations

import re

from sqlalchemy import delete as sql_delete
from sqlalchemy import exists, func, or_, select
from sqlalchemy import update as sql_update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from darkroom.domain import accounts, dedupe, events, pixel_folder, pixel_source
from darkroom.providers import syncthing
from darkroom.storage import db
from darkroom.storage.models import Event, GoogleAccount, ImmichAsset, ManagedPixelSource, Person, Pixel, PixelCopy, PixelPerson

COPY_DETAIL = re.compile(r"copy (\d+)(?::|$)")


class NoSuchPixel(LookupError):
    pass


class NoPeople(ValueError):
    pass


class StillHasCopies(ValueError):
    pass


class InvalidDevice(ValueError):
    pass


class DeviceTaken(ValueError):
    pass


class OwnDevice(ValueError):
    pass


DEVICE_TAKEN = "that Syncthing device ID is already another Pixel's; a device can be paired with one Pixel only"
OWN_DEVICE = "that is Darkroom's own device ID; use the one the Syncthing app on the Pixel shows"


def canonical_device(value: str) -> str:
    try:
        return syncthing.device_id(value)
    except syncthing.InvalidDeviceId as error:
        raise InvalidDevice(str(error)) from None


def checked_device(opened: Session, pixel_id: int | None, value: str | None, stored: str | None, own: str | None = None) -> str | None:
    if value is None or (pixel_id is not None and value == stored):
        return value
    device = canonical_device(value)
    if own is not None and device == own:
        raise OwnDevice(OWN_DEVICE)
    for other_id, other in opened.execute(select(Pixel.id, Pixel.syncthing_device_id).where(Pixel.syncthing_device_id.is_not(None))).all():
        if other_id != pixel_id and syncthing.is_device_id(other) and syncthing.device_id(other) == device:
            raise DeviceTaken(DEVICE_TAKEN)
    return device


def get(opened: Session, pixel_id: int) -> Pixel:
    pixel = opened.get(Pixel, pixel_id)
    if pixel is None:
        raise NoSuchPixel(f"no Pixel {pixel_id}")
    return pixel


def listing(opened: Session) -> list[Pixel]:
    return list(opened.execute(select(Pixel).order_by(Pixel.id)).scalars())


def people_of(opened: Session, pixel_id: int) -> list[int]:
    return sorted(opened.execute(select(PixelPerson.person_id).where(PixelPerson.pixel_id == pixel_id)).scalars())


def held_copies(opened: Session, pixel_id: int, sending: dict[int, float | None]) -> int:
    latest: dict[int, tuple[str, float]] = {}
    rows = opened.execute(select(Event.type, Event.detail, Event.time).where(Event.subject == f"pixel {pixel_id}", Event.detail.startswith("copy ")).order_by(Event.id))
    for kind, detail, at in rows:
        found = COPY_DETAIL.match(str(detail))
        if found is not None:
            latest[int(found.group(1))] = (str(kind), float(at))
    held = 0
    for copy_id, placed_at in sending.items():
        kind, at = latest.get(copy_id, ("", 0.0))
        if kind == "pixel_copy_source_held" and (placed_at is None or at > placed_at):
            held += 1
    return held


def queue_counts(opened: Session, pixel_id: int) -> dict[str, object]:
    states = dict(opened.execute(select(PixelCopy.state, func.count(PixelCopy.id)).where(PixelCopy.pixel_id == pixel_id).group_by(PixelCopy.state)).all())
    sending = {copy_id: placed_at for copy_id, placed_at in opened.execute(
        select(PixelCopy.id, PixelCopy.placed_at).join(ManagedPixelSource, ManagedPixelSource.copy_id == PixelCopy.id)
        .where(PixelCopy.pixel_id == pixel_id, PixelCopy.state.in_(("queued", "placed")))).all()}
    served = select(PixelPerson.person_id).where(PixelPerson.pixel_id == pixel_id)
    without_copy = ~exists().where(PixelCopy.pixel_id == pixel_id, PixelCopy.item_id == ImmichAsset.original_item_id)
    refused = opened.execute(select(ImmichAsset.pixel_refusal, func.count(ImmichAsset.id)).where(
        ImmichAsset.person_id.in_(served), ImmichAsset.status.in_(("cataloged", "stored")), ImmichAsset.original_item_id.is_not(None),
        ImmichAsset.pixel_refusal.is_not(None), without_copy).group_by(ImmichAsset.pixel_refusal).order_by(ImmichAsset.pixel_refusal)).all()
    return {"queued": int(states.get("queued", 0)), "placed": int(states.get("placed", 0)), "held": held_copies(opened, pixel_id, sending),
            "not_queueable": {str(reason): int(count) for reason, count in refused}}


def as_dict(opened: Session, pixel: Pixel) -> dict[str, object]:
    return {
        "id": pixel.id,
        "name": pixel.name,
        "syncthing_device_id": pixel.syncthing_device_id,
        "google_account_id": pixel.google_account_id,
        "people_ids": people_of(opened, pixel.id),
        "last_sync": pixel.last_sync,
        "created": pixel.created,
        "queue": queue_counts(opened, pixel.id),
    }


def require_account(opened: Session, account_id: int) -> GoogleAccount:
    return accounts.get(opened, account_id)


def require_people(opened: Session, people_ids: list[int]) -> None:
    if not people_ids:
        raise NoPeople("a Pixel serves at least one person")
    for person_id in people_ids:
        if opened.get(Person, person_id) is None:
            raise accounts.NoSuchPerson(f"no person {person_id}")


def set_people(opened: Session, pixel_id: int, people_ids: list[int]) -> None:
    opened.execute(sql_delete(PixelPerson).where(PixelPerson.pixel_id == pixel_id))
    for person_id in people_ids:
        opened.add(PixelPerson(pixel_id=pixel_id, person_id=person_id))
    opened.flush()


def create(opened: Session, name: str, syncthing_device_id: str | None, account_id: int, people_ids: list[int] | None, now: float,
           own: str | None = None) -> Pixel:
    db.write_lock(opened)
    account = require_account(opened, account_id)
    chosen = people_ids if people_ids is not None else [account.default_person_id]
    require_people(opened, chosen)
    before = accounts.served_people(opened, account_id)
    pixel = Pixel(name=name, syncthing_device_id=checked_device(opened, None, syncthing_device_id, None, own), google_account_id=account_id, created=now)
    opened.add(pixel)
    opened.flush()
    set_people(opened, pixel.id, chosen)
    dedupe.confirm_newly_served(opened, account_id, before)
    events.record(opened, now, "pixel_created", str(pixel.id))
    return pixel


def lock(opened: Session, pixel_id: int) -> None:
    try:
        db.write_lock(opened)
        opened.execute(sql_update(Pixel).where(Pixel.id == pixel_id).values(id=Pixel.id))
    except OperationalError as error:
        if not db.is_busy(error):
            raise
        raise accounts.Busy("Darkroom is busy with another change; try again in a moment") from None


def delivery(opened: Session, pixel: Pixel) -> tuple[str | None, int, list[int]]:
    return pixel.syncthing_device_id, pixel.google_account_id, people_of(opened, pixel.id)


def locked_delivery(opened: Session, pixel_id: int) -> tuple[str | None, int, list[int]]:
    lock(opened, pixel_id)
    return delivery(opened, get(opened, pixel_id))


def update(opened: Session, pixel_id: int, fields: dict[str, object], now: float, own: str | None = None) -> Pixel:
    lock(opened, pixel_id)
    pixel = get(opened, pixel_id)
    typed = fields.get("syncthing_device_id")
    device = checked_device(opened, pixel.id, typed if isinstance(typed, str) else None, pixel.syncthing_device_id, own)
    account_id = fields.get("google_account_id", pixel.google_account_id)
    assert isinstance(account_id, int)
    require_account(opened, account_id)
    chosen = fields.get("people_ids", people_of(opened, pixel.id))
    assert isinstance(chosen, list)
    require_people(opened, chosen)
    require_still_served(opened, pixel, set(chosen) if account_id == pixel.google_account_id else set())
    earlier = set(people_of(opened, pixel.id))
    leaving = earlier - set(chosen)
    moving = account_id != pixel.google_account_id
    require_no_placed_copies(opened, pixel, None if moving else leaving)
    drop_queued_copies(opened, pixel, leaving, now)
    before = accounts.served_people(opened, account_id)
    pixel.google_account_id = account_id
    if "people_ids" in fields:
        set_people(opened, pixel.id, chosen)
    if "name" in fields:
        pixel.name = str(fields["name"])
    if "syncthing_device_id" in fields:
        pixel.syncthing_device_id = device
    opened.flush()
    dedupe.confirm_newly_served(opened, account_id, before)
    if moving or set(chosen) - earlier:
        pixel_folder.requeue_unconfirmed(opened, pixel, None if moving else set(chosen) - earlier, now)
    events.record(opened, now, "pixel_updated", str(pixel.id))
    return pixel


def require_no_placed_copies(opened: Session, pixel: Pixel, people: set[int] | None) -> None:
    query = select(PixelCopy.id).where(PixelCopy.pixel_id == pixel.id, or_(PixelCopy.state == "placed", pixel_folder.replacing()))
    if people is not None:
        if not people:
            return
        query = query.where(PixelCopy.person_id.in_(people))
    if opened.execute(query.limit(1)).first() is not None:
        raise StillHasCopies(f"{pixel.name} still has photos in its folder for the Google account and people it serves now; they leave only once "
                             "Google Photos has them and Darkroom prunes them, so change the Pixel's account or people after that")


def drop_queued_copies(opened: Session, pixel: Pixel, people: set[int], now: float) -> None:
    if not people:
        return
    waiting = [PixelCopy.pixel_id == pixel.id, PixelCopy.state == "queued", PixelCopy.person_id.in_(people)]
    dropped = opened.execute(select(func.count(PixelCopy.id)).where(*waiting)).scalar_one()
    pixel_source.retire(opened, select(PixelCopy.id).where(*waiting))
    opened.execute(sql_delete(PixelCopy).where(*waiting))
    if dropped:
        events.record(opened, now, "pixel_copies_dropped", f"pixel {pixel.id}", f"{dropped} queued photos of people it no longer serves")


def require_still_served(opened: Session, pixel: Pixel, kept: set[int]) -> None:
    account = require_account(opened, pixel.google_account_id)
    still = {account.default_person_id} | accounts.served_by_pixels(opened, account.id, except_pixel_id=pixel.id) | kept
    accounts.require_confirmations_kept(opened, account.id, still)


def delete(opened: Session, pixel_id: int, now: float) -> None:
    lock(opened, pixel_id)
    pixel = get(opened, pixel_id)
    require_still_served(opened, pixel, set())
    waiting = opened.execute(select(PixelCopy.id).where(PixelCopy.pixel_id == pixel.id, PixelCopy.state.in_(("queued", "placed"))).limit(1)).first()
    if waiting is not None:
        raise StillHasCopies(f"{pixel.name} still has photos in its folder or waiting for it; they leave only once Google Photos has them and Darkroom prunes them, "
                             "so delete the Pixel after that")
    pixel_source.retire(opened, select(PixelCopy.id).where(PixelCopy.pixel_id == pixel.id))
    opened.delete(pixel)
    opened.flush()
    events.record(opened, now, "pixel_deleted", str(pixel_id))

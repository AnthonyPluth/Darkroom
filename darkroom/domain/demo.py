from __future__ import annotations

import json
from collections.abc import Sequence
import os
import struct
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from fractions import Fraction
from io import BytesIO
from pathlib import Path

from PIL import ExifTags, Image, ImageDraw
from pillow_heif import register_heif_opener
from sqlalchemy import delete, exists, select
from sqlalchemy.orm import Session

from darkroom import oidc
from darkroom.config import Settings, sign_in_link
from darkroom.domain import (alerts, browser_jobs, events, index, managed_backfill_command, managed_parity, managed_parity_command, media, pixel_check,
                             renewal, share_check, thumbs, transfer_cameras, transport, transport_status)
from darkroom.providers import immich, syncthing
from darkroom.storage import db, kept_log
from darkroom.storage.models import (Alert, BrowserJob, DedupeDecision, Event, Export, ExportPart, GoogleAccount, ImportRun, ManagedAssetVersion, ManagedBackfillDecision,
                                     ManagedBackfillItem, ManagedHoldResolution, ManagedImportIntent, ManagedImportReceipt, MediaItem, OAuthClient, OAuthGrant, OAuthToken, Person, Pixel, PixelPerson, PixelTransport,
                                     ReviewItem, RunRequest, TakeoutEntry, Transfer, TransferCameraMove, TransferHiddenCamera, TransferItem)
from darkroom.storage.paths import Photos, write_once

register_heif_opener()

HOUR = 3600.0
DAY = 86_400.0
MAKE = "Example"
MODEL = "DemoPhone"
MEMBER = oidc.Identity("demo:avery", "avery@example.com", "Avery Example", ("parents",), True)
SOUTH_PACIFIC = (-33.5, -150.25)
NORTH_ATLANTIC = (41.25, -40.5)
INDIAN_OCEAN = (-12.75, 88.5)
OCEANS = frozenset({SOUTH_PACIFIC, NORTH_ATLANTIC, INDIAN_OCEAN})
QUICKTIME_EPOCH = 2_082_844_800
TIMESCALE = 600
MATRIX = struct.pack(">9I", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)
SIZE = (128, 64)


@dataclass(frozen=True)
class DemoPerson:
    slug: str
    name: str
    email: str


@dataclass(frozen=True)
class DemoAccount:
    email: str
    default: str
    pixel: str | None
    syncthing_device_id: str | None
    serves: tuple[str, ...]
    session_state: str
    schedule_days_left: int
    renewal: str | None = None


@dataclass(frozen=True)
class Shot:
    stem: str
    kind: str
    days_ago: int
    clock: str
    offset: str | None
    gps: tuple[float, float] | None
    colour: tuple[int, int, int]
    seconds: float = 0.0


PEOPLE = (
    DemoPerson("avery", "Avery Example", "avery@example.com"),
    DemoPerson("blair", "Blair Example", "blair@example.com"),
    DemoPerson("casey", "Casey Example", "casey@example.com"),
)

RENEWAL_UNSURE = "ScheduleNotConfirmed: Takeout did not confirm a recurring export; check Takeout before trying again"
RENEWAL_FAILED = "UnexpectedPage: the page stayed unrecognised for more than 5 minutes"

def demo_device(label: str) -> str:
    data = f"DEMO{label}".ljust(52, "A")
    return "DEMO-" + "".join(data[start:start + 13] + syncthing.check_character(data[start:start + 13]) for start in range(0, 52, 13))[4:]


ACCOUNTS = (
    DemoAccount("avery.photos@example.com", "avery", "Family Pixel", "DEMO-FAMILY-PIXEL", ("avery", "blair"), "needs_sign_in", 20, RENEWAL_UNSURE),
    DemoAccount("casey.photos@example.com", "casey", "Casey's Pixel", demo_device("CASEY"), ("casey",), "ok", 300),
    DemoAccount("blair.photos@example.com", "blair", "Blair's Pixel", "DEMO-BLAIR-PIXEL", ("blair",), "ok", -10, RENEWAL_FAILED),
)


@dataclass(frozen=True)
class DemoPixel:
    name: str
    account: str
    syncthing_device_id: str | None
    serves: tuple[str, ...]


SHARED_DEVICE = demo_device("SHARED")

PIXELS = (
    DemoPixel("Avery's old Pixel", "avery.photos@example.com", "DEMO-AVERY-OLD-PIXEL", ("avery",)),
    DemoPixel("Casey's work Pixel", "casey.photos@example.com", SHARED_DEVICE, ("casey",)),
    DemoPixel("Casey's spare Pixel", "casey.photos@example.com", SHARED_DEVICE, ("casey",)),
    DemoPixel("Blair's second Pixel", "blair.photos@example.com", "DEMO-BLAIR-SECOND-PIXEL", ("blair",)),
    DemoPixel("Avery's travel Pixel", "avery.photos@example.com", "DEMO-AVERY-TRAVEL-PIXEL", ("avery",)),
)


@dataclass(frozen=True)
class DemoTransport:
    pixel: str
    connected: bool
    seen_ago: float | None
    error: str | None = None
    unaccounted: int = 0


TRANSPORT = (
    DemoTransport("Family Pixel", True, 6 * 60.0),
    DemoTransport("Casey's Pixel", False, 4 * DAY + 2 * HOUR),
    DemoTransport("Blair's Pixel", False, 2 * DAY, transport.HELD, 2),
    DemoTransport("Avery's old Pixel", False, None, transport.INVALID_DEVICE),
    DemoTransport("Casey's work Pixel", False, 3 * DAY, transport.SHARED_DEVICE),
    DemoTransport("Casey's spare Pixel", False, None, transport.SHARED_DEVICE),
    DemoTransport("Blair's second Pixel", False, 2 * DAY + 3 * HOUR, transport.REMOVED),
    DemoTransport("Avery's travel Pixel", False, None, transport.PATH_REFUSED),
)
APPROVED_PIXEL = "Casey's Pixel"
APPROVED_PIXEL_STATES = {"pixel_not_connected": "unknown", "pixel_not_accepted": syncthing.REMOTE_NOT_SHARING, "pixel_accepted": syncthing.REMOTE_VALID}
SYNCTHING_STATES = ("running", "down", "share_check_failed", *APPROVED_PIXEL_STATES)
UNPAIRED = (DemoPixel("Casey's new Pixel", "casey.photos@example.com", None, ("casey",)),)

SHOTS: dict[str, tuple[Shot, ...]] = {
    "avery": (
        Shot("IMG_0001", "jpeg", 2, "09:15:30", "-10:00", SOUTH_PACIFIC, (200, 40, 40)),
        Shot("IMG_0002", "heic", 9, "18:40:05", None, None, (40, 160, 90)),
        Shot("IMG_0003", "live", 45, "12:05:50", "+06:00", INDIAN_OCEAN, (30, 60, 200), 2.5),
        Shot("IMG_0004", "video", 120, "07:30:15", "-03:00", None, (0, 0, 0), 12.0),
    ),
    "blair": (
        Shot("IMG_0101", "jpeg", 3, "16:20:00", None, NORTH_ATLANTIC, (220, 180, 40)),
        Shot("IMG_0102", "jpeg", 30, "11:11:11", "-10:00", SOUTH_PACIFIC, (120, 40, 200)),
        Shot("IMG_0103", "heic", 400, "20:00:00", None, None, (40, 40, 40)),
    ),
    "casey": (
        Shot("IMG_0201", "heic", 1, "08:00:00", "+06:00", INDIAN_OCEAN, (240, 120, 40)),
        Shot("IMG_0202", "jpeg", 75, "13:45:00", None, None, (90, 200, 220)),
        Shot("IMG_0203", "video", 200, "19:05:00", "-03:00", None, (0, 0, 0), 4.0),
    ),
}


@dataclass(frozen=True)
class Summary:
    people: int
    accounts: int
    pixels: int
    originals: int
    indexed: int
    failed: int
    alerts: int


def noon(today: date) -> float:
    return datetime.combine(today, time(12, 0), UTC).timestamp()


def taken_at(shot: Shot, today: date) -> tuple[datetime, float]:
    local = datetime.combine(today - timedelta(days=shot.days_ago), time.fromisoformat(shot.clock))
    offset = media.parse_offset(shot.offset) if shot.offset else None
    return local, media.local_to_utc(local, offset or 0)


def degrees(value: float) -> tuple[Fraction, Fraction, Fraction]:
    whole = abs(value)
    full = int(whole)
    minutes = int((whole - full) * 60)
    seconds = round(((whole - full) * 60 - minutes) * 60 * 10_000)
    return Fraction(full), Fraction(minutes), Fraction(seconds, 10_000)


def exif_for(shot: Shot, local: datetime) -> bytes:
    exif = Image.Exif()
    exif[ExifTags.Base.Make] = MAKE
    exif[ExifTags.Base.Model] = MODEL
    taken = exif.get_ifd(ExifTags.IFD.Exif)
    taken[ExifTags.Base.DateTimeOriginal] = local.strftime("%Y:%m:%d %H:%M:%S")
    if shot.offset:
        taken[ExifTags.Base.OffsetTimeOriginal] = shot.offset
    if shot.gps:
        gps = exif.get_ifd(ExifTags.IFD.GPSInfo)
        gps[ExifTags.GPS.GPSLatitudeRef] = "N" if shot.gps[0] >= 0 else "S"
        gps[ExifTags.GPS.GPSLatitude] = degrees(shot.gps[0])
        gps[ExifTags.GPS.GPSLongitudeRef] = "E" if shot.gps[1] >= 0 else "W"
        gps[ExifTags.GPS.GPSLongitude] = degrees(shot.gps[1])
    return exif.tobytes()


def picture(colour: tuple[int, int, int]) -> Image.Image:
    image = Image.new("RGB", SIZE, colour)
    for x in range(0, SIZE[0], 4):
        image.putpixel((x, x % SIZE[1]), (255 - colour[0], 255 - colour[1], 255 - colour[2]))
    return image


def atom(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + kind + payload


def creation_keys(created_local: str) -> bytes:
    key = b"mdtacom.apple.quicktime.creationdate"
    handler = atom(b"hdlr", bytes(8) + b"mdta" + bytes(13))
    keys = atom(b"keys", struct.pack(">BxxxI", 0, 1) + struct.pack(">I", 4 + len(key)) + key)
    value = atom(b"data", struct.pack(">II", 1, 0) + created_local.encode())
    return atom(b"meta", handler + keys + atom(b"ilst", atom(struct.pack(">I", 1), value)))


def quicktime(created_utc: float, created_local: str, seconds: float, width: int, height: int) -> bytes:
    stamp = int(created_utc) + QUICKTIME_EPOCH
    duration = int(seconds * TIMESCALE)
    mvhd = atom(b"mvhd", struct.pack(">BxxxIIII", 0, stamp, stamp, TIMESCALE, duration) + struct.pack(">IH", 0x10000, 0x100) + bytes(10)
                + MATRIX + bytes(24) + struct.pack(">I", 2))
    tkhd = atom(b"tkhd", struct.pack(">BBBBIIIII", 0, 0, 0, 7, stamp, stamp, 1, 0, duration) + bytes(16) + MATRIX
                + struct.pack(">II", width << 16, height << 16))
    mdhd = atom(b"mdhd", struct.pack(">BxxxIIIIHH", 0, stamp, stamp, TIMESCALE, duration, 0x55C4, 0))
    handler = atom(b"hdlr", bytes(4) + b"mhlr" + b"vide" + bytes(13))
    vmhd = atom(b"vmhd", struct.pack(">BBBBHHHH", 0, 0, 0, 1, 0, 0, 0, 0))
    dinf = atom(b"dinf", atom(b"dref", struct.pack(">BxxxI", 0, 1) + atom(b"url ", struct.pack(">BBBB", 0, 0, 0, 1))))
    avc1 = atom(b"avc1", bytes(6) + struct.pack(">H", 1) + bytes(16) + struct.pack(">HHIIII", width, height, 0x480000, 0x480000, 0, 1)
                + bytes(32) + struct.pack(">Hh", 24, -1))
    stbl = atom(b"stbl", atom(b"stsd", struct.pack(">BxxxI", 0, 1) + avc1) + atom(b"stts", struct.pack(">BxxxIII", 0, 1, 1, duration))
                + atom(b"stsc", struct.pack(">BxxxIIII", 0, 1, 1, 1, 1)) + atom(b"stsz", struct.pack(">BxxxIII", 0, 0, 1, 4))
                + atom(b"stco", struct.pack(">BxxxII", 0, 1, 0)))
    track = atom(b"trak", tkhd + atom(b"mdia", mdhd + handler + atom(b"minf", vmhd + dinf + stbl)))
    ftyp = atom(b"ftyp", b"qt  " + struct.pack(">I", 0x20050300) + b"qt  ")
    return ftyp + atom(b"moov", mvhd + track + creation_keys(created_local)) + atom(b"mdat", bytes(4))


def encoded(shot: Shot, local: datetime, fmt: str) -> bytes:
    out = BytesIO()
    picture(shot.colour).save(out, format=fmt, exif=exif_for(shot, local))
    return out.getvalue()


def create_only(path: Path, content: bytes, utc: float) -> Path:
    write_once(path, [content])
    os.utime(path, (utc, utc))
    return path


def write_shot(folder: Path, shot: Shot, today: date) -> list[Path]:
    local, utc = taken_at(shot, today)
    written: list[Path] = []
    if shot.kind in ("jpeg", "heic", "live"):
        suffix, fmt = (".JPG", "JPEG") if shot.kind == "jpeg" else (".HEIC", "HEIF")
        written.append(create_only(folder / f"{shot.stem}{suffix}", encoded(shot, local, fmt), utc))
    if shot.kind in ("live", "video"):
        created_local = local.strftime("%Y-%m-%dT%H:%M:%S") + (shot.offset or "+00:00").replace(":", "")
        written.append(create_only(folder / f"{shot.stem}.MOV", quicktime(utc, created_local, shot.seconds, *SIZE), utc))
    return written


def seed_person(opened: Session, photos: Photos, who: DemoPerson, today: date, now: float) -> tuple[Person, int, index.IndexReport]:
    person = Person(name=who.name, slug=who.slug, email=who.email, originals_path=f"{who.slug}/originals", google_only_path=f"{who.slug}/google-only",
                    created=now - 400 * DAY)
    opened.add(person)
    opened.flush()
    originals = photos.ensure_person_tree(who.slug)[0]
    files = [path for shot in SHOTS[who.slug] for path in write_shot(originals, shot, today)]
    report = index.index_person(opened, photos, person, now)
    events.record(opened, now, "originals_indexed", who.slug, f"new={report.new} failed={report.failed}")
    return person, len(files), report


def seed_account(opened: Session, settings: Settings, people: dict[str, Person], spec: DemoAccount, now: float) -> int:
    account = GoogleAccount(email=spec.email, default_person_id=people[spec.default].id, session_state=spec.session_state, session_checked=now - 2 * HOUR,
                            schedule_created=now - (365 - spec.schedule_days_left) * DAY, schedule_end=now + spec.schedule_days_left * DAY, created=now - 300 * DAY)
    opened.add(account)
    opened.flush()
    if spec.pixel is not None:
        pixel = Pixel(name=spec.pixel, syncthing_device_id=spec.syncthing_device_id, google_account_id=account.id, created=now - 300 * DAY)
        opened.add(pixel)
        opened.flush()
        for slug in spec.serves:
            opened.add(PixelPerson(pixel_id=pixel.id, person_id=people[slug].id))
        opened.flush()
    renewing = seed_renewal(opened, settings, account, spec.renewal) if spec.renewal is not None else 0
    if spec.session_state != "needs_sign_in":
        return renewing
    alerts.open_alert(opened, settings, browser_jobs.sign_in_key(account.id), "sign_in_needed", account.email, alerts.sign_in_needed(account.email),
                      sign_in_link(settings, account.id), now - 2 * HOUR, notifier=alerts.recorded, about=alerts.account(account.id))
    return renewing + 1


def seed_pixel(opened: Session, people: dict[str, Person], spec: DemoPixel, now: float) -> None:
    account = opened.execute(select(GoogleAccount).where(GoogleAccount.email == spec.account)).scalar_one()
    pixel = Pixel(name=spec.name, syncthing_device_id=spec.syncthing_device_id, google_account_id=account.id, created=now - 200 * DAY)
    opened.add(pixel)
    opened.flush()
    for slug in spec.serves:
        opened.add(PixelPerson(pixel_id=pixel.id, person_id=people[slug].id))
    opened.flush()


def seed_renewal(opened: Session, settings: Settings, account: GoogleAccount, message: str) -> int:
    assert account.schedule_end is not None
    asked = account.schedule_end - renewal.NOTICE + 5 * HOUR
    job = BrowserJob(account_id=account.id, kind=browser_jobs.RENEW_KIND, status="failed", payload="{}", created=asked, started=asked + 60, heartbeat=asked + 300,
                     finished=asked + 300, message=message)
    opened.add(job)
    opened.flush()
    renewal.job_failed(opened, settings, job, asked + 300)
    return 1


DUPLICATE_OF = "IMG_0101"
KEPT_IN_IMMICH_OF = "IMG_0102"
DUPLICATE_REASON = "Looks like IMG_0101.JPG, but the two differ slightly (recompressed): worth a look"


def seed_import(opened: Session, photos: Photos, people: dict[str, Person], today: date, now: float) -> None:
    owner = people["avery"]
    account = opened.execute(select(GoogleAccount).where(GoogleAccount.default_person_id == owner.id)).scalar_one()
    export = Export(account_id=account.id, kind="incremental", google_id="demo-export-1", created_at=now - 4 * DAY, ready_at=now - 3 * DAY,
                    expires_at=now + 4 * DAY, part_count=1, status="imported", stage="done", owner_person_id=owner.id)
    opened.add(export)
    opened.flush()
    opened.add(ExportPart(export_id=export.id, number=1, filename="takeout-demo-1.zip", bytes=2_400_000, downloads_used=1, attempts=1, status="done"))
    opened.add(ImportRun(export_id=export.id, started=now - 3 * DAY, finished=now - 3 * DAY + 600, stage="done", added=2, skipped_t1=1, skipped_t2=1,
                         skipped_t3=0, review=1, missing_gps=3, failed=0, status="done"))
    shot = next(candidate for candidate in SHOTS["blair"] if candidate.stem == DUPLICATE_OF)
    matched = opened.execute(select(MediaItem).where(MediaItem.person_id == people["blair"].id, MediaItem.path.like(f"%{DUPLICATE_OF}.%"))).scalar_one()
    source = f"Takeout/Google Photos/{DUPLICATE_OF}.JPG"
    decision = DedupeDecision(export_id=export.id, account_id=account.id, source_path=source, person_id=people["blair"].id, matched_item_id=matched.id,
                              tier=4, reason=DUPLICATE_REASON, decided_by="auto", decided_at=now - 3 * DAY + 300)
    opened.add(decision)
    opened.flush()
    blair = people["blair"].slug
    hold = photos.review_hold(blair, f"export-{export.id}") / f"{DUPLICATE_OF}.JPG"
    local, utc = taken_at(shot, today)
    held = Shot(shot.stem, shot.kind, shot.days_ago, shot.clock, shot.offset, shot.gps, (shot.colour[0], shot.colour[1], shot.colour[2] + 20))
    create_only(hold, encoded(held, local, "JPEG"), utc)
    opened.add(ReviewItem(decision_id=decision.id, status="pending", hold_path=f"_inbox/{blair}/review/export-{export.id}/{hold.name}",
                          hold_sha1=media.sha1_of(hold)[0]))


def seed_kept_in_immich(opened: Session, people: dict[str, Person], now: float) -> None:
    owner = people["avery"]
    account = opened.execute(select(GoogleAccount).where(GoogleAccount.default_person_id == owner.id)).scalar_one()
    export = Export(account_id=account.id, kind="incremental", google_id="demo-export-managed", created_at=now - 20 * DAY, ready_at=now - 19 * DAY,
                    expires_at=now - 12 * DAY, part_count=1, status="imported", stage="done", owner_person_id=owner.id)
    opened.add(export)
    opened.flush()
    intent = ManagedImportIntent(person_id=owner.id, export_id=export.id, kind="import", owner_id="demo-immich-user", resource_manifest="[]", created_at=now - 19 * DAY)
    opened.add(intent)
    library = opened.execute(select(MediaItem).where(MediaItem.person_id == owner.id).order_by(MediaItem.id)).scalars().first()
    decision = DedupeDecision(export_id=export.id, account_id=account.id, source_path=f"Takeout/Google Photos/{KEPT_IN_IMMICH_OF}.JPG", person_id=owner.id,
                              matched_item_id=None if library is None else library.id, tier=4, decided_by="owner", decided_at=now - 3 * HOUR,
                              reason=f"Looks like {KEPT_IN_IMMICH_OF}.JPG, but the two differ slightly (recompressed): worth a look")
    opened.add(decision)
    opened.flush()
    opened.add(ReviewItem(decision_id=decision.id, status="kept_both", resolved_at=now - 2 * HOUR))
    seed_managed_holds(opened, export, intent, now)
    seed_released(opened, export, intent, now)
    seed_on_it(opened, export, intent, owner, now)


RELEASED = ("IMG_4201.JPG", "IMG_4202.JPG", "IMG_4203.JPG")


def released_snapshot(taken: float) -> str:
    return json.dumps({"schema": 1, "role": "single", "kind": "IMAGE", "taken_utc": taken, "offset": -300, "taken_from": "sidecar_offset", "latitude": None,
                       "longitude": None, "place_from": None, "description": None, "description_from": None, "sidecar": {}, "hold": None}, sort_keys=True)


def seed_released(opened: Session, export: Export, intent: ManagedImportIntent, now: float) -> None:
    for name in RELEASED:
        entry = TakeoutEntry(export_id=export.id, part_number=1, name=f"Takeout/Google Photos/{name}", kind="media", bytes=42, crc32=0, outcome="recorded",
                             listed_at=now - DAY)
        opened.add(entry)
        opened.flush()
        key = f"takeout-entry:{entry.id}"
        opened.add(ManagedImportReceipt(intent_id=intent.id, resource_key=key, compound_key=key, source_sha1="0" * 40, expected_bytes=entry.bytes,
                                        expected_metadata=released_snapshot(now - 30 * DAY), updated_at=now - HOUR))


ON_IT_DECIDED = "IMG_2210.JPG"
ON_IT_RAN = "Saved decision: not finished in Immich yet; Darkroom tries again."


def seed_on_it(opened: Session, export: Export, intent: ManagedImportIntent, owner: Person, now: float) -> None:
    entry = TakeoutEntry(export_id=export.id, part_number=1, name=f"Takeout/Google Photos/{ON_IT_DECIDED}", kind="media", bytes=42, crc32=0, outcome="recorded",
                         listed_at=now - DAY)
    opened.add(entry)
    opened.flush()
    key = f"takeout-entry:{entry.id}"
    receipt = ManagedImportReceipt(intent_id=intent.id, resource_key=key, compound_key=key, source_sha1="0" * 40, expected_bytes=entry.bytes, expected_metadata="{}",
                                   metadata_hold="unknown_offset", hold_facts=json.dumps({"wall_clock": "2026-06-14T09:12:40", "google_utc": None, "place_known": False}),
                                   updated_at=now - HOUR)
    opened.add(receipt)
    opened.flush()
    opened.add(ManagedHoldResolution(receipt_id=receipt.id, hold="unknown_offset", action="offset", offset_minutes=-300, decided_by_person_id=owner.id,
                                     decided_at=now - 3 * 60))
    opened.add(RunRequest(kind="hold", item_id=receipt.id, asked_by_person_id=owner.id, asked_at=now - 120, state="done", step="hold resolutions",
                          outcome="unchanged", result=ON_IT_RAN, started_at=now - 118, finished_at=now - 60))


WAITING_FILES: tuple[tuple[str, str], ...] = (("IMG_0201.JPG", "a"), ("IMG_0202.JPG", "b"), ("IMG_0203.JPG", "c"))


def seed_waiting_files(opened: Session, people: dict[str, Person], now: float) -> None:
    owner = people["avery"]
    account = opened.execute(select(GoogleAccount).where(GoogleAccount.default_person_id == owner.id)).scalar_one()
    export = Export(account_id=account.id, kind="incremental", google_id="demo-export-waiting", created_at=now - 6 * DAY, ready_at=now - 5 * DAY, expires_at=now + HOUR,
                    part_count=1, status="imported", stage="done", owner_person_id=owner.id)
    opened.add(export)
    opened.flush()
    opened.add(ExportPart(export_id=export.id, number=1, filename="takeout-demo-waiting.zip", bytes=1_200_000, downloads_used=1, attempts=1, status="done"))
    opened.add(ImportRun(export_id=export.id, started=now - 5 * DAY, finished=now - 5 * DAY + 300, stage="done", added=3, status="done"))
    opened.add(ManagedImportIntent(person_id=owner.id, export_id=export.id, kind="import", owner_id=IMMICH_USERS["avery"], resource_manifest="[]", created_at=now - 3 * DAY))
    for name, digit in WAITING_FILES:
        decision = DedupeDecision(export_id=export.id, account_id=export.account_id, source_path=f"Takeout/Google Photos/{name}", person_id=owner.id, tier=5,
                                  decided_by="auto", decided_at=now - 3 * DAY + 400, reason="No match in the originals: it exists only in Google Photos")
        opened.add(decision)
        opened.flush()
        opened.add(TakeoutEntry(export_id=export.id, part_number=1, name=f"Takeout/Google Photos/{name}", kind="media", bytes=42, crc32=0, outcome="placed",
                                decision_id=decision.id, sha1=digit * 40, listed_at=now - 3 * DAY, held_path=f"_inbox/{owner.slug}/held/export-{export.id}/{digit * 16}"))


def seed_managed_holds(opened: Session, export: Export, intent: ManagedImportIntent, now: float) -> None:
    examples: list[tuple[str, str, dict[str, object]]] = [
        ("IMG_4101.JPG", "unknown_offset", {"wall_clock": "2016-07-09T03:04:05", "google_utc": 1241593689.0, "place_known": False}),
        ("IMG_4102.JPG", "unknown_offset", {"wall_clock": None, "file_utc": None, "google_utc": 32481968468.0, "place_known": False}),
        ("IMG_1074.HEIC", "unwritable", {"description_length": 46}),
        ("IMG_1078.JPG", "no_instant", {}),
        ("IMG_1082.HEIC", "unknown_offset", {"wall_clock": "2026-09-12T14:03:22", "google_utc": None, "place_known": False}),
    ]
    opened.add(ExportPart(export_id=export.id, number=1, status="done", ingest_state="ingested"))
    opened.flush()
    for name, hold, facts in examples:
        entry = TakeoutEntry(export_id=export.id, part_number=1, name=f"Takeout/Google Photos/{name}", kind="media", bytes=42, crc32=0,
                             outcome="recorded", listed_at=now - DAY)
        opened.add(entry)
        opened.flush()
        key = f"takeout-entry:{entry.id}"
        opened.add(ManagedImportReceipt(intent_id=intent.id, resource_key=key, compound_key=key, source_sha1="0" * 40, expected_bytes=entry.bytes,
                                        expected_metadata="{}", metadata_hold=hold, hold_facts=json.dumps(facts), updated_at=now - HOUR))
DEMO_SEALED_KEY = "demo-placeholder-not-a-sealed-key"
IMMICH_USERS: dict[str, str] = {"avery": "00000000-0000-4000-8000-0000000000a1", "blair": "00000000-0000-4000-8000-0000000000b2", "casey": "00000000-0000-4000-8000-0000000000c3"}
BACKFILL_EXCEPTIONS: tuple[tuple[str, int], ...] = (("live_partial", 2), ("missing", 1))
BACKFILL_LEFT = 12
CHANGED_ON_DISK = "IMG_5120.JPG"
CHANGED_SHA1 = f"{5120:040x}"
LIVE_UNCLEAR = ("IMG_5130.HEIC", "IMG_5130.MOV")
LIVE_FOLDER = "Takeout/Google Photos/Photos from 2019"
NO_ACCOUNT = "IMG_5140.JPG"
NO_ACCOUNT_SHA1 = f"{5140:040x}"
BACKFILL_STATES: tuple[str, ...] = ("changed", "live", "account")


def seed_immich_controls(opened: Session, people: dict[str, Person], now: float) -> None:
    for slug, person in people.items():
        person.immich_user_id = IMMICH_USERS[slug]
        person.immich_api_key_sealed = DEMO_SEALED_KEY
    people["blair"].managed_imports, people["blair"].managed_imports_since, people["blair"].managed_switch_waiting = "pausing", now - 26 * HOUR, "reconcile"
    people["casey"].managed_imports, people["casey"].managed_imports_since = "on", now - 3 * DAY
    avery = people["avery"]
    avery.managed_backfill = "on"
    items = list(opened.execute(select(MediaItem).where(MediaItem.person_id == avery.id).order_by(MediaItem.id)).scalars())
    mapped, *rest = items
    version = ManagedAssetVersion(person_id=avery.id, owner_id=IMMICH_USERS["avery"], asset_id="demo-asset", sha1="1" * 40, bytes=mapped.bytes, kind="IMAGE",
                                  metadata_snapshot="{}", seen_at=now - HOUR)
    opened.add(version)
    opened.flush()
    opened.add(ManagedBackfillItem(person_id=avery.id, item_id=mapped.id, outcome="mapped", version_id=version.id, checked_at=now - HOUR, since=now - HOUR))
    reasons = [reason for reason, count in BACKFILL_EXCEPTIONS for _ in range(count)]
    for item, reason in zip(rest, reasons, strict=False):
        opened.add(ManagedBackfillItem(person_id=avery.id, item_id=item.id, outcome="exception", reason=reason, checked_at=now - HOUR, since=now - HOUR))
    events.record(opened, now - 25 * 60, "managed_backfill_run", avery.slug, "mapped 1, exceptions 3")
    for number in range(BACKFILL_LEFT):
        opened.add(MediaItem(person_id=avery.id, source="takeout", path=f"{avery.slug}/google-only/Demo/IMG_{5101 + number}.JPG", sha1=f"{5101 + number:040x}",
                             bytes=1000, gps_source="none", time_source="sidecar", indexed_at=now))


def seed_changed_on_disk(opened: Session, photos: Photos, avery: Person, now: float) -> None:
    folder = photos.inside(avery.slug, "google-only", "Demo")
    folder.mkdir(parents=True, exist_ok=True)
    create_only(folder / CHANGED_ON_DISK, b"demo: a file edited after Darkroom recorded it", now - DAY)
    item = MediaItem(person_id=avery.id, source="takeout", path=f"{avery.slug}/google-only/Demo/{CHANGED_ON_DISK}", sha1=CHANGED_SHA1, bytes=1000,
                     gps_source="none", time_source="sidecar", indexed_at=now)
    opened.add(item)
    opened.flush()
    opened.add(ManagedBackfillItem(person_id=avery.id, item_id=item.id, outcome="exception", reason="changed", checked_at=now - 2 * HOUR, since=now - 5 * DAY))


def reset_changed_on_disk(opened: Session, now: float) -> bool:
    db.write_lock(opened)
    item = opened.scalars(select(MediaItem).where(MediaItem.source == "takeout", MediaItem.path.endswith(f"/google-only/Demo/{CHANGED_ON_DISK}"))).first()
    row = None if item is None else opened.scalars(select(ManagedBackfillItem).where(ManagedBackfillItem.item_id == item.id)).first()
    if item is None or row is None:
        return False
    opened.execute(delete(ManagedBackfillDecision).where(ManagedBackfillDecision.backfill_item_id == row.id))
    opened.execute(delete(RunRequest).where(RunRequest.kind == "backfill", RunRequest.item_id == row.id))
    opened.execute(delete(Event).where(Event.subject == f"backfill {row.id}"))
    item.sha1, item.bytes = CHANGED_SHA1, 1000
    row.outcome, row.reason, row.receipt_id, row.version_id, row.checked_at, row.since = "exception", "changed", None, None, now - 2 * HOUR, now - 5 * DAY
    return True


def seed_live_unclear(opened: Session, photos: Photos, avery: Person, now: float) -> None:
    folder = photos.inside(avery.slug, "google-only", "Demo")
    folder.mkdir(parents=True, exist_ok=True)
    export = opened.execute(select(Export).where(Export.google_id == "demo-export-managed")).scalar_one()
    for number, name in enumerate(LIVE_UNCLEAR):
        create_only(folder / name, f"demo: one half of a Live Photo, {name}".encode(), now - 20 * DAY)
        item = MediaItem(person_id=avery.id, source="takeout", path=f"{avery.slug}/google-only/Demo/{name}", sha1=f"{5130 + number:040x}", bytes=1000,
                         gps_source="none", time_source="sidecar", indexed_at=now, export_id=export.id)
        opened.add(item)
        opened.flush()
        opened.add(DedupeDecision(export_id=export.id, account_id=export.account_id, source_path=f"{LIVE_FOLDER}/{name}", person_id=avery.id, takeout_item_id=item.id,
                                  tier=5, reason="new", decided_by="auto", decided_at=now - 19 * DAY))
        opened.add(ManagedBackfillItem(person_id=avery.id, item_id=item.id, outcome="exception", reason="live_ambiguous", checked_at=now - HOUR // 2, since=now - 6 * DAY))


def reset_live_unclear(opened: Session, now: float) -> bool:
    db.write_lock(opened)
    rows = opened.scalars(select(ManagedBackfillItem).join(MediaItem, MediaItem.id == ManagedBackfillItem.item_id)
                          .where(MediaItem.source == "takeout", MediaItem.path.in_([f"{slug}/google-only/Demo/{name}" for slug in IMMICH_USERS for name in LIVE_UNCLEAR]))).all()
    if len(rows) != len(LIVE_UNCLEAR):
        return False
    for row in rows:
        opened.execute(delete(ManagedBackfillDecision).where(ManagedBackfillDecision.backfill_item_id == row.id))
        opened.execute(delete(RunRequest).where(RunRequest.kind == "backfill", RunRequest.item_id == row.id))
        opened.execute(delete(Event).where(Event.subject == f"backfill {row.id}"))
        row.outcome, row.reason, row.receipt_id, row.version_id, row.motion, row.checked_at, row.since = "exception", "live_ambiguous", None, None, None, now - HOUR // 2, now - 6 * DAY
    return True


def seed_no_account(opened: Session, photos: Photos, avery: Person, now: float) -> None:
    folder = photos.inside(avery.slug, "google-only", "Demo")
    folder.mkdir(parents=True, exist_ok=True)
    create_only(folder / NO_ACCOUNT, b"demo: a photo sent to Immich whose Google account Darkroom doesn't know", now - 40 * DAY)
    item = MediaItem(person_id=avery.id, source="takeout", path=f"{avery.slug}/google-only/Demo/{NO_ACCOUNT}", sha1=NO_ACCOUNT_SHA1, bytes=1000,
                     gps_source="none", time_source="sidecar", indexed_at=now)
    version = ManagedAssetVersion(person_id=avery.id, owner_id=IMMICH_USERS["avery"], asset_id="demo-asset-no-account", sha1=NO_ACCOUNT_SHA1, bytes=1000, kind="IMAGE",
                                  metadata_snapshot="{}", seen_at=now - 3 * DAY)
    opened.add_all([item, version])
    opened.flush()
    opened.add(ManagedBackfillItem(person_id=avery.id, item_id=item.id, outcome="mapped", reason="no_source_account", version_id=version.id, checked_at=now - HOUR // 4,
                                   since=now - 5 * DAY))


def reset_no_account(opened: Session, now: float) -> bool:
    db.write_lock(opened)
    item = opened.scalars(select(MediaItem).where(MediaItem.source == "takeout", MediaItem.path.endswith(f"/google-only/Demo/{NO_ACCOUNT}"))
                          .order_by(MediaItem.id)).first()
    row = None if item is None else opened.scalars(select(ManagedBackfillItem).where(ManagedBackfillItem.item_id == item.id).order_by(ManagedBackfillItem.id)).first()
    if item is None or row is None:
        return False
    opened.execute(delete(ManagedBackfillDecision).where(ManagedBackfillDecision.backfill_item_id == row.id))
    opened.execute(delete(RunRequest).where(RunRequest.kind == "backfill", RunRequest.item_id == row.id))
    opened.execute(delete(Event).where(Event.subject == f"backfill {row.id}"))
    row.outcome, row.reason, row.checked_at, row.since = "mapped", "no_source_account", now - HOUR // 4, now - 5 * DAY
    return True


def reset_backfill(opened: Session, state: str, now: float) -> bool:
    if state == "account":
        return reset_no_account(opened, now)
    return reset_live_unclear(opened, now) if state == "live" else reset_changed_on_disk(opened, now)


IMMICH_STATES: tuple[str, ...] = ("not_ready", "pausing", "on")
PARITY_STATES: tuple[str, ...] = ("disagreements", "stopped", "no_key")
PARITY_STATE = ["disagreements"]


def parity_state(state: str) -> None:
    PARITY_STATE[0] = state


def parity_facts(opened: Session, person: Person) -> managed_parity_command.Facts | managed_parity_command.Refusal:
    state = PARITY_STATE[0]
    if state == "no_key":
        return managed_parity_command.Refusal("no_key", managed_parity_command.NO_KEY)
    report = managed_parity.Report(read_back=False, limit=200)
    versions, receipts, compounds = managed_parity_command.counts(opened, person)
    report.checked.update({"r": 2, "v": versions})
    report.verified.update({"r": 2})
    report.mismatch("gone", "v1")
    if state == "stopped":
        report.stopped = managed_parity.Cursor("v", 0)
    rows = managed_parity.listed(opened, person)
    return managed_parity_command.Facts(managed_backfill_command.is_on(person), managed_backfill_command.imports_state(person), report, rows, None, versions, receipts,
                                        compounds, managed_parity.waiting_photos(opened, person, rows))


def immich_state(opened: Session, slug: str, state: str, now: float) -> bool:
    person = opened.execute(select(Person).where(Person.slug == slug)).scalar_one_or_none()
    if person is None:
        return False
    person.managed_imports = None if state == "not_ready" else state
    person.managed_imports_since = None if state == "not_ready" else now - 26 * HOUR
    person.managed_switch_waiting = "reconcile" if state == "pausing" else None
    return True


def seed_unpaired(opened: Session, people: dict[str, Person], spec: DemoPixel, now: float) -> None:
    account = opened.execute(select(GoogleAccount).where(GoogleAccount.email == spec.account)).scalar_one()
    pixel = Pixel(name=spec.name, syncthing_device_id=None, google_account_id=account.id, created=now - DAY)
    opened.add(pixel)
    opened.flush()
    for slug in spec.serves:
        opened.add(PixelPerson(pixel_id=pixel.id, person_id=people[slug].id))
    opened.flush()


def seed_download(opened: Session, now: float) -> None:
    owner = opened.execute(select(Person).where(Person.slug == "casey")).scalar_one()
    account = opened.execute(select(GoogleAccount).where(GoogleAccount.default_person_id == owner.id)).scalar_one()
    export = Export(account_id=account.id, kind="incremental", google_id="demo-export-2", created_at=now - DAY, ready_at=now - 2 * HOUR,
                    expires_at=now + 7 * DAY - 2 * HOUR, part_count=3, status="downloading", download_tries=0, owner_person_id=owner.id)
    opened.add(export)
    opened.flush()
    opened.add(ExportPart(export_id=export.id, number=1, filename="takeout-demo-2-001.zip", bytes=3_200_000_000, bytes_done=3_200_000_000, downloads_used=1, attempts=1,
                          status="done"))
    opened.add(ExportPart(export_id=export.id, number=2, bytes=3_100_000_000, bytes_done=1_240_000_000, downloads_used=2, attempts=2, status="downloading"))
    opened.add(ExportPart(export_id=export.id, number=3, bytes=1_800_000_000, status="pending"))


def seed_failed_download(opened: Session, now: float, slug: str = "blair", number: int = 3) -> None:
    owner = opened.execute(select(Person).where(Person.slug == slug)).scalar_one()
    account = opened.execute(select(GoogleAccount).where(GoogleAccount.default_person_id == owner.id)).scalar_one()
    export = Export(account_id=account.id, kind="incremental", google_id=f"demo-export-{number}", created_at=now - 2 * DAY, ready_at=now - 2 * DAY + HOUR,
                    expires_at=now + 5 * DAY + HOUR, part_count=2, status="failed", download_tries=0, owner_person_id=owner.id)
    opened.add(export)
    opened.flush()
    opened.add(ExportPart(export_id=export.id, number=1, filename=f"takeout-demo-{number}-001.zip", bytes=2_000_000, bytes_done=2_000_000, downloads_used=1,
                          attempts=1, status="done"))
    opened.add(ExportPart(export_id=export.id, number=2, bytes=1_500_000, downloads_used=3, attempts=3, status="failed"))


PART_IMPORT = (
    ("ingested", 1517, 1517, 0, 0, 0),
    ("ingested", 1402, 1402, 21, 2, 0),
    ("ingesting", 1488, 812, 0, 0, 0),
    ("ingested", 1402, 1402, 0, 0, 2),
    ("refused", None, 0, 0, 0, 0),
    ("failed", 900, 300, 0, 0, 0),
    ("queued", None, 0, 0, 0, 0),
)


FREED_PART: dict[str, object] = {"free_state": "freed", "bytes_freed": 2_000_000}
FAILED_PART: dict[str, object] = {"ingest_failure": "files", "ingest_failure_type": "OSError"}


PART_PHOTOS = (671, 1240)


def seed_part_photos(opened: Session, export_id: int, number: int, now: float) -> None:
    done, total = PART_PHOTOS
    for position in range(total):
        opened.add(TakeoutEntry(export_id=export_id, part_number=number, name=f"Takeout/Google Photos/Demo/photo-{number}-{position}.jpg", kind="media", bytes=1000,
                                crc32=position, outcome="placed" if position < done else "listed", listed_at=now - 4 * HOUR))


def seed_part_import(opened: Session, now: float) -> None:
    owner = opened.execute(select(Person).where(Person.slug == "avery")).scalar_one()
    account = opened.execute(select(GoogleAccount).where(GoogleAccount.default_person_id == owner.id)).scalar_one()
    export = Export(account_id=account.id, kind="incremental", google_id="demo-export-5", created_at=now - DAY, ready_at=now - 6 * HOUR,
                    expires_at=now + 7 * DAY - 6 * HOUR, part_count=len(PART_IMPORT) + 1, status="downloading", download_tries=0, owner_person_id=owner.id)
    opened.add(export)
    opened.flush()
    for number, (state, entries, done, sidecar, whole, failed) in enumerate(PART_IMPORT, start=1):
        opened.add(ExportPart(export_id=export.id, number=number, filename=f"takeout-demo-5-00{number}.zip", bytes=2_000_000_000, bytes_done=2_000_000_000, downloads_used=1,
                              attempts=1, status="done", ingest_state=state, ingest_queued_at=now - 5 * HOUR, entries=entries, entries_done=done,
                              held=sidecar + whole, failed_items=failed, **(FREED_PART if number == 1 else {}),
                              **(FAILED_PART if state == "failed" else {})))
        opened.flush()
        for held in range(sidecar + whole):
            opened.add(TakeoutEntry(export_id=export.id, part_number=number, name=f"Takeout/Google Photos/Demo/held-{number}-{held}.jpg", kind="media", bytes=1000,
                                    crc32=held, outcome="waiting_sidecar" if held < sidecar else "waiting_export", listed_at=now - 4 * HOUR))
        if state == "ingesting":
            seed_part_photos(opened, export.id, number, now)
    opened.add(ExportPart(export_id=export.id, number=len(PART_IMPORT) + 1, bytes=2_000_000_000, bytes_done=1_240_000_000, downloads_used=1, attempts=1,
                          status="downloading"))


def seed_finishing(opened: Session, now: float) -> None:
    owner = opened.execute(select(Person).where(Person.slug == "avery")).scalar_one()
    account = opened.execute(select(GoogleAccount).where(GoogleAccount.default_person_id == owner.id)).scalar_one()
    export = Export(account_id=account.id, kind="incremental", google_id="demo-export-7", created_at=now - 12 * DAY, ready_at=now - 11 * DAY,
                    expires_at=now - 4 * DAY, part_count=2, status="importing", stage="unpacked", ingest_route="per_part", owner_person_id=owner.id)
    opened.add(export)
    opened.add(Export(account_id=account.id, kind="incremental", google_id="demo-export-8", created_at=now - 13 * DAY, status="announced", owner_person_id=owner.id))
    opened.flush()
    for number in (1, 2):
        opened.add(ExportPart(export_id=export.id, number=number, filename=f"takeout-demo-7-00{number}.zip", bytes=2_000_000, bytes_done=2_000_000, downloads_used=1,
                              attempts=1, status="done", ingest_state="ingested", ingest_queued_at=now - 11 * DAY, entries=2000, entries_done=2000))
    opened.add(ImportRun(export_id=export.id, started=now - 20 * 60, stage="unpacked", status="running", phase="send_to_immich", phase_done=1200, phase_total=4000))


def seed_failed_items(opened: Session, now: float) -> None:
    owner = opened.execute(select(Person).where(Person.slug == "avery")).scalar_one()
    account = opened.execute(select(GoogleAccount).where(GoogleAccount.default_person_id == owner.id)).scalar_one()
    export = Export(account_id=account.id, kind="incremental", google_id="demo-export-6", created_at=now - 10 * DAY, ready_at=now - 9 * DAY,
                    expires_at=now - 2 * DAY, part_count=2, status="imported", stage="done", ingest_route="per_part", owner_person_id=owner.id)
    opened.add(export)
    opened.flush()
    for number in (1, 2):
        opened.add(ExportPart(export_id=export.id, number=number, filename=f"takeout-demo-6-00{number}.zip", bytes=2_000_000, bytes_done=2_000_000, downloads_used=1,
                              attempts=1, status="done", ingest_state="ingested", ingest_queued_at=now - 9 * DAY, entries=900, entries_done=900,
                              failed_items=3 if number == 2 else 0))
    opened.flush()
    for failed in range(3):
        opened.add(TakeoutEntry(export_id=export.id, part_number=2, name=f"Takeout/Google Photos/Demo/failed-{failed}.jpg", kind="media", bytes=1000, crc32=failed,
                                outcome="failed", sha1=f"{failed:040x}", listed_at=now - 9 * DAY))
    opened.add(ImportRun(export_id=export.id, started=now - 9 * DAY, finished=now - 9 * DAY + 600, stage="done", added=1797, failed=3, status="done"))


def seed_transport(opened: Session, now: float) -> None:
    for spec in TRANSPORT:
        pixel = opened.execute(select(Pixel).where(Pixel.name == spec.pixel)).scalar_one()
        row = opened.get(PixelTransport, pixel.id) or PixelTransport(pixel_id=pixel.id, updated=now)
        opened.add(row)
        seen = None if spec.seen_ago is None else now - spec.seen_ago
        row.paired, row.connected, row.last_seen, row.completion, row.error, row.updated = spec.error is None, spec.connected, seen, None if seen is None else 100.0, spec.error, now
        row.synced, row.remote_state = spec.connected and seen is not None, None
        pixel.last_sync = seen
        if spec.error == transport.REMOVED and not transport.removed_before(opened, pixel.id):
            events.record(opened, now - 2 * DAY, transport.FOLDER_REMOVED, f"pixel {pixel.id}")
        if spec.unaccounted:
            events.record(opened, now - 2 * HOUR, pixel_check.UNACCOUNTED, f"pixel {pixel.id}", f"files {spec.unaccounted}")
    opened.flush()


def transport_rows(opened: Session, error: str, now: float) -> None:
    for row in opened.execute(select(PixelTransport)).scalars().all():
        row.paired, row.connected, row.synced, row.error, row.updated = False, False, False, error, now


def approved_pixel(opened: Session, state: str, now: float) -> None:
    row = opened.execute(select(PixelTransport).join(Pixel, Pixel.id == PixelTransport.pixel_id).where(Pixel.name == APPROVED_PIXEL)).scalar_one()
    row.remote_state, row.updated = APPROVED_PIXEL_STATES[state], now
    row.connected, row.synced = state != "pixel_not_connected", state == "pixel_accepted"
    if row.connected:
        row.last_seen, row.completion = now, 100.0 if row.synced else None


def syncthing_state(opened: Session, settings: Settings, state: str, now: float) -> None:
    db.write_lock(opened)
    if state == "down":
        events.record(opened, now - 2 * HOUR, transport.FAILED, transport.SUBJECT, transport.UNREACHABLE)
        transport_rows(opened, transport.DOWN, now)
    elif state == "share_check_failed":
        events.record(opened, now - HOUR, share_check.FAILED, share_check.SUBJECT, share_check.MISSING)
        events.record(opened, now - HOUR, transport.PAUSED, transport.SUBJECT, share_check.MISSING)
        transport_rows(opened, transport.SHARE, now)
    elif state in APPROVED_PIXEL_STATES:
        approved_pixel(opened, state, now)
    else:
        last = share_check.last_share_event(opened)
        if last is not None and last[0] == share_check.FAILED:
            events.record(opened, now, share_check.PASSED, share_check.SUBJECT)
        if transport.last_outcome(opened) not in (None, (transport.RECOVERED, None)):
            events.record(opened, now, transport.RECOVERED, transport.SUBJECT)
        seed_transport(opened, now)
    transport_status.review_unlocked(opened, settings, now, alerts.recorded)
    opened.commit()


LOG_LINES: tuple[tuple[int, str, str, dict[str, int | str | bool]], ...] = (
    (-180, "app", "darkroom started", {"version": "demo", "commit": "demo"}),
    (-175, "app", "serving", {"port": 8000}),
    (-120, "app", "syncthing reconciled", {"corrected": 1, "approved": 0, "resumed": 1, "paused": False, "failed": False}),
    (-118, "app", "pixel backlog swept", {"person": 1, "queued": 12, "held_back": 0, "already": 340, "waiting": 0, "not_queueable": 3}),
    (-117, "app", "pixel folders tended", {"placed": 12, "pruned": 4, "skipped": 0, "deferred": 0, "failed": 0, "refused": 0, "held": 1}),
    (-60, "app", "syncthing reconciled", {"corrected": 0, "approved": 0, "resumed": 0, "paused": False, "failed": False}),
    (-58, "app", "pixel backlog swept", {"person": 2, "queued": 0, "held_back": 2, "already": 128, "waiting": 5, "not_queueable": 0}),
    (-57, "app", "pixel folders tended", {"placed": 0, "pruned": 0, "skipped": 0, "deferred": 2, "failed": 0, "refused": 0, "held": 1}),
    (-30, "jobs", "traceback", {"text": "Traceback (most recent call last):\n  File \"darkroom/domain/transport.py\", line 1, in reconcile\nbuiltins.TimeoutError: [removed]"}),
    (-5, "app", "syncthing reconciled", {"corrected": 0, "approved": 0, "resumed": 0, "paused": False, "failed": False}),
)


def seed_logs(data_dir: Path, now: float) -> None:
    keepers = {process: kept_log.Keeper(data_dir, process) for process in {line[1] for line in LOG_LINES}}
    for minutes, process, event, fields in LOG_LINES:
        keepers[process].keep(now + minutes * 60, event, fields)


DEMO_ASSISTANT = "drk_demo-claude"
DEMO_ASSISTANT_RETURN = "https://claude.ai/api/mcp/auth_callback"


def seed_assistant(opened: Session, now: float) -> None:
    opened.add(OAuthClient(id=DEMO_ASSISTANT, name="Claude", redirect_uris=json.dumps([DEMO_ASSISTANT_RETURN]), auth_method="none", created=now - 2 * DAY))
    grant = OAuthGrant(client_id=DEMO_ASSISTANT, sub=MEMBER.sub, email=MEMBER.email, scope="read", resource="http://127.0.0.1/mcp", created=now - 2 * DAY,
                       last_used=now - 3 * HOUR)
    opened.add(grant)
    opened.flush()
    opened.add(OAuthToken(token_hash="demo-refresh-" + "0" * 51, kind="refresh", grant_id=grant.id, created=now - 3 * HOUR, expires=now + 80 * DAY))


def seed(opened: Session, photos: Photos, settings: Settings, today: date) -> Summary:
    now = noon(today)
    people: dict[str, Person] = {}
    originals = indexed = failed = 0
    for who in PEOPLE:
        person, written, report = seed_person(opened, photos, who, today, now)
        people[who.slug] = person
        originals, indexed, failed = originals + written, indexed + report.new, failed + report.failed
    opened_alerts = sum(seed_account(opened, settings, people, spec, now) for spec in ACCOUNTS)
    for extra in PIXELS:
        seed_pixel(opened, people, extra, now)
    opened.flush()
    for unpaired in UNPAIRED:
        seed_unpaired(opened, people, unpaired, now)
    seed_import(opened, photos, people, today, now)
    seed_download(opened, now)
    seed_failed_download(opened, now)
    seed_failed_download(opened, now, "casey", 4)
    seed_part_import(opened, now)
    seed_finishing(opened, now)
    seed_failed_items(opened, now)
    seed_kept_in_immich(opened, people, now)
    seed_immich_controls(opened, people, now)
    seed_changed_on_disk(opened, photos, people["avery"], now)
    seed_live_unclear(opened, photos, people["avery"], now)
    seed_no_account(opened, photos, people["avery"], now)
    seed_waiting_files(opened, people, now)
    seed_transfers(opened, people, now)
    events.record(opened, now - 3 * HOUR, transport.RECOVERED, transport.SUBJECT)
    seed_transport(opened, now)
    transport_status.review_unlocked(opened, settings, now - 2 * HOUR, alerts.recorded)
    seed_logs(settings.data_dir, now)
    seed_assistant(opened, now)
    opened.flush()
    held = len(opened.execute(select(Alert.id).where(Alert.kind == "pixel_held", Alert.closed.is_(None))).all())
    return Summary(len(PEOPLE), len(ACCOUNTS), sum(spec.pixel is not None for spec in ACCOUNTS) + len(PIXELS) + len(UNPAIRED), originals, indexed, failed,
                   opened_alerts + held)


def sign_in(opened: Session, settings: Settings, now: float) -> str:
    return oidc.demo_session(opened, settings, MEMBER, now)


TRANSFER_CAMERAS: tuple[tuple[str | None, str | None, int, date, str | None], ...] = (
    ("Example", "DemoPhone 1", 24, date(2016, 3, 5), "UTC-8"),
    ("Example", "DemoPhone 2", 12, date(2017, 6, 11), "Europe/London"),
    ("Example", "Compact C3", 9, date(2015, 10, 2), "UTC+9"),
    (None, None, 6, date(2016, 11, 20), None),
    ("Example", "ProCam 7", 120, date(2018, 1, 3), "UTC-5"),
)
FIRST_TRANSFER_NUMBER = 4101
TRANSFER_SIZE = (320, 240)


def transfer_shots() -> tuple[immich.Nearby, ...]:
    found = []
    number = FIRST_TRANSFER_NUMBER
    for make, model, count, start, zone in TRANSFER_CAMERAS:
        for position in range(count):
            moment = datetime.combine(start + timedelta(days=9 * position), time(10, 30), tzinfo=UTC)
            asset = immich.Asset(f"00000000-0000-4000-9000-{number:012d}", IMMICH_USERS["avery"], None, f"{number:040x}", f"IMG_{number}.JPG", "IMAGE", "timeline",
                                 None, False, False)
            found.append(immich.Nearby(asset, moment, make, model, TRANSFER_SIZE[0], TRANSFER_SIZE[1], None, zone))
            number += 1
    return tuple(found)


def transfer_picture(number: int) -> bytes:
    colour = ((number * 47) % 160 + 60, (number * 83) % 140 + 70, (number * 29) % 150 + 80)
    image = Image.new("RGB", TRANSFER_SIZE, colour)
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, TRANSFER_SIZE[1] * 2 // 3, TRANSFER_SIZE[0], TRANSFER_SIZE[1]), fill=tuple(part // 2 for part in colour))
    draw.ellipse((200 + number % 40, 30, 260 + number % 40, 90), fill=(235, 225, 190))
    return thumbs.jpeg(image)


class TransferSource:
    def cameras(self) -> list[transfer_cameras.Camera]:
        return transfer_cameras.cameras_from(transfer_shots())

    def preview(self, camera: transfer_cameras.Camera, since: date | None, until: date | None) -> transfer_cameras.Preview:
        return transfer_cameras.preview_from(transfer_shots(), camera, since, until)

    def id_page(self, variants: Sequence[transfer_cameras.Variant], since: date | None, until: date | None, cursor: str | None) -> transfer_cameras.IdPage:
        chosen = [shot for shot in sorted(transfer_shots(), key=lambda shot: (shot.taken, shot.asset.id), reverse=True)
                  if any(variant.matches(shot) for variant in variants) and transfer_cameras.within(shot, since, until)]
        start = int(cursor or 0)
        end = start + transfer_cameras.PAGE
        return transfer_cameras.IdPage(tuple(shot.asset.id for shot in chosen[start:end]), str(end) if end < len(chosen) else None)

    def thumbnail(self, asset_id: str, known_tags: frozenset[str] = frozenset()) -> thumbs.Thumb:
        for shot in transfer_shots():
            if shot.asset.id == asset_id:
                return thumbs.Thumb(None, transfer_picture(int(asset_id[-12:])))
        raise LookupError("no such photo")

    def holds(self, camera_id: str) -> bool:
        return any(camera.id == camera_id for camera in self.cameras())

    def kept(self, asset_id: str, sha1: str, known_tags: frozenset[str] = frozenset()) -> thumbs.Thumb:
        raise LookupError("no such photo")


NOT_ADMIN_RECIPIENT = "casey"
NOT_AVAILABLE = "not an available photo of this person"
DEMO_WAIT = "a Pixel still holds a copy that is checked against this photo in Immich; it moves once that copy is gone"
SEEDED_FIRST = FIRST_TRANSFER_NUMBER + TRANSFER_CAMERAS[0][2]
SEEDED_STATES: tuple[tuple[str, str | None], ...] = (
    ("trashed", None), ("trashed", None), ("trashed", None), ("trash_requested", None), ("verified", DEMO_WAIT), ("planned", None), ("planned", None),
    ("refused", "the photo's date, place, description or time zone changed in Immich after it was copied, so nothing was moved out of the library"),
)


@dataclass(frozen=True)
class DemoPlan:
    transfer_id: int | None
    planned: int
    refused: int
    skipped: int


def shot_sha1(number: int) -> str:
    return f"{number:040x}"


def demo_item(transfer_id: int, source_id: int, number: int, state: str, reason: str | None, now: float) -> TransferItem:
    requested = now - HOUR if state in ("trash_requested", "trashed") else None
    return TransferItem(transfer_id=transfer_id, source_person_id=source_id, source_asset_id=f"00000000-0000-4000-9000-{number:012d}", source_sha1=shot_sha1(number),
                        state=state, reason=reason, trash_requested_at=requested, trashed_at=now - 30 * 60 if state == "trashed" else None,
                        created_at=now - 2 * HOUR, updated_at=now - 30 * 60)


def seed_transfers(opened: Session, people: dict[str, Person], now: float) -> None:
    avery, blair, casey = people["avery"], people["blair"], people["casey"]
    running = Transfer(source_person_id=avery.id, target_person_id=blair.id, state="active", created_at=now - 2 * HOUR, updated_at=now - 30 * 60)
    done = Transfer(source_person_id=avery.id, target_person_id=casey.id, state="finished", created_at=now - 2 * DAY, updated_at=now - 2 * DAY + HOUR)
    opened.add_all([running, done])
    opened.flush()
    for offset, (state, reason) in enumerate(SEEDED_STATES):
        opened.add(demo_item(running.id, avery.id, SEEDED_FIRST + offset, state, reason, now))
    for offset in range(4):
        opened.add(demo_item(done.id, avery.id, SEEDED_FIRST + len(SEEDED_STATES) + offset, "trashed", None, now - 2 * DAY + HOUR))
    events.record(opened, now - 2 * HOUR, "transfer_planned", avery.slug, f"{len(SEEDED_STATES)} photos to {blair.slug}, 0 refused, 0 left as they were")
    for name, state, found, reason in (("listing", "resolving", 500, None), ("waiting", "resolving", 0, "Waiting, will try again: Immich could not be reached"),
                                       ("failed", "failed", 500, "Immich answered 502")):
        opened.add(TransferCameraMove(source_person_id=avery.id, target_person_id=blair.id, camera_id=f"{SEEDED_MOVE_PREFIX}{name}", state=state, found=found, reason=reason,
                                      created_at=now - HOUR, updated_at=now - HOUR // 2))


def plan_transfer(opened: Session, source: Person, target: Person, asset_ids: list[str], now: float, into: int | None = None) -> DemoPlan:
    known = {shot.asset.id: shot for shot in transfer_shots()}
    taken = set(opened.execute(select(TransferItem.source_asset_id).where(TransferItem.source_person_id == source.id)).scalars())
    wanted = [asset for asset in dict.fromkeys(asset_ids) if asset not in taken]
    skipped = len(set(asset_ids)) - len(wanted)
    if not wanted:
        return DemoPlan(None, 0, 0, skipped)
    moved = opened.get(Transfer, into) if into is not None else None
    if moved is None:
        moved = Transfer(source_person_id=source.id, target_person_id=target.id, created_at=now, updated_at=now)
        opened.add(moved)
    opened.flush()
    refused = 0
    for asset in wanted:
        shot = known.get(asset)
        refused += shot is None
        number = int(asset[-12:]) if shot is not None else 0
        opened.add(TransferItem(transfer_id=moved.id, source_person_id=source.id, source_asset_id=asset, source_sha1=shot_sha1(number) if shot else "0" * 40,
                                state="planned" if shot else "refused", reason=None if shot else NOT_AVAILABLE, created_at=now, updated_at=now))
    events.record(opened, now, "transfer_planned", source.slug, f"{len(wanted) - refused} photos to {target.slug}, {refused} refused, {skipped} left as they were")
    return DemoPlan(moved.id, len(wanted) - refused, refused, skipped)


def seeded_asset_ids() -> frozenset[str]:
    return frozenset(f"00000000-0000-4000-9000-{SEEDED_FIRST + offset:012d}" for offset in range(len(SEEDED_STATES) + 4))


SEEDED_MOVE_PREFIX = "seed-"
MOVES_UNREADABLE: set[str] = set()


def reset_transfers(opened: Session) -> None:
    kept = seeded_asset_ids()
    opened.execute(delete(TransferCameraMove).where(TransferCameraMove.camera_id.not_like(f"{SEEDED_MOVE_PREFIX}%")))
    opened.execute(delete(TransferHiddenCamera))
    MOVES_UNREADABLE.clear()
    opened.execute(delete(TransferItem).where(TransferItem.source_asset_id.not_in(kept)))
    opened.execute(delete(Transfer).where(~exists(select(TransferItem.id).where(TransferItem.transfer_id == Transfer.id))))

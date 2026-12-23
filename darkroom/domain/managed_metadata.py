from __future__ import annotations

import hashlib
import io
import json
import math
import re
import time
from collections import Counter
from collections.abc import Callable, Generator, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import PurePosixPath
from typing import Any, BinaryIO, Final, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import and_, select, update
from sqlalchemy.orm import Session, aliased

from darkroom import dates
from darkroom.domain import managed_manifest, managed_upload, media, xmp
from darkroom.domain.ingest import metadata as ingest_metadata
from darkroom.domain.ingest import pairing
from darkroom.domain.managed_upload import Report
from darkroom.providers import immich
from darkroom.storage import db
from darkroom.storage.models import ManagedCompound, ManagedCompoundMember, ManagedImportIntent, ManagedImportReceipt

Role = Literal["single", "live_still", "live_video"]
Kind = Literal["IMAGE", "VIDEO"]
Source = Literal["media", "sidecar", "sidecar_offset", "owner", "google", "original", "file_utc", "filename", "clock"]
Hold = Literal["unknown_offset", "no_instant", "unwritable", "mismatch", "not_enriched", "not_linked"]
SCHEMA = 1
FILLS_SCHEMA = 2
NOT_A_CAPTURE_DATE = "DateCreated"
ROLES = ("single", "live_still", "live_video")
KINDS = ("IMAGE", "VIDEO")
FILE_OR_GOOGLE_SOURCES = (None, "media", "sidecar", "sidecar_offset")
SOURCES = (*FILE_OR_GOOGLE_SOURCES, "owner", "google", "original", "file_utc", "filename", "clock")
FILE_UTC: Final = "file_utc"
CLOCK: Final = "clock"
FILENAME: Final = "filename"
MOTION_CLIP: Final = pairing.MOTION_CLIP_SUFFIX
ISO_MEDIA_HEAD: Final = 12
ISO_MEDIA_BOX: Final = b"ftyp"
AS_MP4: Final = ".mp4"
PIXEL_NAME = re.compile(r"PXL_(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})(\d{3})(?:[.~(-].*)?", re.DOTALL)
NAMED_HOLDS = ("no_instant", "unknown_offset")
FILE_UTC_OFFSET = 0
HELD_BEFORE_UPLOAD = ("unknown_offset", "no_instant", "unwritable")
KEYS = {"schema", "role", "kind", "taken_utc", "offset", "taken_from", "latitude", "longitude", "place_from", "description", "description_from", "sidecar", "hold"}
FILLS_KEYS = KEYS | {"fills", "capture_tag"}
Fill = Literal["description", "place", "capture_time", "offset"]
FILLS: Final = ("capture_time", "description", "offset", "place")
FILL_OF_FIELD: Final[dict[str, Fill]] = {xmp.DESCRIPTION: "description", xmp.LATITUDE: "place", xmp.CREATED: "capture_time"}
NOT_CAPTURE_GROUPS: Final = frozenset({"System", "File", "ExifTool"})
POLLS = managed_upload.POLLS
POLL_SECONDS = managed_upload.POLL_SECONDS
SAME_INSTANT_SECONDS = 1.0
EARLIEST_INSTANT = -2208988800.0
DAY_SECONDS = 24 * 3600.0
GOOGLE_OFFSET = 0
AGREED_UNDER_SECONDS = 5.0
SAME_PLACE_DEGREES = 1e-5
ZONE = re.compile(r"(?:UTC)?([+-])(\d{1,2})(?::?(\d{2}))?|UTC")
REASONS = {
    "unknown_offset": "held for review: the capture time's offset is not known, and none is invented",
    "no_instant": "held for review: nothing gives the capture time",
    "unwritable": "held for review: the description cannot be written as XMP",
    "mismatch": "Immich's extracted metadata differs from the intended metadata",
    "not_enriched": "not enriched: the existing Immich asset lacks metadata that only an approved enrichment path may add",
    "not_linked": "the Live Photo's still is not linked to its hidden video",
    "not_extracted": managed_upload.NOT_EXTRACTED,
}
VERIFIED = Report("verified", "Immich shows the intended metadata")
WAITING = frozenset(REASONS[hold] for hold in ("not_extracted", "mismatch", "not_linked", "not_enriched"))
STILL_NOT_LINKED: Final = "still_not_linked"
LINKED_VIDEO_UNUSABLE: Final = "linked_video_unusable"
SENT_VIDEO_MISSING: Final = "sent_video_missing"
LINK_CAUSES: Final = (STILL_NOT_LINKED, LINKED_VIDEO_UNUSABLE, SENT_VIDEO_MISSING)
LINKED_AS_IMMICH_HAS_IT: Final = ("import", "backfill")
NOT_ONE_LIVE_PHOTO = Report("pending", "the receipts are not one Live Photo's video and still")
CHECKED = ("returned", "bytes_verified", "metadata_verified", "committed")
Turn = Literal["sent", "waiting"]
Job = Generator[Turn]
Steps = Generator[Turn, None, Report]


@dataclass(frozen=True)
class Intended:
    role: Role
    kind: Kind
    taken_utc: float | None
    offset: int | None
    taken_from: Source | None
    latitude: float | None = field(repr=False)
    longitude: float | None = field(repr=False)
    place_from: Source | None
    description: str | None = field(repr=False)
    description_from: Source | None
    sidecar: tuple[tuple[str, str], ...] = field(repr=False)
    hold: Hold | None
    fills: tuple[Fill, ...] | None = None
    capture_tag: bool | None = None


@dataclass(frozen=True)
class Resource:
    receipt_id: int
    original: Callable[[], immich.UploadSource] = field(repr=False)
    filename: str = field(repr=False)
    motion_clip_as_mp4: bool = False


def sendable_name(name: str, handle: BinaryIO) -> str:
    if PurePosixPath(name).suffix.lower() != MOTION_CLIP:
        return name
    handle.seek(0)
    head = handle.read(ISO_MEDIA_HEAD)
    handle.seek(0)
    return f"{name}{AS_MP4}" if len(head) == ISO_MEDIA_HEAD and head[4:8] == ISO_MEDIA_BOX else name


@dataclass(frozen=True)
class OwnerValues:
    offset: int | None = None
    wall: datetime | None = None
    instant: float | None = None
    drop_description: bool = False


def number_of(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def usable_google_instant(value: object, now: float) -> float | None:
    found = number_of(value)
    return found if found is not None and EARLIEST_INSTANT <= found <= now + DAY_SECONDS else None


def automatic_google_instant(value: object, now: float) -> float | None:
    found = usable_google_instant(value, now)
    return None if found == 0 else found


def google_offset(own: dict[str, object], google: xmp.GoogleMetadata, place: tuple[float | None, float | None], instant: float) -> int:
    at_place = media.wall_clock_at(instant, *place)[1]
    if at_place is not None:
        return at_place
    own_lat, own_lon, _ = media.location(own)
    _, local, own_offset, _ = media.capture(own, own_lat, own_lon)
    if own_offset is not None:
        return own_offset
    agreed = agreed_offset(local, google, True)
    return GOOGLE_OFFSET if agreed is None else agreed


def google_time(own: dict[str, object], fields: dict[str, str], google: xmp.GoogleMetadata, place: tuple[float | None, float | None], corrects: bool,
                worked_out: tuple[float | None, int | None, Source | None, Hold | None]) -> tuple[float | None, int | None, Source | None, Hold | None] | None:
    taken, _, source, hold = worked_out
    instant = automatic_google_instant(google.taken_utc, dates.utc_now().timestamp())
    zoneless = hold == "unknown_offset" or source == FILE_UTC
    if instant is None or not (hold is None or zoneless):
        return None
    if not zoneless and (not corrects or taken is None or same_moment(taken, instant)):
        return None
    found = owner_time(own, fields, google, place, OwnerValues(google_offset(own, google, place, instant), None, instant))
    return None if found is None or found[3] is not None else (found[0], found[1], "google", None)


def pixel_name_instant(name: str | None, now: float) -> float | None:
    found = None if name is None else PIXEL_NAME.fullmatch(name.rsplit("/", 1)[-1])
    if found is None:
        return None
    year, month, day, hour, minute, second, milli = (int(part) for part in found.groups())
    try:
        moment = datetime(year, month, day, hour, minute, second, milli * 1000, UTC).timestamp()
    except (ValueError, OverflowError):
        return None
    return automatic_google_instant(moment, now)


def name_time(own: dict[str, object], fields: dict[str, str], google: xmp.GoogleMetadata, place: tuple[float | None, float | None],
              name: str | None) -> tuple[float | None, int | None, Source | None, Hold | None] | None:
    now = dates.utc_now().timestamp()
    instant = pixel_name_instant(name, now)
    own_lat, own_lon, _ = media.location(own)
    utc, local, _, _ = media.capture(own, own_lat, own_lon)
    if instant is None or utc is not None or local is not None or automatic_google_instant(google.taken_utc, now) is not None:
        return None
    found = owner_time(own, fields, google, place, OwnerValues(google_offset(own, google, place, instant), None, instant))
    return None if found is None or found[3] is not None else (found[0], found[1], FILENAME, None)


def same_moment(file_utc: float, google_utc: float) -> bool:
    return abs(file_utc - google_utc) < AGREED_UNDER_SECONDS


def agreed_offset(local: str | None, google: xmp.GoogleMetadata, corrects: bool) -> int | None:
    if local is None or google.taken_utc is None or not corrects:
        return None
    try:
        return ingest_metadata.zone_offset(local, datetime.fromtimestamp(google.taken_utc, UTC), AGREED_UNDER_SECONDS)
    except (OverflowError, OSError, ValueError):
        return None


def derived_time(own: dict[str, object], place: tuple[float | None, float | None], google: xmp.GoogleMetadata,
                 corrects: bool) -> tuple[float, int, str | None] | None:
    own_lat, own_lon, _ = media.location(own)
    utc, local, _, _ = media.capture(own, own_lat, own_lon)
    if utc is not None or local is None or (derived := agreed_offset(local, google, corrects)) is None:
        return None
    agreed = media.utc_or_none(datetime.fromisoformat(local), derived)
    if agreed is None:
        return None
    if place[0] is not None and place[1] is not None:
        return (agreed + media.seconds_fraction(own), derived, None) if media.wall_clock_at(agreed, *place)[1] == derived else None
    created = xmp.created_text(agreed, None, None, derived)
    return None if created is None else (agreed + media.seconds_fraction(own), derived, created)


def taken_of(own: dict[str, object], fields: dict[str, str], place: tuple[float | None, float | None], google: xmp.GoogleMetadata,
             corrects: bool) -> tuple[float | None, int | None, Source | None, Hold | None]:
    if xmp.CREATED in fields:
        parsed = media.parse_local(fields[xmp.CREATED])
        if parsed is None or parsed[1] is None:
            if (found := derived_time(own, place, google, corrects)) is None or found[2] is None:
                return file_instant(own, fields, place) or (None, None, None, "unknown_offset")
            fields[xmp.CREATED] = found[2]
            return found[0], found[1], "sidecar_offset", None
        utc = media.utc_or_none(parsed[0], parsed[1])
        return (None, None, None, "no_instant") if utc is None else (utc, parsed[1], "sidecar", None)
    own_lat, own_lon, _ = media.location(own)
    utc, local, offset, source = media.capture(own, own_lat, own_lon)
    if source == "quicktime_utc" and utc is not None:
        offset = media.wall_clock_at(utc, *place)[1]
    if source == "gps_lookup" and utc is not None and media.wall_clock_at(utc, *place)[1] != offset:
        return None, None, None, "unknown_offset"
    if (found := derived_time(own, place, google, corrects)) is not None:
        if found[2] is not None:
            fields[xmp.CREATED] = found[2]
        return found[0], found[1], "sidecar_offset", None
    if utc is None and local is None:
        return None, None, None, "no_instant"
    if utc is None or offset is None:
        return file_instant(own, fields, place) or (None, None, None, "unknown_offset")
    return utc, offset, "media", None


def file_instant(own: dict[str, object], fields: dict[str, str], place: tuple[float | None, float | None]) -> tuple[float, int, Source, None] | None:
    own_lat, own_lon, _ = media.location(own)
    utc, _, _, source = media.capture(own, own_lat, own_lon)
    if source != "quicktime_utc" or utc is None or media.wall_clock_at(utc, *place)[1] is not None:
        return None
    created = xmp.created_text(utc, None, None, FILE_UTC_OFFSET)
    if created is None:
        return None
    fields[xmp.CREATED] = created
    return utc, FILE_UTC_OFFSET, FILE_UTC, None


def at_offset(intended: Intended, offset: int) -> Intended:
    created = None if intended.taken_utc is None else xmp.created_text(intended.taken_utc, None, None, offset)
    if intended.taken_from != FILE_UTC or intended.hold is not None or created is None:
        return intended
    return replace(intended, offset=offset, sidecar=tuple(sorted((dict(intended.sidecar) | {xmp.CREATED: created}).items())))


def clock_only(tags: dict[str, object], google: xmp.GoogleMetadata, intended: Intended) -> Intended | None:
    if (intended.hold != "unknown_offset" or intended.role != "single" or intended.kind != "IMAGE" or intended.latitude is not None
            or intended.longitude is not None or google.taken_utc is not None or xmp.CREATED in dict(intended.sidecar)):
        return None
    own = {key: value for key, value in tags.items() if key.rsplit(":", 1)[-1] != NOT_A_CAPTURE_DATE}
    own_lat, own_lon, _ = media.location(own)
    utc, local, offset, source = media.capture(own, own_lat, own_lon)
    if utc is not None or offset is not None or local is None or source != "unknown" or own_lat is not None:
        return None
    try:
        clock = media.utc_or_none(datetime.fromisoformat(local), 0)
        xmp.upload_sidecar(dict(intended.sidecar))
    except ValueError:
        return None
    if clock is None:
        return None
    return replace(intended, taken_utc=clock + media.seconds_fraction(own), offset=None, taken_from=CLOCK, hold=None)


def owner_time(own: dict[str, object], fields: dict[str, str], google: xmp.GoogleMetadata, place: tuple[float | None, float | None],
               owner: OwnerValues) -> tuple[float | None, int | None, Source | None, Hold | None] | None:
    offset = owner.offset
    if offset is None:
        return None
    instant = owner.instant
    if instant is None and owner.wall is not None:
        instant = media.utc_or_none(owner.wall, offset)
    if instant is None and xmp.CREATED in fields:
        instant = google.taken_utc
    if instant is None:
        own_lat, own_lon, _ = media.location(own)
        utc, local, _, source = media.capture(own, own_lat, own_lon)
        if source == "quicktime_utc":
            instant = utc
        elif local is not None:
            whole = media.utc_or_none(datetime.fromisoformat(local), offset)
            instant = None if whole is None else whole + media.seconds_fraction(own)
    if instant is None or media.wall_clock_at(instant, *place)[1] not in (None, offset):
        return None, None, None, "unknown_offset"
    created = xmp.created_text(instant, None, None, offset)
    if created is None:
        return None, None, None, "unknown_offset"
    fields[xmp.CREATED] = created
    return instant, offset, "owner", None


def intend(tags: dict[str, object], google: xmp.GoogleMetadata, kind: Kind, role: Role = "single", corrects: bool = True,
           owner: OwnerValues = OwnerValues(), google_clock: bool = True, name: str | None = None) -> Intended:
    own = {key: value for key, value in tags.items() if key.rsplit(":", 1)[-1] != NOT_A_CAPTURE_DATE}
    fields = xmp.gaps(own, {}, google, with_date=True, still=kind == "IMAGE", corrects=corrects)
    own_lat, own_lon, _ = media.location(own)
    lat, lon = own_lat, own_lon
    place_from: Source | None = None if own_lat is None else "media"
    if xmp.LATITUDE in fields:
        lat, lon, place_from = float(fields[xmp.LATITUDE]), float(fields[xmp.LONGITUDE]), "sidecar"
    if owner.drop_description:
        fields.pop(xmp.DESCRIPTION, None)
    description = media.text(media.tag(own, *xmp.DESCRIPTION_TAGS))
    description_from: Source | None = None if description is None else "media"
    if xmp.DESCRIPTION in fields:
        description, description_from = fields[xmp.DESCRIPTION], "sidecar"
    taken, offset, taken_from, hold = owner_time(own, fields, google, (lat, lon), owner) or taken_of(own, fields, (lat, lon), google, corrects)
    if google_clock and owner.offset is None:
        taken, offset, taken_from, hold = google_time(own, fields, google, (lat, lon), corrects, (taken, offset, taken_from, hold)) or (taken, offset, taken_from, hold)
    if owner.offset is None and hold in NAMED_HOLDS:
        taken, offset, taken_from, hold = name_time(own, fields, google, (lat, lon), name) or (taken, offset, taken_from, hold)
    try:
        xmp.upload_sidecar(fields)
    except ValueError:
        hold = hold or "unwritable"
    return Intended(role, kind, taken, offset, taken_from, lat, lon, place_from, description, description_from, tuple(sorted(fields.items())), hold,
                    fills_of(own, google, kind, taken_from, owner), has_capture_tag(tags))


def fills_of(own: dict[str, object], google: xmp.GoogleMetadata, kind: Kind, taken_from: Source | None, owner: OwnerValues) -> tuple[Fill, ...]:
    found: set[Fill] = {FILL_OF_FIELD[name] for name in xmp.gaps(own, {}, google, with_date=True, still=kind == "IMAGE", corrects=False) if name in FILL_OF_FIELD}
    if owner.drop_description:
        found.discard("description")
    if taken_from == "sidecar_offset":
        found.add("offset")
    return tuple(sorted(found))


def has_capture_tag(tags: dict[str, object]) -> bool:
    return any("Date" in name and group not in NOT_CAPTURE_GROUPS for group, _, name in (key.rpartition(":") for key in tags))


def snapshot(intended: Intended) -> str:
    fills = {} if intended.fills is None else {"schema": FILLS_SCHEMA, "fills": list(intended.fills), "capture_tag": intended.capture_tag}
    return json.dumps({"schema": SCHEMA, "role": intended.role, "kind": intended.kind, "taken_utc": intended.taken_utc, "offset": intended.offset,
                       "taken_from": intended.taken_from, "latitude": intended.latitude, "longitude": intended.longitude, "place_from": intended.place_from,
                       "description": intended.description, "description_from": intended.description_from, "sidecar": dict(intended.sidecar),
                       "hold": intended.hold} | fills, sort_keys=True)


def number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def readable(found: dict[str, Any]) -> bool:
    sidecar, offset = found["sidecar"], found["offset"]
    if (found["role"] not in ROLES or found["kind"] not in KINDS or found["hold"] not in (None, *HELD_BEFORE_UPLOAD)
            or found["taken_from"] not in SOURCES or any(found[name] not in FILE_OR_GOOGLE_SOURCES for name in ("place_from", "description_from"))
            or not isinstance(sidecar, dict) or not all(isinstance(key, str) and isinstance(value, str) for key, value in sidecar.items())
            or not (found["description"] is None or isinstance(found["description"], str))
            or not all(found[name] is None or number(found[name]) for name in ("taken_utc", "latitude", "longitude"))
            or (found["latitude"] is None) != (found["longitude"] is None)
            or not (offset is None or (type(offset) is int and media.WESTMOST_OFFSET_MINUTES <= offset <= media.EASTMOST_OFFSET_MINUTES))):
        return False
    if found["hold"] is not None:
        return True
    try:
        xmp.upload_sidecar(sidecar)
    except ValueError:
        return False
    return found["taken_utc"] is not None and (offset is None) == (found["taken_from"] == CLOCK)


def readable_fills(found: dict[str, Any]) -> bool:
    fills = found["fills"]
    return (isinstance(fills, list) and all(isinstance(name, str) and name in FILLS for name in fills) and fills == sorted(set(fills))
            and type(found["capture_tag"]) is bool)


def intended_of(raw: str) -> Intended | None:
    try:
        found = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(found, dict) or (found.get("schema"), set(found)) not in ((SCHEMA, KEYS), (FILLS_SCHEMA, FILLS_KEYS)) or not readable(found):
        return None
    if found["schema"] == FILLS_SCHEMA and not readable_fills(found):
        return None
    return Intended(found["role"], found["kind"], found["taken_utc"], found["offset"], found["taken_from"], found["latitude"], found["longitude"],
                    found["place_from"], found["description"], found["description_from"], tuple(sorted(found["sidecar"].items())), found["hold"],
                    tuple(found["fills"]) if found["schema"] == FILLS_SCHEMA else None, found["capture_tag"] if found["schema"] == FILLS_SCHEMA else None)


def clock_reading(intended: Intended) -> datetime:
    if intended.taken_utc is None or intended.taken_from != CLOCK:
        raise ValueError("no intended clock time")
    return datetime.fromtimestamp(intended.taken_utc, UTC).replace(tzinfo=None)


def taken_text(intended: Intended) -> str:
    if intended.taken_from == CLOCK:
        return clock_reading(intended).isoformat()
    if intended.taken_utc is None or intended.offset is None:
        raise ValueError("no intended capture time")
    return datetime.fromtimestamp(intended.taken_utc, timezone(timedelta(minutes=intended.offset))).isoformat()


def file_time_text(intended: Intended) -> str:
    if intended.taken_from == CLOCK:
        return clock_reading(intended).replace(tzinfo=UTC).isoformat()
    return taken_text(intended)


def sidecar_source(intended: Intended) -> immich.UploadSource | None:
    packet = xmp.upload_sidecar(dict(intended.sidecar))
    if packet is None:
        return None
    return immich.UploadSource(io.BytesIO(packet), len(packet), hashlib.sha1(packet, usedforsecurity=False).hexdigest())  # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1


def instant_of(value: str | None) -> float | None:
    try:
        moment = datetime.fromisoformat(value) if value is not None else None
    except ValueError:
        return None
    return None if moment is None or moment.tzinfo is None else moment.timestamp()


def zone_offset(zone: str | None, instant: float) -> int | None:
    if not zone:
        return None
    named = ZONE.fullmatch(zone.strip())
    if named is not None:
        if named.group(1) is None:
            return 0
        hours, minutes = int(named.group(2)), int(named.group(3) or 0)
        total = hours * 60 + minutes
        if minutes >= 60 or total > media.EASTMOST_OFFSET_MINUTES:
            return None
        return total if named.group(1) == "+" else -total
    try:
        offset = datetime.fromtimestamp(instant, UTC).astimezone(ZoneInfo(zone)).utcoffset()
    except (ZoneInfoNotFoundError, ValueError, OSError, OverflowError):
        return None
    return None if offset is None else int(offset.total_seconds() // 60)


def normalized(text: str | None) -> str | None:
    return None if text is None else media.text(text.replace("\r\n", "\n").replace("\r", "\n"))


def same_place(intended: Intended, seen: immich.Extracted) -> bool:
    lat, lon = seen.latitude, seen.longitude
    if lat is None or lon is None or (lat == 0 and lon == 0):
        return intended.latitude is None
    return (intended.latitude is not None and intended.longitude is not None
            and abs(lat - intended.latitude) < SAME_PLACE_DEGREES and abs(lon - intended.longitude) < SAME_PLACE_DEGREES)


def enrichable_duplicate(outcome: str | None, intended: Intended) -> bool:
    return outcome == "duplicate" and (bool(intended.sidecar) or intended.taken_from == "sidecar_offset")


def shown_clock(seen: immich.Extracted) -> datetime | None:
    for text in (seen.local, seen.taken):
        try:
            moment = None if text is None else datetime.fromisoformat(text)
        except ValueError:
            moment = None
        if moment is not None:
            return moment.replace(tzinfo=None)
    return None


def same_time(intended: Intended, seen: immich.Extracted) -> bool:
    if intended.taken_from == CLOCK:
        clock = shown_clock(seen)
        return clock is not None and intended.taken_utc is not None and abs((clock - clock_reading(intended)).total_seconds()) < SAME_INSTANT_SECONDS
    instant = instant_of(seen.taken)
    return instant is not None and intended.taken_utc is not None and abs(instant - intended.taken_utc) < SAME_INSTANT_SECONDS


def same_offset(intended: Intended, seen: immich.Extracted) -> bool:
    if intended.taken_from == CLOCK:
        return seen.zone is None
    instant = instant_of(seen.taken)
    return instant is not None and zone_offset(seen.zone, instant) == intended.offset


def problem(intended: Intended, asset: immich.Asset, seen: immich.Extracted | None, video_id: str | None) -> str | None:
    if asset.kind != intended.kind:
        return "mismatch"
    if intended.role == "live_still" and asset.live_video_id != video_id:
        return "not_linked"
    if seen is None:
        return "not_extracted"
    if (not same_time(intended, seen) or not same_offset(intended, seen) or not same_place(intended, seen)
            or normalized(seen.description) != normalized(intended.description)):
        return "mismatch"
    return None


def differences(intended: Intended, seen: immich.Extracted) -> str:
    instant = instant_of(seen.taken)
    shown_offset = None if instant is None else zone_offset(seen.zone, instant)
    differs = [name for name, same in (
        ("capture_time", same_time(intended, seen)),
        ("offset", same_offset(intended, seen)), ("place", same_place(intended, seen)),
        ("description", normalized(seen.description) == normalized(intended.description))) if not same]
    try:
        wanted = taken_text(intended)
    except (OverflowError, OSError, ValueError):
        wanted = None
    return json.dumps({"differs": differs, "immich_taken": None if instant is None else seen.taken, "immich_offset": shown_offset,
                       "intended_taken": wanted, "intended_offset": intended.offset}, sort_keys=True)


def held_facts(tags: dict[str, object], google: xmp.GoogleMetadata, intended: Intended) -> str | None:
    if intended.hold is None:
        return None
    own = {key: value for key, value in tags.items() if key.rsplit(":", 1)[-1] != NOT_A_CAPTURE_DATE}
    own_lat, own_lon, _ = media.location(own)
    utc, local, _, source = media.capture(own, own_lat, own_lon)
    unwritable = intended.hold == "unwritable"
    return json.dumps({"wall_clock": local, "file_utc": utc if source == "quicktime_utc" else None, "google_utc": google.taken_utc,
                       "place_known": intended.latitude is not None,
                       "description_length": len(intended.description) if unwritable and intended.description is not None else None,
                       "description_unwritable": unwritable}, sort_keys=True)


def evidence(asset: immich.Asset, seen: immich.Extracted | None) -> str:
    shown: dict[str, object] = {} if seen is None else {"taken": seen.taken, "zone": seen.zone, "latitude": seen.latitude, "longitude": seen.longitude, "description": seen.description}
    return json.dumps(shown | {"kind": asset.kind, "live_video_id": asset.live_video_id}, sort_keys=True)


def with_link(raw: str | None, video_id: str) -> str:
    return json.dumps(json.loads(raw or "{}") | {"live_video_id": video_id}, sort_keys=True)


def verify_metadata(opened: Session, reader: immich.ManagedReader, receipt_id: int, intended: Intended, now: float,
                    pause: Callable[[float], None], video_id: str | None, polls: int = POLLS, last: bool = True) -> Report:
    found = "not_extracted"
    shown: tuple[immich.Extracted, str | None] | None = None
    for attempt in range(polls):
        if attempt:
            pause(POLL_SECONDS)
        row = managed_upload.fresh(opened, receipt_id)
        if row.state in ("metadata_verified", "committed"):
            return VERIFIED
        if row.state != "bytes_verified" or row.asset_id is None:
            return Report("pending", "the original is not verified yet")
        try:
            asset, seen = reader.extracted(row.asset_id)
        except (immich.NotCustody, immich.NotVisible) as error:
            return managed_upload.hold_unusable(opened, row, ("bytes_verified",), now, managed_upload.kind_of(error))
        except immich.ImmichFailed:
            return Report("pending", "Immich's extracted metadata could not be read")
        if asset.sha1 != row.source_sha1:
            return managed_upload.hold_unusable(opened, row, ("bytes_verified",), now, "other_bytes", "Immich's asset holds other bytes than the source")
        seen_problem = problem(intended, asset, seen, video_id)
        if seen_problem is None:
            moved = managed_upload.move(opened, row, ("bytes_verified",), now, state="metadata_verified", metadata_evidence=evidence(asset, seen),
                                        metadata_verified_at=now, metadata_hold=None, hold_facts=None)
            return VERIFIED if moved else Report("pending", "the receipt moved")
        found = seen_problem
        shown = None if seen is None else (seen, differences(intended, seen))
    hold = "not_enriched" if found == "mismatch" and enrichable_duplicate(row.upload_outcome, intended) else found
    facts = shown[1] if shown is not None and hold in ("mismatch", "not_enriched") else None
    if last and hold != "not_extracted" and (row.metadata_hold != hold or (facts is not None and row.hold_facts != facts)):
        managed_upload.move(opened, row, ("bytes_verified",), now, metadata_hold=hold, **({} if facts is None else {"hold_facts": facts}))
    return Report("pending", REASONS[hold])


def complete_receipt(opened: Session, reader: immich.ManagedReader, resource: Resource, now: float,
                     pause: Callable[[float], None] = time.sleep, live_video_id: str | None = None, polls: int = POLLS,
                     last: bool = True) -> Report:
    row = managed_upload.fresh(opened, resource.receipt_id)
    intended = intended_of(row.expected_metadata)
    if intended is None:
        return Report("pending", "the receipt's intended metadata cannot be read")
    if intended.hold is not None and intended.hold in HELD_BEFORE_UPLOAD:
        if row.metadata_hold != intended.hold:
            managed_upload.move(opened, row, (row.state,), now, ManagedImportReceipt.expected_metadata == row.expected_metadata,
                                ManagedImportReceipt.metadata_hold == row.metadata_hold, metadata_hold=intended.hold)
        return Report("held", REASONS[intended.hold])
    if (intended.role == "live_still") != (live_video_id is not None):
        return Report("pending", "a Live Photo's still is sent only after its video, linked to it")
    try:
        taken = file_time_text(intended)
    except (OverflowError, OSError, ValueError):
        return Report("pending", "the intended capture time cannot be sent")

    def body() -> immich.MultipartUpload:
        source = resource.original()
        name = sendable_name(resource.filename, source.reader) if resource.motion_clip_as_mp4 else resource.filename
        return immich.MultipartUpload(source, name, taken, taken, sidecar_source(intended), live_video_id)
    try:
        uploaded = managed_upload.upload_receipt(opened, reader, row.id, body, now, expected_metadata=row.expected_metadata, pause=pause, polls=polls)
    except (immich.ImmichFailed, OSError):
        return Report("pending", "the upload could not be built from the source", "body_failed")
    if uploaded.outcome != "verified":
        return uploaded
    return verify_metadata(opened, reader, row.id, intended, now, pause, live_video_id, polls, last)


def members(opened: Session, intent_id: int, compound_key: str) -> list[ManagedImportReceipt]:
    receipt = ManagedImportReceipt
    query = (select(receipt).where(receipt.intent_id == intent_id, receipt.compound_key == compound_key).order_by(receipt.id)
             .execution_options(populate_existing=True))
    rows = list(opened.scalars(query))
    for row in rows:
        opened.expunge(row)
    opened.commit()
    return rows


def linked(intents: list[Intended], assets: list[immich.Asset]) -> bool:
    by_role = {intent.role: asset for intent, asset in zip(intents, assets, strict=True)}
    if "live_still" in by_role:
        still, video = by_role["live_still"], by_role["live_video"]
        return still.kind == "IMAGE" and video.kind == "VIDEO" and still.live_video_id == video.id and video.visibility == "hidden"
    ids = {asset.id for asset in assets}
    return not any(asset.live_video_id in ids for asset in assets)


def own_hidden_video(reader: immich.ManagedReader, still: immich.Asset) -> bool:
    if still.live_video_id is None or still.live_video_id == still.id:
        return False
    try:
        found = reader.get_asset(still.live_video_id)
    except (immich.NotCustody, immich.NotVisible):
        return False
    except immich.ImmichFailed as error:
        if error.status == 404:
            return False
        raise
    return found.kind == "VIDEO" and found.visibility == "hidden"


def link_cause(reader: immich.ManagedReader, still: immich.Asset, sent_video_id: str | None) -> str | None:
    if sent_video_id is None:
        return SENT_VIDEO_MISSING
    if still.live_video_id is None:
        return STILL_NOT_LINKED
    return None if still.live_video_id == sent_video_id or own_hidden_video(reader, still) else LINKED_VIDEO_UNUSABLE


def shown_link(receipt: ManagedImportReceipt) -> str | None:
    try:
        found = json.loads(receipt.metadata_evidence or "null")
    except ValueError:
        return None
    link = found.get("live_video_id") if isinstance(found, dict) else None
    return link if isinstance(link, str) else None


def linked_elsewhere(opened: Session, resource_key: str) -> bool:
    receipt, mate = ManagedImportReceipt, aliased(ManagedImportReceipt)
    rows = opened.scalars(select(mate).join(receipt, and_(mate.intent_id == receipt.intent_id, mate.compound_key == receipt.compound_key))
                          .where(receipt.resource_key == resource_key, receipt.compound_key != resource_key)).all()
    compounds: dict[tuple[int, str], dict[str | None, ManagedImportReceipt]] = {}
    for row in rows:
        compounds.setdefault((row.intent_id, row.compound_key), {})[role_of(row)] = row
    return any(shown_link(found["live_still"]) not in (None, found["live_video"].asset_id) for found in compounds.values()
               if found.keys() == {"live_still", "live_video"})


def linked_to_another(opened: Session, reader: immich.ManagedReader, intent_id: int, intents: list[Intended], assets: list[immich.Asset]) -> str | None:
    by_role = {intent.role: asset for intent, asset in zip(intents, assets, strict=True)}
    still, video = by_role.get("live_still"), by_role.get("live_video")
    if still is None or video is None or still.kind != "IMAGE" or video.kind != "VIDEO" or still.live_video_id in (None, video.id):
        return None
    kind = opened.scalar(select(ManagedImportIntent.kind).where(ManagedImportIntent.id == intent_id))
    opened.commit()
    return still.live_video_id if kind in LINKED_AS_IMMICH_HAS_IT and own_hidden_video(reader, still) else None


def sent_video_refusal(opened: Session, reader: immich.ManagedReader, sent: ManagedImportReceipt, now: float) -> Report | None:
    try:
        reader.verify_stored(str(sent.asset_id), sent.source_sha1, sent.expected_bytes)
    except (immich.NotCustody, immich.NotVisible) as error:
        return managed_upload.hold_unusable(opened, sent, ("metadata_verified",), now, managed_upload.kind_of(error),
                                            "the video Darkroom sent is not an available managed original of this person")
    except immich.ChecksumMismatch:
        return managed_upload.hold_unusable(opened, sent, ("metadata_verified",), now, "other_bytes", "the video Darkroom sent has another size in Immich")
    return None


def role_of(row: ManagedImportReceipt) -> str | None:
    intended = intended_of(row.expected_metadata)
    return None if intended is None else intended.role


def manifest_refusal(opened: Session, intent_id: int, compound_key: str) -> Report | None:
    intent = opened.get(ManagedImportIntent, intent_id, populate_existing=True)
    if intent is None or not managed_manifest.known(intent.resource_manifest):
        return None
    receipt, member = ManagedImportReceipt, ManagedCompoundMember
    rows = list(opened.execute(select(receipt).where(receipt.intent_id == intent_id, receipt.compound_key == compound_key)
                               .execution_options(populate_existing=True)).scalars())
    compound = opened.execute(select(ManagedCompound).where(ManagedCompound.intent_id == intent_id, ManagedCompound.compound_key == compound_key)
                              .execution_options(populate_existing=True)).scalar_one_or_none()
    if compound is None:
        named = opened.execute(select(member.id).where(member.intent_id == intent_id, member.resource_key == compound_key).limit(1)).first()
        if len(rows) == 1 and rows[0].resource_key == compound_key and named is None:
            return None
        return Report("pending", "the item's receipts are not one single resource, as its manifest requires")
    if compound.hold is not None:
        return Report("held", "the Live Photo is held, so nothing of it is committed")
    frozen = [(found.resource_key, found.role, found.source_sha1, found.expected_bytes)
              for found in opened.execute(select(member).where(member.compound_id == compound.id).execution_options(populate_existing=True)).scalars()]
    present = [(row.resource_key, role_of(row), row.source_sha1, row.expected_bytes) for row in rows]
    if Counter(frozen) != Counter(present):
        return Report("pending", "the Live Photo's receipts differ from its frozen members")
    return None


def commit_compound(opened: Session, reader: immich.ManagedReader, intent_id: int, compound_key: str, now: float, *,
                    current: Callable[[], bool] | None = None, on_commit: Callable[[], None] | None = None) -> Report:
    rows = members(opened, intent_id, compound_key)
    if rows and all(row.state == "committed" for row in rows):
        if on_commit is not None:
            db.write_lock(opened)
            if current is None or current():
                on_commit()
            opened.commit()
        return Report("verified", "every resource of the item is committed")
    if not rows or any(row.state not in ("metadata_verified", "committed") for row in rows):
        return Report("pending", "a resource of the item has no verified metadata yet")
    intents = [intended_of(row.expected_metadata) for row in rows]
    roles = sorted(intent.role if intent is not None else "" for intent in intents)
    if "" in roles or (roles != ["live_still", "live_video"] and roles != ["single"] * len(rows)) or len({row.asset_id for row in rows}) != len(rows):
        return Report("pending", "the item's resources are neither one Live Photo nor separate assets")
    assets = []
    for row in rows:
        try:
            assets.append(reader.get_asset(str(row.asset_id)))
        except (immich.NotCustody, immich.NotVisible) as error:
            return managed_upload.hold_unusable(opened, row, ("metadata_verified",), now, managed_upload.kind_of(error),
                                                "an asset of the item is not an available managed original of this person")
        except immich.ImmichFailed:
            return Report("pending", "the item's assets could not be read again")
    for asset, row in zip(assets, rows, strict=True):
        if asset.sha1 != row.source_sha1:
            return managed_upload.hold_unusable(opened, row, ("metadata_verified",), now, "other_bytes", "an asset of the item holds other bytes than its source")
    known = [intent for intent in intents if intent is not None]
    other: str | None = None
    if not linked(known, assets):
        try:
            other = linked_to_another(opened, reader, intent_id, known, assets)
            refused = None if other is None else sent_video_refusal(opened, reader, rows[[intent.role for intent in known].index("live_video")], now)
        except immich.ImmichFailed:
            return Report("pending", "the item's assets could not be read again")
        if refused is not None:
            return refused
        if other is None:
            return Report("pending", REASONS["not_linked"] if "live_still" in roles else "separate assets of the item are linked")
    opened.commit()
    db.write_lock(opened)
    if current is not None and not current():
        opened.rollback()
        return Report("pending", "the item's owner or source changed while it was checked")
    refusal = manifest_refusal(opened, intent_id, compound_key)
    if refusal is not None:
        opened.rollback()
        return refusal
    receipt = ManagedImportReceipt
    changed = 0
    for row in rows:
        if row.state == "metadata_verified":
            relinked = {"metadata_evidence": with_link(row.metadata_evidence, other)} if other is not None and role_of(row) == "live_still" else {}
            changed += opened.connection().execute(update(receipt).where(receipt.id == row.id, receipt.state == "metadata_verified", receipt.asset_id == row.asset_id,
                                                                        receipt.updated_at == row.updated_at, receipt.metadata_hold.is_(None))
                                                   .values(state="committed", committed_at=now, updated_at=now, **relinked)).rowcount
    present = set(opened.scalars(select(receipt.id).where(receipt.intent_id == intent_id, receipt.compound_key == compound_key)))
    if changed != sum(row.state == "metadata_verified" for row in rows) or present != {row.id for row in rows}:
        opened.rollback()
        return Report("pending", "the item changed while it was checked")
    opened.connection().execute(update(ManagedCompound).where(ManagedCompound.intent_id == intent_id, ManagedCompound.compound_key == compound_key,
                                                              ManagedCompound.committed_at.is_(None)).values(committed_at=now))
    if on_commit is not None:
        on_commit()
    opened.commit()
    return Report("verified", "every resource of the item is committed")


def one_live_photo(opened: Session, video: Resource, still: Resource) -> tuple[int, str] | None:
    rows = [managed_upload.fresh(opened, part.receipt_id) for part in (video, still)]
    intents = [intended_of(row.expected_metadata) for row in rows]
    if [None if intent is None else intent.role for intent in intents] != ["live_video", "live_still"] or len({(row.intent_id, row.compound_key) for row in rows}) != 1:
        return None
    return rows[0].intent_id, rows[0].compound_key


def video_read_again(opened: Session, reader: immich.ManagedReader, video: Resource, now: float) -> tuple[Report | None, str | None]:
    sent = managed_upload.fresh(opened, video.receipt_id)
    try:
        seen = reader.get_asset(str(sent.asset_id))
    except (immich.NotCustody, immich.NotVisible) as error:
        return managed_upload.hold_unusable(opened, sent, ("metadata_verified",), now, managed_upload.kind_of(error),
                                            "the Live Photo's video is no longer an available managed original of this person"), None
    except immich.ImmichFailed:
        return Report("pending", "the Live Photo's video could not be read again before its still was sent"), None
    if seen.kind != "VIDEO" or seen.sha1 != sent.source_sha1:
        return managed_upload.hold_unusable(opened, sent, ("metadata_verified",), now, "other_bytes", "the Live Photo's video is no longer the video that was sent"), None
    return None, sent.asset_id


def complete_live_photo(opened: Session, reader: immich.ManagedReader, video: Resource, still: Resource, now: float,
                        pause: Callable[[float], None] = time.sleep) -> Report:
    compound = one_live_photo(opened, video, still)
    if compound is None:
        return NOT_ONE_LIVE_PHOTO
    first = complete_receipt(opened, reader, video, now, pause)
    if first.outcome != "verified":
        return first
    refusal, video_id = video_read_again(opened, reader, video, now)
    if refusal is not None:
        return refusal
    second = complete_receipt(opened, reader, still, now, pause, video_id)
    if second.outcome != "verified":
        return second
    return commit_compound(opened, reader, *compound, now)


def waits(report: Report) -> bool:
    return report.outcome == "pending" and report.reason in WAITING


def receipt_steps(opened: Session, reader: immich.ManagedReader, resource: Resource, now: float, live_video_id: str | None = None) -> Steps:
    report = complete_receipt(opened, reader, resource, now, live_video_id=live_video_id, polls=0)
    tries = {"returned": 0, "bytes_verified": 0}
    turn: Turn = "sent"
    while waits(report):
        yield turn
        turn = "waiting"
        state = managed_upload.fresh(opened, resource.receipt_id).state
        if state not in CHECKED:
            return Report("pending", "the receipt moved")
        phase = "returned" if state == "returned" else "bytes_verified"
        last = phase == "bytes_verified" and tries[phase] == POLLS - 1
        report = complete_receipt(opened, reader, resource, now, live_video_id=live_video_id, polls=1, last=last)
        tries[phase] += 1
        if phase == "returned" and managed_upload.fresh(opened, resource.receipt_id).state != "returned":
            phase = "bytes_verified"
            tries[phase] += 1
        if tries[phase] == POLLS:
            return report
    return report


def live_photo_steps(opened: Session, reader: immich.ManagedReader, video: Resource, still: Resource, now: float) -> Steps:
    compound = one_live_photo(opened, video, still)
    if compound is None:
        return NOT_ONE_LIVE_PHOTO
    first = yield from receipt_steps(opened, reader, video, now)
    if first.outcome != "verified":
        return first
    refusal, video_id = video_read_again(opened, reader, video, now)
    if refusal is not None:
        return refusal
    second = yield from receipt_steps(opened, reader, still, now, video_id)
    if second.outcome != "verified":
        return second
    return commit_compound(opened, reader, *compound, now)


def together(jobs: Sequence[Job], pause: Callable[[float], None]) -> None:
    running = [(job, "sent") for job in jobs]
    try:
        while running:
            if any(turn == "waiting" for _, turn in running):
                pause(POLL_SECONDS)
            running = [(job, turn) for job, _ in running if (turn := step(job)) is not None]
    finally:
        for job, _ in running:
            job.close()


def step(job: Job) -> Turn | None:
    try:
        return next(job)
    except StopIteration:
        return None


def drive[T](steps: Generator[Turn, None, T], pause: Callable[[float], None]) -> T:
    found: list[T] = []

    def kept() -> Job:
        found.append((yield from steps))
    together([kept()], pause)
    return found[0]

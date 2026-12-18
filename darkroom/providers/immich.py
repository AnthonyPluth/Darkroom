from __future__ import annotations

import base64
import binascii
import contextlib
import functools
import hashlib
import inspect
import json
import math
import re
import threading
import time
import urllib.error
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, BinaryIO, Literal, cast
from urllib.parse import quote, urlsplit
from uuid import UUID, uuid4

from darkroom import config, tls

TIMEOUT = 15.0
MAX_REPLY = 4 * 1024 * 1024
PAGE_SIZE = 250
MAX_PASSES = 5
DOWNLOAD_CHUNK = 1024 * 1024
PHONE_KEY = "mobile-app"
PING_PATH = "/api/server/ping"
CHECK_TIMEOUT = 5.0
CHECK_LIMIT = 4096
USER_AGENT = "Darkroom"
NOT_READABLE = "Not found or no asset.read access"
UPLOAD_REFUSALS = {"Quota has been exceeded!": "quota", "File is empty": "empty_file", "Not found or no asset.update permission": "live_video",
                   "Not found or no asset.update access": "live_video"}
UNSUPPORTED_TYPE = "Unsupported file type "
UPLOAD_FIELDS = frozenset({"assetData", "sidecarData", "fileCreatedAt", "fileModifiedAt", "filename", "livePhotoVideoId", "deviceAssetId", "deviceId",
                           "duration", "isFavorite", "visibility", "metadata"})
AddressCheck = Literal["answered", "no_answer", "not_immich", "tls_failed"]
MANAGED_READ_PERMISSIONS = frozenset({"user.read", "server.about", "asset.read", "asset.download"})
MANAGED_IMPORT_PERMISSIONS = MANAGED_READ_PERMISSIONS | {"asset.upload"}
COUNTING_PERMISSION = "asset.statistics"
COUNTING_REFUSAL = ("counting photos needs the Asset statistics permission on the Immich key: add it to an administrator's key (only an administrator's key can move photos) "
                    "and leave the key of anyone who is not an administrator as it is, since their imports refuse it")
ManagedAccess = Literal["read", "import", "read_or_import", "browse"]
ManagedForm = Literal["scoped", "all"]
ALL_PERMISSIONS = frozenset({"all"})
ENRICH_BODY_FIELDS = frozenset({"description", "latitude", "longitude", "dateTimeOriginal"})
ENRICH_DATE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-](\d{2}):(\d{2})")
ENRICH_WESTMOST_MINUTES = -12 * 60
ENRICH_EASTMOST_MINUTES = 14 * 60
FALLBACK_SECONDS = 1.0
type EnrichValue = str | float
ALL_REFUSAL = "the Immich key must list exactly the all permission for enrichment"
MANAGED_GRANTS: dict[str, tuple[tuple[frozenset[str], ...], str]] = {
    "read": ((MANAGED_READ_PERMISSIONS,), "managed Immich reads require only the approved read permissions"),
    "import": ((MANAGED_IMPORT_PERMISSIONS,), "managed Immich imports require only the approved import permissions"),
    "read_or_import": ((MANAGED_READ_PERMISSIONS, MANAGED_IMPORT_PERMISSIONS),
                       "managed Immich reads require exactly the approved read or import permissions"),
    "browse": ((MANAGED_READ_PERMISSIONS, MANAGED_IMPORT_PERMISSIONS, MANAGED_READ_PERMISSIONS | {COUNTING_PERMISSION}, MANAGED_IMPORT_PERMISSIONS | {COUNTING_PERMISSION}),
               "browsing photos requires exactly the approved read or import permissions, with or without the Asset statistics permission"),
}
READ_ROUTES = frozenset({("GET", "/api/server/ping"), ("GET", "/api/server/about"), ("GET", "/api/users/me"),
                         ("GET", "/api/api-keys/me"), ("GET", "/api/libraries"), ("POST", "/api/search/metadata"),
                         ("POST", "/api/search/statistics"), ("POST", "/api/search/random")})
UPLOAD_PATH = "/api/assets"
BULK_CHECK_PATH = "/api/assets/bulk-upload-check"
IMPORT_ROUTES = frozenset({("POST", UPLOAD_PATH), ("POST", BULK_CHECK_PATH)})
UPLOAD_TIMEOUT = 300.0
BULK_CHECK_ID = "darkroom-source"
CHECKSUM_PAGE = 100
CHECKSUM_PAGES = 10
NEAR_PAGE = 100
NEAR_PAGES = 10
NEAR_PADDING = 1.0
NEAR_MAX_SECONDS = 60.0
CAMERA_PAGE = 500
DATE_MARGIN_DAYS = 31
SAMPLE_MAX = 1000
SUGGESTION_LIMIT = 500
SUGGESTIONS_PATH = "/api/search/suggestions"
STATISTICS_PATH = "/api/search/statistics"
RANDOM_PATH = "/api/search/random"


TRASH_ROUTE = ("DELETE", "/api/assets")
TRASH_REFUSAL = ("Darkroom can move a photo to Immich's trash only when the person's Immich user is an administrator: make the person's Immich user an "
                 "administrator, or move these photos in Immich itself")


def require_allowed_request(method: str, path: str, *, importing: bool = False, enriching: bool = False, trashing: bool = False) -> None:
    if (method, path) in READ_ROUTES or (importing is True and (method, path) in IMPORT_ROUTES) or (trashing is True and (method, path) == TRASH_ROUTE):
        return
    if enriching is True and method == "PUT" and path.startswith("/api/assets/") and is_canonical_id(path[len("/api/assets/"):]):
        return
    if method == "GET" and re.fullmatch(r"/api/assets/[A-Za-z0-9_-]+(?:/metadata|/original(?:\?edited=false)?)?", path):
        return
    if method == "GET" and re.fullmatch(r"/api/search/suggestions\?type=camera-(?:make|model(?:&make=[A-Za-z0-9%._~-]*)?)", path):
        return
    if method == "POST" and re.fullmatch(r"/api/libraries/[A-Za-z0-9_-]+/scan", path):
        return
    raise ImmichFailed("the Immich operation is not allowed")


def safe_to_repeat(method: str, path: str) -> bool:
    return method == "GET" or (method, path) in READ_ROUTES or (method, path) == ("POST", BULK_CHECK_PATH)


def trash_body(method: str, body: object) -> None:
    if (method, "/api/assets") != TRASH_ROUTE or not isinstance(body, dict) or set(body) != {"ids", "force"} or body["force"] is not False:
        raise ImmichFailed("the Immich operation is not allowed")
    ids = body["ids"]
    if not isinstance(ids, list) or len(ids) != 1 or not is_canonical_id(ids[0]):
        raise ImmichFailed("the Immich operation is not allowed")


def is_canonical_id(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


class ImmichFailed(RuntimeError):
    def __init__(self, message: str, status: int | None = None, detail: str | None = None, *, not_accepted: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail
        self.not_accepted = not_accepted


class NotConfigured(ImmichFailed):
    pass


class Unavailable(ImmichFailed):
    pass


class ChecksumMismatch(ImmichFailed):
    pass


class NotVisible(ImmichFailed):
    pass


class SizeNotReported(ImmichFailed):
    pass


class NotOwner(ImmichFailed):
    pass


QUOTA_ABSENT = "not_reported"


@dataclass(frozen=True)
class Account:
    version: str | None
    quota_bytes: int | str | None
    used_bytes: int | None


class NotCustody(ImmichFailed):
    def __init__(self, message: str, kind: str = "unavailable") -> None:
        super().__init__(message)
        self.kind = kind


class UploadUncertain(ImmichFailed):
    pass


class NotMissing(ImmichFailed):
    pass


class NotPermitted(ImmichFailed):
    pass


def custody_kind(found: object, asset_id: str, owner_id: str) -> str:
    if not isinstance(found, dict) or found.get("id") != asset_id:
        return "unavailable"
    if found.get("ownerId") != owner_id:
        return "other_owner"
    if found.get("libraryId") is not None:
        return "external"
    if found.get("isTrashed") is True:
        return "trashed"
    if found.get("isOffline") is True:
        return "offline"
    return "unavailable"


def custody_of(found: object, asset_id: str, owner_id: str) -> dict[str, Any]:
    if (not isinstance(found, dict) or found.get("id") != asset_id or found.get("ownerId") != owner_id
            or "libraryId" not in found or found["libraryId"] is not None
            or found.get("isTrashed") is not False or found.get("isOffline") is not False
            or found.get("type") not in ("IMAGE", "VIDEO")
            or (found.get("livePhotoVideoId") is not None and not is_canonical_id(found["livePhotoVideoId"]))):
        raise NotCustody("the asset is not an available managed original of this person", custody_kind(found, asset_id, owner_id))
    return found


def trashed_of(found: object, asset_id: str, owner_id: str) -> bool:
    if (not isinstance(found, dict) or found.get("id") != asset_id or found.get("ownerId") != owner_id or found.get("libraryId") is not None
            or not isinstance(found.get("isTrashed"), bool)):
        raise NotCustody("the asset is not this person's own managed original", custody_kind(found, asset_id, owner_id))
    return bool(found["isTrashed"])


def checksum_of(sha1: str) -> str:
    if not isinstance(sha1, str) or not re.fullmatch(r"[a-f0-9]{40}", sha1):
        raise ImmichFailed("not a source checksum")
    return base64.b64encode(bytes.fromhex(sha1)).decode("ascii")


@dataclass(frozen=True)
class BulkMatch:
    asset_id: str = field(repr=False)
    trashed: bool


def not_readable(raw: bytes) -> bool:
    if len(raw) > CHECK_LIMIT:
        return False
    try:
        found = json.loads(raw)
    except ValueError:
        return False
    return (isinstance(found, dict) and found.get("message") == NOT_READABLE
            and found.get("error", "Bad Request") == "Bad Request" and type(found.get("statusCode", 400)) is int and found.get("statusCode", 400) == 400)


def denial_of(error: urllib.error.HTTPError) -> bytes:
    try:
        return error.read(CHECK_LIMIT + 1) if error.code == 400 else b""
    except (OSError, ValueError):
        return b""
    finally:
        error.close()


def byte_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def refusal_of(raw: bytes) -> str:
    if not raw or len(raw) > CHECK_LIMIT:
        return "unread"
    try:
        found = json.loads(raw)
    except ValueError:
        return "unread"
    message = found.get("message") if isinstance(found, dict) else None
    if isinstance(message, str):
        return "unsupported_type" if message.startswith(UNSUPPORTED_TYPE) else UPLOAD_REFUSALS.get(message, "other")
    if isinstance(message, list) and message and all(isinstance(line, str) for line in message):
        named = sorted({line.partition(" ")[0].partition(".")[0] for line in message} & UPLOAD_FIELDS)
        return f"invalid_{named[0]}" if len(named) == 1 else "invalid_fields"
    return "other"


@dataclass(frozen=True)
class UploadSource:
    reader: BinaryIO = field(repr=False)
    size: int
    sha1: str = field(repr=False)

    def __post_init__(self) -> None:
        if (type(self.size) is not int or self.size <= 0 or not isinstance(self.sha1, str) or not re.fullmatch(r"[a-f0-9]{40}", self.sha1)
                or not callable(getattr(self.reader, "read", None))):
            raise ImmichFailed("an upload source needs a positive size and recorded checksum")


def upload_timestamp(value: str) -> bytes:
    if (not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", value)
            or value.endswith("-00:00")):
        raise ImmichFailed("upload timestamps require an explicit known UTC offset")
    try:
        datetime.fromisoformat(value)
    except ValueError:
        raise ImmichFailed("the upload timestamp is not valid") from None
    return value.encode("ascii")


def upload_filename(value: str) -> tuple[bytes, str]:
    if not isinstance(value, str) or any(char in value for char in "\r\n\x00/\\"):
        raise ImmichFailed("the upload filename is not a supported basename")
    stem, dot, suffix = value.rpartition(".")
    if not stem or not dot or not re.fullmatch(r"[A-Za-z0-9]{1,10}", suffix):
        raise ImmichFailed("the upload filename is not a supported basename")
    try:
        encoded = value.encode("utf-8")
    except UnicodeError:
        raise ImmichFailed("the upload filename is not valid UTF-8") from None
    if len(encoded) > 4096:
        raise ImmichFailed("the upload filename is too long")
    return encoded, suffix


def upload_source_chunks(source: UploadSource) -> Iterator[bytes]:
    remaining = source.size
    digest = hashlib.sha1(usedforsecurity=False)  # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
    try:
        while remaining:
            chunk = source.reader.read(min(DOWNLOAD_CHUNK, remaining))
            if not isinstance(chunk, bytes) or not chunk or len(chunk) > min(DOWNLOAD_CHUNK, remaining):
                raise ImmichFailed("the upload source does not match its recorded size")
            remaining -= len(chunk)
            digest.update(chunk)
            yield chunk
        if source.reader.read(1) != b"":
            raise ImmichFailed("the upload source does not match its recorded size")
    except (OSError, ValueError):
        raise ImmichFailed("the upload source could not be read") from None
    if digest.hexdigest() != source.sha1:
        raise ChecksumMismatch("the upload source does not match its recorded checksum")


def is_upload_id(value: object) -> bool:
    return is_canonical_id(value) and UUID(str(value)).version == 4


class MultipartUpload:
    def __init__(self, original: UploadSource, filename: str, file_created_at: str, file_modified_at: str,
                 sidecar: UploadSource | None = None, live_video_id: str | None = None) -> None:
        if not isinstance(original, UploadSource) or (sidecar is not None and not isinstance(sidecar, UploadSource)):
            raise ImmichFailed("an upload body requires recorded binary sources")
        encoded_name, suffix = upload_filename(filename)
        created, modified = upload_timestamp(file_created_at), upload_timestamp(file_modified_at)
        if live_video_id is not None and not is_upload_id(live_video_id):
            raise ImmichFailed("not a Live Photo video id")
        if sidecar is not None and sidecar.reader is original.reader:
            raise ImmichFailed("the original and sidecar need independent upload sources")
        self.original = original
        boundary = f"darkroom-{uuid4().hex}"
        self._content_type = f"multipart/form-data; boundary={boundary}"
        marker = boundary.encode("ascii")
        parts: list[bytes | UploadSource] = []
        for name, value in (("fileCreatedAt", created), ("fileModifiedAt", modified)):
            parts.append(b"--" + marker + b'\r\nContent-Disposition: form-data; name="' + name.encode("ascii") + b'"\r\n\r\n' + value + b"\r\n")
        if live_video_id is not None:
            parts.append(b"--" + marker + b'\r\nContent-Disposition: form-data; name="livePhotoVideoId"\r\n\r\n' + live_video_id.encode("ascii") + b"\r\n")
        files = [("assetData", f"original.{suffix}", original)]
        if sidecar is not None:
            files.append(("sidecarData", "sidecar.xmp", sidecar))
        for name, header_filename, source in files:
            parts.extend((b"--" + marker + b'\r\nContent-Disposition: form-data; name="' + name.encode("ascii") + b'"; filename="'
                          + header_filename.encode("ascii") + b'"\r\nContent-Type: application/octet-stream\r\n\r\n', source, b"\r\n"))
        parts.append(b"--" + marker + b'\r\nContent-Disposition: form-data; name="filename"\r\n\r\n' + encoded_name + b"\r\n")
        parts.append(b"--" + marker + b"--\r\n")
        self._parts = tuple(parts)
        self._length = sum(len(part) if isinstance(part, bytes) else part.size for part in self._parts)
        self._used = False
        self._complete = False

    @property
    def headers(self) -> dict[str, str]:
        return {"Content-Type": self._content_type, "Content-Length": str(self._length)}

    @property
    def complete(self) -> bool:
        return self._complete

    def __iter__(self) -> Iterator[bytes]:
        if self._used:
            raise ImmichFailed("an upload body can only be consumed once")
        self._used = True
        for part in self._parts:
            if isinstance(part, bytes):
                yield part
            else:
                yield from upload_source_chunks(part)
        self._complete = True


@dataclass(frozen=True)
class UploadResult:
    asset_id: str = field(repr=False)
    status: str


def upload_result(http_status: int, found: object) -> UploadResult:
    if not isinstance(found, dict) or not is_upload_id(found.get("id")):
        raise ImmichFailed("the upload response has no valid asset id")
    status = found.get("status")
    if not isinstance(status, str) or type(http_status) is not int or (http_status, status) not in ((201, "created"), (200, "duplicate")):
        raise ImmichFailed("the upload response has an unrecognized outcome")
    return UploadResult(found["id"], status)


@dataclass(frozen=True)
class Asset:
    id: str
    owner_id: str
    library_id: str | None
    sha1: str
    file_name: str
    kind: str
    visibility: str
    live_video_id: str | None
    trashed: bool
    offline: bool
    taken: float | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class Extracted:
    taken: str | None = field(repr=False)
    zone: str | None = field(repr=False)
    latitude: float | None = field(repr=False)
    longitude: float | None = field(repr=False)
    description: str | None = field(repr=False)


def extracted_of(info: object) -> Extracted | None:
    if not isinstance(info, dict):
        return None

    def text(name: str) -> str | None:
        value = info.get(name)
        return value if isinstance(value, str) else None

    def degrees(name: str) -> float | None:
        value = info.get(name)
        return float(value) if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value) else None
    return Extracted(text("dateTimeOriginal"), text("timeZone"), degrees("latitude"), degrees("longitude"), text("description"))


def stored_size(info: object) -> int | None:
    size = info.get("fileSizeInByte") if isinstance(info, dict) else None
    return size if type(size) is int and size > 0 else None


def sha1_of_checksum(checksum: object) -> str:
    try:
        raw = base64.b64decode(str(checksum), validate=True)
    except (binascii.Error, ValueError):
        raise ImmichFailed("Immich sent a checksum that is not base64") from None
    if len(raw) != 20:
        raise ImmichFailed("Immich sent a checksum that is not a SHA-1")
    return raw.hex()


def asset_of(entry: object) -> Asset:
    if not isinstance(entry, dict) or not all(isinstance(entry.get(name), str) and entry[name] for name in ("id", "ownerId", "checksum", "type")):
        raise ImmichFailed("Immich sent an asset without its id, owner, type or checksum")
    library, video, name = entry.get("libraryId"), entry.get("livePhotoVideoId"), entry.get("originalFileName")
    return Asset(entry["id"], entry["ownerId"], library if isinstance(library, str) else None, sha1_of_checksum(entry["checksum"]),
                 name if isinstance(name, str) else "", entry["type"], str(entry.get("visibility") or "timeline"),
                 video if isinstance(video, str) and video else None, entry.get("isTrashed") is True, entry.get("isOffline") is True,
                 taken_of(entry))


def taken_of(entry: dict[str, Any]) -> float | None:
    info = entry.get("exifInfo")
    taken = instant_of(info.get("dateTimeOriginal") if isinstance(info, dict) else None) or instant_of(entry.get("fileCreatedAt"))
    return None if taken is None else taken.timestamp()


@dataclass(frozen=True)
class Nearby:
    asset: Asset = field(repr=False)
    taken: datetime = field(repr=False)
    make: str | None = field(repr=False)
    model: str | None = field(repr=False)
    width: int | None
    height: int | None
    duration_ms: int | None
    zone: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class NearShots:
    found: tuple[Nearby, ...]
    crowded: bool


@dataclass(frozen=True)
class CameraSearch:
    make: str | None = None
    model: str | None = None
    since: date | None = None
    until: date | None = None

    def body(self) -> dict[str, object]:
        found: dict[str, object] = {"type": "IMAGE", "libraryId": None, "isOffline": False}
        if self.make is not None:
            found["make"] = self.make
        if self.model is not None:
            found["model"] = self.model
        after, before = self.window()
        if after is not None:
            found["takenAfter"] = f"{after.isoformat()}T00:00:00.000Z"
        if before is not None:
            found["takenBefore"] = f"{before.isoformat()}T23:59:59.999Z"
        return found

    def window(self) -> tuple[date | None, date | None]:
        try:
            return (None if self.since is None else self.since - timedelta(days=DATE_MARGIN_DAYS),
                    None if self.until is None else self.until + timedelta(days=DATE_MARGIN_DAYS))
        except OverflowError:
            return None, None


@dataclass(frozen=True)
class CameraPage:
    found: tuple[Nearby, ...]
    following: int | None


def search_stamp(instant: float) -> str:
    return datetime.fromtimestamp(instant, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def instant_of(value: object) -> datetime | None:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+(?:Z|[+-][0-9]{2}:[0-9]{2})", value):
        return None
    try:
        return datetime.fromisoformat(value).astimezone(UTC)
    except ValueError:
        return None


def whole(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def nearby_of(entry: object) -> Nearby:
    if not isinstance(entry, dict):
        raise ImmichFailed("Immich sent an asset that is not an object")
    asset = asset_of(entry)
    info = entry.get("exifInfo")
    exif = info if isinstance(info, dict) else {}
    captured = instant_of(exif.get("dateTimeOriginal"))
    taken = captured or instant_of(entry.get("fileCreatedAt"))
    if taken is None:
        raise ImmichFailed("Immich sent an asset without a capture or file time")

    def text(name: str) -> str | None:
        value = exif.get(name)
        return value if isinstance(value, str) and value else None
    width = whole(exif.get("exifImageWidth"))
    height = whole(exif.get("exifImageHeight"))
    if width is None or height is None:
        width, height = whole(entry.get("width")), whole(entry.get("height"))
    return Nearby(asset, taken, text("make"), text("model"), width, height, whole(entry.get("duration")), text("timeZone") if captured else None)


def asset_path(asset_id: str) -> str:
    if not asset_id or "/" in asset_id or "?" in asset_id:
        raise ImmichFailed("not an asset id")
    return f"/api/assets/{quote(asset_id, safe='')}"


def check_address(url: str, timeout: float = CHECK_TIMEOUT) -> AddressCheck:
    require_allowed_request("GET", PING_PATH)
    host = urlsplit(url).hostname or ""
    try:
        with tls.urlopen(f"{url}{PING_PATH}", headers={"Accept": "application/json", "User-Agent": USER_AGENT}, timeout=timeout, allow_http=config.local_host(host)) as response:
            raw = response.read(CHECK_LIMIT + 1)
    except urllib.error.HTTPError as error:
        error.close()
        return "not_immich"
    except tls.Refused:
        return "not_immich"
    except tls.NOT_HTTP_REPLIES as error:
        return "no_answer" if isinstance(error, ConnectionError) else "not_immich"
    except tls.CONNECTION_PROBLEMS as error:
        return "tls_failed" if tls.tls_failure(error) else "no_answer"
    if len(raw) > CHECK_LIMIT:
        return "not_immich"
    try:
        found = json.loads(raw)
    except ValueError:
        return "not_immich"
    return "answered" if isinstance(found, dict) and found.get("res") == "pong" else "not_immich"


@dataclass(frozen=True)
class Library:
    id: str
    owner_id: str


@dataclass(frozen=True)
class Client:
    url: str
    admin_key: str = field(repr=False)
    timeout: float = TIMEOUT
    deadline: float | None = None

    @classmethod
    def of(cls, settings: config.Settings) -> Client:
        if not settings.immich_url or not settings.immich_admin_key:
            raise NotConfigured("IMMICH_URL and IMMICH_ADMIN_KEY are not both set")
        return cls(settings.immich_url, settings.immich_admin_key)

    @classmethod
    def at(cls, settings: config.Settings) -> Client:
        if not settings.immich_url:
            raise NotConfigured("IMMICH_URL is not set")
        return cls(settings.immich_url, settings.immich_admin_key)

    def open(self, method: str, path: str, key: str, body: object | None = None, *, importing: bool = False,
             enriching: bool = False, upload: MultipartUpload | None = None, trashing: bool = False) -> contextlib.AbstractContextManager[Any]:
        require_allowed_request(method, path, importing=importing, enriching=enriching, trashing=trashing)
        if trashing is True:
            trash_body(method, body)
        if enriching is True:
            if method != "PUT":
                raise ImmichFailed("an enrichment only updates")
            enrichment_body(body)
        host = urlsplit(self.url).hostname or ""
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if key:
            headers["x-api-key"] = key
        data: bytes | MultipartUpload | None = b"" if method == "POST" else None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        if upload is not None:
            headers |= upload.headers
            data = upload
        timeout = self.timeout if upload is None else max(self.timeout, UPLOAD_TIMEOUT)
        if self.deadline is not None:
            timeout = min(timeout, self.deadline - time.monotonic())
            if timeout <= 0:
                raise ImmichFailed("the Immich read deadline passed")
        return tls.urlopen(f"{self.url}{path}", method=method, headers=headers, data=data, timeout=timeout, allow_http=config.local_host(host),
                           keep_alive=True, repeatable=upload is None and safe_to_repeat(method, path))

    def call(self, method: str, path: str, keyed: bool = True, key: str | None = None, body: object | None = None, *,
             importing: bool = False, enriching: bool = False, trashing: bool = False) -> object:
        try:
            with self.open(method, path, (key or self.admin_key) if keyed else "", body, importing=importing, enriching=enriching, trashing=trashing) as response:
                raw = response.read(MAX_REPLY + 1)
        except urllib.error.HTTPError as error:
            denial = denial_of(error)
            if error.code in (401, 403):
                raise ImmichFailed(f"Immich refused the {'person key' if key else 'admin key'} ({error.code})", error.code) from None
            if error.code == 400 and not_readable(denial):
                raise NotVisible("Immich answered 400: not found or not readable with this key", 400) from None
            raise (Unavailable if error.code >= 500 else ImmichFailed)(f"Immich answered {error.code}", error.code) from None
        except tls.Refused as error:
            raise Unavailable(str(error)) from None
        except tls.CONNECTION_PROBLEMS as error:
            raise Unavailable(f"Immich could not be reached ({type(error).__name__})") from None
        if len(raw) > MAX_REPLY:
            raise ImmichFailed("Immich's answer was too large")
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            raise ImmichFailed("Immich's answer was not JSON") from None

    def update_asset(self, key: str, asset_id: str, body: dict[str, EnrichValue]) -> None:
        self.call("PUT", asset_path(asset_id), key=key, body=body, enriching=True)

    def trash_asset(self, key: str, asset_id: str) -> None:
        self.call(TRASH_ROUTE[0], TRASH_ROUTE[1], key=self.person_key(key), body={"ids": [asset_id], "force": False}, trashing=True)

    def ping(self) -> bool:
        found = self.call("GET", "/api/server/ping", keyed=False)
        return isinstance(found, dict) and found.get("res") == "pong"

    def list_libraries(self) -> list[Library]:
        found = self.call("GET", "/api/libraries")
        if not isinstance(found, list):
            raise ImmichFailed("Immich's library list was not a list")
        libraries = []
        for entry in found:
            if isinstance(entry, dict) and isinstance(entry.get("id"), str) and isinstance(entry.get("ownerId"), str):
                libraries.append(Library(entry["id"], entry["ownerId"]))
        return libraries

    def find_library(self, owner_id: str) -> str | None:
        owned = sorted(library.id for library in self.list_libraries() if library.owner_id == owner_id)
        if len(owned) > 1:
            raise ImmichFailed("the Immich user owns several libraries")
        return owned[0] if owned else None

    def rescan_library(self, library_id: str) -> None:
        if not library_id or "/" in library_id:
            raise ImmichFailed("not a library id")
        self.call("POST", f"/api/libraries/{quote(library_id, safe='')}/scan")

    def search_stable(self, key: str, since: str | None, until: str) -> list[Asset]:
        previous = list(self.search_updated(key, since, until))
        for _ in range(MAX_PASSES):
            current = list(self.search_updated(key, since, until))
            if {asset.id for asset in current} == {asset.id for asset in previous}:
                return current
            previous = current
        raise ImmichFailed("Immich's assets kept changing while they were listed")

    def user_id(self, key: str) -> str:
        found = self.call("GET", "/api/users/me", key=key)
        identity = found.get("id") if isinstance(found, dict) else None
        if not isinstance(identity, str):
            raise ImmichFailed("Immich's answer about the key's user had no id")
        return identity

    def search_updated(self, key: str, since: str | None, until: str) -> Iterator[Asset]:
        window = {"lte": until} if since is None else {"gte": since, "lte": until}
        cursor: object = None
        while True:
            body: dict[str, object] = {"filter": {"updatedAt": window}, "size": PAGE_SIZE, "orderBy": {"field": "fileCreatedAt", "direction": "asc"}}
            if cursor is not None:
                body["cursor"] = cursor
            found = self.call("POST", "/api/search/metadata", key=key, body=body)
            page = found.get("assets") if isinstance(found, dict) else None
            if not isinstance(page, dict) or not isinstance(page.get("items"), list):
                raise ImmichFailed("Immich's search answer had no assets")
            yield from (asset_of(entry) for entry in page["items"])
            cursor = page.get("nextCursor")
            if not cursor:
                return

    def updated_ids(self, key: str, since: str, until: str, size: int) -> tuple[list[str], bool]:
        found = self.call("POST", "/api/search/metadata", key=key, body={"filter": {"updatedAt": {"gte": since, "lte": until}}, "size": size})
        page = found.get("assets") if isinstance(found, dict) else None
        items = page.get("items") if isinstance(page, dict) else None
        if not isinstance(page, dict) or not isinstance(items, list):
            raise ImmichFailed("Immich's search answer had no assets")
        ids = [entry.get("id") if isinstance(entry, dict) else None for entry in items]
        if not all(isinstance(each, str) and each for each in ids):
            raise ImmichFailed("Immich's search answer had an asset without an id")
        return [str(each) for each in ids], bool(page.get("nextCursor"))

    def get_asset(self, key: str, asset_id: str) -> Asset:
        return asset_of(self.call("GET", asset_path(asset_id), key=key))

    def metadata_keys(self, key: str, asset_id: str) -> set[str]:
        found = self.call("GET", f"{asset_path(asset_id)}/metadata", key=key)
        if not isinstance(found, list):
            raise ImmichFailed("Immich's metadata answer was not a list")
        return {entry["key"] for entry in found if isinstance(entry, dict) and isinstance(entry.get("key"), str)}

    def person_key(self, key: str) -> str:
        if not isinstance(key, str) or not key or key == self.admin_key:
            raise ImmichFailed("an upload needs the person's own key")
        return key

    def upload(self, key: str, body: MultipartUpload) -> UploadResult:
        try:
            with self.open("POST", UPLOAD_PATH, self.person_key(key), importing=True, upload=body) as response:
                status, raw = response.status, response.read(CHECK_LIMIT + 1)
        except urllib.error.HTTPError as error:
            detail = refusal_of(denial_of(error)) if error.code == 400 else None
            error.close()
            if error.code >= 500:
                raise UploadUncertain(f"Immich answered {error.code}", error.code) from None
            raise ImmichFailed(f"Immich refused the upload ({error.code})", error.code, detail) from None
        except tls.Refused as error:
            raise UploadUncertain(str(error)) from None
        except tls.CONNECTION_PROBLEMS as error:
            raise UploadUncertain(f"the upload's answer was lost ({type(error).__name__})") from None
        try:
            return upload_result(status, json.loads(raw) if len(raw) <= CHECK_LIMIT else None)
        except (ValueError, ImmichFailed):
            raise UploadUncertain("the upload's answer was not understood") from None

    def bulk_check(self, key: str, sha1: str) -> BulkMatch | None:
        found = self.call("POST", BULK_CHECK_PATH, key=self.person_key(key), importing=True, body={"assets": [{"id": BULK_CHECK_ID, "checksum": checksum_of(sha1)}]})
        results = found.get("results") if isinstance(found, dict) else None
        entry = results[0] if isinstance(results, list) and len(results) == 1 and isinstance(results[0], dict) else {}
        if entry.get("id") == BULK_CHECK_ID and entry.get("action") == "accept":
            return None
        if entry.get("id") == BULK_CHECK_ID and entry.get("action") == "reject" and entry.get("reason") == "duplicate" and is_canonical_id(entry.get("assetId")):
            return BulkMatch(entry["assetId"], entry.get("isTrashed") is not False)
        raise ImmichFailed("Immich's upload check answer was not understood")

    def search_checksum(self, key: str, sha1: str) -> list[Asset]:
        checksum = checksum_of(sha1)
        found: list[Asset] = []
        cursor: str | None = None
        for _ in range(CHECKSUM_PAGES):
            body: dict[str, object] = {"filter": {"checksum": {"eq": checksum}}, "size": CHECKSUM_PAGE, "orderBy": {"field": "fileCreatedAt", "direction": "asc"}}
            if cursor is not None:
                body["cursor"] = cursor
            answer = self.call("POST", "/api/search/metadata", key=key, body=body)
            page = answer.get("assets") if isinstance(answer, dict) else None
            items = page.get("items") if isinstance(page, dict) else None
            following = page.get("nextCursor") if isinstance(page, dict) else None
            if (not isinstance(page, dict) or not isinstance(items, list) or len(items) > CHECKSUM_PAGE
                    or (following is not None and (not isinstance(following, str) or not following or following == cursor))):
                raise ImmichFailed("Immich's checksum search answer was not understood")
            found.extend(asset_of(entry) for entry in items)
            if following is None:
                return found
            cursor = following
        raise ImmichFailed("Immich's checksum search had more pages than are read")

    def search_taken(self, key: str, after: str, before: str) -> NearShots:
        found: dict[str, Nearby] = {}
        cursor: str | None = None
        for _ in range(NEAR_PAGES):
            body: dict[str, object] = {"filter": {"takenAt": {"gte": after, "lte": before}}, "withExif": True, "size": NEAR_PAGE,
                                       "orderBy": {"field": "fileCreatedAt", "direction": "asc"}}
            if cursor is not None:
                body["cursor"] = cursor
            answer = self.call("POST", "/api/search/metadata", key=key, body=body)
            page = answer.get("assets") if isinstance(answer, dict) else None
            items = page.get("items") if isinstance(page, dict) else None
            following = page.get("nextCursor") if isinstance(page, dict) else None
            if (not isinstance(page, dict) or not isinstance(items, list) or len(items) > NEAR_PAGE
                    or (following is not None and (not isinstance(following, str) or not following or following == cursor))):
                raise ImmichFailed("Immich's capture time search answer was not understood")
            for nearby in map(nearby_of, items):
                found.setdefault(nearby.asset.id, nearby)
            if following is None:
                return NearShots(tuple(found.values()), False)
            cursor = following
        return NearShots((), True)

    def search_suggestions(self, key: str, make: str | None, models: bool) -> list[str]:
        query = "type=camera-model" if models else "type=camera-make"
        if models and make is not None:
            query += f"&make={quote(make, safe='')}"
        answer = self.call("GET", f"{SUGGESTIONS_PATH}?{query}", key=key)
        if not isinstance(answer, list) or len(answer) > SUGGESTION_LIMIT or not all(isinstance(entry, str) for entry in answer):
            raise ImmichFailed("Immich's camera list was not understood")
        return [entry for entry in answer if entry.strip()]

    def search_count(self, key: str, narrowed: CameraSearch) -> int:
        try:
            answer = self.call("POST", STATISTICS_PATH, key=key, body=narrowed.body())
        except ImmichFailed as failure:
            if failure.status == 403:
                raise NotPermitted(COUNTING_REFUSAL, 403) from None
            raise
        total = answer.get("total") if isinstance(answer, dict) else None
        if type(total) is not int or total < 0:
            raise ImmichFailed("Immich's photo count was not understood")
        return total

    def search_random(self, key: str, narrowed: CameraSearch, size: int) -> tuple[Nearby, ...]:
        if type(size) is not int or not 1 <= size <= SAMPLE_MAX:
            raise ImmichFailed("not a sample size")
        answer = self.call("POST", RANDOM_PATH, key=key, body={**narrowed.body(), "size": size, "withExif": True})
        if not isinstance(answer, list) or len(answer) > size:
            raise ImmichFailed("Immich's random photos were not understood")
        return tuple(nearby_of(entry) for entry in answer)

    def search_page(self, key: str, narrowed: CameraSearch, page: int, size: int, newest_first: bool) -> CameraPage:
        if type(page) is not int or page < 1 or type(size) is not int or not 1 <= size <= SAMPLE_MAX:
            raise ImmichFailed("not a page of photos")
        body: dict[str, object] = {**narrowed.body(), "withExif": True, "size": size, "page": page, "order": "desc" if newest_first else "asc"}
        answer = self.call("POST", "/api/search/metadata", key=key, body=body)
        found = answer.get("assets") if isinstance(answer, dict) else None
        items = found.get("items") if isinstance(found, dict) else None
        following = found.get("nextPage") if isinstance(found, dict) else None
        if not isinstance(items, list) or len(items) > size or (following is not None and (not isinstance(following, str) or not following.isdigit() or int(following) <= page)):
            raise ImmichFailed("Immich's photo listing was not understood")
        return CameraPage(tuple(nearby_of(entry) for entry in items), None if following is None else int(following))

    def original_chunks(self, key: str, asset: Asset) -> Iterator[bytes]:
        digest = hashlib.sha1(usedforsecurity=False)  # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
        total = 0
        try:
            with self.open("GET", f"{asset_path(asset.id)}/original?edited=false", key) as response:
                expected = response.headers.get("Content-Length")
                while chunk := response.read(DOWNLOAD_CHUNK):
                    digest.update(chunk)
                    total += len(chunk)
                    yield chunk
        except urllib.error.HTTPError as error:
            error.close()
            raise ImmichFailed(f"Immich answered {error.code}", error.code) from None
        except tls.Refused as error:
            raise ImmichFailed(str(error)) from None
        except tls.CONNECTION_PROBLEMS as error:
            raise ImmichFailed(f"Immich download broke off ({type(error).__name__})") from None
        if (expected is not None and expected.isdigit() and int(expected) != total) or digest.hexdigest() != asset.sha1:
            raise ChecksumMismatch("the downloaded original does not match Immich's checksum")


@dataclass(frozen=True)
class CustodyReads:
    found: dict[str, dict[str, Any]] = field(repr=False)
    refused: tuple[str, ...] = field(repr=False)
    complete: bool


class AccessPass:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.held: tuple[str, str, str, str, str] | None = None
        self.generation = 0

    def holds(self, identity: tuple[str, str, str, str, str]) -> bool:
        with self.lock:
            return self.held == identity

    def mark(self) -> int:
        with self.lock:
            return self.generation

    def grant(self, identity: tuple[str, str, str, str, str], marked: int) -> None:
        with self.lock:
            if self.generation == marked:
                self.held = identity

    def drop(self) -> None:
        with self.lock:
            self.held = None
            self.generation += 1


def guarded[F: Callable[..., Any]](method: F) -> F:
    if inspect.isgeneratorfunction(method):
        @functools.wraps(method)
        def chunks(self: Any, *args: Any, **kwargs: Any) -> Iterator[Any]:
            with self.guard():
                yield from method(self, *args, **kwargs)
        return cast(F, chunks)

    @functools.wraps(method)
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        with self.guard():
            return method(self, *args, **kwargs)
    return cast(F, wrapper)


@dataclass(frozen=True)
class ManagedReader:
    client: Client = field(repr=False)
    key: str = field(repr=False)
    owner_id: str = field(repr=False)
    access: ManagedAccess = "read"
    form: ManagedForm = "scoped"
    passes: AccessPass = field(default_factory=AccessPass, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.access, str) or self.access not in MANAGED_GRANTS:
            raise ImmichFailed("managed Immich access must be read, import, read_or_import or browse")
        if self.form not in ("scoped", "all"):
            raise ImmichFailed("a managed Immich key is the scoped or the all form")
        if self.form == "all" and self.access != "read":
            raise ImmichFailed("the all form of a managed Immich key only reads")
        if (not isinstance(self.key, str) or not self.key or any(not 33 <= ord(c) <= 126 for c in self.key)
                or self.key == self.client.admin_key or not is_canonical_id(self.owner_id)):
            raise ImmichFailed("managed Immich access requires a person key and owner")
        try:
            address = urlsplit(self.client.url)
            valid = (address.hostname and address.username is None and address.password is None
                     and "?" not in self.client.url and "#" not in self.client.url)
        except ValueError:
            valid = False
        if not valid:
            raise ImmichFailed("the managed Immich address is not valid")

    @guarded
    def is_administrator(self) -> bool:
        identity = self.client.call("GET", "/api/users/me", key=self.key)
        return isinstance(identity, dict) and identity.get("id") == self.owner_id and identity.get("isAdmin") is True

    def identity(self) -> tuple[str, str, str, str, str]:
        return (self.client.url, self.key, self.owner_id, self.access, self.form)

    @contextlib.contextmanager
    def guard(self) -> Iterator[None]:
        try:
            yield
        except Exception:
            self.passes.drop()
            raise

    def check_access(self) -> None:
        identity = self.identity()
        if self.passes.holds(identity):
            return
        marked = self.passes.mark()
        with self.guard():
            self.verify_access()
        self.passes.grant(identity, marked)

    def verify_access(self) -> None:
        identity = self.client.call("GET", "/api/users/me", key=self.key)
        if isinstance(identity, dict) and isinstance(identity.get("id"), str) and identity["id"] != self.owner_id:
            raise ImmichFailed("the Immich key does not belong to the expected person", not_accepted=True)
        if not isinstance(identity, dict) or identity.get("id") != self.owner_id:
            raise ImmichFailed("the Immich key does not belong to the expected person")
        is_admin = identity.get("isAdmin")
        if not isinstance(is_admin, bool):
            raise ImmichFailed("Immich did not say whether the key's user is an administrator")
        if is_admin:
            return
        found = self.client.call("GET", "/api/api-keys/me", key=self.key)
        permissions = found.get("permissions") if isinstance(found, dict) else None
        accepted, refusal = MANAGED_GRANTS[self.access]
        if self.form == "all":
            accepted, refusal = (ALL_PERMISSIONS,), ALL_REFUSAL
        if not isinstance(permissions, list) or not all(isinstance(p, str) for p in permissions):
            raise ImmichFailed(refusal)
        if frozenset(permissions) not in accepted:
            raise ImmichFailed(refusal, not_accepted=True)

    @guarded
    def account(self) -> Account:
        identity = self.client.call("GET", "/api/users/me", key=self.key)
        if not isinstance(identity, dict) or identity.get("id") != self.owner_id:
            raise NotOwner("the Immich key does not belong to the expected person")
        about = self.client.call("GET", "/api/server/about", key=self.key)
        version = about.get("version") if isinstance(about, dict) else None
        quota, used = identity.get("quotaSizeInBytes", QUOTA_ABSENT), identity.get("quotaUsageInBytes")
        limit: int | str | None = quota if quota is None or (isinstance(quota, int) and byte_count(quota)) else QUOTA_ABSENT
        return Account(version if isinstance(version, str) else None, limit, used if isinstance(used, int) and byte_count(used) else None)

    @guarded
    def custody(self, asset_id: str) -> dict[str, Any]:
        if not is_canonical_id(asset_id):
            raise ImmichFailed("not a managed asset id")
        self.check_access()
        return self._read_custody(asset_id)

    @guarded
    def custody_all(self, asset_ids: Sequence[str], deadline: float | None = None) -> CustodyReads:
        if deadline is not None and time.monotonic() >= deadline:
            return CustodyReads({}, tuple(asset_ids), False)
        reader = self if deadline is None else replace(self, client=replace(self.client, deadline=deadline))
        reader.check_access()
        found: dict[str, dict[str, Any]] = {}
        refused: list[str] = []
        for position, asset_id in enumerate(asset_ids):
            if deadline is not None and time.monotonic() >= deadline:
                return CustodyReads(found, (*refused, *asset_ids[position:]), False)
            if not is_canonical_id(asset_id):
                refused.append(asset_id)
                continue
            try:
                asset = reader._read_custody(asset_id)
                if deadline is not None and time.monotonic() >= deadline:
                    return CustodyReads(found, (*refused, *asset_ids[position:]), False)
                found[asset_id] = asset
            except (NotCustody, NotVisible):
                refused.append(asset_id)
            except ImmichFailed as failure:
                if failure.status != 404:
                    return CustodyReads(found, (*refused, *asset_ids[position:]), False)
                refused.append(asset_id)
        return CustodyReads(found, tuple(refused), deadline is None or time.monotonic() < deadline)

    @guarded
    def _read_custody(self, asset_id: str) -> dict[str, Any]:
        return custody_of(self.client.call("GET", asset_path(asset_id), key=self.key), asset_id, self.owner_id)

    @guarded
    def get_asset(self, asset_id: str) -> Asset:
        return asset_of(self.custody(asset_id))

    @guarded
    def extracted(self, asset_id: str) -> tuple[Asset, Extracted | None]:
        found = self.custody(asset_id)
        return asset_of(found), extracted_of(found.get("exifInfo"))

    @guarded
    def upload(self, body: MultipartUpload, sending: Callable[[], None]) -> UploadResult:
        if self.access != "import":
            raise ImmichFailed("only a managed import may upload")
        self.check_access()
        sending()
        return self.client.upload(self.key, body)

    @guarded
    def bulk_check(self, sha1: str) -> BulkMatch | None:
        if self.access != "import":
            raise ImmichFailed("only a managed import may check an upload")
        self.check_access()
        return self.client.bulk_check(self.key, sha1)

    @guarded
    def managed_with_checksum(self, sha1: str) -> list[str]:
        self.check_access()
        found = self.client.search_checksum(self.key, sha1)
        return sorted(asset.id for asset in found if asset.owner_id == self.owner_id
                      and asset.library_id is None and not asset.trashed and not asset.offline and asset.sha1 == sha1)

    @guarded
    def taken_near(self, instant: float, seconds: float) -> NearShots:
        if (not isinstance(instant, int | float) or isinstance(instant, bool) or not math.isfinite(instant)
                or not isinstance(seconds, int | float) or isinstance(seconds, bool) or not 0 <= seconds <= NEAR_MAX_SECONDS):
            raise ImmichFailed("not a capture time and window")
        try:
            after, before = search_stamp(instant - seconds - NEAR_PADDING), search_stamp(instant + seconds + NEAR_PADDING)
        except (OverflowError, OSError, ValueError):
            raise ImmichFailed("not a capture time and window") from None
        self.check_access()
        shots = self.client.search_taken(self.key, after, before)
        return NearShots(tuple(nearby for nearby in shots.found if nearby.asset.owner_id == self.owner_id), shots.crowded)

    @guarded
    def camera_names(self, make: str | None, models: bool) -> list[str]:
        require_browsing(self.access)
        self.check_access()
        return self.client.search_suggestions(self.key, make, models)

    @guarded
    def camera_count(self, narrowed: CameraSearch) -> int:
        require_browsing(self.access)
        self.check_access()
        return self.client.search_count(self.key, narrowed)

    @guarded
    def camera_random(self, narrowed: CameraSearch, size: int) -> tuple[Nearby, ...]:
        require_browsing(self.access)
        self.check_access()
        return tuple(nearby for nearby in self.client.search_random(self.key, narrowed, size) if own_image(self.owner_id, nearby))

    @guarded
    def camera_shared(self, narrowed: CameraSearch, size: int) -> bool:
        require_browsing(self.access)
        self.check_access()
        return any(not own_image(self.owner_id, nearby) for nearby in self.client.search_random(self.key, narrowed, size))

    @guarded
    def camera_page(self, narrowed: CameraSearch, page: int, size: int, newest_first: bool) -> CameraPage:
        require_browsing(self.access)
        self.check_access()
        shots = self.client.search_page(self.key, narrowed, page, size, newest_first)
        return CameraPage(tuple(nearby for nearby in shots.found if own_image(self.owner_id, nearby)), shots.following)

    @guarded
    def can_trash(self) -> bool:
        return self.access == "read_or_import" and self.form == "scoped" and self.is_administrator()

    @guarded
    def transfer_trash(self, asset_id: str) -> None:
        if not is_canonical_id(asset_id):
            raise ImmichFailed("not a managed asset id")
        self.check_access()
        if not self.can_trash():
            raise NotPermitted(TRASH_REFUSAL)
        self.client.trash_asset(self.key, asset_id)

    @guarded
    def is_in_trash(self, asset_id: str) -> bool:
        if not is_canonical_id(asset_id):
            raise ImmichFailed("not a managed asset id")
        self.check_access()
        return trashed_of(self.client.call("GET", asset_path(asset_id), key=self.key), asset_id, self.owner_id)

    @guarded
    def unless_trashed(self, asset_id: str) -> dict[str, Any] | None:
        if not is_canonical_id(asset_id):
            raise ImmichFailed("not a managed asset id")
        self.check_access()
        found = self.client.call("GET", asset_path(asset_id), key=self.key)
        return None if trashed_of(found, asset_id, self.owner_id) else custody_of(found, asset_id, self.owner_id)

    @guarded
    def verify_original(self, asset_id: str, sha1: str, size: int) -> None:
        if not isinstance(sha1, str) or not re.fullmatch(r"[a-f0-9]{40}", sha1) or type(size) is not int or size <= 0:
            raise ImmichFailed("not a recorded source")
        asset = self.get_asset(asset_id)
        if asset.sha1 != sha1:
            raise NotCustody("the asset holds other bytes than the source", "other_bytes")
        total = sum(len(chunk) for chunk in self.client.original_chunks(self.key, asset))
        if total != size:
            raise ChecksumMismatch("the downloaded original's size differs from the source")

    @guarded
    def verify_stored(self, asset_id: str, sha1: str, size: int) -> dict[str, Any]:
        if not isinstance(sha1, str) or not re.fullmatch(r"[a-f0-9]{40}", sha1) or type(size) is not int or size <= 0:
            raise ImmichFailed("not a recorded source")
        found = self.custody(asset_id)
        if asset_of(found).sha1 != sha1:
            raise NotCustody("the asset holds other bytes than the source", "other_bytes")
        reported = stored_size(found.get("exifInfo"))
        if reported is None:
            raise SizeNotReported("Immich has not reported the stored file's size")
        if reported != size:
            raise ChecksumMismatch("the stored original's size differs from the source")
        return found

    @guarded
    def original_chunks(self, asset_id: str, expected_sha1: str) -> Iterator[bytes]:
        if not re.fullmatch(r"[a-f0-9]{40}", expected_sha1):
            raise ImmichFailed("not an original checksum")
        asset = self.get_asset(asset_id)
        if asset.sha1 != expected_sha1:
            raise ChecksumMismatch("the managed original changed since it was recorded")
        yield from self.client.original_chunks(self.key, asset)


def require_browsing(access: str) -> None:
    if access != "browse":
        raise NotPermitted("only a browsing reader may search by camera")


def own_image(owner_id: str, nearby: Nearby) -> bool:
    asset = nearby.asset
    return asset.owner_id == owner_id and asset.library_id is None and not asset.trashed and not asset.offline and asset.kind == "IMAGE"


def description_to_fill(text: object) -> str:
    if not isinstance(text, str) or not text.strip() or "\x00" in text:
        raise ImmichFailed("an enrichment sends only a description text")
    return text


def degrees_to_fill(value: object, bound: float) -> float:
    if not isinstance(value, int | float) or isinstance(value, bool) or not math.isfinite(value) or not -bound <= value <= bound:
        raise ImmichFailed("an enrichment sends a place as two numbers in range")
    return float(value)


def taken_to_fill(text: object) -> datetime:
    if not isinstance(text, str) or (found := ENRICH_DATE.fullmatch(text)) is None:
        raise ImmichFailed("an enrichment sends a capture time only with its offset")
    try:
        taken = datetime.fromisoformat(text)
    except ValueError:
        raise ImmichFailed("an enrichment sends a capture time only with its offset") from None
    offset = taken.utcoffset()
    minutes = None if offset is None else int(offset.total_seconds() // 60)
    if minutes is None or int(found.group(2)) >= 60 or not ENRICH_WESTMOST_MINUTES <= minutes <= ENRICH_EASTMOST_MINUTES:
        raise ImmichFailed("an enrichment sends a capture time only with its offset")
    return taken


def enrichment_body(body: object) -> dict[str, EnrichValue]:
    if not isinstance(body, dict) or not body or not set(body) <= ENRICH_BODY_FIELDS:
        raise ImmichFailed("an enrichment sends only a description, a place or a capture time")
    if ("latitude" in body) != ("longitude" in body):
        raise ImmichFailed("an enrichment sends a place as a latitude and a longitude together")
    sent: dict[str, EnrichValue] = {}
    if "description" in body:
        sent["description"] = description_to_fill(body["description"])
    if "latitude" in body:
        sent["latitude"], sent["longitude"] = degrees_to_fill(body["latitude"], 90.0), degrees_to_fill(body["longitude"], 180.0)
        if sent["latitude"] == 0 and sent["longitude"] == 0:
            raise ImmichFailed("an enrichment never sends the place 0, 0")
    if "dateTimeOriginal" in body:
        taken_to_fill(body["dateTimeOriginal"])
        sent["dateTimeOriginal"] = body["dateTimeOriginal"]
    return sent


def instant_shown(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def no_place(latitude: object, longitude: object) -> bool:
    if latitude is None and longitude is None:
        return True
    numbers = all(isinstance(v, int | float) and not isinstance(v, bool) for v in (latitude, longitude))
    return numbers and latitude == 0 and longitude == 0


def require_missing(found: dict[str, Any], sent: dict[str, EnrichValue], fallback: datetime | None = None) -> None:
    info = found.get("exifInfo")
    if not isinstance(info, dict):
        raise NotMissing("Immich has not said which fields the asset has")
    if "description" in sent:
        if "description" not in info:
            raise NotMissing("Immich has not said whether the asset has a description")
        present = info["description"]
        if present is not None and not (isinstance(present, str) and not present.strip()):
            raise NotMissing("the asset already has a description")
    if "latitude" in sent:
        if "latitude" not in info or "longitude" not in info:
            raise NotMissing("Immich has not said whether the asset has a place")
        if not no_place(info["latitude"], info["longitude"]):
            raise NotMissing("the asset already has a place")
    if "dateTimeOriginal" in sent:
        require_date_missing(info, taken_to_fill(sent["dateTimeOriginal"]), fallback)


def require_date_missing(info: dict[str, Any], taken: datetime, fallback: datetime | None = None) -> None:
    if "dateTimeOriginal" not in info or "timeZone" not in info:
        raise NotMissing("Immich has not said whether the asset has a capture time")
    if info["timeZone"] is not None:
        raise NotMissing("the asset already has a capture time with its offset")
    if info["dateTimeOriginal"] is None:
        return
    shown = instant_shown(info["dateTimeOriginal"])
    if shown is None:
        raise NotMissing("Immich's capture time for the asset could not be read")
    if shown.astimezone(UTC).replace(tzinfo=None) == taken.replace(tzinfo=None):
        return
    if fallback is not None and abs((shown - fallback).total_seconds()) < FALLBACK_SECONDS:
        return
    raise NotMissing("the asset already shows another capture time, so it is left as it is")


@dataclass(frozen=True)
class EnrichReader:
    client: Client = field(repr=False)
    key: str = field(repr=False)
    owner_id: str = field(repr=False)
    reader: ManagedReader = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "reader", ManagedReader(self.client, self.key, self.owner_id, access="read", form="all"))

    def guard(self) -> contextlib.AbstractContextManager[None]:
        return self.reader.guard()

    def check_access(self) -> None:
        self.reader.check_access()

    @guarded
    def fill(self, asset_id: str, body: dict[str, EnrichValue], sending: Callable[[], None], *, no_capture_tag: bool = False) -> None:
        sent = enrichment_body(body)
        if not is_canonical_id(asset_id):
            raise ImmichFailed("not a managed asset id")
        if no_capture_tag is not True and no_capture_tag is not False:
            raise ImmichFailed("whether the file has a capture tag must be stated as true or false")
        self.check_access()
        found = self.reader._read_custody(asset_id)
        if "livePhotoVideoId" not in found or found["livePhotoVideoId"] is not None or found.get("visibility") != "timeline":
            raise NotCustody("the asset is part of a Live Photo or not on the timeline", "compound")
        require_missing(found, sent, instant_shown(found.get("fileCreatedAt")) if no_capture_tag else None)
        sending()
        try:
            self.client.update_asset(self.key, asset_id, sent)
        except ImmichFailed as failure:
            if failure.status == 403:
                raise NotPermitted("the Immich key may not change this asset", 403) from None
            raise

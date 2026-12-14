from __future__ import annotations

import contextlib
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Final

from darkroom import monitoring

SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
NAME = re.compile(r"^[A-Za-z0-9._~ -]{1,200}$")
CHUNK = 1024 * 1024
SIDECAR_SUFFIX = ".xmp"
DROPPING = ".dropping-"
KEEPING = ".keeping-"
LOSING = ".losing-"
RENAME_NOREPLACE = 1
RENAME_EXCHANGE = 2
PRIVATE_MODE = 0o700
CLAIMED = "copy"
CLAIMED_SIDECAR = "copy.xmp"
HELD = re.compile(r"\.keeping-[0-9a-f]{16}")
SET_ASIDE = re.compile(rf"^{re.escape(DROPPING)}[0-9a-f]{{16}}-(.+)$")
SET_ASIDE_RECORD = re.compile(rf"^{re.escape(DROPPING)}([0-9a-f]{{16}})\.json$")
TOKEN = len(DROPPING) + 16
PLACING = ".placing-"
PLACING_RECORD = re.compile(rf"^{re.escape(PLACING)}([0-9a-f]{{16}})\.json$")
OLD_PLACING_MARKER = re.compile(rf"^{re.escape(PLACING)}([0-9a-f]{{16}})-(.+)$")
UPLOADS_TMP = ".uploads_tmp"
DOWNLOADS = ".downloads"
PIXELS = "_pixels"
INCOMING = ".incoming"
PIXEL_COPY_MODE = 0o644
PIXEL_FOLDER_MODE = 0o755
SHARED_FOLDER_MODE = 0o2770
INBOX = "_inbox"
SCRATCH = "scratch"
HELD_STORE = "held"
REVIEW_STORE = "review"
HELD_FILE = re.compile(r"^[0-9]{1,18}(?:\.[a-z0-9]{1,10})?$")
SCRATCH_FILE = re.compile(r"^(?:[0-9]{1,18}(?:\.[a-z0-9]{1,10})?|\.write-once-[0-9a-f]{16})$")
PLACEMENTS = ".placements"
COPIED_UNDER_THE_LOCK = "placement copied under the lock"
PLACEMENT_FILE = re.compile(r"^[0-9a-f]{16}\.copy$")
BROWSER = "_browser"
OPEN_FILES = Path("/proc/self/fd") if os.path.isdir("/proc/self/fd") else Path("/dev/fd")


class OutsideRoot(ValueError):
    pass


class LinkRefused(OutsideRoot):
    pass


class ChangedWhileCopied(OSError):
    pass


class AlreadyExists(FileExistsError):
    pass


class NotASidecar(ValueError):
    pass


class ProfileNotRemoved(OSError):
    pass


class NotInTheInbox(ValueError):
    pass


class NotALibraryCopy(ValueError):
    pass


class NotAPixelCopy(ValueError):
    pass


LIVE_PROFILE = "the account's browser folder"
STALE_PROFILE = "the account's old browser folder on the photo share (_browser/, from before the move to appdata)"
UNSAFE_BROWSER_ROOT = "the browser's folder is the photo folder, inside it or holds it, so nothing was removed"


class BrowserState:
    def __init__(self, root: Path, share: Path, within: Path | None = None) -> None:
        self.given = root
        self.root = root.resolve()
        self.share = share.resolve()
        self.within = within.resolve() if within is not None else self.root

    def unsafe(self) -> bool:
        root, share = self.given.resolve(), self.share
        return share.is_relative_to(root) or (root.is_relative_to(share) and root != share / BROWSER)

    def inside(self, *parts: str) -> Path:
        if self.unsafe():
            raise OutsideRoot(UNSAFE_BROWSER_ROOT)
        path = self.root.joinpath(*parts).resolve()
        if not path.is_relative_to(self.root) or not path.is_relative_to(self.within) or path == self.root:
            raise OutsideRoot(f"{'/'.join(parts)} is outside the browser's folder")
        return path

    def name_part(self, name: str) -> str:
        if not NAME.match(name) or name in {".", ".."} or name.startswith("."):
            raise OutsideRoot(f"{name!r} is not a valid folder name")
        return name

    def profile(self, account: str) -> Path:
        return self.inside(self.name_part(account), "profile")

    def failures(self, account: str, job: str) -> Path:
        return self.inside(self.name_part(account), "failures", self.name_part(job))

    def retire_account(self, account: str, what: str = LIVE_PROFILE) -> None:
        name = self.name_part(account)
        if self.unsafe():
            raise ProfileNotRemoved(UNSAFE_BROWSER_ROOT)
        target = self.given / name
        if self.given.is_symlink() or target.is_symlink():
            raise ProfileNotRemoved(f"{what} is a link, so it was not removed")
        if not target.exists():
            return
        if target.resolve() != self.profile(name).parent:
            raise ProfileNotRemoved(f"{what} is not where it should be, so it was not removed")
        try:
            shutil.rmtree(target)
        except OSError as error:
            raise ProfileNotRemoved(f"{what} could not be removed") from error


def browser_state(photos_root: Path, browser_root: Path | None) -> BrowserState:
    return Photos(photos_root).browser_state() if browser_root is None else BrowserState(browser_root, photos_root)


class Photos:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    def inside(self, *parts: str) -> Path:
        path = self.root.joinpath(*parts).resolve()
        if not path.is_relative_to(self.root) or path == self.root:
            raise OutsideRoot(f"{'/'.join(parts)} is outside the photo folder")
        return path

    def free_bytes(self) -> int:
        found = os.statvfs(self.root)
        return found.f_bavail * found.f_frsize

    def person_part(self, slug: str) -> str:
        if not SLUG.match(slug):
            raise OutsideRoot(f"{slug!r} is not a valid folder name")
        return slug

    def originals(self, person: str) -> Path:
        return self.inside(self.person_part(person), "originals")

    def original(self, person: str, relative: str) -> Path:
        folder = self.originals(person)
        path = self.inside(relative)
        if not path.is_relative_to(folder) or path == folder:
            raise OutsideRoot("not a file in the person's originals folder")
        return path

    def google_only(self, person: str, year: int, month: int) -> Path:
        if not (1900 <= year <= 2200 and 1 <= month <= 12):
            raise OutsideRoot("not a valid year and month")
        return self.inside(self.person_part(person), "google-only", f"{year:04d}", f"{month:02d}")

    def google_only_undated(self, person: str) -> Path:
        return self.inside(self.person_part(person), "google-only", "undated")

    def inbox(self, person: str) -> Path:
        return self.inside("_inbox", self.person_part(person))

    def in_the_inbox(self, *parts: str) -> Path:
        expected = self.root.joinpath(INBOX, *parts)
        if linked_on_the_way(self.root, (INBOX, *parts)) or self.inside(INBOX, *parts) != expected:
            raise LinkRefused("a link is on the way into the inbox")
        return expected

    def manual_inbox(self, person: str) -> Path:
        return self.in_the_inbox(self.person_part(person), "manual")

    def staging(self, person: str, export: str) -> Path:
        return self.in_the_inbox(self.person_part(person), self.name_part(export), "staging")

    def scratch(self, person: str, export: str) -> Path:
        return self.in_the_inbox(self.person_part(person), self.name_part(export), SCRATCH)

    def held(self, person: str, export: str) -> Path:
        return self.in_the_inbox(self.person_part(person), HELD_STORE, self.name_part(export))

    def placements(self, person: str, export: str) -> Path:
        return self.in_the_inbox(self.person_part(person), self.name_part(export), PLACEMENTS)

    def review_hold(self, person: str, export: str) -> Path:
        return self.in_the_inbox(self.person_part(person), REVIEW_STORE, self.name_part(export))

    def uploads_tmp(self, person: str) -> Path:
        return self.inside(self.person_part(person), "originals", UPLOADS_TMP)

    def thumbs(self, person: str) -> Path:
        return self.in_the_inbox(self.person_part(person), ".thumbs")

    def pixel_root(self, pixel_id: int) -> Path:
        if type(pixel_id) is not int or pixel_id <= 0:
            raise OutsideRoot("not a valid Pixel")
        expected = self.root / PIXELS / str(pixel_id)
        if linked_on_the_way(self.root, (PIXELS, str(pixel_id))) or self.inside(PIXELS, str(pixel_id)) != expected:
            raise OutsideRoot("the Pixel's folder is a link")
        return expected

    def pixel_folder(self, pixel_id: int, person: str) -> Path:
        if type(pixel_id) is not int or pixel_id <= 0:
            raise OutsideRoot("not a valid Pixel")
        expected = self.root / PIXELS / str(pixel_id) / self.person_part(person)
        if self.inside(PIXELS, str(pixel_id), person) != expected:
            raise OutsideRoot("the Pixel's folder is a link")
        return expected

    def pixel_copy(self, pixel_id: int, person: str, name: str) -> Path:
        folder = self.pixel_folder(pixel_id, person)
        parts = name.split("/")
        if "\0" in name or any(part in {"", ".", ".."} or part.startswith(".") for part in parts):
            raise OutsideRoot("not a file in the Pixel's folder")
        path = folder.joinpath(*parts)
        if path.resolve() != path:
            raise OutsideRoot("a link is on the way to the Pixel's copy")
        return path

    def pixel_incoming(self) -> Path:
        expected = self.root / PIXELS / INCOMING
        if self.inside(PIXELS, INCOMING) != expected:
            raise OutsideRoot("the Pixels' staging folder is a link")
        return expected

    def browser_state(self) -> BrowserState:
        return BrowserState(self.root / BROWSER, self.root, within=self.root)

    def browser_profile(self, account: str) -> Path:
        return self.browser_state().profile(account)

    def failures(self, account: str, job: str) -> Path:
        return self.browser_state().failures(account, job)

    def name_part(self, name: str) -> str:
        if not NAME.match(name) or name in {".", ".."} or name.startswith("."):
            raise OutsideRoot(f"{name!r} is not a valid folder name")
        return name

    def retire_browser_account(self, account: str) -> None:
        self.browser_state().retire_account(account)

    def retire_account_downloads(self, account: str) -> None:
        name = self.name_part(account)
        inbox = self.root / "_inbox"
        target = inbox / DOWNLOADS / name
        if any(each.is_symlink() for each in (inbox, inbox / DOWNLOADS, target)):
            raise ProfileNotRemoved("the account's downloads folder is a link, so it was not removed")
        if not target.exists():
            return
        if not target.is_dir() or target.resolve() != target:
            raise ProfileNotRemoved("the account's downloads folder is not where it should be, so it was not removed")
        try:
            shutil.rmtree(target)
        except OSError as error:
            raise ProfileNotRemoved("the account's downloads folder could not be removed") from error

    def share_inbox(self) -> list[Path]:
        inbox = self.root / "_inbox"
        made = [make_shared(inbox), make_shared(inbox / DOWNLOADS)]
        for each in sorted(inbox.iterdir()):
            if SLUG.match(each.name) and not each.is_symlink() and each.is_dir():
                share_folder(each)
                made.append(each)
        return made

    def make_export_folder(self, person: str, export: str) -> Path:
        inbox = self.root / "_inbox"
        make_shared(inbox)
        make_shared(inbox / self.person_part(person))
        return make_shared(inbox / self.person_part(person) / self.name_part(export))

    def inbox_root(self) -> Path:
        return self.inside("_inbox")

    def export_tree(self, person: str, export: str) -> Path:
        return self.inside("_inbox", self.person_part(person), self.name_part(export))

    def google_only_file(self, relative: str) -> Path:
        parts = relative.split("/")
        if len(parts) < 3 or parts[1] != "google-only" or any(part in {"", ".", ".."} for part in parts):
            raise NotALibraryCopy("not a file in a person's google-only folder")
        folder = self.inside(self.person_part(parts[0]), "google-only")
        path = self.root.joinpath(*parts)
        if path.is_symlink() or not path.is_file() or path.resolve() != path or not path.is_relative_to(folder):
            raise NotALibraryCopy("not a file in a person's google-only folder")
        return path

    def kept_folders(self) -> list[Path]:
        found = []
        for child in sorted(self.root.iterdir()) if self.root.is_dir() else []:
            if child.name.startswith("_"):
                continue
            found += [child / "originals", child / "google-only"]
        return found

    def removable(self, path: Path) -> Path:
        if path.is_symlink():
            raise NotInTheInbox("a link is never removed through")
        resolved = path.resolve()
        inbox = self.inbox_root()
        if not resolved.is_relative_to(inbox) or resolved == inbox or resolved.parent == inbox:
            raise NotInTheInbox("only what is inside a person's inbox folder is removed")
        for kept in self.kept_folders():
            if resolved.is_relative_to(kept.resolve()) or kept.resolve().is_relative_to(resolved):
                raise NotInTheInbox("originals and google-only folders are never removed")
        return resolved

    def ensure_person_tree(self, person: str, fresh: bool = False) -> list[Path]:
        folders = [self.originals(person), self.inside(self.person_part(person), "google-only"), self.inbox(person), self.manual_inbox(person)]
        made: list[Path] = []
        try:
            for folder in folders[:2]:
                missing: list[Path] = []
                ancestor = folder
                while ancestor != self.root and not ancestor.exists():
                    missing.append(ancestor)
                    ancestor = ancestor.parent
                for path in reversed(missing):
                    path.mkdir()
                    made.append(path)
            make_inbox_tree(self, folders[3], fresh)
        except (OSError, OutsideRoot):
            for path in reversed(made):
                with contextlib.suppress(OSError):
                    path.rmdir()
            raise
        return folders


def linked_on_the_way(top: Path, parts: Iterable[str]) -> bool:
    current = top
    for part in parts:
        current = current / part
        try:
            found = current.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return False
        if stat.S_ISLNK(found.st_mode):
            return True
    return False


def share_folder(path: Path) -> None:
    found = path.lstat()
    if not stat.S_ISDIR(found.st_mode):
        raise NotInTheInbox(f"{path.name} is not a folder")
    if found.st_uid != os.geteuid():
        return
    if found.st_gid != os.getegid():
        os.chown(path, -1, os.getegid(), follow_symlinks=False)
    if stat.S_IMODE(path.lstat().st_mode) != SHARED_FOLDER_MODE:
        os.chmod(path, SHARED_FOLDER_MODE)  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions -- the configured shared inbox group needs rwx, others get nothing


def make_shared(path: Path) -> Path:
    with contextlib.suppress(FileExistsError):
        path.mkdir()
    share_folder(path)
    return path


def copy_exclusive(source: Path, destination: Path) -> None:
    try:
        target = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError as error:
        raise AlreadyExists(destination.name) from error
    try:
        with os.fdopen(target, "wb") as out, source.open("rb") as origin:
            while chunk := origin.read(CHUNK):
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
    except BaseException:
        destination.unlink(missing_ok=True)
        raise


def write_once(destination: Path, chunks: Iterable[bytes]) -> str:
    destination.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha1(usedforsecurity=False)  # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
    handle, temp_name = tempfile.mkstemp(dir=destination.parent, prefix=".write-once-")
    temp = Path(temp_name)
    try:
        with os.fdopen(handle, "wb") as out:
            for chunk in chunks:
                digest.update(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        if destination.exists():
            raise AlreadyExists(destination.name)
        try:
            os.link(temp, destination)
        except FileExistsError as error:
            raise AlreadyExists(destination.name) from error
        except OSError:
            copy_exclusive(temp, destination)
    finally:
        temp.unlink(missing_ok=True)
    return digest.hexdigest()


def placing_token() -> str:
    return secrets.token_hex(8)


def placing_record(destination: Path, token: str) -> Path:
    return destination.with_name(f"{PLACING}{token}.json")


@dataclass(frozen=True)
class Placing:
    name: str
    sha1: str
    made: bool
    new_sidecar: bool
    sidecar_sha1: str | None = None


def mark_placing(destination: Path, token: str, placing: Placing) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    data = {"name": placing.name, "sha1": placing.sha1, "made": placing.made, "sidecar": placing.new_sidecar, "sidecar_sha1": placing.sidecar_sha1}
    handle, temp_name = tempfile.mkstemp(dir=destination.parent, prefix=".write-once-")
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(json.dumps(data).encode())
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp_name, placing_record(destination, token))
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise


def read_placing(record: Path) -> Placing | None:
    try:
        data = json.loads(record.read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or set(data) != {"name", "sha1", "made", "sidecar", "sidecar_sha1"}:
        return None
    name, sha1, made, new_sidecar, sidecar_sha1 = data["name"], data["sha1"], data["made"], data["sidecar"], data["sidecar_sha1"]
    if not (isinstance(name, str) and name and not name.startswith(".") and "/" not in name and "\0" not in name
            and isinstance(sha1, str) and re.fullmatch(r"[0-9a-f]{40}", sha1) and type(made) is bool and type(new_sidecar) is bool
            and (sidecar_sha1 is None or (new_sidecar and isinstance(sidecar_sha1, str) and re.fullmatch(r"[0-9a-f]{40}", sidecar_sha1)))):
        return None
    return Placing(name, sha1, made, new_sidecar, sidecar_sha1)


def present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def clear_placing(destination: Path, token: str, committed: bool) -> None:
    record = placing_record(destination, token)
    found = None if committed else read_placing(record)
    if found is not None and ((found.made and present(destination)) or (found.new_sidecar and present(sidecar_of(destination)))):
        return
    with contextlib.suppress(OSError):
        record.unlink(missing_ok=True)


def sidecar_of(media: Path) -> Path:
    return media.with_name(f"{media.name}{SIDECAR_SUFFIX}")


def checked_sidecar(destination: Path) -> Path:
    if destination.suffix != SIDECAR_SUFFIX or destination.name == SIDECAR_SUFFIX:
        raise NotASidecar("a sidecar's name ends in .xmp")
    if destination.is_symlink() or (destination.exists() and not destination.is_file()):
        raise NotASidecar("the sidecar's place holds something that is not a sidecar")
    return destination


def write_sidecar(destination: Path, render: Callable[[Path, Path | None], None]) -> None:
    checked_sidecar(destination)
    source = destination if destination.exists() else None
    before = None if source is None else source.read_bytes()
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".xmp-") as folder:
        temp = Path(folder) / destination.name
        render(temp, source)
        if not temp.is_file():
            raise NotASidecar("no sidecar was written")
        checked_sidecar(destination)
        if source is not None:
            if not source.is_file() or source.read_bytes() != before:
                raise AlreadyExists(destination.name)
            os.replace(temp, destination)
            return
        try:
            os.link(temp, destination)
        except FileExistsError as error:
            raise AlreadyExists(destination.name) from error
        except OSError:
            copy_exclusive(temp, destination)


def write_new_sidecar(destination: Path, write: Callable[[Path], bool], recording: Callable[[str | None], None]) -> bool:
    checked_sidecar(destination)
    if present(destination):
        raise AlreadyExists(destination.name)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".xmp-") as folder:
        temp = Path(folder) / destination.name
        if not write(temp):
            return False
        if not regular(temp):
            raise NotASidecar("no sidecar was written")
        claim_exclusively(temp, destination, file_sha1(temp), recording)
    return True


def claim_exclusively(temp: Path, destination: Path, sha1: str, recording: Callable[[str | None], None]) -> None:
    recording(sha1)
    try:
        try:
            os.link(temp, destination)
        except FileExistsError as error:
            raise AlreadyExists(destination.name) from error
        except OSError:
            copy_exclusive(temp, destination)
    except AlreadyExists:
        recording(None)
        raise


def remove_inbox_tree(photos: Photos, path: Path) -> bool:
    if not path.exists() and not path.is_symlink():
        return False
    target = photos.removable(path)
    if not target.is_dir():
        raise NotInTheInbox("not a folder")
    shutil.rmtree(target)
    return True


def remove_inbox_file(photos: Photos, path: Path) -> bool:
    if not path.exists() and not path.is_symlink():
        return False
    target = photos.removable(path)
    if not target.is_file():
        raise NotInTheInbox("not a file")
    target.unlink()
    return True


def file_sha1(path: Path) -> str:
    digest = hashlib.sha1(usedforsecurity=False)  # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def carry_sidecar(source: Path, destination: Path, recording: Callable[[str | None], None] | None = None) -> bool:
    found = sidecar_of(source)
    if found.is_symlink() or not found.is_file():
        return False
    target = checked_sidecar(sidecar_of(destination))
    data = found.read_bytes()
    if target.exists():
        if recording is not None:
            recording(None)
        if target.read_bytes() == data:
            return True
        raise AlreadyExists(target.name)
    if recording is None:
        write_once(target, [data])
        return True
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".xmp-") as folder:
        temp = Path(folder) / target.name
        temp.write_bytes(data)
        claim_exclusively(temp, target, hashlib.sha1(data, usedforsecurity=False).hexdigest(), recording)  # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
    return True


class SetAside:
    def __init__(self, staged: list[tuple[Path, Path]], records: list[Path] | None = None) -> None:
        self.staged = staged
        self.records = records or []

    def finish(self) -> None:
        for _, aside in self.staged:
            with contextlib.suppress(OSError):
                aside.unlink()
        if any(aside.exists() or aside.is_symlink() for _, aside in self.staged):
            return
        for record in self.records:
            with contextlib.suppress(OSError):
                record.unlink()

    def restore(self) -> None:
        taken = [path for path, aside in reversed(self.staged) if not move_without_replacing(aside, path)]
        if taken:
            raise AlreadyExists(taken[0].name)
        for record in self.records:
            with contextlib.suppress(OSError):
                record.unlink()


def record_of(aside: Path) -> Path:
    return aside.with_name(f"{aside.name[:TOKEN]}.json")


@dataclass(frozen=True)
class SidecarRecord:
    sha1: str
    review_id: int
    undone_before: int


def read_record(record: Path) -> SidecarRecord | None:
    try:
        data = json.loads(record.read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or set(data) != {"sha1", "review", "undone"}:
        return None
    sha1, review_id, undone_before = data["sha1"], data["review"], data["undone"]
    if not (isinstance(sha1, str) and re.fullmatch(r"[0-9a-f]{40}", sha1) and type(review_id) is int and type(undone_before) is int
            and review_id > 0 and undone_before >= 0):
        return None
    return SidecarRecord(sha1, review_id, undone_before)


def drop_new_sidecar(photos: Photos, relative: str) -> None:
    sidecar = sidecar_of(photos.google_only_file(relative))
    if sidecar.is_file() and not sidecar.is_symlink():
        sidecar.unlink()


def restore_sidecar(destination: Path, data: bytes) -> None:
    checked_sidecar(destination)
    if destination.is_file() and destination.read_bytes() == data:
        return
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".xmp-") as folder:
        temp = Path(folder) / destination.name
        temp.write_bytes(data)
        checked_sidecar(destination)
        os.replace(temp, destination)


def set_sidecar_aside(photos: Photos, relative: str, review_id: int, undone_before: int) -> SetAside:
    photo = photos.google_only_file(relative)
    sidecar = sidecar_of(photo)
    if sidecar.is_symlink() or not sidecar.is_file():
        return SetAside([])
    aside = sidecar.with_name(f"{DROPPING}{secrets.token_hex(8)}-{sidecar.name}")
    record = record_of(aside)
    write_once(record, [json.dumps({"sha1": file_sha1(photo), "review": review_id, "undone": undone_before}).encode()])
    try:
        os.rename(sidecar, aside)
    except OSError:
        record.unlink(missing_ok=True)
        raise
    return SetAside([(sidecar, aside)], [record])


def drop_library_copy(photos: Photos, relative: str, kept: Path, with_sidecar: bool = True) -> None:
    set_library_copy_aside(photos, relative, kept, with_sidecar).finish()


def set_library_copy_aside(photos: Photos, relative: str, kept: Path, with_sidecar: bool = True) -> SetAside:
    target = photos.google_only_file(relative)
    if kept.is_symlink() or not kept.is_file() or kept.resolve() == target or not kept.resolve().is_relative_to(photos.root):
        raise NotALibraryCopy("no other copy of the file is kept")
    if file_sha1(kept) != file_sha1(target):
        raise NotALibraryCopy("the kept copy is not the same file")
    sidecar = sidecar_of(target)
    going = [target, sidecar] if with_sidecar and sidecar.is_file() and not sidecar.is_symlink() else [target]
    token = secrets.token_hex(8)
    staged: list[tuple[Path, Path]] = []
    try:
        for path in going:
            aside = path.with_name(f"{DROPPING}{token}-{path.name}")
            os.rename(path, aside)
            staged.append((path, aside))
    except OSError:
        SetAside(staged).restore()
        raise
    return SetAside(staged)


@dataclass
class Swept:
    dropped: int = 0
    restored: int = 0


def set_aside_name(path: Path) -> Path | None:
    match = SET_ASIDE.match(path.name)
    return None if match is None else path.with_name(match.group(1))


def move_without_replacing(path: Path, destination: Path) -> bool:
    try:
        os.link(path, destination)
    except OSError:
        return False
    path.unlink()
    return True


def put_back(path: Path, original: Path) -> bool:
    if not move_without_replacing(path, original):
        return False
    sidecar = sidecar_of(path)
    if sidecar.is_file() and not sidecar.is_symlink():
        move_without_replacing(sidecar, sidecar_of(original))
    return True


def put_sidecar_back(path: Path, recorded: Callable[[Path, str], bool], undo_committed: Callable[[int, int], bool | None]) -> str | None:
    original, record = set_aside_name(path), record_of(path)
    found = None if original is None or record.is_symlink() or not record.is_file() else read_record(record)
    if original is None or found is None:
        return None
    committed = undo_committed(found.review_id, found.undone_before)
    if committed:
        path.unlink()
        record.unlink()
        return "dropped"
    photo = original.with_name(original.name.removesuffix(SIDECAR_SUFFIX))
    if committed is None or photo.is_symlink() or not photo.is_file() or file_sha1(photo) != found.sha1 or not recorded(photo, found.sha1):
        return None
    if not move_without_replacing(path, original):
        return None
    record.unlink()
    return "restored"


def leftovers(photos: Photos, prefix: str) -> Iterator[list[Path]]:
    for folder in photos.kept_folders():
        if folder.name != "google-only" or folder.is_symlink() or not folder.is_dir():
            continue
        yield [path for path in sorted(folder.rglob(f"{prefix}*"))
               if not path.is_symlink() and path.is_file() and path.resolve().is_relative_to(folder.resolve())]


def settled(path: Path, older_than: float) -> bool:
    return path.stat().st_ctime < older_than


def written_before(record: Path, older_than: float) -> bool:
    found = record.stat()
    return max(found.st_mtime, found.st_ctime) < older_than


def sweep_dropping(photos: Photos, older_than: float, copy_kept: Callable[[Path, str], bool], recorded: Callable[[Path, str], bool],
                   undo_committed: Callable[[int, int], bool | None]) -> Swept:
    swept = Swept()
    for found in leftovers(photos, DROPPING):
        records = [path for path in found if SET_ASIDE_RECORD.match(path.name)]
        for path in [path for path in found if path.suffix != SIDECAR_SUFFIX and path not in records and settled(path, older_than)]:
            sha1, original = file_sha1(path), set_aside_name(path)
            if original is not None and recorded(original, sha1) and put_back(path, original):
                swept.restored += 1
            elif copy_kept(path, sha1):
                path.unlink()
                swept.dropped += 1
        for path in [path for path in found if path.suffix == SIDECAR_SUFFIX and path.is_file()]:
            if record_of(path).is_file():
                if written_before(record_of(path), older_than):
                    outcome = put_sidecar_back(path, recorded, undo_committed)
                    swept.restored += outcome == "restored"
                    swept.dropped += outcome == "dropped"
                continue
            if not settled(path, older_than):
                continue
            photo = path.with_name(path.name.removesuffix(SIDECAR_SUFFIX))
            original = set_aside_name(photo)
            if photo.exists() or photo.is_symlink() or (original is not None and (original.exists() or original.is_symlink())):
                continue
            path.unlink()
            swept.dropped += 1
        for record in records:
            if record.is_file() and written_before(record, older_than) and not any(record.parent.glob(f"{record.name.removesuffix('.json')}-*")):
                record.unlink(missing_ok=True)
    return swept


def regular(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def regular_sha1(path: Path) -> str | None:
    return file_sha1(path) if regular(path) else None


def take_back(record: Path, placing: Placing, copy_kept: Callable[[Path, str], bool], recorded: Callable[[Path, str], bool]) -> bool:
    made = record.with_name(placing.name)
    sidecar = sidecar_of(made)
    sha1 = regular_sha1(made)
    kept_by_a_row = sha1 is not None and recorded(made, sha1)
    ours = placing.made and sha1 == placing.sha1 and not kept_by_a_row
    if ours and not copy_kept(made, placing.sha1):
        return False
    if placing.sidecar_sha1 is not None and sha1 == placing.sha1 and regular_sha1(sidecar) == placing.sidecar_sha1 and not kept_by_a_row:
        sidecar.unlink()
    if ours:
        made.unlink()
    record.unlink()
    return ours


def sweep_old_marker(marker: Path, older_than: float) -> None:
    if OLD_PLACING_MARKER.match(marker.name) is not None and regular(marker) and settled(marker, older_than):
        marker.unlink()


def sweep_placing(photos: Photos, older_than: float, committed: Callable[[str], bool], copy_kept: Callable[[Path, str], bool],
                  recorded: Callable[[Path, str], bool]) -> int:
    taken_back = 0
    for found in leftovers(photos, PLACING):
        for record in found:
            match = PLACING_RECORD.match(record.name)
            if match is None:
                sweep_old_marker(record, older_than)
                continue
            placing = None if not written_before(record, older_than) else read_placing(record)
            if placing is None:
                continue
            if committed(match.group(1)):
                record.unlink()
            elif take_back(record, placing, copy_kept, recorded):
                taken_back += 1
    return taken_back


def pixel_copy_name(photos: Photos, person: str, relative: str) -> str:
    original = photos.original(person, relative)
    return original.relative_to(photos.originals(person)).as_posix()


NO_FOLLOW_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


MOUNTINFO = Path("/proc/self/mountinfo")
OCTAL_ESCAPE = re.compile(r"\\([0-7]{3})")


def mounts_under(folder: Path) -> list[Path]:
    if not sys.platform.startswith("linux"):
        return []
    try:
        lines = MOUNTINFO.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as error:
        raise NotAPixelCopy("the mounts could not be read, so the Pixels' folder is not touched") from error
    found = []
    for line in lines:
        fields = line.split(" ")
        if len(fields) > 4:
            point = Path(OCTAL_ESCAPE.sub(lambda match: chr(int(match.group(1), 8)), fields[4]))
            if point.is_relative_to(folder):
                found.append(point)
    return found


def kept_identities(photos: Photos) -> set[tuple[int, int]]:
    found = set()
    for folder in photos.kept_folders():
        with contextlib.suppress(OSError):
            each = folder.stat()
            found.add((each.st_dev, each.st_ino))
    return found


class PinnedFolders:
    def __init__(self, photos: Photos, parts: list[str], create: bool) -> None:
        self.parts = parts
        self.device = -1
        self.fds = [os.open(photos.root, os.O_RDONLY | os.O_DIRECTORY)]
        try:
            kept = kept_identities(photos)
            for part in parts:
                made = False
                if create:
                    with contextlib.suppress(FileExistsError):
                        os.mkdir(part, PIXEL_FOLDER_MODE, dir_fd=self.fds[-1])
                        made = True
                try:
                    self.fds.append(os.open(part, NO_FOLLOW_FOLDER, dir_fd=self.fds[-1]))
                except NotADirectoryError as error:
                    raise NotAPixelCopy("a link or a file is on the way to the Pixel's folder") from error
                except OSError as error:
                    if error.errno == errno.ELOOP:
                        raise NotAPixelCopy("a link is on the way to the Pixel's folder") from error
                    raise
                found = os.fstat(self.fds[-1])
                if (found.st_dev, found.st_ino) in kept:
                    raise NotAPixelCopy("originals and google-only folders are never part of a Pixel's folder")
                if len(self.fds) == 2:
                    self.device = found.st_dev
                    if mounts_under(photos.root / part):
                        raise NotAPixelCopy("a folder is mounted inside the Pixels' folder")
                elif found.st_dev != self.device:
                    raise NotAPixelCopy("a folder on another device is inside the Pixels' folder")
                if made:
                    os.fchmod(self.fds[-1], PIXEL_FOLDER_MODE)  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions -- Syncthing runs as another uid and must traverse the folders it sends; nothing is writable by others
        except BaseException:
            self.close()
            raise

    @property
    def fd(self) -> int:
        return self.fds[-1]

    def close(self) -> None:
        for fd in reversed(self.fds):
            os.close(fd)
        self.fds = []

    def __enter__(self) -> PinnedFolders:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def open_no_follow(name: str, folder: int, flags: int = os.O_RDONLY, mode: int = 0o644) -> int:
    try:
        return os.open(name, flags | os.O_NOFOLLOW, mode, dir_fd=folder)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise NotAPixelCopy("a link is where the Pixel's copy goes") from error
        raise


def fd_sha1(fd: int) -> str:
    digest = hashlib.sha1(usedforsecurity=False)  # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
    os.lseek(fd, 0, os.SEEK_SET)
    while chunk := os.read(fd, CHUNK):
        digest.update(chunk)
    return digest.hexdigest()


def copy_fd(source: int, target: int) -> None:
    os.lseek(source, 0, os.SEEK_SET)
    while chunk := os.read(source, CHUNK):
        view = memoryview(chunk)
        while view:
            view = view[os.write(target, view):]
    os.fchmod(target, PIXEL_COPY_MODE)
    os.fsync(target)


STAGED_COPY = re.compile(r"^\.copy-[0-9a-f]{16}$")
STALE_STAGING_SECONDS = 3600


def sweep_staging(folder: int, older_than: float) -> int:
    swept = 0
    for entry in os.listdir(folder):
        if not STAGED_COPY.match(entry):
            continue
        try:
            found = os.stat(entry, dir_fd=folder, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if stat.S_ISREG(found.st_mode) and found.st_mtime < older_than:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(entry, dir_fd=folder)
                swept += 1
    return swept


def leftover_claim(found: os.stat_result) -> bool:
    return stat.S_ISREG(found.st_mode) and found.st_size == 0 and found.st_nlink == 1


def drop_staged_twin(incoming: int, found: os.stat_result) -> bool:
    for entry in os.listdir(incoming):
        if not STAGED_COPY.match(entry):
            continue
        with contextlib.suppress(FileNotFoundError):
            if os.path.samestat(os.stat(entry, dir_fd=incoming, follow_symlinks=False), found):
                os.unlink(entry, dir_fd=incoming)
                return True
    return False


def still_at(name: str, folder: int, found: os.stat_result) -> bool:
    try:
        now = os.stat(name, dir_fd=folder, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return os.path.samestat(now, found) and now.st_size == found.st_size


def existing_copy(name: str, folder: int, sha1: str, original: os.stat_result, incoming: int) -> os.stat_result | bool:
    try:
        fd = open_no_follow(name, folder, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    try:
        found = os.fstat(fd)
        if not stat.S_ISREG(found.st_mode):
            raise AlreadyExists(name)
        if os.path.samestat(found, original):
            raise NotAPixelCopy("the original itself is in the copy's place")
        matches = fd_sha1(fd) == sha1
        if not still_at(name, folder, found):
            raise NotAPixelCopy("the file in the copy's place changed while it was read")
        if found.st_nlink != 1:
            if not (matches and found.st_nlink == 2 and drop_staged_twin(incoming, found)):
                raise NotAPixelCopy("the file in the copy's place has another name, so it is not touched")
        elif not matches:
            if leftover_claim(found):
                return found
            raise AlreadyExists(name)
        if stat.S_IMODE(found.st_mode) != PIXEL_COPY_MODE:
            os.fchmod(fd, PIXEL_COPY_MODE)  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions -- Syncthing runs as another uid and must read the copies it sends; nothing is writable by others
        return True
    finally:
        os.close(fd)


def copy_time(taken: float | None, now: float) -> float | None:
    if taken is None or isinstance(taken, bool) or not 0 < taken <= now:
        return None
    return float(taken)


def stamp_copy(fd: int, stamp: float | None) -> None:
    if stamp is not None and stamp > 0:
        os.utime(fd, (stamp, stamp))


def place_pixel_copy(photos: Photos, pixel_id: int, person: str, relative: str, sha1: str, now: float, taken: float | None = None) -> str:
    original = photos.original(person, relative)
    if original.is_symlink() or not original.is_file():
        raise NotAPixelCopy("the original is not a file")
    name = pixel_copy_name(photos, person, relative)
    photos.pixel_copy(pixel_id, person, name)
    photos.pixel_incoming()
    *folders, leaf = name.split("/")
    with PinnedFolders(photos, [PIXELS, str(pixel_id), photos.person_part(person), *folders], create=True) as destination, \
            PinnedFolders(photos, [PIXELS, INCOMING], create=True) as incoming:
        sweep_staging(incoming.fd, now - STALE_STAGING_SECONDS)
        source = os.open(original, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(source).st_mode):
                raise NotAPixelCopy("the original is not a file")
            found = existing_copy(leaf, destination.fd, sha1, os.fstat(source), incoming.fd)
            if found is True:
                return name
            temp = f".copy-{secrets.token_hex(8)}"
            staged = open_no_follow(temp, incoming.fd, os.O_RDWR | os.O_CREAT | os.O_EXCL)
            try:
                copy_fd(source, staged)
                if fd_sha1(staged) != sha1:
                    raise NotAPixelCopy("the original no longer has the SHA-1 Darkroom recorded")
                stamp_copy(staged, copy_time(taken, now) or copy_time(os.fstat(source).st_mtime, now))
                if found is False:
                    publish_staged(temp, incoming.fd, leaf, destination.fd)
                else:
                    replace_claim(temp, incoming.fd, leaf, destination.fd, found)
                os.fsync(destination.fd)
            finally:
                os.close(staged)
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(temp, dir_fd=incoming.fd)
        finally:
            os.close(source)
    return name


def write_chunks(target: int, chunks: Iterable[bytes], size: int) -> int:
    written = 0
    for chunk in chunks:
        written += len(chunk)
        if written > size:
            raise NotAPixelCopy("the managed original is larger than Darkroom recorded")
        view = memoryview(chunk)
        while view:
            view = view[os.write(target, view):]
    return written


@contextlib.contextmanager
def staged_pixel_copy(photos: Photos, chunks: Iterable[bytes], sha1: str, size: int, now: float) -> Iterator[str]:
    photos.pixel_incoming()
    with PinnedFolders(photos, [PIXELS, INCOMING], create=True) as incoming:
        sweep_staging(incoming.fd, now - STALE_STAGING_SECONDS)
        temp = f".copy-{secrets.token_hex(8)}"
        staged = open_no_follow(temp, incoming.fd, os.O_RDWR | os.O_CREAT | os.O_EXCL)
        try:
            try:
                written = write_chunks(staged, chunks, size)
                os.fchmod(staged, PIXEL_COPY_MODE)
                os.fsync(staged)
                if written != size or fd_sha1(staged) != sha1:
                    raise NotAPixelCopy("the managed original is not the one Darkroom recorded")
            finally:
                os.close(staged)
            yield temp
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=incoming.fd)


def publish_pixel_copy(photos: Photos, pixel_id: int, person: str, name: str, staged: str, sha1: str, size: int, taken: float | None = None) -> str:
    if not STAGED_COPY.match(staged):
        raise NotAPixelCopy("not a staged Pixel copy")
    photos.pixel_copy(pixel_id, person, name)
    photos.pixel_incoming()
    *folders, leaf = name.split("/")
    with PinnedFolders(photos, [PIXELS, str(pixel_id), photos.person_part(person), *folders], create=True) as destination, \
            PinnedFolders(photos, [PIXELS, INCOMING], create=False) as incoming:
        source = open_no_follow(staged, incoming.fd, os.O_RDONLY | os.O_NONBLOCK)
        try:
            found = os.fstat(source)
            if (not stat.S_ISREG(found.st_mode) or found.st_nlink != 1 or found.st_size != size or fd_sha1(source) != sha1
                    or not still_at(staged, incoming.fd, found)):
                raise NotAPixelCopy("the staged copy is not the managed original Darkroom verified")
            existing = existing_copy(leaf, destination.fd, sha1, found, incoming.fd)
            if existing is True:
                return name
            stamp_copy(source, taken)
            if existing is False:
                publish_staged(staged, incoming.fd, leaf, destination.fd)
            else:
                replace_claim(staged, incoming.fd, leaf, destination.fd, existing)
            os.fsync(destination.fd)
        finally:
            os.close(source)
    return name


def publish_staged(temp: str, incoming: int, leaf: str, folder: int) -> None:
    try:
        os.link(temp, leaf, src_dir_fd=incoming, dst_dir_fd=folder, follow_symlinks=False)
        return
    except FileExistsError as error:
        raise AlreadyExists(leaf) from error
    except OSError:
        pass
    try:
        claim = open_no_follow(leaf, folder, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    except FileExistsError as error:
        raise AlreadyExists(leaf) from error
    try:
        claimed = os.fstat(claim)
    finally:
        os.close(claim)
    try:
        replace_claim(temp, incoming, leaf, folder, claimed)
    except BaseException:
        drop_claim(leaf, folder, claimed)
        raise


def replace_claim(temp: str, incoming: int, leaf: str, folder: int, claimed: os.stat_result) -> None:
    now = os.stat(leaf, dir_fd=folder, follow_symlinks=False)
    if not (os.path.samestat(now, claimed) and leftover_claim(now)):
        raise AlreadyExists(leaf)
    try:
        os.rename(temp, leaf, src_dir_fd=incoming, dst_dir_fd=folder)
    except OSError as error:
        if error.errno == errno.EXDEV:
            raise NotAPixelCopy("the staging folder and the Pixel's folder are on different disks") from error
        raise


def drop_claim(leaf: str, folder: int, claimed: os.stat_result) -> None:
    with contextlib.suppress(OSError):
        now = os.stat(leaf, dir_fd=folder, follow_symlinks=False)
        if os.path.samestat(now, claimed) and leftover_claim(now):
            os.unlink(leaf, dir_fd=folder)


def pixel_copy_intact(photos: Photos, pixel_id: int, person: str, name: str, sha1: str, size: int, single_name: bool = False) -> bool:
    return pixel_copy_proof(photos, pixel_id, person, name, sha1, size, single_name) is not None


def pixel_copy_proof(photos: Photos, pixel_id: int, person: str, name: str, sha1: str, size: int, single_name: bool = False) -> os.stat_result | None:
    photos.pixel_copy(pixel_id, person, name)
    *folders, leaf = name.split("/")
    try:
        pinned = PinnedFolders(photos, [PIXELS, str(pixel_id), photos.person_part(person), *folders], create=False)
    except (FileNotFoundError, NotAPixelCopy):
        return None
    with pinned:
        try:
            copy = open_no_follow(leaf, pinned.fd, os.O_RDONLY | os.O_NONBLOCK)
        except (FileNotFoundError, NotAPixelCopy):
            return None
        try:
            found = os.fstat(copy)
            if not stat.S_ISREG(found.st_mode) or found.st_size != size or (single_name and found.st_nlink != 1):
                return None
            return found if fd_sha1(copy) == sha1 and still_at(leaf, pinned.fd, found) else None
        finally:
            os.close(copy)


def pixel_copy_identity(photos: Photos, pixel_id: int, person: str, name: str) -> os.stat_result | None:
    photos.pixel_copy(pixel_id, person, name)
    *folders, leaf = name.split("/")
    try:
        pinned = PinnedFolders(photos, [PIXELS, str(pixel_id), photos.person_part(person), *folders], create=False)
    except (FileNotFoundError, NotAPixelCopy):
        return None
    with pinned:
        try:
            found = os.stat(leaf, dir_fd=pinned.fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        return found if stat.S_ISREG(found.st_mode) else None


STAMP_TOLERANCE_SECONDS = 1.0


def restamp_pixel_copy(photos: Photos, pixel_id: int, person: str, name: str, sha1: str, size: int, stamp: float) -> bool:
    photos.pixel_copy(pixel_id, person, name)
    *folders, leaf = name.split("/")
    try:
        pinned = PinnedFolders(photos, [PIXELS, str(pixel_id), photos.person_part(person), *folders], create=False)
    except FileNotFoundError:
        return False
    with pinned:
        try:
            copy = open_no_follow(leaf, pinned.fd, os.O_RDONLY | os.O_NONBLOCK)
        except FileNotFoundError:
            return False
        try:
            found = os.fstat(copy)
            if not stat.S_ISREG(found.st_mode) or found.st_nlink != 1 or found.st_size != size:
                raise NotAPixelCopy("the file at the copy's name is not the Pixel copy Darkroom placed")
            if abs(found.st_mtime - stamp) < STAMP_TOLERANCE_SECONDS:
                return False
            if fd_sha1(copy) != sha1 or not still_at(leaf, pinned.fd, found):
                raise NotAPixelCopy("the file at the copy's name is not the Pixel copy Darkroom placed")
            stamp_copy(copy, stamp)
            return True
        finally:
            os.close(copy)


PIXEL_CONTROL_ENTRIES = frozenset({".stignore", ".stfolder"})
DEEPEST_PIXEL_FOLDER = 32


def pixel_folder_entries(photos: Photos, pixel_id: int) -> list[tuple[str, ...]]:
    if type(pixel_id) is not int or pixel_id <= 0:
        raise OutsideRoot("not a valid Pixel")
    try:
        pinned = PinnedFolders(photos, [PIXELS, str(pixel_id)], create=False)
    except FileNotFoundError:
        return []
    except (NotAPixelCopy, OSError):
        return [()]
    found: list[tuple[str, ...]] = []
    with pinned:
        try:
            listed = os.listdir(pinned.fd)
        except OSError:
            return [()]
        walk_entries(pinned.fd, (), [name for name in listed if name not in PIXEL_CONTROL_ENTRIES], pinned.device, found)
    return found


def walk_entries(folder: int, spelled: tuple[str, ...], names: list[str], device: int, found: list[tuple[str, ...]]) -> None:
    for name in sorted(names):
        here = (*spelled, name)
        try:
            entry = os.stat(name, dir_fd=folder, follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError:
            found.append(here)
            continue
        if not stat.S_ISDIR(entry.st_mode):
            found.append(here)
            continue
        if entry.st_dev != device or len(here) > DEEPEST_PIXEL_FOLDER:
            found.append(here)
            continue
        try:
            inner = os.open(name, NO_FOLLOW_FOLDER | os.O_NONBLOCK, dir_fd=folder)
        except FileNotFoundError:
            continue
        except OSError:
            found.append(here)
            continue
        try:
            if not os.path.samestat(os.fstat(inner), entry):
                found.append(here)
                continue
            walk_entries(inner, here, os.listdir(inner), device, found)
        except OSError:
            found.append(here)
        finally:
            os.close(inner)


def remove_pixel_copy(photos: Photos, pixel_id: int, person: str, name: str, sha1: str) -> bool:
    target = photos.pixel_copy(pixel_id, person, name)
    if not present(target):
        return False
    if not regular(target):
        raise NotAPixelCopy("only a file is pruned from a Pixel's folder")
    *folders, leaf = name.split("/")
    try:
        pinned = PinnedFolders(photos, [PIXELS, str(pixel_id), photos.person_part(person), *folders], create=False)
    except FileNotFoundError:
        return False
    with pinned:
        try:
            copy = open_no_follow(leaf, pinned.fd, os.O_RDONLY | os.O_NONBLOCK)
        except FileNotFoundError:
            return False
        try:
            found = os.fstat(copy)
            if not stat.S_ISREG(found.st_mode):
                raise NotAPixelCopy("only a file is pruned from a Pixel's folder")
            if fd_sha1(copy) != sha1:
                raise NotAPixelCopy("the file is not the copy Darkroom placed")
            if not os.path.samestat(found, os.stat(leaf, dir_fd=pinned.fd, follow_symlinks=False)):
                raise NotAPixelCopy("the copy changed while it was being pruned")
            os.unlink(leaf, dir_fd=pinned.fd)
        finally:
            os.close(copy)
        for depth in range(len(folders), 0, -1):
            try:
                os.rmdir(folders[depth - 1], dir_fd=pinned.fds[depth + 2])
            except OSError:
                break
    return True


class NotALosingCopy(ValueError):
    pass


class KeeperBusy(NotALosingCopy):
    pass


LOSING_FOLDERS = (("google-only",), ("originals", "immich"))
KEEPING_FOLDERS = (("google-only",), ("originals",))


def library_parts(photos: Photos, person: str, relative: str, folders: tuple[tuple[str, ...], ...]) -> list[str]:
    parts = relative.split("/")
    inside = any(tuple(parts[1:1 + len(folder)]) == folder and len(parts) > 1 + len(folder) for folder in folders)
    if "\0" in relative or parts[0] != photos.person_part(person) or any(part in {"", ".", ".."} for part in parts) or not inside:
        raise NotALosingCopy("not a file in the person's library")
    if photos.root.joinpath(*parts).resolve() != photos.root.joinpath(*parts):
        raise NotALosingCopy("a link is on the way to the copy")
    return parts


@contextlib.contextmanager
def pinned_folder(photos: Photos, parts: list[str]) -> Iterator[int]:
    fds = [os.open(photos.root, os.O_RDONLY | os.O_DIRECTORY)]
    try:
        for part in parts:
            try:
                fds.append(os.open(part, NO_FOLLOW_FOLDER, dir_fd=fds[-1]))
            except NotADirectoryError as error:
                raise NotALosingCopy("a link or a file is on the way to the copy") from error
            except OSError as error:
                if error.errno == errno.ELOOP:
                    raise NotALosingCopy("a link is on the way to the copy") from error
                raise
        yield fds[-1]
    finally:
        for fd in reversed(fds):
            os.close(fd)


def open_copy(name: str, folder: int) -> int:
    try:
        return os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=folder)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise NotALosingCopy("the copy is a link") from error
        raise


@dataclass(frozen=True)
class Keeper:
    path: Path
    folder: int
    name: str
    fd: int
    found: os.stat_result

    def still_there(self) -> None:
        held = os.fstat(self.fd)
        try:
            named = os.stat(self.name, dir_fd=self.folder, follow_symlinks=False)
        except FileNotFoundError as error:
            raise NotALosingCopy("the kept copy went away") from error
        if held.st_nlink < 1 or not os.path.samestat(held, self.found) or not os.path.samestat(named, self.found):
            raise NotALosingCopy("the kept copy went away")

    def sidecar(self) -> bytes | None:
        return read_entry(self.name + SIDECAR_SUFFIX, self.folder)

    def write_sidecar(self, data: bytes, before: bytes | None) -> None:
        self.still_there()
        if self.sidecar() != before:
            raise NotALosingCopy("the kept copy's sidecar changed")
        name, temp = self.name + SIDECAR_SUFFIX, f".xmp-{secrets.token_hex(8)}"
        fd = open_no_follow(temp, self.folder, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            if before is None:
                os.link(temp, name, src_dir_fd=self.folder, dst_dir_fd=self.folder, follow_symlinks=False)
            elif not exchange(temp, name, self.folder):
                raise NotALosingCopy("the sidecar can't be swapped atomically here")
            elif read_entry(temp, self.folder) != before:
                if read_entry(name, self.folder) == data:
                    exchange(temp, name, self.folder)
                raise NotALosingCopy("the kept copy's sidecar changed")
        finally:
            with contextlib.suppress(FileNotFoundError, NotALosingCopy):
                if read_entry(temp, self.folder) in (data, before):
                    os.unlink(temp, dir_fd=self.folder)


def read_entry(name: str, folder: int) -> bytes | None:
    try:
        fd = open_copy(name, folder)
    except FileNotFoundError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise NotALosingCopy("the kept copy's sidecar is not a file")
        return b"".join(iter(lambda: os.read(fd, CHUNK), b""))
    finally:
        os.close(fd)


def exchange(first: str, second: str, folder: int) -> bool:
    renameat2 = getattr(LIBC, "renameat2", None)
    if renameat2 is None:
        return False
    if renameat2(folder, os.fsencode(first), folder, os.fsencode(second), RENAME_EXCHANGE) == 0:
        return True
    failure = ctypes.get_errno()
    if failure in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
        return False
    raise OSError(failure, os.strerror(failure), first)


def drop_held_links(folder: int, kept: os.stat_result) -> None:
    for name in os.listdir(folder):
        found = entry_at(name, folder) if HELD.fullmatch(name) else None
        if found is not None and os.path.samestat(found, kept):
            os.unlink(name, dir_fd=folder)


@contextlib.contextmanager
def checked_keeper(photos: Photos, person: str, keeping: str, sha1: str) -> Iterator[Keeper]:
    parts = library_parts(photos, person, keeping, KEEPING_FOLDERS)
    try:
        with pinned_folder(photos, parts[:-1]) as folder:
            kept = open_copy(parts[-1], folder)
            try:
                found = os.fstat(kept)
                try:
                    fcntl.flock(kept, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as error:
                    raise KeeperBusy("another removal is using the kept copy") from error
                if stat.S_ISREG(found.st_mode) and found.st_nlink > 1:
                    drop_held_links(folder, found)
                    found = os.fstat(kept)
                if not stat.S_ISREG(found.st_mode) or found.st_nlink != 1 or fd_sha1(kept) != sha1:
                    raise NotALosingCopy("the kept copy is not the file Darkroom recorded")
                yield Keeper(photos.root.joinpath(*parts), folder, parts[-1], kept, found)
            finally:
                os.close(kept)
    except FileNotFoundError as error:
        raise NotALosingCopy("the kept copy is missing") from error


def remove_losing_copy(photos: Photos, person: str, losing: str, losing_sha1: str, keeping: str, keeping_sha1: str,
                       carry: Callable[[Keeper], bytes | None] | None = None) -> bool:
    parts = library_parts(photos, person, losing, LOSING_FOLDERS)
    try:
        with checked_keeper(photos, person, keeping, keeping_sha1) as keeper, holding(keeper):
            kept_sidecar = keeper.sidecar() if carry is None else carry(keeper)
            try:
                with pinned_folder(photos, parts[:-1]) as folder:
                    return drop_losing_copy(folder, parts[-1], losing_sha1, keeper, kept_sidecar)
            except FileNotFoundError:
                return False
    except KeeperBusy:
        raise
    except NotALosingCopy:
        restore_losing_copy(photos, person, losing, losing_sha1)
        raise


def restore_losing_copy(photos: Photos, person: str, losing: str, losing_sha1: str) -> bool:
    parts = library_parts(photos, person, losing, LOSING_FOLDERS)
    try:
        with pinned_folder(photos, parts[:-1]) as folder, private_folder(folder, claim_name(losing_sha1, parts[-1]), create=False) as private:
            claimed = None if private is None else entry_at(CLAIMED, private)
            if private is None or claimed is None or entry_at(parts[-1], folder) is not None or not recorded_copy(private, losing_sha1, claimed):
                return False
            put_claim_back(private, CLAIMED, folder, parts[-1])
            restored = entry_at(parts[-1], folder)
            return restored is not None and os.path.samestat(restored, claimed)
    except (FileNotFoundError, NotALosingCopy):
        return False


def losing_copy_state(photos: Photos, person: str, losing: str, losing_sha1: str) -> tuple[bool, bool]:
    parts = library_parts(photos, person, losing, LOSING_FOLDERS)
    try:
        with pinned_folder(photos, parts[:-1]) as folder:
            at_name = entry_at(parts[-1], folder) is not None
            try:
                private = os.open(claim_name(losing_sha1, parts[-1]), NO_FOLLOW_FOLDER, dir_fd=folder)
            except FileNotFoundError:
                return at_name, False
            except OSError:
                return at_name, True
            try:
                return at_name, entry_at(CLAIMED, private) is not None
            finally:
                os.close(private)
    except FileNotFoundError:
        return False, False


def recorded_copy(private: int, sha1: str, claimed: os.stat_result) -> bool:
    if not stat.S_ISREG(claimed.st_mode):
        return False
    copy = open_copy(CLAIMED, private)
    try:
        return os.path.samestat(os.fstat(copy), claimed) and fd_sha1(copy) == sha1
    finally:
        os.close(copy)


@contextlib.contextmanager
def holding(keeper: Keeper) -> Iterator[None]:
    held = f"{KEEPING}{secrets.token_hex(8)}"
    os.link(keeper.name, held, src_dir_fd=keeper.folder, dst_dir_fd=keeper.folder, follow_symlinks=False)
    if not os.path.samestat(os.stat(held, dir_fd=keeper.folder, follow_symlinks=False), keeper.found):
        os.unlink(held, dir_fd=keeper.folder)
        raise NotALosingCopy("the kept copy changed while it was being held")
    try:
        yield
    finally:
        try:
            keeper.still_there()
        except NotALosingCopy:
            try:
                rename_no_replace(held, keeper.name, keeper.folder)
            except (OSError, NotALosingCopy) as error:
                raise NotALosingCopy(f"the kept copy's name was taken, so it stays as {held}") from error
        else:
            os.unlink(held, dir_fd=keeper.folder)


def entry_at(name: str, folder: int) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=folder, follow_symlinks=False)
    except FileNotFoundError:
        return None


def claim_name(sha1: str, name: str) -> str:
    return f"{LOSING}{sha1[:16]}-{hashlib.sha256(name.encode()).hexdigest()[:16]}"


LIBC = ctypes.CDLL(None, use_errno=True)


def rename_no_replace(source: str, target: str, folder: int, into: int | None = None) -> None:
    into = folder if into is None else into
    renameat2 = getattr(LIBC, "renameat2", None)
    if renameat2 is not None:
        if renameat2(folder, os.fsencode(source), into, os.fsencode(target), RENAME_NOREPLACE) == 0:
            return
        failure = ctypes.get_errno()
        if failure not in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
            raise OSError(failure, os.strerror(failure), source)
    os.link(source, target, src_dir_fd=folder, dst_dir_fd=into, follow_symlinks=False)
    linked = entry_at(target, into)
    still = entry_at(source, folder)
    if linked is None or still is None or not os.path.samestat(linked, still):
        raise NotALosingCopy("the file changed while it was being claimed")
    os.unlink(source, dir_fd=folder)


@contextlib.contextmanager
def private_folder(folder: int, name: str, create: bool) -> Iterator[int | None]:
    if create:
        with contextlib.suppress(FileExistsError):
            os.mkdir(name, PRIVATE_MODE, dir_fd=folder)
    try:
        private = os.open(name, NO_FOLLOW_FOLDER, dir_fd=folder)
    except FileNotFoundError:
        yield None
        return
    except OSError as error:
        raise NotALosingCopy("the claim folder is not Darkroom's") from error
    try:
        found = os.fstat(private)
        if found.st_uid != os.getuid() or found.st_mode & 0o077:
            raise NotALosingCopy("the claim folder is not Darkroom's")
        try:
            fcntl.flock(private, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise KeeperBusy("another removal is using this claim") from error
        yield private
    finally:
        os.close(private)
        with contextlib.suppress(OSError):
            os.rmdir(name, dir_fd=folder)


def put_claim_back(private: int, claim: str, folder: int, name: str) -> None:
    with contextlib.suppress(OSError, NotALosingCopy):
        rename_no_replace(claim, name, private, folder)


def drop_losing_copy(folder: int, name: str, sha1: str, keeper: Keeper, kept_sidecar: bytes | None) -> bool:
    with private_folder(folder, claim_name(sha1, name), create=True) as private:
        assert private is not None
        if entry_at(CLAIMED, private) is None:
            with contextlib.suppress(FileNotFoundError, FileExistsError):
                rename_no_replace(name, CLAIMED, folder, private)
        try:
            copy = open_copy(CLAIMED, private)
        except FileNotFoundError:
            copy = -1
        except NotALosingCopy:
            put_claim_back(private, CLAIMED, folder, name)
            raise
        if copy >= 0:
            try:
                drop_claimed(folder, name, private, copy, sha1, keeper, kept_sidecar)
            finally:
                os.close(copy)
        if entry_at(name, folder) is None and entry_at(CLAIMED, private) is None:
            drop_losing_sidecar(folder, name, private)
    return copy >= 0


def drop_claimed(folder: int, name: str, private: int, copy: int, sha1: str, keeper: Keeper, kept_sidecar: bytes | None) -> None:
    found = os.fstat(copy)
    try:
        if not stat.S_ISREG(found.st_mode) or os.path.samestat(found, keeper.found) or fd_sha1(copy) != sha1:
            raise NotALosingCopy("the copy is not the file Darkroom recorded")
        keeper.still_there()
        if keeper.sidecar() != kept_sidecar:
            raise NotALosingCopy("the kept copy's sidecar changed before the loser went")
    except NotALosingCopy:
        put_claim_back(private, CLAIMED, folder, name)
        raise
    twin = entry_at(name, folder)
    if twin is not None and os.path.samestat(twin, found):
        os.unlink(name, dir_fd=folder)
    unlink_claimed(private, CLAIMED, found)


def unlink_claimed(private: int, claim: str, expected: os.stat_result) -> None:
    found = entry_at(claim, private)
    if found is None or not os.path.samestat(found, expected):
        raise NotALosingCopy("the claimed file is not the one that was checked")
    os.unlink(claim, dir_fd=private)


def drop_losing_sidecar(folder: int, name: str, private: int) -> None:
    sidecar = name + SIDECAR_SUFFIX
    left = entry_at(CLAIMED_SIDECAR, private)
    if left is not None and stat.S_ISREG(left.st_mode):
        with contextlib.suppress(FileNotFoundError, NotALosingCopy):
            unlink_claimed(private, CLAIMED_SIDECAR, left)
    seen = entry_at(sidecar, folder)
    if seen is None or not stat.S_ISREG(seen.st_mode):
        return
    with contextlib.suppress(FileNotFoundError, FileExistsError):
        rename_no_replace(sidecar, CLAIMED_SIDECAR, folder, private)
        try:
            if entry_at(name, folder) is not None:
                raise NotALosingCopy("a photo is at the name again, so the sidecar is its")
            unlink_claimed(private, CLAIMED_SIDECAR, seen)
        except NotALosingCopy:
            put_claim_back(private, CLAIMED_SIDECAR, folder, sidecar)


class NotAThirdCopy(ValueError):
    pass


THIRD_COPY_FOLDERS = (("google-only",), ("originals", "immich"))
THIRD = ".third-"


def third_copy_parts(photos: Photos, person: str, relative: str) -> list[str]:
    try:
        parts = library_parts(photos, person, relative, THIRD_COPY_FOLDERS)
    except NotALosingCopy as error:
        raise NotAThirdCopy(str(error)) from None
    if any(part.startswith(".") for part in parts) or parts[-1].lower().endswith(SIDECAR_SUFFIX):
        raise NotAThirdCopy("not a photo in the person's library")
    return parts


def third_claim_name(sha1: str, name: str) -> str:
    return f"{THIRD}{sha1[:16]}-{hashlib.sha256(name.encode()).hexdigest()[:16]}"


@contextlib.contextmanager
def third_copy_folder(photos: Photos, parts: list[str]) -> Iterator[int]:
    try:
        with pinned_folder(photos, parts[:-1]) as folder:
            yield folder
    except NotALosingCopy as error:
        raise NotAThirdCopy(str(error)) from None


def open_third_copy(name: str, folder: int) -> int:
    try:
        return os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise NotAThirdCopy("the copy is a link") from error
        raise


def checked_third_copy(name: str, folder: int, expected: os.stat_result | None, sha1: str, size: int) -> os.stat_result:
    fd = open_third_copy(name, folder)
    try:
        found = os.fstat(fd)
        if expected is not None and not os.path.samestat(found, expected):
            raise NotAThirdCopy("the copy changed while it was being claimed")
        if not plain_file(found):
            raise NotAThirdCopy("the copy is not a plain, single-linked file")
        if found.st_size != size or fd_sha1(fd) != sha1:
            raise NotAThirdCopy("the copy is not the file Darkroom proved")
        if not os.path.samestat(os.fstat(fd), found):
            raise NotAThirdCopy("the copy changed while it was being read")
        return found
    finally:
        os.close(fd)


def third_copy_contents(photos: Photos, person: str, relative: str) -> tuple[str, int] | None:
    parts = third_copy_parts(photos, person, relative)
    try:
        with third_copy_folder(photos, parts) as folder:
            fd = open_third_copy(parts[-1], folder)
            try:
                found = os.fstat(fd)
                if not plain_file(found):
                    raise NotAThirdCopy("the copy is not a plain, single-linked file")
                return fd_sha1(fd), found.st_size
            finally:
                os.close(fd)
    except FileNotFoundError:
        return None


def third_copy_sidecar(photos: Photos, person: str, relative: str) -> bool:
    parts = third_copy_parts(photos, person, relative)
    try:
        with third_copy_folder(photos, parts) as folder:
            return entry_at(parts[-1] + SIDECAR_SUFFIX, folder) is not None
    except FileNotFoundError:
        return False


def third_copy_state(photos: Photos, person: str, relative: str, sha1: str) -> tuple[bool, bool, bool]:
    parts = third_copy_parts(photos, person, relative)
    with third_copy_folder(photos, parts) as folder:
        at_name = entry_at(parts[-1], folder) is not None
        try:
            private = os.open(third_claim_name(sha1, parts[-1]), NO_FOLLOW_FOLDER, dir_fd=folder)
        except FileNotFoundError:
            return at_name, False, False
        except OSError:
            return at_name, True, False
        try:
            found = set(os.listdir(private))
            return at_name, bool(found - {CLAIMED_SIDECAR}), CLAIMED_SIDECAR in found
        finally:
            os.close(private)


def restore_third_copy(photos: Photos, person: str, relative: str, sha1: str) -> bool:
    parts = third_copy_parts(photos, person, relative)
    with third_copy_folder(photos, parts) as folder, private_folder(folder, third_claim_name(sha1, parts[-1]), create=False) as private:
        if private is None:
            return True
        for claim, name in ((CLAIMED, parts[-1]), (CLAIMED_SIDECAR, parts[-1] + SIDECAR_SUFFIX)):
            if entry_at(claim, private) is not None and entry_at(name, folder) is None:
                put_claim_back(private, claim, folder, name)
        return entry_at(CLAIMED, private) is None and entry_at(CLAIMED_SIDECAR, private) is None


def claim_third_copy(photos: Photos, person: str, relative: str, sha1: str, size: int) -> os.stat_result | None:
    parts = third_copy_parts(photos, person, relative)
    name = parts[-1]
    try:
        with third_copy_folder(photos, parts) as folder, private_folder(folder, third_claim_name(sha1, name), create=True) as private:
            assert private is not None
            if entry_at(CLAIMED, private) is None:
                seen = entry_at(name, folder)
                if seen is None:
                    return None
                if not plain_file(seen):
                    raise NotAThirdCopy("the copy is not a plain, single-linked file")
                rename_no_replace(name, CLAIMED, folder, private)
                moved = entry_at(CLAIMED, private)
                if moved is None or not os.path.samestat(moved, seen):
                    if moved is not None:
                        put_claim_back(private, CLAIMED, folder, name)
                    raise NotAThirdCopy("the copy changed while it was being claimed")
            claimed = entry_at(CLAIMED, private)
            assert claimed is not None
            try:
                return checked_third_copy(CLAIMED, private, claimed, sha1, size)
            except (NotAThirdCopy, OSError):
                put_claim_back(private, CLAIMED, folder, name)
                raise
    except NotALosingCopy as error:
        raise NotAThirdCopy(str(error)) from None


def drop_third_copy(photos: Photos, person: str, relative: str, sha1: str, claimed: os.stat_result | None, with_sidecar: bool) -> bool:
    parts = third_copy_parts(photos, person, relative)
    name = parts[-1]
    try:
        with third_copy_folder(photos, parts) as folder, private_folder(folder, third_claim_name(sha1, name), create=claimed is None) as private:
            if private is None:
                raise NotAThirdCopy("the copy was not claimed")
            found = entry_at(CLAIMED, private)
            if claimed is None:
                if found is not None or entry_at(name, folder) is not None:
                    raise NotAThirdCopy("the copy is still there, so it has to be claimed and checked first")
                if with_sidecar:
                    drop_losing_sidecar(folder, name, private)
                return False
            if (found is None or not plain_file(found) or not os.path.samestat(found, claimed) or found.st_size != claimed.st_size
                    or found.st_mtime_ns != claimed.st_mtime_ns or found.st_ctime_ns != claimed.st_ctime_ns):
                put_claim_back(private, CLAIMED, folder, name)
                raise NotAThirdCopy("the claimed copy is not the one that was checked")
            unlink_claimed(private, CLAIMED, claimed)
            if with_sidecar and entry_at(name, folder) is None:
                drop_losing_sidecar(folder, name, private)
            return True
    except NotALosingCopy as error:
        raise NotAThirdCopy(str(error)) from None


def inbox_parts(photos: Photos, path: Path) -> tuple[str, ...]:
    if not path.is_absolute() or not path.is_relative_to(photos.root):
        raise OutsideRoot("not a place inside the inbox")
    parts = path.relative_to(photos.root).parts
    if parts[:1] != (INBOX,) or any(part in {".", ".."} for part in parts):
        raise OutsideRoot("not a place inside the inbox")
    return parts


def inbox_child(name: str, folder: int, create: bool) -> int:
    if create:
        with contextlib.suppress(FileExistsError):
            os.mkdir(name, dir_fd=folder)
    try:
        return os.open(name, NO_FOLLOW_FOLDER, dir_fd=folder)
    except NotADirectoryError as error:
        raise LinkRefused("a link or a file is on the way into the inbox") from error
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise LinkRefused("a link is on the way into the inbox") from error
        raise


@contextlib.contextmanager
def inbox_subfolder(folder: int, parts: Sequence[str], create: bool) -> Iterator[int]:
    fds: list[int] = []
    try:
        for part in parts:
            fds.append(inbox_child(part, fds[-1] if fds else folder, create))
        yield fds[-1] if fds else folder
    finally:
        for fd in reversed(fds):
            os.close(fd)


@contextlib.contextmanager
def inbox_folder(photos: Photos, path: Path, create: bool) -> Iterator[int]:
    parts = inbox_parts(photos, path)
    if create:
        photos.root.mkdir(parents=True, exist_ok=True)
    root = os.open(photos.root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with inbox_subfolder(root, parts, create) as folder:
            yield folder
    finally:
        os.close(root)


def plain_file(found: os.stat_result) -> bool:
    return stat.S_ISREG(found.st_mode) and found.st_nlink == 1


def open_entry(name: str, folder: int, flags: int, mode: int = 0o666) -> int:
    try:
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, mode, dir_fd=folder)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise LinkRefused("a link is where a file in the inbox should be") from error
        raise


def open_inbox_file(photos: Photos, path: Path) -> BinaryIO:
    with inbox_folder(photos, path.parent, create=False) as folder:
        fd = open_entry(path.name, folder, os.O_RDONLY)
    if not plain_file(os.fstat(fd)):
        os.close(fd)
        raise LinkRefused("not a plain file in the inbox")
    return os.fdopen(fd, "rb")


class LibraryUnavailable(OSError):
    pass


GOOGLE_ONLY_FOLDERS: Final = (("google-only",),)
BACKFILL_FOLDERS: Final = (("google-only",), ("originals", "immich"))


def open_library_file(photos: Photos, person: str, relative: str, folders: tuple[tuple[str, ...], ...] = GOOGLE_ONLY_FOLDERS) -> BinaryIO:
    parts = library_parts(photos, person, relative, folders)
    with contextlib.ExitStack() as stack:
        try:
            folder = stack.enter_context(pinned_folder(photos, parts[:-1]))
        except FileNotFoundError as error:
            raise LibraryUnavailable(errno.ENOENT, "a folder on the way to the file is not there") from error
        fd = open_entry(parts[-1], folder, os.O_RDONLY)
    if not plain_file(os.fstat(fd)):
        os.close(fd)
        raise LinkRefused("not a plain file in the person's library")
    return os.fdopen(fd, "rb")


def inbox_chunks(photos: Photos, path: Path) -> Iterator[bytes]:
    with open_inbox_file(photos, path) as handle:
        while chunk := handle.read(CHUNK):
            yield chunk


def inbox_sha1(photos: Photos, path: Path) -> str:
    digest = hashlib.sha1(usedforsecurity=False)  # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
    for chunk in inbox_chunks(photos, path):
        digest.update(chunk)
    return digest.hexdigest()


@contextlib.contextmanager
def pinned_path(path: Path) -> Iterator[int]:
    top = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        with inbox_subfolder(top, Path(os.path.abspath(path)).parts[1:], create=False) as folder:
            yield folder
    finally:
        os.close(top)


def open_plain_file(path: Path) -> BinaryIO:
    spelled = Path(os.path.abspath(path))
    with pinned_path(spelled.parent) as folder:
        fd = open_entry(spelled.name, folder, os.O_RDONLY)
    if not plain_file(os.fstat(fd)):
        os.close(fd)
        raise LinkRefused("not a plain file")
    return os.fdopen(fd, "rb")


def open_import_part(photos: Photos, path: Path) -> BinaryIO:
    inbox = photos.root / INBOX
    spelled = Path(os.path.abspath(path))
    if spelled.is_relative_to(inbox):
        return open_inbox_file(photos, spelled)
    return open_plain_file(spelled)


def plain_sha1(path: Path) -> str:
    digest = hashlib.sha1(usedforsecurity=False)  # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
    with open_plain_file(path) as handle:
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def plain_entries(folder: str, names: Iterable[str]) -> list[str]:
    found = []
    for name in names:
        try:
            if plain_file(os.lstat(os.path.join(folder, name))):
                found.append(name)
        except FileNotFoundError:
            continue
    return sorted(found)


def open_inbox_entry(name: str, folder: int, size: int) -> BinaryIO | None:
    found = entry_at(name, folder)
    if found is not None:
        if not plain_file(found):
            raise LinkRefused("something other than a plain file is where a file in the inbox goes")
        if found.st_size == size:
            return None
    fd = open_entry(name, folder, os.O_WRONLY | os.O_CREAT)
    if not plain_file(os.fstat(fd)):
        os.close(fd)
        raise LinkRefused("something other than a plain file is where a file in the inbox goes")
    os.ftruncate(fd, 0)
    return os.fdopen(fd, "wb")


def inbox_marker_set(name: str, folder: int) -> bool:
    found = entry_at(name, folder)
    if found is None:
        return False
    if not plain_file(found):
        raise LinkRefused("something other than a plain file is where a marker in the inbox goes")
    return True


def set_inbox_marker(name: str, folder: int) -> None:
    with os.fdopen(open_entry(name, folder, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "wb") as out:
        out.write(b"done")


def write_inbox_once(photos: Photos, destination: Path, chunks: Iterable[bytes], sha1: str | None = None, durable: bool = True) -> str:
    digest = hashlib.sha1(usedforsecurity=False)  # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
    with inbox_folder(photos, destination.parent, create=True) as folder:
        temp = f".write-once-{secrets.token_hex(8)}"
        try:
            with os.fdopen(open_entry(temp, folder, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
                for chunk in chunks:
                    digest.update(chunk)
                    out.write(chunk)
                out.flush()
                if durable:
                    os.fsync(out.fileno())
            if sha1 is not None and digest.hexdigest() != sha1:
                raise ChangedWhileCopied("the file changed while it was copied")
            if entry_at(destination.name, folder) is not None:
                raise AlreadyExists(destination.name)
            try:
                os.link(temp, destination.name, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False)
            except FileExistsError as error:
                raise AlreadyExists(destination.name) from error
            except OSError:
                copy_entry(temp, destination.name, folder)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=folder)
    return digest.hexdigest()


def write_held(photos: Photos, person: str, export: str, name: str, chunks: Iterable[bytes], sha1: str) -> Path:
    if not HELD_FILE.match(name):
        raise OutsideRoot("not a held file name")
    target = photos.held(person, export) / name
    try:
        write_inbox_once(photos, target, chunks, sha1)
    except AlreadyExists:
        if inbox_sha1(photos, target) != sha1:
            raise
    return target


def scratch_file(photos: Photos, person: str, export: str, name: str) -> Path:
    if not SCRATCH_FILE.match(name) or name.startswith("."):
        raise OutsideRoot("not a scratch file name")
    return photos.scratch(person, export) / name


def sweep_scratch(photos: Photos, person: str, export: str) -> int:
    folder = photos.scratch(person, export)
    try:
        with inbox_folder(photos, folder.parent, create=False) as parent:
            try:
                scratch = inbox_child(SCRATCH, parent, False)
            except FileNotFoundError:
                return 0
            swept = 0
            try:
                for name in sorted(os.listdir(scratch)):
                    found = entry_at(name, scratch)
                    if not SCRATCH_FILE.match(name) or found is None or not plain_file(found):
                        continue
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(name, dir_fd=scratch)
                        swept += 1
            finally:
                os.close(scratch)
            with contextlib.suppress(OSError):
                os.rmdir(SCRATCH, dir_fd=parent)
            return swept
    except FileNotFoundError:
        return 0


def copy_entry(source: str, target: str, folder: int) -> None:
    try:
        out = open_entry(target, folder, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError as error:
        raise AlreadyExists(target) from error
    try:
        origin = open_entry(source, folder, os.O_RDONLY)
        try:
            copy_fd(origin, out)
        finally:
            os.close(origin)
    except BaseException:
        os.close(out)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(target, dir_fd=folder)
        raise
    os.close(out)


@contextlib.contextmanager
def pinned_inbox_files(photos: Photos, sources: Iterable[Path]) -> Iterator[dict[Path, Path]]:
    with contextlib.ExitStack() as stack:
        pinned: dict[Path, Path] = {}
        for source in sources:
            try:
                handle = stack.enter_context(open_inbox_file(photos, source))
            except (OutsideRoot, FileNotFoundError):
                continue
            pinned[source] = OPEN_FILES / str(handle.fileno())
        yield pinned


def pinned_fds(names: Iterable[Path]) -> tuple[int, ...]:
    return tuple(int(name.name) for name in names if name.parent == OPEN_FILES and name.name.isdigit())


def inbox_files(photos: Photos, folder: Path, suffix: str) -> list[Path]:
    found: list[Path] = []
    try:
        with inbox_folder(photos, folder, create=False) as top:
            walk_inbox(top, folder, suffix, found)
    except FileNotFoundError:
        return []
    return sorted(found)


def walk_inbox(folder: int, spelled: Path, suffix: str, found: list[Path]) -> None:
    with os.scandir(folder) as listing:
        entries = sorted(listing, key=lambda entry: entry.name)
    for entry in entries:
        try:
            seen = entry.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(seen.st_mode):
            try:
                child = inbox_child(entry.name, folder, False)
            except FileNotFoundError:
                continue
            try:
                walk_inbox(child, spelled / entry.name, suffix, found)
            finally:
                os.close(child)
        elif entry.name.endswith(suffix) and plain_file(seen):
            found.append(spelled / entry.name)


def make_inbox_folder(name: str, folder: int, spelled: Path) -> bool:
    try:
        os.mkdir(name, dir_fd=folder)
    except FileExistsError:
        return False
    except OSError as error:
        error.filename = str(spelled)
        raise
    return True


def open_made_folder(name: str, folder: int, spelled: Path) -> int:
    found = os.stat(name, dir_fd=folder, follow_symlinks=False)
    if stat.S_ISLNK(found.st_mode):
        raise LinkRefused("a link is on the way into the inbox")
    if not stat.S_ISDIR(found.st_mode):
        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(spelled))
    try:
        return os.open(name, NO_FOLLOW_FOLDER, dir_fd=folder)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise LinkRefused("a link is on the way into the inbox") from error
        raise


def share_open_folder(folder: int) -> None:
    found = os.fstat(folder)
    if found.st_uid != os.geteuid():
        return
    if found.st_gid != os.getegid():
        os.fchown(folder, -1, os.getegid())
    if stat.S_IMODE(os.fstat(folder).st_mode) != SHARED_FOLDER_MODE:
        os.fchmod(folder, SHARED_FOLDER_MODE)  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions -- the configured shared inbox group needs rwx, others get nothing


def taken(spelled: Path) -> FileExistsError:
    return FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(spelled))


@dataclass(frozen=True)
class MadeFolder:
    parent: int
    name: str
    identity: tuple[int, int]


def identity_of(found: os.stat_result) -> tuple[int, int]:
    return found.st_dev, found.st_ino


def make_inbox_tree(photos: Photos, path: Path, fresh: bool = False) -> None:
    parts = inbox_parts(photos, path)
    made: list[MadeFolder] = []
    with contextlib.ExitStack() as stack:
        root = os.open(photos.root, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, root)
        held = [root]
        try:
            spelled = photos.root
            for index, part in enumerate(parts):
                spelled = spelled / part
                parent, shared_top = held[-1], index == 0
                if entry_at(part, parent) is None:
                    new = make_inbox_folder(part, parent, spelled)
                    if not new and not shared_top:
                        raise taken(spelled)
                elif fresh and not shared_top:
                    raise taken(spelled)
                else:
                    new = False
                folder = open_made_folder(part, parent, spelled)
                stack.callback(os.close, folder)
                held.append(folder)
                if new:
                    if os.listdir(folder):
                        raise taken(spelled)
                    made.append(MadeFolder(parent, part, identity_of(os.fstat(folder))))
                    share_open_folder(folder)
            still_held(root, parts, held[1:], spelled)
        except BaseException:
            remove_made(made)
            raise


def still_held(root: int, parts: Sequence[str], held: list[int], spelled: Path) -> None:
    current = root
    for part, folder in zip(parts, held, strict=True):
        seen = entry_at(part, current)
        if seen is None or stat.S_ISLNK(seen.st_mode) or identity_of(seen) != identity_of(os.fstat(folder)):
            raise taken(spelled)
        current = folder


def remove_made(made: list[MadeFolder]) -> None:
    for folder in reversed(made):
        with contextlib.suppress(OSError):
            name = name_of(folder)
            if name is not None:
                os.rmdir(name, dir_fd=folder.parent)


def name_of(folder: MadeFolder) -> str | None:
    seen = entry_at(folder.name, folder.parent)
    if seen is not None and stat.S_ISDIR(seen.st_mode) and identity_of(seen) == folder.identity:
        return folder.name
    with os.scandir(folder.parent) as listing:
        for entry in listing:
            found = entry.stat(follow_symlinks=False)
            if stat.S_ISDIR(found.st_mode) and identity_of(found) == folder.identity:
                return entry.name
    return None


class NotAPartZip(ValueError):
    pass


class NotAHeldCopy(ValueError):
    pass


class NotAReviewHold(ValueError):
    pass


Identity = tuple[int, int, int, int, int]
PART_ZIP_SUFFIX = ".zip"


def file_identity(found: os.stat_result) -> Identity:
    return found.st_dev, found.st_ino, found.st_size, found.st_mtime_ns, found.st_ctime_ns


def part_zip_path(photos: Photos, person: str, export: str, filename: str) -> Path:
    if not filename.endswith(PART_ZIP_SUFFIX) or "/" in filename or "\0" in filename:
        raise NotAPartZip("not a part's zip")
    return photos.in_the_inbox(photos.person_part(person), photos.name_part(export)) / photos.name_part(filename)


def held_copy_path(photos: Photos, person: str, export: str, name: str) -> Path:
    if not HELD_FILE.match(name):
        raise NotAHeldCopy("not a held file name")
    return photos.held(person, export) / name


def held_copy_at(photos: Photos, relative: str, export: str) -> Path:
    parts = relative.split("/")
    if len(parts) != 5 or parts[0] != INBOX or parts[2] != HELD_STORE or parts[3] != export:
        raise NotAHeldCopy("not a held copy of this export")
    return held_copy_path(photos, parts[1], export, parts[4])


def review_hold_path(photos: Photos, person: str, export: str, name: str) -> Path:
    if not 0 < len(name.encode()) <= 255 or "/" in name or "\0" in name or name.startswith("."):
        raise NotAReviewHold("not a review hold file name")
    return photos.review_hold(person, export) / name


def review_hold_at(photos: Photos, relative: str, export: str) -> Path:
    parts = relative.split("/")
    if len(parts) != 5 or parts[0] != INBOX or parts[2] != REVIEW_STORE or parts[3] != export:
        raise NotAReviewHold("not a review hold of this export")
    return review_hold_path(photos, parts[1], export, parts[4])


def fingerprint(handle: BinaryIO) -> tuple[str, Identity]:
    digest = hashlib.sha1(usedforsecurity=False)  # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
    while chunk := handle.read(CHUNK):
        digest.update(chunk)
    return digest.hexdigest(), file_identity(os.fstat(handle.fileno()))


def inbox_fingerprint(photos: Photos, path: Path) -> tuple[str, Identity]:
    with open_inbox_file(photos, path) as handle:
        return fingerprint(handle)


def plain_fingerprint(path: Path) -> tuple[str, Identity]:
    with open_plain_file(path) as handle:
        return fingerprint(handle)


def plain_identity(folder: int, name: str) -> Identity | None:
    found = entry_at(name, folder)
    return None if found is None or not plain_file(found) else file_identity(found)


FREEING_CLAIM = ".freeing-"


def freeing_claim(name: str) -> str:
    return f"{FREEING_CLAIM}{hashlib.sha256(name.encode()).hexdigest()[:16]}"


def same_file(found: os.stat_result, expected: Identity) -> bool:
    return plain_file(found) and file_identity(found)[:4] == expected[:4]


def claim_left(folder: int, name: str) -> bool:
    try:
        with private_folder(folder, freeing_claim(name), create=False) as private:
            return private is not None and entry_at(CLAIMED, private) is not None
    except (NotALosingCopy, OSError):
        return True


def inbox_entry_absent(photos: Photos, path: Path) -> bool:
    with inbox_folder(photos, path.parent, create=False) as folder:
        return entry_at(path.name, folder) is None and not claim_left(folder, path.name)


def claims_left_in(photos: Photos, folder: Path) -> bool:
    with inbox_folder(photos, folder, create=False) as opened:
        return any(name.startswith(FREEING_CLAIM) for name in os.listdir(opened))


def put_back_claimed(photos: Photos, path: Path) -> bool:
    with inbox_folder(photos, path.parent, create=False) as folder:
        try:
            with private_folder(folder, freeing_claim(path.name), create=False) as private:
                if private is None or entry_at(CLAIMED, private) is None:
                    return False
                put_claim_back(private, CLAIMED, folder, path.name)
                return entry_at(CLAIMED, private) is None
        except NotALosingCopy:
            return False


def inbox_identity(photos: Photos, path: Path) -> Identity | None:
    with inbox_folder(photos, path.parent, create=False) as folder:
        return plain_identity(folder, path.name)


def library_identity(path: Path) -> Identity | None:
    spelled = Path(os.path.abspath(path))
    with pinned_path(spelled.parent) as folder:
        return plain_identity(folder, spelled.name)


def remove_checked(photos: Photos, path: Path, expected: Identity, refused: type[ValueError]) -> int | None:
    if photos.removable(path) != path:
        raise refused("a link is on the way to the file")
    with inbox_folder(photos, path.parent, create=False) as folder:
        try:
            with private_folder(folder, freeing_claim(path.name), create=True) as private:
                assert private is not None
                if entry_at(CLAIMED, private) is not None:
                    put_claim_back(private, CLAIMED, folder, path.name)
                    raise refused("a file claimed before was put back first")
                found = entry_at(path.name, folder)
                if found is None:
                    return None
                if not plain_file(found) or file_identity(found) != expected:
                    raise refused("the file changed since it was checked")
                try:
                    rename_no_replace(path.name, CLAIMED, folder, private)
                except (OSError, NotALosingCopy) as error:
                    raise refused("the file could not be claimed") from error
                claimed = entry_at(CLAIMED, private)
                if claimed is None or not same_file(claimed, expected):
                    put_claim_back(private, CLAIMED, folder, path.name)
                    raise refused("another file was claimed in its place")
                os.unlink(CLAIMED, dir_fd=private)
                removed = claimed.st_size
        except (NotALosingCopy, KeeperBusy) as error:
            raise refused("the claim folder is not usable") from error
        if entry_at(path.name, folder) is not None or claim_left(folder, path.name):
            raise refused("another file took its name after it was claimed")
        return removed


def remove_part_zip(photos: Photos, person: str, export: str, filename: str, expected: Identity) -> int | None:
    return remove_checked(photos, part_zip_path(photos, person, export, filename), expected, NotAPartZip)


def remove_held_copy(photos: Photos, person: str, export: str, name: str, expected: Identity) -> int | None:
    return remove_checked(photos, held_copy_path(photos, person, export, name), expected, NotAHeldCopy)


def remove_review_hold(photos: Photos, person: str, export: str, name: str, expected: Identity) -> int | None:
    return remove_checked(photos, review_hold_path(photos, person, export, name), expected, NotAReviewHold)


class PlacementRefused(LinkRefused):
    pass


@contextlib.contextmanager
def placement_folder(photos: Photos, person: str, export: str, create: bool) -> Iterator[int | None]:
    with inbox_folder(photos, photos.placements(person, export).parent, create=create) as parent:
        if create:
            with contextlib.suppress(FileExistsError):
                os.mkdir(PLACEMENTS, PRIVATE_MODE, dir_fd=parent)
        try:
            private = os.open(PLACEMENTS, NO_FOLLOW_FOLDER, dir_fd=parent)
        except FileNotFoundError:
            yield None
            return
        except OSError as error:
            raise PlacementRefused("the placement folder is a link or not a folder") from error
        found = os.fstat(private)
        if found.st_uid != os.getuid() or found.st_mode & 0o077:
            os.close(private)
            raise PlacementRefused("the placement folder is not Darkroom's")
        try:
            yield private
        finally:
            os.close(private)
            with contextlib.suppress(OSError):
                os.rmdir(PLACEMENTS, dir_fd=parent)


def write_all(fd: int, chunk: bytes) -> None:
    view = memoryview(chunk)
    while view:
        view = view[os.write(fd, view):]


def own_copy_at(folder: int, name: str, fd: int) -> bool:
    found = entry_at(name, folder)
    return found is not None and plain_file(found) and os.path.samestat(found, os.fstat(fd))


class StagedPlacement:
    def __init__(self, folder: int, name: str, fd: int, sha1: str) -> None:
        self.folder, self.name, self.fd, self.sha1 = folder, name, fd, sha1
        self.published = False

    def chunks(self) -> Iterator[bytes]:
        offset = 0
        while chunk := os.pread(self.fd, CHUNK, offset):
            offset += len(chunk)
            yield chunk

    def publish(self, destination: Path) -> str:
        if self.published:
            raise AlreadyExists(destination.name)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with pinned_path(destination.parent) as folder:
            if entry_at(destination.name, folder) is not None:
                raise AlreadyExists(destination.name)
            if not own_copy_at(self.folder, self.name, self.fd):
                raise ChangedWhileCopied("the copy made ahead is not the one Darkroom wrote")
            try:
                rename_no_replace(self.name, destination.name, self.folder, folder)
            except FileExistsError as error:
                raise AlreadyExists(destination.name) from error
            except NotALosingCopy as error:
                raise ChangedWhileCopied("the copy made ahead changed while it was moved into place") from error
            except OSError as error:
                monitoring.log(COPIED_UNDER_THE_LOCK, reason=errno.errorcode.get(error.errno or 0, "unknown"))
                return write_once(destination, self.chunks())
            self.published = True
            self.verify_published(folder, destination.name)
        return self.sha1

    def verify_published(self, folder: int, name: str) -> None:
        held = os.fstat(self.fd)
        if not plain_file(held):
            raise ChangedWhileCopied("the placed copy is hard-linked elsewhere")
        found = entry_at(name, folder)
        if found is None or not stat.S_ISREG(found.st_mode) or not os.path.samestat(found, held):
            raise ChangedWhileCopied("another file took the copy's place while it was moved")
        try:
            placed = open_entry(name, folder, os.O_RDONLY)
        except (OSError, LinkRefused) as error:
            raise ChangedWhileCopied("the placed copy could not be opened") from error
        try:
            if not stat.S_ISREG(os.fstat(placed).st_mode) or fd_sha1(placed) != self.sha1:
                raise ChangedWhileCopied("the placed file is not the bytes Darkroom copied")
        finally:
            os.close(placed)


def drop_own_copy(folder: int, name: str, fd: int) -> None:
    if own_copy_at(folder, name, fd):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name, dir_fd=folder)


@contextlib.contextmanager
def staged_placement(photos: Photos, person: str, export: str, chunks: Iterable[bytes], sha1: str) -> Iterator[StagedPlacement]:
    with placement_folder(photos, person, export, create=True) as private:
        if private is None:
            raise PlacementRefused("the placement folder could not be made")
        name = f"{secrets.token_hex(8)}.copy"
        fd = open_entry(name, private, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        staged = StagedPlacement(private, name, fd, sha1)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            digest = hashlib.sha1(usedforsecurity=False)  # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
            for chunk in chunks:
                digest.update(chunk)
                write_all(fd, chunk)
            os.fsync(fd)
            if digest.hexdigest() != sha1:
                raise ChangedWhileCopied("the file changed while it was copied")
            yield staged
        finally:
            try:
                if not staged.published:
                    drop_own_copy(private, name, fd)
            finally:
                os.close(fd)


def drop_stray_copy(folder: int, name: str, found: os.stat_result) -> bool:
    try:
        fd = open_entry(name, folder, os.O_RDONLY)
    except (FileNotFoundError, LinkRefused):
        return False
    try:
        if not os.path.samestat(os.fstat(fd), found) or not plain_file(os.fstat(fd)):
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        if not own_copy_at(folder, name, fd):
            return False
        os.unlink(name, dir_fd=folder)
        return True
    finally:
        os.close(fd)


def sweep_placements(photos: Photos, person: str, export: str) -> int:
    try:
        with placement_folder(photos, person, export, create=False) as private:
            if private is None:
                return 0
            swept = 0
            for name in sorted(os.listdir(private)):
                found = entry_at(name, private)
                if PLACEMENT_FILE.match(name) and found is not None and plain_file(found) and found.st_uid == os.getuid():
                    swept += drop_stray_copy(private, name, found)
            return swept
    except (FileNotFoundError, OutsideRoot):
        return 0


def open_catalogue_scratch(data_dir: Path, slug: str) -> Path:
    if not SLUG.fullmatch(slug):
        raise OutsideRoot("not a person's folder name")
    base = data_dir / "catalogue"
    root = base / slug
    for folder in (base, root):
        if folder.is_symlink():
            raise OSError("the catalogue scratch folder is a link")
    root.mkdir(parents=True, exist_ok=True)
    if not root.is_dir():
        raise OSError("the catalogue scratch folder is not a folder")
    return root


def clear_catalogue_scratch(data_dir: Path, slug: str) -> None:
    if not SLUG.fullmatch(slug):
        raise OutsideRoot("not a person's folder name")
    base = data_dir / "catalogue"
    if base.is_symlink() or not base.is_dir():
        return
    root = base / slug
    if root.is_symlink() or not root.is_dir():
        return
    for folder in root.iterdir():
        if folder.is_symlink() or not folder.is_dir():
            continue
        for entry in folder.iterdir():
            if entry.is_file() and not entry.is_symlink():
                entry.unlink()
        with contextlib.suppress(OSError):
            folder.rmdir()

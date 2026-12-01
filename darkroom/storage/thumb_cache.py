from __future__ import annotations

import contextlib
import errno
import os
import re
import secrets
import stat
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from uuid import UUID

FOLDER = ("cache", "transfer-thumbs")
CAP = 256 * 1024 * 1024
LARGEST = 4 * 1024 * 1024
SWEEP_EVERY = 32
KEEP_FRACTION = 0.9
STALE_PART = 3600
PART = ".part-"
SHA1 = re.compile(r"[a-f0-9]{40}")
PERSON = re.compile(r"[1-9][0-9]{0,17}")
CACHE_NAME = re.compile(r"(?P<asset>[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})-[a-f0-9]{40}\.jpg")
PART_NAME = re.compile(r"\.part-[a-f0-9]{16}")
JPEG_START = b"\xff\xd8\xff"
JPEG_END = b"\xff\xd9"
NO_FOLLOW_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class NotACacheFolder(Exception):
    pass


def canonical(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def cache_name(name: str) -> bool:
    found = CACHE_NAME.fullmatch(name)
    return found is not None and canonical(found.group("asset"))


def open_below(name: str, parent: int, create: bool) -> int:
    if create:
        with contextlib.suppress(FileExistsError):
            os.mkdir(name, 0o700, dir_fd=parent)
    try:
        return os.open(name, NO_FOLLOW_FOLDER, dir_fd=parent)
    except NotADirectoryError as error:
        raise NotACacheFolder("a file or a link is on the way to the thumbnail cache") from error
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise NotACacheFolder("a link is on the way to the thumbnail cache") from error
        raise


@contextlib.contextmanager
def pinned(data_dir: Path, parts: tuple[str, ...], create: bool) -> Iterator[int]:
    fds = [os.open(data_dir, os.O_RDONLY | os.O_DIRECTORY)]
    try:
        for part in parts:
            fds.append(open_below(part, fds[-1], create))
        yield fds[-1]
    finally:
        for fd in reversed(fds):
            with contextlib.suppress(OSError):
                os.close(fd)


def remove_cache_file(folder: int, name: str, expected: os.stat_result | None = None) -> bool:
    if not cache_name(name) and not PART_NAME.fullmatch(name):
        return False
    try:
        found = os.stat(name, dir_fd=folder, follow_symlinks=False)
    except OSError:
        return False
    if not stat.S_ISREG(found.st_mode) or found.st_nlink != 1:
        return False
    if expected is not None and not os.path.samestat(found, expected):
        return False
    try:
        os.unlink(name, dir_fd=folder)
    except OSError:
        return False
    return True


class ThumbCache:
    def __init__(self, data_dir: Path, cap: int = CAP, sweep_every: int = SWEEP_EVERY) -> None:
        self.data_dir = data_dir
        self.root = data_dir.joinpath(*FOLDER)
        self.cap = cap
        self.sweep_every = sweep_every
        self.written = 0
        self.lock = threading.Lock()
        self.sweeping = threading.Lock()

    def person_part(self, person_id: int) -> str | None:
        if type(person_id) is not int or person_id <= 0:
            return None
        return str(person_id)

    def name_of(self, person_id: int, asset_id: str, sha1: str) -> tuple[str, str] | None:
        part = self.person_part(person_id)
        if part is None or not canonical(asset_id) or not isinstance(sha1, str) or not SHA1.fullmatch(sha1):
            return None
        return part, f"{asset_id}-{sha1}.jpg"

    def path_of(self, person_id: int, asset_id: str, sha1: str) -> Path | None:
        found = self.name_of(person_id, asset_id, sha1)
        if found is None:
            return None
        return self.root / found[0] / found[1]

    def read(self, person_id: int, asset_id: str, sha1: str, valid: Callable[[bytes], bool]) -> bytes | None:
        found = self.name_of(person_id, asset_id, sha1)
        if found is None:
            return None
        part, name = found
        try:
            with pinned(self.data_dir, (*FOLDER, part), create=False) as folder:
                return self.read_in(folder, name, valid)
        except (OSError, NotACacheFolder):
            return None

    def read_in(self, folder: int, name: str, valid: Callable[[bytes], bool]) -> bytes | None:
        try:
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        except OSError:
            return None
        try:
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
                return None
            with os.fdopen(descriptor, "rb", closefd=False) as handle:
                data = handle.read(LARGEST + 1)
            intact = len(data) <= LARGEST and data.startswith(JPEG_START) and data.endswith(JPEG_END) and valid(data)
            if intact:
                with contextlib.suppress(OSError):
                    os.utime(descriptor)
        except OSError:
            return None
        finally:
            os.close(descriptor)
        if not intact:
            remove_cache_file(folder, name, opened)
            return None
        return data

    def write(self, person_id: int, asset_id: str, sha1: str, data: bytes) -> bool:
        found = self.name_of(person_id, asset_id, sha1)
        if found is None or not data or len(data) > LARGEST:
            return False
        part, name = found
        try:
            with pinned(self.data_dir, (*FOLDER, part), create=True) as folder:
                if not self.write_in(folder, asset_id, name, data):
                    return False
        except (OSError, NotACacheFolder):
            return False
        with self.lock:
            self.written += 1
            due = self.written >= self.sweep_every
            if due:
                self.written = 0
        if due:
            self.sweep()
        return True

    def write_in(self, folder: int, asset_id: str, name: str, data: bytes) -> bool:
        temp = f"{PART}{secrets.token_hex(8)}"
        try:
            descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder)
        except OSError:
            return False
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.rename(temp, name, src_dir_fd=folder, dst_dir_fd=folder)
        except OSError:
            remove_cache_file(folder, temp)
            return False
        self.forget_other_versions(folder, asset_id, name)
        return True

    def forget_other_versions(self, folder: int, asset_id: str, kept: str) -> None:
        try:
            names = os.listdir(folder)
        except OSError:
            return
        older = [other for other in names if other != kept and other.startswith(f"{asset_id}-") and cache_name(other)]
        for other in older:
            remove_cache_file(folder, other)

    def sweep(self) -> None:
        if not self.sweeping.acquire(blocking=False):
            return
        try:
            self.evict()
        except (OSError, NotACacheFolder):
            pass
        finally:
            self.sweeping.release()

    def evict(self) -> None:
        with contextlib.ExitStack() as stack:
            try:
                top = stack.enter_context(pinned(self.data_dir, FOLDER, create=False))
                people = [name for name in os.listdir(top) if PERSON.fullmatch(name)]
            except (OSError, NotACacheFolder):
                return
            now = time.time()
            folders: list[int] = []
            stale: list[tuple[int, str]] = []
            kept: list[tuple[float, int, int, str]] = []
            for person in sorted(people):
                try:
                    folder = open_below(person, top, False)
                except (OSError, NotACacheFolder):
                    continue
                stack.callback(os.close, folder)
                folders.append(folder)
                try:
                    names = os.listdir(folder)
                except OSError:
                    continue
                for name in names:
                    is_part = PART_NAME.fullmatch(name) is not None
                    if not is_part and not cache_name(name):
                        continue
                    try:
                        state = os.stat(name, dir_fd=folder, follow_symlinks=False)
                    except OSError:
                        continue
                    if not stat.S_ISREG(state.st_mode) or state.st_nlink != 1:
                        continue
                    if is_part:
                        if now - state.st_mtime > STALE_PART:
                            stale.append((folder, name))
                    else:
                        kept.append((state.st_mtime, state.st_size, folder, name))
            for folder, name in stale:
                remove_cache_file(folder, name)
            total = sum(size for _, size, _, _ in kept)
            if total <= self.cap:
                return
            goal = self.cap * KEEP_FRACTION
            doomed: list[tuple[int, str]] = []
            for _, size, folder, name in sorted(kept, key=lambda item: (item[0], item[3])):
                if total <= goal:
                    break
                doomed.append((folder, name))
                total -= size
            for folder, name in doomed:
                remove_cache_file(folder, name)

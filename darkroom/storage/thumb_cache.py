from __future__ import annotations

import contextlib
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable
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
JPEG_START = b"\xff\xd8\xff"
JPEG_END = b"\xff\xd9"


def canonical(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


class ThumbCache:
    def __init__(self, data_dir: Path, cap: int = CAP, sweep_every: int = SWEEP_EVERY) -> None:
        self.root = data_dir.joinpath(*FOLDER)
        self.cap = cap
        self.sweep_every = sweep_every
        self.written = 0
        self.lock = threading.Lock()
        self.sweeping = threading.Lock()

    def folder_of(self, person_id: int) -> Path | None:
        if type(person_id) is not int or person_id <= 0:
            return None
        return self.root / str(person_id)

    def path_of(self, person_id: int, asset_id: str, sha1: str) -> Path | None:
        folder = self.folder_of(person_id)
        if folder is None or not canonical(asset_id) or not isinstance(sha1, str) or not SHA1.fullmatch(sha1):
            return None
        return folder / f"{asset_id}-{sha1}.jpg"

    def read(self, person_id: int, asset_id: str, sha1: str, valid: Callable[[bytes], bool]) -> bytes | None:
        path = self.path_of(person_id, asset_id, sha1)
        if path is None:
            return None
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return None
        try:
            with os.fdopen(descriptor, "rb") as handle:
                data = handle.read(LARGEST + 1)
        except OSError:
            return None
        if len(data) > LARGEST or not data.startswith(JPEG_START) or not data.endswith(JPEG_END) or not valid(data):
            self.discard(path)
            return None
        with contextlib.suppress(OSError):
            os.utime(path)
        return data

    def discard(self, path: Path) -> None:
        with contextlib.suppress(OSError):
            path.unlink()

    def write(self, person_id: int, asset_id: str, sha1: str, data: bytes) -> bool:
        final = self.path_of(person_id, asset_id, sha1)
        if final is None or not data or len(data) > LARGEST:
            return False
        folder = final.parent
        temp = ""
        try:
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            descriptor, temp = tempfile.mkstemp(dir=folder, prefix=PART)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, final)
            temp = ""
        except OSError:
            if temp:
                self.discard(Path(temp))
            return False
        self.forget_other_versions(folder, asset_id, final)
        with self.lock:
            self.written += 1
            due = self.written >= self.sweep_every
            if due:
                self.written = 0
        if due:
            self.sweep()
        return True

    def forget_other_versions(self, folder: Path, asset_id: str, kept: Path) -> None:
        try:
            older = [entry for entry in folder.glob(f"{asset_id}-*.jpg") if entry != kept]
        except OSError:
            return
        for entry in older:
            self.discard(entry)

    def sweep(self) -> None:
        if not self.sweeping.acquire(blocking=False):
            return
        try:
            self.evict()
        finally:
            self.sweeping.release()

    def evict(self) -> None:
        try:
            entries = [entry for entry in self.root.glob("*/*") if entry.is_file() and not entry.is_symlink()]
        except OSError:
            return
        now = time.time()
        stale: list[Path] = []
        kept: list[tuple[float, int, Path]] = []
        for entry in entries:
            try:
                state = entry.stat()
            except OSError:
                continue
            if entry.name.startswith(PART):
                if now - state.st_mtime > STALE_PART:
                    stale.append(entry)
            elif entry.suffix == ".jpg":
                kept.append((state.st_mtime, state.st_size, entry))
        for entry in stale:
            self.discard(entry)
        total = sum(size for _, size, _ in kept)
        if total <= self.cap:
            return
        goal = self.cap * KEEP_FRACTION
        doomed: list[Path] = []
        for _, size, entry in sorted(kept, key=lambda item: (item[0], item[2].name)):
            if total <= goal:
                break
            doomed.append(entry)
            total -= size
        for entry in doomed:
            self.discard(entry)

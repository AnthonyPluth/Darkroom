from __future__ import annotations

import contextlib
import errno
import json
import math
import os
import re
import stat
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

FOLDER = "logs"
MOST_BYTES = 2 * 1024 * 1024
READ_AT_MOST = 2 * MOST_BYTES
LONGEST_TEXT = 4000
LONGEST_LINE = 16 * 1024
SUFFIX = ".jsonl"
OLDER = ".1"
PROCESS = re.compile(r"[a-z][a-z0-9-]{0,31}")
FILE_NAME = re.compile(r"(?P<process>[a-z][a-z0-9-]{0,31})(?:\.1)?\.jsonl")
FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
DATA_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
NO_FOLLOW_FOLDER = DATA_FOLDER | os.O_NOFOLLOW
APPEND = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC

Value = int | float | str | bool


class Unreadable(Exception):
    pass


@dataclass(frozen=True)
class Line:
    time: float
    process: str
    event: str
    fields: Mapping[str, Value]


@dataclass(frozen=True)
class Page:
    lines: list[Line]
    older: float | None


def clipped(value: object) -> Value:
    if isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    text = value if isinstance(value, str) else str(value)
    return text if len(text) <= LONGEST_TEXT else text[:LONGEST_TEXT] + "…"


def encoded(time: float, process: str, event: str, fields: Mapping[str, object]) -> bytes:
    kept = {name: clipped(value) for name, value in fields.items() if FIELD_NAME.fullmatch(name)}
    line = {"time": round(time, 6), "process": process, "event": clipped(event), "fields": kept}
    text = json.dumps(line, sort_keys=True)
    if len(text) > LONGEST_LINE:
        text = json.dumps(line | {"fields": {"clipped": True}}, sort_keys=True)
    return (text + "\n").encode()


def open_logs(data_dir: Path, create: bool) -> int:
    data = os.open(data_dir, DATA_FOLDER)
    try:
        if create:
            with contextlib.suppress(FileExistsError):
                os.mkdir(FOLDER, 0o700, dir_fd=data)
        return os.open(FOLDER, NO_FOLLOW_FOLDER, dir_fd=data)
    finally:
        os.close(data)


def only_link(found: os.stat_result) -> bool:
    return stat.S_ISREG(found.st_mode) and found.st_nlink == 1


def write_whole(fd: int, data: bytes) -> None:
    while data:
        data = data[os.write(fd, data):]


class Keeper:
    def __init__(self, data_dir: Path, process: str) -> None:
        if not PROCESS.fullmatch(process):
            raise ValueError("a process name is a short lowercase word")
        self.data_dir = data_dir
        self.process = process
        self.lock = threading.Lock()

    @property
    def current(self) -> str:
        return self.process + SUFFIX

    @property
    def older(self) -> str:
        return self.process + OLDER + SUFFIX

    def keep(self, time: float, event: str, fields: Mapping[str, object]) -> None:
        with contextlib.suppress(OSError, ValueError, TypeError, OverflowError), self.lock:
            self.append(encoded(time, self.process, event, fields))

    def append(self, data: bytes) -> None:
        folder = open_logs(self.data_dir, create=True)
        try:
            fd = os.open(self.current, APPEND, 0o600, dir_fd=folder)
            try:
                if not only_link(os.fstat(fd)):
                    return
                write_whole(fd, data)
                size = os.fstat(fd).st_size
            finally:
                os.close(fd)
            if size >= MOST_BYTES:
                os.replace(self.current, self.older, src_dir_fd=folder, dst_dir_fd=folder)
        finally:
            os.close(folder)


def read_tail(folder: int, name: str) -> bytes:
    fd = os.open(name, READ, dir_fd=folder)
    try:
        found = os.fstat(fd)
        if not only_link(found):
            return b""
        size = found.st_size
        start = max(0, size - READ_AT_MOST)
        data = os.pread(fd, size - start, start)
    finally:
        os.close(fd)
    if start > 0:
        data = data[data.find(b"\n") + 1:] if b"\n" in data else b""
    return data


def value_of(raw: object) -> Value | None:
    if isinstance(raw, bool | int | str):
        return raw
    if isinstance(raw, float) and math.isfinite(raw):
        return raw
    return None


def parsed(raw: bytes, process: str) -> Line | None:
    try:
        found = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(found, dict) or found.get("process") != process:
        return None
    time, event, fields = found.get("time"), found.get("event"), found.get("fields")
    if isinstance(time, bool) or not isinstance(time, int | float) or not math.isfinite(time) or not isinstance(event, str) or not isinstance(fields, dict):
        return None
    kept: dict[str, Value] = {}
    for name, value in fields.items():
        checked = value_of(value)
        if checked is None or not isinstance(name, str) or not FIELD_NAME.fullmatch(name):
            return None
        kept[name] = checked
    return Line(float(time), process, event, kept)


def lines_in(folder: int, name: str, process: str) -> list[Line]:
    try:
        data = read_tail(folder, name)
    except FileNotFoundError:
        return []
    except OSError as error:
        if error.errno == errno.ELOOP:
            return []
        raise Unreadable(type(error).__name__) from error
    return [line for raw in data.splitlines() if raw.strip() and (line := parsed(raw, process)) is not None]


def all_lines(data_dir: Path) -> list[Line]:
    try:
        folder = open_logs(data_dir, create=False)
    except FileNotFoundError:
        return []
    except OSError as error:
        raise Unreadable(type(error).__name__) from error
    try:
        try:
            names = sorted(os.listdir(folder))
        except OSError as error:
            raise Unreadable(type(error).__name__) from error
        out: list[Line] = []
        for name in names:
            found = FILE_NAME.fullmatch(name)
            if found is not None:
                out += lines_in(folder, name, found.group("process"))
        return out
    finally:
        os.close(folder)


def searchable(line: Line) -> str:
    shown = " ".join(f"{name}={str(value).lower() if isinstance(value, bool) else value}" for name, value in line.fields.items())
    return f"{line.process} {line.event} {shown}".casefold()


def recent(data_dir: Path, *, matching: str = "", before: float | None = None, limit: int = 100) -> Page:
    wanted = matching.strip().casefold()
    found = [line for line in all_lines(data_dir) if (before is None or line.time < before) and (not wanted or wanted in searchable(line))]
    found.sort(key=lambda line: line.time, reverse=True)
    if len(found) <= limit:
        return Page(found, None)
    end = limit
    while end < len(found) and found[end].time == found[limit - 1].time:
        end += 1
    return Page(found[:end], found[end - 1].time if end < len(found) else None)

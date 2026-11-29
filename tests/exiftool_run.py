from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any
from unittest import mock

from darkroom.providers import exiftool

REAL = exiftool.run
PATH_TAGS = ("SourceFile", "System:FileName", "System:Directory")


def digest(path: Path) -> tuple[str, str] | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest(), path.suffix.lower()
    except OSError:
        return None


def finished(command: list[str], stdout: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(command, 0, stdout, "")


class Memo:
    def __init__(self) -> None:
        self.tags: dict[tuple[object, ...], dict[str, Any]] = {}
        self.sidecars: dict[tuple[object, ...], bytes] = {}

    def run(self, command: list[str], timeout: float = exiftool.TIMEOUT, keep: tuple[int, ...] = ()) -> subprocess.CompletedProcess[str]:
        if "-j" in command and "-fast2" in command:
            return self.read(command, timeout, keep)
        if "-o" in command and "-q" in command:
            return self.write(command, timeout, keep)
        return REAL(command, timeout, keep)

    def read(self, command: list[str], timeout: float, keep: tuple[int, ...]) -> subprocess.CompletedProcess[str]:
        start = command.index("-fast2") + 1
        flags, given = tuple(command[:start]), [Path(each) for each in command[start:]]
        keys = [(flags, digest(path)) for path in given]
        if not given or any(key[1] is None for key in keys):
            return REAL(command, timeout, keep)
        missing = [path for path, key in zip(given, keys, strict=True) if key not in self.tags]
        if missing:
            done = REAL([*command[:start], *map(str, missing)], timeout, keep)
            if done.returncode != 0 or done.stderr:
                return REAL(command, timeout, keep)
            try:
                entries = {entry["SourceFile"]: entry for entry in json.loads(done.stdout)}
            except (ValueError, KeyError, TypeError):
                return REAL(command, timeout, keep)
            if any(str(path) not in entries or "ExifTool:Error" in entries[str(path)] for path in missing):
                return REAL(command, timeout, keep)
            for path, key in zip(given, keys, strict=True):
                if str(path) in entries:
                    self.tags[key] = {name: value for name, value in entries[str(path)].items() if name not in PATH_TAGS}
        found = []
        for path, key in zip(given, keys, strict=True):
            found.append({"SourceFile": str(path), "System:FileName": path.name, "System:Directory": str(path.parent), **self.tags[key]})
        return finished(command, json.dumps(found))

    def write(self, command: list[str], timeout: float, keep: tuple[int, ...]) -> subprocess.CompletedProcess[str]:
        target = Path(command[command.index("-o") + 1])
        assignments = tuple(each for each in command if each.startswith("-") and "=" in each)
        tail = command[command.index("-o") + 2 + len(assignments):]
        source = Path(tail[0]) if len(tail) == 1 else None
        if len(tail) > 1 or any(each not in {"-q", "-n", "-o", str(target), *assignments, *tail} for each in command[1:]):
            return REAL(command, timeout, keep)
        origin = None if source is None else digest(source)
        if source is not None and origin is None:
            return REAL(command, timeout, keep)
        key = (assignments, origin)
        made = self.sidecars.get(key)
        if made is None:
            done = REAL(command, timeout, keep)
            if done.returncode == 0 and target.is_file():
                self.sidecars[key] = target.read_bytes()
            return done
        target.write_bytes(made)
        return finished(command)


MEMO = Memo()


def installed(test: Any) -> None:
    patch = mock.patch.object(exiftool, "run", MEMO.run)
    patch.start()
    test.addCleanup(patch.stop)

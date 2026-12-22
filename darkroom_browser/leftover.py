from __future__ import annotations

import os
from pathlib import Path

PROC = Path("/proc")
PROFILE_OPTION = b"--user-data-dir"


def arguments(process: Path) -> list[bytes]:
    try:
        return (process / "cmdline").read_bytes().split(b"\0")
    except (FileNotFoundError, ProcessLookupError):
        return []


def uses_profile_under(folder: bytes, argument: bytes) -> bool:
    option, _, value = argument.partition(b"=")
    return option == PROFILE_OPTION and value.startswith(folder)


def browser_running(state_root: Path, proc: Path = PROC) -> bool:
    folder = os.fsencode(state_root) + b"/"
    try:
        processes = [entry for entry in proc.iterdir() if entry.name.isdigit()]
        return not processes or any(uses_profile_under(folder, each) for process in processes for each in arguments(process))
    except OSError:
        return True

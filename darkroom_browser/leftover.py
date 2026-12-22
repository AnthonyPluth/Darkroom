from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

PROC = Path("/proc")
PROFILE_OPTION = b"--user-data-dir"
LOCKS = ("SingletonLock", "SingletonSocket", "SingletonCookie")


def arguments(process: Path) -> list[bytes]:
    try:
        return (process / "cmdline").read_bytes().split(b"\0")
    except (FileNotFoundError, ProcessLookupError):
        return []


def opened_profile(argument: bytes) -> bytes | None:
    option, _, value = argument.partition(b"=")
    return value if option == PROFILE_OPTION else None


def any_browser(matches: Callable[[bytes], bool], proc: Path) -> bool:
    try:
        processes = [entry for entry in proc.iterdir() if entry.name.isdigit()]
        profiles = (opened_profile(each) for process in processes for each in arguments(process))
        return not processes or any(matches(profile) for profile in profiles if profile is not None)
    except OSError:
        return True


def browser_running(state_root: Path, proc: Path = PROC) -> bool:
    folder = os.fsencode(state_root) + b"/"
    return any_browser(lambda profile: profile.startswith(folder), proc)


def clear_stale_lock(profile_dir: Path, proc: Path = PROC) -> bool:
    locks = [profile_dir / name for name in LOCKS if os.path.lexists(profile_dir / name)]
    if not locks or any_browser(lambda profile: profile == os.fsencode(profile_dir), proc):
        return False
    for lock in locks:
        lock.unlink(missing_ok=True)
    return True

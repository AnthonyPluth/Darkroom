from __future__ import annotations

import contextlib
import json
import os
import stat
from pathlib import Path
from typing import Any

WANTED = Path(__file__).with_name("chrome-policy.json")
FOLDERS = (Path("/etc/opt/chrome/policies/managed"), Path("/etc/opt/chrome_for_testing/policies/managed"), Path("/etc/chromium/policies/managed"))
FILE = "darkroom.json"
PROBE = "devtools://devtools/bundled/inspector.html"
REFUSED = "ERR_BLOCKED_BY_ADMINISTRATOR"
PROBE_TIMEOUT_MS = 10_000
BLANK_TRIES = 30
BLANK_POLL_MS = 100


def only_roots(path: Path) -> bool:
    found = os.lstat(path)
    return found.st_uid == 0 and not stat.S_ISLNK(found.st_mode) and not found.st_mode & (stat.S_IWGRP | stat.S_IWOTH)


def installed(folders: tuple[Path, ...] = FOLDERS) -> bool:
    try:
        wanted = json.loads(WANTED.read_bytes())
        return all(only_roots(folder) and only_roots(folder / FILE) and json.loads((folder / FILE).read_bytes()) == wanted for folder in folders)
    except (OSError, ValueError):
        return False


def refuses(page: Any) -> bool:
    refused = False
    try:
        page.goto(PROBE, timeout=PROBE_TIMEOUT_MS)
    except Exception as error:
        refused = REFUSED in str(error)
    for _ in range(BLANK_TRIES):
        with contextlib.suppress(Exception):
            page.goto("about:blank", timeout=PROBE_TIMEOUT_MS)
            break
        with contextlib.suppress(Exception):
            page.wait_for_timeout(BLANK_POLL_MS)
    return refused


def in_force(page: Any) -> bool:
    return installed() and refuses(page)

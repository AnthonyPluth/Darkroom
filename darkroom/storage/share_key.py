from __future__ import annotations

import base64
import contextlib
import os
import re
import stat
from pathlib import Path

from darkroom.storage.secret_key import write_new_key

SHARE_KEY_FILE = ".darkroom-google-key"
KEY = re.compile(rb"([A-Za-z0-9_-]{43})\n?")
LONGEST_KEY = 64


class Unusable(Exception):
    pass


def read(root: Path) -> bytes | None:
    try:
        fd = os.open(root / SHARE_KEY_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise Unusable(type(error).__name__) from None
    try:
        found = os.fstat(fd)
        held = os.read(fd, LONGEST_KEY + 1) if stat.S_ISREG(found.st_mode) and found.st_nlink == 1 else b""
    except OSError as error:
        raise Unusable(type(error).__name__) from None
    finally:
        os.close(fd)
    key = KEY.fullmatch(held)
    if key is None:
        raise Unusable("not a key")
    return base64.urlsafe_b64decode(key.group(1) + b"=")


def read_or_create(root: Path) -> bytes:
    found = read(root)
    if found is not None:
        return found
    try:
        with contextlib.suppress(FileExistsError):
            write_new_key(root / SHARE_KEY_FILE)
    except OSError as error:
        raise Unusable(type(error).__name__) from None
    written = read(root)
    if written is None:
        raise Unusable("not written")
    return written

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from darkroom import config
from darkroom.storage import locks

LOCKS: dict[int, threading.Lock] = {}
LOCKS_GUARD = threading.Lock()


class Busy(RuntimeError):
    pass


def lock_file(settings: config.Settings, account_id: int) -> Path:
    return settings.data_dir / "locks" / f"import-account-{account_id}.lock"


@contextmanager
def account_lock(settings: config.Settings, account_id: int) -> Iterator[None]:
    with LOCKS_GUARD:
        local = LOCKS.setdefault(account_id, threading.Lock())
    if not local.acquire(blocking=False):
        raise Busy("an import is already running for this account")
    try:
        with locks.exclusive(lock_file(settings, account_id)):
            yield
    except locks.Held as error:
        raise Busy("an import is already running for this account") from error
    finally:
        local.release()

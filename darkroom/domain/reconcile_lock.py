from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from darkroom import config
from darkroom.storage import locks
from darkroom.storage.models import Person


class Busy(RuntimeError):
    pass


@contextmanager
def person_lock(settings: config.Settings, person: Person) -> Iterator[None]:
    try:
        with locks.exclusive(settings.data_dir / "locks" / f"immich-reconcile-{person.slug}.lock"):
            yield
    except locks.Held as error:
        raise Busy("an Immich reconcile is already running for this person") from error

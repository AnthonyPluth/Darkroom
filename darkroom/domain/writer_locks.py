from __future__ import annotations

import contextlib
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from darkroom import config
from darkroom.domain import accounts as account_links
from darkroom.domain import legacy_lock, reconcile_lock
from darkroom.domain.ingest import account_lock
from darkroom.storage.models import Export, Person


class Busy(RuntimeError):
    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def accounts_of(opened: Session, person: Person) -> set[int]:
    owned = select(Export.account_id).where(Export.owner_person_id == person.id)
    return account_links.accounts_serving(opened, person.id) | set(opened.execute(owned).scalars())


def hold(stack: contextlib.ExitStack, opened: Session, settings: config.Settings, people: list[Person], accounts: Iterable[int]) -> None:
    try:
        for account_id in sorted(set(accounts)):
            stack.enter_context(account_lock.account_lock(settings, account_id))
        for person in sorted(people, key=lambda found: found.id):
            stack.enter_context(legacy_lock.person_lock(settings, person))
            stack.enter_context(reconcile_lock.person_lock(settings, person))
    except account_lock.Busy as error:
        raise Busy("account", str(error)) from error
    except legacy_lock.Busy as error:
        raise Busy("legacy", str(error)) from error
    except reconcile_lock.Busy as error:
        raise Busy("reconcile", str(error)) from error

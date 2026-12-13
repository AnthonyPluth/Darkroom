from __future__ import annotations

import threading
from dataclasses import dataclass, field

from typing import Final

from sqlalchemy import select, union
from sqlalchemy.orm import Session

from darkroom import config, monitoring
from darkroom.domain import immich_reconcile
from darkroom.providers import immich
from darkroom.storage.models import ImmichAsset, ManagedImportIntent, ManagedImportReceipt, Person

PAGE: Final = 50
HELD: Final = ("stored", "cataloged")


@dataclass(frozen=True)
class Watched:
    person_id: int
    key: str = field(repr=False)
    since: float


@dataclass
class Changes:
    people: set[int] = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass
class Watch:
    asked: dict[int, float] = field(default_factory=dict)

    def watched(self, opened: Session, settings: config.Settings) -> list[Watched]:
        people = opened.execute(select(Person).where(Person.immich_api_key_sealed.is_not(None), Person.immich_user_id.is_not(None),
                                                     Person.immich_reconciled_until.is_not(None)).order_by(Person.id)).scalars().all()
        found = []
        for person in people:
            since = person.immich_reconciled_until
            if since is None or self.asked.get(person.id) == since:
                continue
            try:
                found.append(Watched(person.id, immich_reconcile.person_key(settings, person), since))
            except (immich_reconcile.NotReady, immich.ImmichFailed):
                continue
        return found

    def known(self, opened: Session, person_id: int, ids: list[str]) -> set[str]:
        held = select(ImmichAsset.asset_id).where(ImmichAsset.person_id == person_id, ImmichAsset.status.in_(HELD), ImmichAsset.asset_id.in_(ids))
        uploaded = (select(ManagedImportReceipt.asset_id).join(ManagedImportIntent, ManagedImportIntent.id == ManagedImportReceipt.intent_id)
                    .where(ManagedImportIntent.person_id == person_id, ManagedImportReceipt.asset_id.in_(ids)))
        found = {str(each) for each in opened.execute(union(held, uploaded)).scalars()}
        opened.rollback()
        return found

    def look(self, opened: Session, settings: config.Settings, client: immich.Client, now: float) -> set[int]:
        watched = self.watched(opened, settings)
        opened.rollback()
        until = now - immich_reconcile.MARGIN_SECONDS
        changed: set[int] = set()
        for each in watched:
            if each.since > until:
                continue
            try:
                ids, more = client.updated_ids(each.key, immich_reconcile.stamp(each.since), immich_reconcile.stamp(until), PAGE)
            except immich.ImmichFailed:
                continue
            if not more and not set(ids) - self.known(opened, each.person_id, ids):
                continue
            self.asked[each.person_id] = each.since
            changed.add(each.person_id)
            monitoring.log("immich changed since the last reconcile; reconciling now", person=each.person_id)
        return changed

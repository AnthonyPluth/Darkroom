from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from darkroom import config, monitoring
from darkroom.domain import immich_reconcile
from darkroom.providers import immich
from darkroom.storage.models import Person


@dataclass(frozen=True)
class Watched:
    person_id: int
    key: str = field(repr=False)
    since: float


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

    def look(self, opened: Session, settings: config.Settings, client: immich.Client, now: float) -> bool:
        watched = self.watched(opened, settings)
        opened.rollback()
        until = now - immich_reconcile.MARGIN_SECONDS
        for each in watched:
            if each.since > until:
                continue
            try:
                changed = client.changed_since(each.key, immich_reconcile.stamp(each.since), immich_reconcile.stamp(until))
            except immich.ImmichFailed:
                continue
            if changed:
                self.asked[each.person_id] = each.since
                monitoring.log("immich changed since the last reconcile; reconciling now", person=each.person_id)
                return True
        return False

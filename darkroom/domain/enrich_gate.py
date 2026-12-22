from __future__ import annotations

import json
from typing import Final

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from darkroom import config
from darkroom.domain import alerts, events
from darkroom.providers import immich
from darkroom.storage import db, secretbox
from darkroom.storage.models import Alert, ManagedEnrichment, Person

PAUSED: Final = "paused"
OFF: Final = "off"
ALERT_KIND: Final = "enrich_permission"
TURNED_ON: Final = "enrichment_turned_on"
TURNED_OFF: Final = "enrichment_turned_off"
TURNED_OFF_REASON: Final = "turned_off"
NEEDED: Final = ", ".join(sorted(immich.MANAGED_FILL_PERMISSIONS))


def is_on(person: Person) -> bool:
    return person.managed_enrichment is None


def is_off(person: Person) -> bool:
    return person.managed_enrichment == OFF


def has_key(person: Person) -> bool:
    return immich.is_canonical_id(person.immich_user_id) and bool(person.immich_api_key_sealed)


def may_fill(person: Person) -> bool:
    return is_on(person) and has_key(person)


def usable_key(settings: config.Settings, person: Person) -> str:
    return secretbox.unseal(person.immich_api_key_sealed or "", settings.secret_key)


def paused_alert(person_id: int) -> str:
    return f"enrich:paused:{person_id}"


def permission_alert(person_id: int) -> str:
    return f"enrich:permission:{person_id}"


def ended_key_alert(person_id: int) -> str:
    return f"enrich:key:{person_id}"


def told_of_permission(opened: Session, person_id: int) -> bool:
    return opened.execute(select(Alert.id).where(Alert.key == permission_alert(person_id), Alert.closed.is_(None)).limit(1)).first() is not None


def tell_of_permission(opened: Session, settings: config.Settings, person_id: int, now: float) -> bool:
    db.write_lock(opened)
    person = opened.get(Person, person_id, populate_existing=True)
    told = person is not None and may_fill(person)
    if person is not None and told:
        message = (f"Darkroom can't fill in what Immich lacks for {person.name}, because their Immich key may not edit photos. In Immich, allow asset.update on that key, "
                   f"or paste a new key on the People page. If {person.name} is not an Immich administrator, the key must have exactly these permissions: {NEEDED}.")
        alerts.open_alert(opened, settings, permission_alert(person.id), ALERT_KIND, person.slug, alerts.Wording(alerts.TITLES[ALERT_KIND], message), None, now,
                          about=alerts.person(person.id))
    opened.commit()
    return told


def permission_settled(opened: Session, person_id: int, now: float) -> None:
    db.write_lock(opened)
    alerts.close(opened, permission_alert(person_id), now)
    opened.commit()


def close_alerts(opened: Session, person_id: int, now: float) -> None:
    for key in (paused_alert(person_id), permission_alert(person_id), ended_key_alert(person_id)):
        alerts.close(opened, key, now)


def cancel_planned(opened: Session, person_id: int, reason: str, now: float) -> None:
    opened.execute(update(ManagedEnrichment).where(ManagedEnrichment.person_id == person_id, ManagedEnrichment.state == "planned")
                   .values(state="cancelled", result=json.dumps({"row": reason}), updated_at=now))


def turn_off(opened: Session, person: Person, now: float, who: str) -> None:
    person.managed_enrichment = OFF
    opened.flush()
    cancel_planned(opened, person.id, TURNED_OFF_REASON, now)
    events.record(opened, now, TURNED_OFF, person.slug, who)
    for key in (paused_alert(person.id), permission_alert(person.id)):
        alerts.close(opened, key, now)


def turn_on(opened: Session, person: Person, now: float, who: str) -> None:
    person.managed_enrichment = None
    opened.flush()
    events.record(opened, now, TURNED_ON, person.slug, who)

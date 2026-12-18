from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Final, Literal

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, object_session

from darkroom import config, oidc
from darkroom.domain import alerts, events
from darkroom.storage import db, secretbox
from darkroom.storage.models import ManagedEnrichment, Person, User

ON: Final = "on"
PAUSED: Final = "paused"
ALL_FORM: Final = "all"
ALERT_KIND: Final = "enrich_key"
OPTED_IN: Final = "enrichment_opted_in"
OPTED_OUT: Final = "enrichment_opted_out"
KEY_ENDED: Final = "enrichment_key_ended"
SIGN_IN_ENDED: Final = "sign_in_ended"
OPTED_OUT_REASON: Final = "opted_out"
KEY_UNREADABLE: Final = "key_unreadable"
NO_SIGN_IN_SETUP: Final = "sign_in_not_configured"
NO_SIGN_IN: Final = "no_sign_in"
REFUSALS: Final = {
    NO_SIGN_IN_SETUP: "Sign-in is not set up",
    NO_SIGN_IN: "this person has no sign-in of their own (their email must match exactly one verified user who has signed in)",
    SIGN_IN_ENDED: "this person can no longer sign in",
}
ENDINGS: Final = {
    SIGN_IN_ENDED: "they can no longer sign in",
    OPTED_OUT_REASON: "enrichment was turned off for them",
    KEY_UNREADABLE: "the stored key could not be read with DARKROOM_SECRET_KEY",
}
STOPPED: Final = ("Their Immich reconcile, imports, backfill and Pixel copies from Immich wait until a key is entered again. "
                  "The key still works in Immich: revoke it in Immich if it should not be used.")
ENDED_TEXT: Final = "this person's all-permission Immich key ended with their sign-in or opt-out; a key must be entered again"
LOCKED_FIELDS: Final = "turn enrichment off for this person first: their Immich key, Immich user and email can't change while it is on"
LOCKED_DELETE: Final = "turn enrichment off for this person first: a person can't be deleted while it is on"

type Form = Literal["scoped", "all"]


class KeyEnded(Exception):
    pass


@dataclass(frozen=True)
class UsableKey:
    key: str
    form: Form


def alert_key(person: Person) -> str:
    return f"enrich:key:{person.id}"


def is_opted_in(person: Person) -> bool:
    return person.managed_enrichment in (ON, PAUSED)


def sign_in_user(opened: Session, person: Person) -> User | None:
    if not person.email or not person.email.strip():
        return None
    found = list(opened.execute(select(User).where(func.lower(User.email) == person.email.strip().lower(), User.email_verified.is_(True))).scalars())
    return found[0] if len(found) == 1 else None


def sign_in_refusal(opened: Session, settings: config.Settings, person: Person, now: float, key_set_at: float | None) -> str | None:
    if not config.oidc_configured(settings):
        return NO_SIGN_IN_SETUP
    user = sign_in_user(opened, person)
    if user is None:
        return NO_SIGN_IN
    if oidc.access_lapsed(opened, settings, user.sub, user.email, now) is not None or user.access_ended_at is not None:
        return SIGN_IN_ENDED
    if user.access_refused_at is not None and (key_set_at is None or key_set_at <= user.access_refused_at):
        return SIGN_IN_ENDED
    return None


def may_enrich(opened: Session, settings: config.Settings, person: Person, now: float) -> bool:
    return sign_in_refusal(opened, settings, person, now, person.immich_key_set_at) is None


def may_use(opened: Session, settings: config.Settings, person: Person, now: float) -> bool:
    return person.immich_key_form != ALL_FORM or (is_opted_in(person) and may_enrich(opened, settings, person, now))


def usable_key(settings: config.Settings, person: Person, now: float) -> UsableKey:
    if person.immich_key_form == ALL_FORM:
        opened = object_session(person)
        if opened is None or not may_use(opened, settings, person, now):
            raise KeyEnded(ENDED_TEXT)
    return UsableKey(secretbox.unseal(person.immich_api_key_sealed or "", settings.secret_key), "all" if person.immich_key_form == ALL_FORM else "scoped")


def end_key(opened: Session, settings: config.Settings, person: Person, reason: str, now: float, notifier: alerts.Notifier | None = None) -> None:
    had_key = bool(person.immich_api_key_sealed)
    person.immich_api_key_sealed, person.immich_key_form, person.managed_enrichment = None, None, None
    person.immich_key_ended_at, person.immich_key_ended_reason = now, reason
    opened.flush()
    cancel_planned(opened, person.id, reason, now)
    events.record(opened, now, KEY_ENDED, person.slug, reason)
    alerts.close(opened, f"enrich:paused:{person.id}", now)
    if had_key:
        events.record(opened, now, "immich_key_removed", person.slug)
    wording = alerts.Wording(alerts.TITLES[ALERT_KIND], f"Darkroom erased {person.name}'s Immich key because {ENDINGS.get(reason, 'it ended')}. {STOPPED}")
    alerts.open_alert(opened, settings, alert_key(person), ALERT_KIND, person.slug, wording, None, now, notifier=notifier, about=alerts.person(person.id))


def cancel_planned(opened: Session, person_id: int, reason: str, now: float) -> None:
    opened.execute(update(ManagedEnrichment).where(ManagedEnrichment.person_id == person_id, ManagedEnrichment.state == "planned")
                   .values(state="cancelled", result=json.dumps({"row": reason}), updated_at=now))


def ending_of(opened: Session, settings: config.Settings, person: Person, now: float) -> str | None:
    if sign_in_refusal(opened, settings, person, now, person.immich_key_set_at) is not None:
        return SIGN_IN_ENDED
    if not settings.secret_key:
        return None
    try:
        secretbox.unseal(person.immich_api_key_sealed or "", settings.secret_key)
    except secretbox.Unreadable:
        return KEY_UNREADABLE
    return None


def sweep_keys(opened: Session, settings: config.Settings, now: float, notifier: alerts.Notifier | None = None) -> int:
    if opened.execute(select(Person.id).where(Person.immich_key_form == ALL_FORM).limit(1)).first() is None:
        opened.rollback()
        return 0
    db.write_lock(opened)
    ended = 0
    for person in opened.execute(select(Person).where(Person.immich_key_form == ALL_FORM).order_by(Person.id)).scalars().all():
        reason = ending_of(opened, settings, person, now)
        if reason is not None:
            end_key(opened, settings, person, reason, now, notifier)
            ended += 1
    opened.commit()
    return ended


def opt_in(opened: Session, settings: config.Settings, person: Person, sealed_key: str, now: float, who: str) -> None:
    person.immich_api_key_sealed, person.immich_key_form, person.managed_enrichment = sealed_key, ALL_FORM, ON
    person.immich_key_set_at, person.immich_key_verified_at = now, now
    person.immich_key_ended_at, person.immich_key_ended_reason = None, None
    opened.flush()
    events.record(opened, now, OPTED_IN, person.slug, who)
    events.record(opened, now, "immich_key_set", person.slug)
    alerts.close(opened, alert_key(person), now)


def opt_out(opened: Session, settings: config.Settings, person: Person, now: float, who: str, notifier: alerts.Notifier | None = None) -> None:
    events.record(opened, now, OPTED_OUT, person.slug, who)
    end_key(opened, settings, person, OPTED_OUT_REASON, now, notifier)


def require_unlocked(person: Person, changes: dict[str, str | None], change_key: bool) -> None:
    if not is_opted_in(person):
        return
    moved = [field for field in ("email", "immich_user_id") if field in changes and changes[field] != getattr(person, field)]
    if change_key or moved:
        raise LockedWhileOn(LOCKED_FIELDS)


def require_deletable(person: Person) -> None:
    if is_opted_in(person) or person.immich_key_form == ALL_FORM:
        raise LockedWhileOn(LOCKED_DELETE)


class LockedWhileOn(ValueError):
    pass

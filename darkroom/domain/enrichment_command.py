from __future__ import annotations

from typing import Final

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from darkroom import config
from darkroom.domain import enrich_gate, managed_enrich
from darkroom.domain.managed_switch_command import Result
from darkroom.providers import immich
from darkroom.storage import db, secretbox
from darkroom.storage.models import Person

COMMAND_LINE: Final = "command line"
NO_USER: Final = "this person has no Immich user saved, so enrichment can't be turned on; nothing was changed"
NO_SECRET: Final = "Darkroom has no DARKROOM_SECRET_KEY, so it can't keep the key sealed; nothing was changed"
REFUSED: Final = "Immich did not accept this key for this person's Immich user, or could not be asked; nothing was changed"
NOT_ADMIN: Final = ("this key's Immich user is not an administrator. Until Darkroom's import and Pixel readers take an all-permission key, "
                    "enrichment can be turned on only with an administrator's key; nothing was changed")
CHANGED: Final = "this person's Immich user or opt-in changed while the key was being checked; nothing was changed"
ALREADY_ON: Final = "Enrichment was already on for this person; nothing was changed. To enter another key, turn it off first."
ALREADY_OFF: Final = "Enrichment was already off for this person; nothing was changed, and their Immich key was left as it was."
ON_NOTE: Final = ("This key is now this person's one Immich key for everything Darkroom does in Immich. It does not expire: Darkroom erases it when they can "
                  "no longer sign in or when enrichment is turned off, and Darkroom cannot revoke it in Immich, so revoke it there when it should no longer work.")
WHAT_IT_SENDS: Final = managed_enrich.WHAT_IT_SENDS
NOT_PAUSED: Final = "Enrichment was not paused for this person; nothing was changed."
RESUMED: Final = "Darkroom will fill this person's Immich photos again on its next run."
OFF_NOTE: Final = "Darkroom erased this person's Immich key. " + enrich_gate.STOPPED


def refusal(slug: str, text: str) -> Result:
    return Result(False, (f"{slug}: {text}",))


def locked(opened: Session, person: Person) -> tuple[bool, str | None]:
    db.write_lock(opened)
    opened.refresh(person)
    return enrich_gate.is_opted_in(person), person.immich_user_id


def live_refusal(settings: config.Settings, owner: str, key: str, client: immich.Client | None) -> str | None:
    try:
        reader = immich.ManagedReader(client or immich.Client.at(settings), key, owner, access="read_or_import")
        reader.account()
        if not reader.is_administrator():
            return NOT_ADMIN
        reader.check_access()
    except immich.ImmichFailed:
        return REFUSED
    return None


def turn_on(opened: Session, settings: config.Settings, person: Person, key: str, now: float, client: immich.Client | None = None) -> Result:
    already, owner = locked(opened, person)
    opened.rollback()
    if already:
        return Result(True, (ALREADY_ON, *status_lines(opened)))
    if not immich.is_canonical_id(owner):
        return refusal(person.slug, NO_USER)
    if not settings.secret_key:
        return refusal(person.slug, NO_SECRET)
    found = enrich_gate.sign_in_refusal(opened, settings, person, now, now)
    if found is not None:
        return refusal(person.slug, f"{enrich_gate.REFUSALS[found]}; nothing was changed")
    refused = live_refusal(settings, str(owner), key, client)
    if refused is not None:
        return refusal(person.slug, refused)
    sealed = secretbox.seal(key, settings.secret_key)
    again, still = locked(opened, person)
    if again or still != owner:
        opened.rollback()
        return refusal(person.slug, CHANGED)
    found = enrich_gate.sign_in_refusal(opened, settings, person, now, now)
    if found is not None:
        opened.rollback()
        return refusal(person.slug, f"{enrich_gate.REFUSALS[found]}; nothing was changed")
    enrich_gate.opt_in(opened, settings, person, sealed, now, COMMAND_LINE)
    opened.commit()
    return Result(True, (f"{person.slug}: enrichment on", ON_NOTE, WHAT_IT_SENDS))


def turn_off(opened: Session, settings: config.Settings, person: Person, now: float) -> Result:
    opted_in, _ = locked(opened, person)
    if not opted_in:
        opened.rollback()
        return Result(True, (ALREADY_OFF,))
    enrich_gate.opt_out(opened, settings, person, now, COMMAND_LINE)
    opened.commit()
    return Result(True, (f"{person.slug}: enrichment off", OFF_NOTE))


def turn_back_on(opened: Session, person: Person, now: float) -> Result:
    if not managed_enrich.resume(opened, person, now):
        return Result(True, (NOT_PAUSED,))
    return Result(True, (f"{person.slug}: enrichment resumed", RESUMED))


def status_lines(opened: Session) -> tuple[str, ...]:
    states = dict(opened.execute(select(Person.managed_enrichment, func.count(Person.id)).where(Person.managed_enrichment.is_not(None))
                                 .group_by(Person.managed_enrichment)).tuples().all())
    ended = opened.execute(select(Person.immich_key_ended_reason, func.count(Person.id)).where(Person.immich_key_ended_reason.is_not(None))
                           .group_by(Person.immich_key_ended_reason).order_by(Person.immich_key_ended_reason)).tuples().all()
    lines = [f"People opted in to enrichment: {states.get(enrich_gate.ON, 0)} on, {states.get(enrich_gate.PAUSED, 0)} paused"]
    lines.append("Keys ended and not entered again: " + (", ".join(f"{reason} {count}" for reason, count in ended) if ended else "none"))
    return (*lines, *managed_enrich.status_lines(opened))

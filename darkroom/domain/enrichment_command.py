from __future__ import annotations

from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from darkroom.domain import enrich_gate, managed_enrich
from darkroom.domain.managed_switch_command import Result
from darkroom.storage import db
from darkroom.storage.models import Person

COMMAND_LINE: Final = "command line"
ALREADY_ON: Final = "Enrichment was already on for this person; nothing was changed. It is on for everyone unless it is turned off."
ALREADY_OFF: Final = "Enrichment was already off for this person; nothing was changed."
STILL_PAUSED: Final = ("Enrichment is on for this person but paused, and nothing was changed. Look at the photo in Immich, then run enrichment resume for them.")
ON_NOTE: Final = "Darkroom uses the Immich key already saved for this person, and starts on its next run."
NO_KEY_YET: Final = "This person has no Immich user and key saved yet, so nothing is filled until both are on the People page."
WHAT_IT_SENDS: Final = managed_enrich.WHAT_IT_SENDS
NOT_PAUSED: Final = "Enrichment was not paused for this person; nothing was changed."
RESUMED: Final = "Darkroom will fill this person's Immich photos again on its next run."
OFF_NOTE: Final = "Darkroom fills nothing more in Immich for this person. Their Immich key was left as it was, and what was already filled stays."


def lock(opened: Session, person: Person) -> None:
    db.write_lock(opened)
    opened.refresh(person)


def turn_on(opened: Session, person: Person, now: float) -> Result:
    lock(opened, person)
    if not enrich_gate.is_off(person):
        paused = not enrich_gate.is_on(person)
        opened.rollback()
        return Result(True, (STILL_PAUSED if paused else ALREADY_ON,))
    enrich_gate.turn_on(opened, person, now, COMMAND_LINE)
    ready = enrich_gate.has_key(person)
    opened.commit()
    return Result(True, (f"{person.slug}: enrichment on", ON_NOTE if ready else NO_KEY_YET, WHAT_IT_SENDS))


def turn_off(opened: Session, person: Person, now: float) -> Result:
    lock(opened, person)
    if enrich_gate.is_off(person):
        opened.rollback()
        return Result(True, (ALREADY_OFF,))
    enrich_gate.turn_off(opened, person, now, COMMAND_LINE)
    opened.commit()
    return Result(True, (f"{person.slug}: enrichment off", OFF_NOTE))


def turn_back_on(opened: Session, person: Person, now: float) -> Result:
    if not managed_enrich.resume(opened, person, now):
        return Result(True, (NOT_PAUSED,))
    return Result(True, (f"{person.slug}: enrichment resumed", RESUMED))


def status_lines(opened: Session) -> tuple[str, ...]:
    people = opened.execute(select(Person)).scalars().all()
    on = [person for person in people if enrich_gate.is_on(person)]
    waiting = sum(not enrich_gate.has_key(person) for person in on)
    told = sum(enrich_gate.told_of_permission(opened, person.id) for person in on)
    off = sum(enrich_gate.is_off(person) for person in people)
    lines = [f"Enrichment: {len(on)} on (the default), {off} off, {len(people) - len(on) - off} paused",
             f"Of those on: {waiting} with no Immich user and key saved, {told} whose Immich key may not edit photos"]
    return (*lines, *managed_enrich.status_lines(opened))

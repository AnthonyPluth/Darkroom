from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from darkroom import config
from darkroom.domain import backfill, events, managed_switch, managed_switch_command, same_shot_resolution
from darkroom.domain.managed_switch_command import Result
from darkroom.providers import immich
from darkroom.storage import db
from darkroom.storage.models import Event, ManagedBackfillItem, ManagedImportReceipt, ManagedSameShotHold, MediaItem, Person

EVENT: Final = "managed_backfill_set"
NO_KEY: Final = "this person has no Immich user and key saved, so the backfill cannot be turned on; nothing was changed"
UNKNOWN_REASON: Final = "a reason this version of Darkroom does not know"
ON_NOTE: Final = ("The next Immich reconcile tick (the import tick) maps this person's local items that Immich already holds and uploads the rest. "
                  "This command ran nothing and touched no file.")
OFF_NOTE: Final = "A run already in flight finishes its batch. Nothing is undone and the state is kept, so turning it on again resumes from the receipts."
INDEPENDENT: Final = "The backfill does not depend on this person's Immich-managed imports switch: it runs by its own setting, whatever that is ({state})."
SKIP_ON: Final = "Photos with no location (no latitude or longitude, from the file or from Google's sidecar) are skipped: they stay in the old folder, are not uploaded and are listed as no_gps."
SKIP_OFF: Final = "Photos with no location are backfilled like any other; those skipped earlier are picked up by the next run."
ALREADY: Final = "The backfill was already {state}; nothing was changed."
NOTES: Final = frozenset({ON_NOTE, OFF_NOTE, SKIP_ON, SKIP_OFF, ALREADY.format(state="on"), ALREADY.format(state="off"), managed_switch_command.ADMIN_KEY})


def is_on(person: Person) -> bool:
    return person.managed_backfill == backfill.ON


def imports_state(person: Person) -> str:
    return managed_switch.state_of(person) or "unknown"


def last_run(opened: Session, person: Person) -> float | None:
    return opened.scalar(select(func.max(Event.time)).where(Event.type == "managed_backfill_run", Event.subject == person.slug))


def held_by_reason(opened: Session, person: Person) -> Counter[str]:
    held: Counter[str] = Counter()
    for hold in opened.scalars(select(ManagedSameShotHold).where(ManagedSameShotHold.person_id == person.id, ManagedSameShotHold.status == "pending")):
        held["edited copy" if same_shot_resolution.stored_of(hold).get("edited") is True else "not edited"] += 1
    return held


@dataclass(frozen=True)
class Progress:
    on: bool
    imports_state: str
    key_saved: bool
    mapped: int
    duplicates: int
    skip_gps: bool
    exceptions: tuple[tuple[str, int, str], ...]
    last_run: float | None
    left: int
    held: tuple[tuple[str, int], ...]


def progress(opened: Session, person: Person) -> Progress:
    mapped = opened.scalar(select(func.count(ManagedBackfillItem.id)).where(ManagedBackfillItem.person_id == person.id, ManagedBackfillItem.outcome == "mapped")) or 0
    duplicates = opened.scalar(select(func.count(ManagedBackfillItem.id)).join(ManagedImportReceipt, ManagedImportReceipt.id == ManagedBackfillItem.receipt_id)
                               .where(ManagedBackfillItem.person_id == person.id, ManagedBackfillItem.outcome == "mapped",
                                      ManagedImportReceipt.upload_outcome == "duplicate")) or 0
    rows = opened.execute(select(ManagedBackfillItem.reason, func.count(ManagedBackfillItem.id)).where(ManagedBackfillItem.person_id == person.id,
                                                                                                     ManagedBackfillItem.reason.is_not(None))
                          .group_by(ManagedBackfillItem.reason).order_by(ManagedBackfillItem.reason)).all()
    left = opened.scalar(select(func.count(MediaItem.id)).where(*backfill.left_to_do(person))) or 0
    held = tuple(sorted(held_by_reason(opened, person).items()))
    exceptions = tuple((str(reason), count, backfill.REASONS.get(str(reason), UNKNOWN_REASON)) for reason, count in rows)
    return Progress(is_on(person), imports_state(person), managed_switch.has_key(person), mapped, duplicates, person.managed_backfill_skip_gps is True, exceptions,
                    last_run(opened, person), left, held)


def status_lines(opened: Session, person: Person, now: float) -> list[str]:
    found = progress(opened, person)
    lines = [f"{person.slug}: Immich backfill {'on' if found.on else 'off'}",
             f"Immich user and key: {'saved' if found.key_saved else 'missing'}",
             INDEPENDENT.format(state=found.imports_state),
             f"Mapped to Immich: {found.mapped}",
             f"  of them already in Immich with the same bytes (not uploaded again): {found.duplicates}",
             f"Skip photos with missing GPS: {'yes' if found.skip_gps else 'no'}"]
    if found.exceptions:
        lines.append("Exceptions:")
        lines.extend(f"  {reason}: {count} ({text})" for reason, count, text in found.exceptions)
    else:
        lines.append("Exceptions: none")
    lines.append("Last backfill run: never" if found.last_run is None else f"Last backfill run: {managed_switch_command.duration(now - found.last_run)} ago")
    lines.append(f"Local items left to process: {found.left}")
    lines.append(f"Same-shot photos held for a decision: {sum(count for _, count in found.held)}" + "".join(f"; {reason}: {count}" for reason, count in found.held))
    return lines


def set_option(opened: Session, person: Person, skip_gps: bool | None, now: float) -> bool:
    if skip_gps is None or (person.managed_backfill_skip_gps is True) == skip_gps:
        opened.commit()
        return False
    person.managed_backfill_skip_gps = skip_gps or None
    events.record(opened, now, EVENT, person.slug, f"skip_missing_gps {'on' if skip_gps else 'off'}")
    opened.commit()
    return True


def option_note(person: Person, changed: bool) -> tuple[str, ...]:
    if not changed:
        return ()
    return (SKIP_ON if person.managed_backfill_skip_gps is True else SKIP_OFF,)


def locked(opened: Session, person: Person) -> tuple[bool, tuple[str | None, str | None]]:
    db.write_lock(opened)
    opened.refresh(person)
    return is_on(person), (person.immich_user_id, person.immich_api_key_sealed)


def turn_on(opened: Session, settings: config.Settings, person: Person, now: float, client: immich.Client | None = None, skip_gps: bool | None = None) -> Result:
    validated: tuple[str | None, str | None] | None = None
    probe = person
    for _ in range(managed_switch_command.CHECK_TRIES):
        already, credentials = locked(opened, person)
        if already:
            changed = set_option(opened, person, skip_gps, now)
            opened.refresh(person)
            return Result(True, (*(() if changed else (ALREADY.format(state="on"),)), *status_lines(opened, person, now), *option_note(person, changed)))
        if validated == credentials:
            break
        opened.rollback()
        probe = Person(slug=person.slug, immich_user_id=credentials[0], immich_api_key_sealed=credentials[1])
        if not managed_switch.has_key(probe):
            return Result(False, (f"{person.slug}: {NO_KEY}",))
        refused = managed_switch_command.live_check(settings, probe, client)
        if refused is not None:
            return Result(False, (f"{person.slug}: {refused}",))
        validated = credentials
    else:
        opened.rollback()
        return Result(False, (f"{person.slug}: {managed_switch_command.CHANGED}",))
    person.managed_backfill = backfill.ON
    events.record(opened, now, EVENT, person.slug, "on")
    changed = set_option(opened, person, skip_gps, now)
    opened.commit()
    opened.refresh(person)
    return Result(True, (*status_lines(opened, person, now), *option_note(person, changed), ON_NOTE, *managed_switch_command.administrator_note(settings, probe, client)))


def turn_off(opened: Session, person: Person, now: float) -> Result:
    already, _ = locked(opened, person)
    if not already:
        opened.rollback()
        return Result(True, (ALREADY.format(state="off"), *status_lines(opened, person, now)))
    person.managed_backfill = None
    events.record(opened, now, EVENT, person.slug, "off")
    opened.commit()
    opened.refresh(person)
    return Result(True, (*status_lines(opened, person, now), OFF_NOTE))

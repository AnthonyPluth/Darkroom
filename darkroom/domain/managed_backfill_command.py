from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from darkroom import config
from darkroom.domain import backfill, enrich_gate, events, managed_switch, managed_switch_command
from darkroom.domain.managed_switch_command import Result
from darkroom.providers import immich
from darkroom.storage import db
from darkroom.storage.models import Event, ManagedBackfillItem, ManagedImportReceipt, MediaItem, Person

EVENT: Final = "managed_backfill_set"
NO_KEY: Final = "this person has no Immich user and key saved, so the backfill cannot be turned on; nothing was changed"
UNKNOWN_REASON: Final = "a reason this version of Darkroom does not know"
ON_NOTE: Final = ("The next Immich reconcile tick (the import tick) maps this person's local items that Immich already holds and uploads the rest. "
                  "This command ran nothing and touched no file.")
STARTED_NOTE: Final = ("Darkroom starts it now, or right after the Immich reconcile if one is running: it maps this person's local items that Immich "
                       "already holds and uploads the rest.")
OFF_NOTE: Final = "A run already in flight finishes its batch. Nothing is undone and the state is kept, so turning it on again resumes from the receipts."
INDEPENDENT: Final = "The backfill does not depend on whether this person's Immich-managed imports are switched on yet ({state}): it runs by its own setting."
ALREADY: Final = "The backfill was already {state}; nothing was changed."
NOTES: Final = frozenset({ON_NOTE, STARTED_NOTE, OFF_NOTE, ALREADY.format(state="on"), ALREADY.format(state="off"), managed_switch_command.ADMIN_KEY})


def is_on(person: Person) -> bool:
    return person.managed_backfill == backfill.ON


def imports_state(person: Person) -> str:
    return managed_switch.state_of(person) or "unknown"


def last_run(opened: Session, person: Person) -> float | None:
    return opened.scalar(select(func.max(Event.time)).where(Event.type == "managed_backfill_run", Event.subject == person.slug))


@dataclass(frozen=True)
class Progress:
    on: bool
    imports_state: str
    key_saved: bool
    mapped: int
    duplicates: int
    exceptions: tuple[tuple[str, int, str], ...]
    last_run: float | None
    left: int
    declined: int = 0
    left_out: int = 0


def progress(opened: Session, person: Person) -> Progress:
    mapped = opened.scalar(select(func.count(ManagedBackfillItem.id)).where(ManagedBackfillItem.person_id == person.id, ManagedBackfillItem.outcome == "mapped")) or 0
    duplicates = opened.scalar(select(func.count(ManagedBackfillItem.id)).join(ManagedImportReceipt, ManagedImportReceipt.id == ManagedBackfillItem.receipt_id)
                               .where(ManagedBackfillItem.person_id == person.id, ManagedBackfillItem.outcome == "mapped",
                                      ManagedImportReceipt.upload_outcome == "duplicate")) or 0
    rows = opened.execute(select(ManagedBackfillItem.reason, func.count(ManagedBackfillItem.id)).where(ManagedBackfillItem.person_id == person.id,
                                                                                                     ManagedBackfillItem.reason.is_not(None))
                          .group_by(ManagedBackfillItem.reason).order_by(ManagedBackfillItem.reason)).all()
    left = opened.scalar(select(func.count(MediaItem.id)).where(*backfill.left_to_do(person))) or 0
    declined = opened.scalar(select(func.count(ManagedBackfillItem.id)).where(ManagedBackfillItem.person_id == person.id,
                                                                            ManagedBackfillItem.outcome == backfill.DECLINED)) or 0
    left_out = opened.scalar(select(func.count(ManagedBackfillItem.id)).where(ManagedBackfillItem.person_id == person.id,
                                                                            ManagedBackfillItem.outcome == backfill.OWNER_DECLINED)) or 0
    exceptions = tuple((str(reason), count, backfill.REASONS.get(str(reason), UNKNOWN_REASON)) for reason, count in rows)
    return Progress(is_on(person), imports_state(person), managed_switch.has_key(person), mapped, duplicates, exceptions,
                    last_run(opened, person), left, declined, left_out)


def covered(opened: Session, person: Person) -> int:
    return opened.scalar(select(func.count(ManagedBackfillItem.id)).where(ManagedBackfillItem.person_id == person.id, ManagedBackfillItem.outcome == backfill.COVERED)) or 0


def status_lines(opened: Session, person: Person, now: float) -> list[str]:
    found = progress(opened, person)
    lines = [f"{person.slug}: Immich backfill {'on' if found.on else 'off'}",
             f"Immich user and key: {'saved' if found.key_saved else 'missing'}",
             INDEPENDENT.format(state=found.imports_state),
             f"Mapped to Immich: {found.mapped}",
             f"  of them already in Immich with the same bytes (not uploaded again): {found.duplicates}",
             f"Motion videos already inside their uploaded still (not uploaded again): {covered(opened, person)}"]
    if found.exceptions:
        lines.append("Exceptions:")
        lines.extend(f"  {reason}: {count} ({text})" for reason, count, text in found.exceptions)
    else:
        lines.append("Exceptions: none")
    lines.append(f"Declined (in Immich's trash, not sent again): {found.declined}")
    lines.append(f"Left out of Immich by you: {found.left_out}")
    lines.append("Last backfill run: never" if found.last_run is None else f"Last backfill run: {managed_switch_command.duration(now - found.last_run)} ago")
    lines.append(f"Local items left to process: {found.left}")
    return lines


def locked(opened: Session, person: Person) -> tuple[bool, tuple[str | None, str | None]]:
    db.write_lock(opened)
    opened.refresh(person)
    return is_on(person), (person.immich_user_id, person.immich_api_key_sealed)


def turn_on(opened: Session, settings: config.Settings, person: Person, now: float, client: immich.Client | None = None) -> Result:
    validated: tuple[str | None, str | None] | None = None
    probe = person
    for _ in range(managed_switch_command.CHECK_TRIES):
        already, credentials = locked(opened, person)
        if already:
            opened.commit()
            opened.refresh(person)
            return Result(True, (ALREADY.format(state="on"), *status_lines(opened, person, now)))
        if validated == credentials:
            break
        opened.rollback()
        probe = Person(slug=person.slug, immich_user_id=credentials[0], immich_api_key_sealed=credentials[1])
        if not enrich_gate.may_use(opened, settings, person, now):
            return Result(False, (f"{person.slug}: {enrich_gate.ENDED_TEXT}",))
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
    opened.commit()
    opened.refresh(person)
    return Result(True, (*status_lines(opened, person, now), ON_NOTE, *managed_switch_command.administrator_note(settings, probe, client)))


def turned_on(done: Result) -> bool:
    return done.ok and ON_NOTE in done.lines


def started_now(done: Result) -> Result:
    return Result(done.ok, tuple(STARTED_NOTE if line == ON_NOTE else line for line in done.lines))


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

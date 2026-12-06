from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from darkroom import config
from darkroom.domain import events
from darkroom.storage import db, stored_settings

CHANGED_EVENT = "setting_changed"
BY_NAME = {tunable.name: tunable for tunable in config.TUNABLES}
Rows = dict[str, tuple[str | None, str | None]]


@dataclass(frozen=True)
class Shown:
    value: config.TunableValue
    stored: bool


def current(rows: Rows) -> dict[str, Shown]:
    shown: dict[str, Shown] = {}
    for tunable in config.TUNABLES:
        found = stored_settings.stored_tunable(tunable, rows)
        shown[tunable.name] = Shown(config.default_of(tunable) if found is None else found, found is not None)
    return shown


def read(opened: Session) -> dict[str, Shown]:
    return current(stored_settings.stored_tunables(opened))


def changed_detail(before: config.TunableValue, after: config.TunableValue, suffix: str) -> str:
    return f"{config.tunable_shown(before)} → {config.tunable_shown(after)}{suffix}"


def change(opened: Session, wanted: Mapping[str, config.TunableValue], by: int | None, now: float) -> list[str]:
    db.write_lock(opened)
    before = read(opened)
    done = []
    for tunable in config.TUNABLES:
        if tunable.name not in wanted:
            continue
        after = wanted[tunable.name]
        if before[tunable.name].stored and before[tunable.name].value == after:
            continue
        stored_settings.store_tunable(opened, tunable, after, now)
        if before[tunable.name].value != after:
            events.record(opened, now, CHANGED_EVENT, tunable.name, changed_detail(before[tunable.name].value, after, "" if by is None else f", by person {by}"))
            done.append(tunable.name)
    return done


def note_for(tunable: config.Tunable, raw: str, rows: Rows, carrying: bool) -> str:
    if stored_settings.stored_tunable(tunable, rows) is not None:
        return config.ignored_tunable_note(tunable)
    value = config.tunable_value(tunable, raw)
    if value is None:
        return config.invalid_tunable_note(tunable)
    return config.carried_note(tunable, value) if carrying else config.pending_tunable_note(tunable, value)


def environment_notes(rows: Rows, given: Mapping[str, str]) -> list[str]:
    return [note_for(tunable, raw, rows, carrying=False) for tunable, raw in config.tunables_in_environment(given).items()]


def carry_over(engine: Engine, given: Mapping[str, str], now: float) -> list[str]:
    found = config.tunables_in_environment(given)
    if not found:
        return []
    notes = []
    with db.session(engine, writing=True) as opened:
        rows = stored_settings.stored_tunables(opened)
        for tunable, raw in found.items():
            notes.append(note_for(tunable, raw, rows, carrying=True))
            value = config.tunable_value(tunable, raw)
            if stored_settings.stored_tunable(tunable, rows) is not None or value is None:
                continue
            stored_settings.store_tunable(opened, tunable, value, now)
            if value != config.default_of(tunable):
                events.record(opened, now, CHANGED_EVENT, tunable.name, changed_detail(config.default_of(tunable), value, f", carried over from {tunable.variable}"))
    return notes

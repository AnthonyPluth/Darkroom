from __future__ import annotations

import contextlib
import hashlib
import threading
import time
from collections import Counter
from collections.abc import Callable, Hashable, Iterable, Iterator
from dataclasses import dataclass
from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from darkroom import dates, monitoring
from darkroom.storage import db
from darkroom.storage.models import ManagedImportReceipt, TickAttempt

STEP_SECONDS: Final = 240.0
FIRST_WAIT: Final = 60.0
MOST_DOUBLINGS: Final = 11
DAY: Final = 24 * 3600.0
HOUR: Final = 3600.0
POLLS_ACROSS_TICKS: Final = 5
SUMMARY: Final = ("considered", "done", "unchanged", "failed", "resting")
ROWS_AT_A_TIME: Final = 500
QUIET_SECONDS: Final = 1.0
Signature = tuple[Hashable, ...]


class Step:
    def __init__(self, name: str, seconds: float | None = STEP_SECONDS, clock: Callable[[], float] = time.monotonic) -> None:
        self.name, self.seconds, self.clock = name, seconds, clock
        self.started = clock()
        self.counts: Counter[str] = Counter()
        self.slowest: tuple[int, float] | None = None
        self.stopped = False

    def over(self) -> bool:
        if not self.stopped and self.seconds is not None and self.clock() - self.started >= self.seconds:
            self.stopped = True
        return self.stopped

    def count(self, outcome: str, by: int = 1) -> None:
        self.counts[outcome] += by

    @contextlib.contextmanager
    def item(self, number: int) -> Iterator[None]:
        began = self.clock()
        self.counts["considered"] += 1
        try:
            yield
        finally:
            spent = self.clock() - began
            if self.slowest is None or spent > self.slowest[1]:
                self.slowest = (number, spent)

    def fields(self) -> dict[str, int | str | bool]:
        found: dict[str, int | str | bool] = {"step": self.name, **{name: self.counts[name] for name in SUMMARY},
                                              "seconds": round(self.clock() - self.started), "stopped": self.stopped}
        if self.slowest is not None:
            found |= {"slowest": self.slowest[0], "slowest_ms": round(self.slowest[1] * 1000)}
        return found

    def log(self) -> None:
        fields = self.fields()
        if any(self.counts[name] for name in SUMMARY) or self.stopped or self.clock() - self.started >= QUIET_SECONDS:
            monitoring.log("finish step", **fields)


Key = tuple[str, int]


def digest(signature: Signature) -> str:
    return hashlib.sha256(repr(signature).encode()).hexdigest()


def wall_clock() -> float:
    return dates.utc_now().timestamp()


def wait_of(tries: int, longest: float) -> float:
    wait: float = FIRST_WAIT * 2 ** min(tries, MOST_DOUBLINGS)
    return min(wait, longest)


@dataclass
class Rested:
    signature: str
    tries: int
    last: float
    following: float


@dataclass
class Told:
    step: str | None
    outcome: str | None
    tried_at: float | None
    tick_started_at: float | None
    step_started_at: float | None


class Memory:
    def __init__(self) -> None:
        self.seen: dict[Key, Rested] = {}
        self.told: dict[Key, Told] = {}
        self.dirty: set[Key] = set()
        self.loaded = False
        self.guard = threading.RLock()


class Rest:
    def __init__(self, remembers: bool = True, wall: Callable[[], float] = wall_clock, memory: Memory | None = None) -> None:
        self.remembers, self.wall = remembers, wall
        self.memory = memory or Memory()
        self.seen, self.told, self.dirty, self.guard = self.memory.seen, self.memory.told, self.memory.dirty, self.memory.guard
        self.reached: dict[str, int] = {}
        self.step: str | None = None
        self.tick_started_at: float | None = None
        self.step_started_at: float | None = None

    @property
    def loaded(self) -> bool:
        return self.memory.loaded

    def beside(self) -> Rest:
        return Rest(self.remembers, self.wall, self.memory)

    def tries(self, kind: str, number: int, signature: Signature) -> int:
        found = self.seen.get((kind, number))
        return 0 if found is None or found.signature != digest(signature) else found.tries

    def resting(self, kind: str, number: int, signature: Signature, now: float, longest: float = DAY) -> bool:
        found = self.seen.get((kind, number))
        if found is None or found.signature != digest(signature):
            return False
        return now - found.last < wait_of(found.tries, longest) and now < found.following

    def unchanged(self, kind: str, number: int, signature: Signature, now: float, longest: float = DAY, outcome: str = "unchanged") -> None:
        if not self.remembers:
            return
        with self.guard:
            tries = self.tries(kind, number, signature) + 1
            self.seen[(kind, number)] = Rested(digest(signature), tries, now, now + wait_of(tries, longest))
            self.tell(kind, number, outcome, now)

    def wake(self, kind: str, number: int, now: float) -> None:
        with self.guard:
            found = self.seen.get((kind, number))
            if found is not None and found.following > now:
                found.following = now
                self.dirty.add((kind, number))

    def ended(self, kind: str, number: int, outcome: str, now: float) -> None:
        if self.remembers:
            self.tell(kind, number, outcome, now)

    def tell(self, kind: str, number: int, outcome: str, tried_at: float | None = None) -> None:
        with self.guard:
            earlier = self.told.get((kind, number))
            when = tried_at if tried_at is not None else None if earlier is None else earlier.tried_at
            self.told[(kind, number)] = Told(self.step, outcome, when, self.tick_started_at, self.step_started_at)
            self.dirty.add((kind, number))

    def forget(self, kind: str, number: int) -> None:
        with self.guard:
            if self.seen.pop((kind, number), None) is not None:
                self.dirty.add((kind, number))

    def polls(self, kind: str, number: int, signature: Signature, polls: int = POLLS_ACROSS_TICKS) -> tuple[int, bool]:
        if not self.remembers:
            return polls, True
        return 1, self.tries(kind, number, signature) + 1 >= polls

    def from_last(self, kind: str, numbers: Iterable[int]) -> list[int]:
        listed = list(numbers)
        last = self.reached.get(kind)
        if last is None:
            return listed
        return [number for number in listed if number > last] + [number for number in listed if number <= last]

    def stopped_at(self, kind: str, number: int | None) -> None:
        if number is None or not self.remembers:
            self.reached.pop(kind, None)
        else:
            self.reached[kind] = number

    def within(self, kind: str, numbers: Iterable[int], step: Step | None) -> Iterator[int]:
        ordered = self.from_last(kind, numbers)
        last: int | None = None
        for index, number in enumerate(ordered):
            if step is not None and step.over():
                if last is not None:
                    self.stopped_at(kind, last)
                self.not_reached(kind, ordered[index:])
                return
            last = number
            yield number
        self.stopped_at(kind, None)

    def not_reached(self, kind: str, numbers: Iterable[int]) -> None:
        if self.remembers:
            for number in numbers:
                self.tell(kind, number, "not_reached")

    def turn(self, kind: str, step: Step | None) -> bool:
        second_first = kind in self.reached
        self.stopped_at(kind, None if second_first or step is None or not step.stopped else 1)
        return second_first

    def failing_last(self, kind: str, numbers: Iterable[int]) -> list[int]:
        listed = list(numbers)
        with self.guard:
            seen = {number for each, number in self.seen if each == kind}
        return [number for number in listed if number not in seen] + [number for number in listed if number in seen]

    def begin(self, opened: Session, name: str, now: float | None) -> None:
        self.load(opened)
        self.step, self.tick_started_at, self.step_started_at = name, now, self.wall()

    def load(self, opened: Session) -> None:
        if not self.remembers or self.loaded:
            return
        with self.guard:
            if self.loaded:
                return
            try:
                rows = self.read(opened)
            except Exception as error:
                opened.rollback()
                monitoring.log("tick memory not read", error=type(error).__name__)
                return
            self.memory.loaded = True
            for row in rows:
                key = (row.kind, row.number)
                if key in self.dirty:
                    continue
                if row.signature is not None and row.waited_from is not None and row.next_try_at is not None:
                    self.seen[key] = Rested(row.signature, row.tries, row.waited_from, row.next_try_at)
                self.told[key] = Told(row.step, row.outcome, row.last_try_at, row.tick_started_at, row.step_started_at)

    def read(self, opened: Session) -> list[TickAttempt]:
        return list(opened.scalars(select(TickAttempt)))

    def save(self, opened: Session) -> None:
        if not self.remembers or not self.dirty:
            return
        with self.guard:
            keys = sorted(self.dirty)
            self.dirty.difference_update(keys)
        try:
            self.write(opened, keys)
        except Exception as error:
            opened.rollback()
            with self.guard:
                self.dirty.update(keys)
            monitoring.log("tick memory not saved", step=self.step or "none", rows=len(keys), error=type(error).__name__)

    def write(self, opened: Session, keys: list[Key]) -> None:
        db.write_lock(opened)
        for kind in sorted({kind for kind, _ in keys}):
            numbers = [number for each, number in keys if each == kind]
            for start in range(0, len(numbers), ROWS_AT_A_TIME):
                chunk = numbers[start:start + ROWS_AT_A_TIME]
                found = {row.number: row for row in opened.scalars(select(TickAttempt).where(TickAttempt.kind == kind, TickAttempt.number.in_(chunk)))}
                for number in chunk:
                    row = found.get(number) or TickAttempt(kind=kind, number=number)
                    self.fill(row, (kind, number))
                    opened.add(row)
        opened.commit()

    def fill(self, row: TickAttempt, key: Key) -> None:
        with self.guard:
            rested, told = self.seen.get(key), self.told.get(key)
        if told is not None:
            row.step, row.outcome, row.tick_started_at, row.step_started_at = told.step, told.outcome, told.tick_started_at, told.step_started_at
        row.last_try_at = told.tried_at if told is not None and told.tried_at is not None else None if rested is None else rested.last
        found = (rested.signature, rested.tries, rested.last, rested.following) if rested is not None else (None, 0, None, None)
        row.signature, row.tries, row.waited_from, row.next_try_at = found


class Items:
    def __init__(self) -> None:
        self.guard = threading.Condition()
        self.busy: dict[tuple[str, int], tuple[int, int]] = {}
        self.local = threading.local()

    @contextlib.contextmanager
    def one_at_a_time(self, kind: str, number: int) -> Iterator[None]:
        key, me = (kind, number), threading.get_ident()
        with self.guard:
            owner = self.busy.get(key)
            if owner is not None and owner[0] == me:
                self.busy[key] = (me, owner[1] + 1)
                waits = None
            else:
                waits = owner is not None
        if waits is not None:
            if waits:
                self.told_to_wait(kind)
            with self.guard:
                while key in self.busy:
                    self.guard.wait()
                self.busy[key] = (me, 1)
        try:
            yield
        finally:
            self.let_go(key, me)

    @contextlib.contextmanager
    def if_free(self, kind: str, number: int) -> Iterator[bool]:
        key, me = (kind, number), threading.get_ident()
        with self.guard:
            owner = self.busy.get(key)
            free = owner is None or owner[0] == me
            if free:
                self.busy[key] = (me, 1 if owner is None else owner[1] + 1)
        if not free:
            yield False
            return
        try:
            yield True
        finally:
            self.let_go(key, me)

    def let_go(self, key: tuple[str, int], me: int) -> None:
        with self.guard:
            held = self.busy[key][1]
            if held > 1:
                self.busy[key] = (me, held - 1)
            else:
                del self.busy[key]
                self.guard.notify_all()

    def told_to_wait(self, kind: str) -> None:
        waiting: Callable[[str], None] | None = getattr(self.local, "waiting", None)
        if waiting is not None:
            waiting(kind)

    @contextlib.contextmanager
    def telling(self, waiting: Callable[[str], None]) -> Iterator[None]:
        self.local.waiting = waiting
        try:
            yield
        finally:
            self.local.waiting = None


ITEMS: Final = Items()
RECEIPT: Final = "receipt"


def receipt_signatures(opened: Session, receipt_ids: Iterable[int]) -> dict[int, Signature]:
    wanted = sorted(set(receipt_ids))
    found: dict[int, Signature] = {}
    model = ManagedImportReceipt
    for start in range(0, len(wanted), ROWS_AT_A_TIME):
        chunk = wanted[start:start + ROWS_AT_A_TIME]
        rows = opened.execute(select(model.id, model.state, model.updated_at, model.metadata_hold, model.hold_facts, model.expected_metadata, model.send_attempts,
                                     model.asset_id).where(model.id.in_(chunk))).all()
        found.update({row[0]: tuple(row[1:]) for row in rows})
    return found


def isolated(opened: Session, name: str, work: Callable[[Step], object], seconds: float | None = STEP_SECONDS,
             clock: Callable[[], float] = time.monotonic, beat: Callable[[str], None] | None = None, rest: Rest | None = None,
             now: float | None = None) -> Step:
    if rest is not None:
        rest.begin(opened, name, now)
    step = Step(name, seconds, clock)
    if beat is not None:
        beat(name)
    try:
        work(step)
    except Exception as error:
        opened.rollback()
        step.count("failed")
        monitoring.log("finish step failed", step=name, error=type(error).__name__)
    finally:
        step.log()
        if rest is not None:
            rest.save(opened)
    return step

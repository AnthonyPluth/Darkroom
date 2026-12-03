from __future__ import annotations

import contextlib
import time
from collections import Counter
from collections.abc import Callable, Hashable, Iterable, Iterator
from dataclasses import dataclass
from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from darkroom import monitoring
from darkroom.storage.models import ManagedImportReceipt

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


@dataclass
class Rested:
    signature: Signature
    tries: int
    last: float


class Rest:
    def __init__(self, remembers: bool = True) -> None:
        self.remembers = remembers
        self.seen: dict[tuple[str, int], Rested] = {}
        self.reached: dict[str, int] = {}

    def tries(self, kind: str, number: int, signature: Signature) -> int:
        found = self.seen.get((kind, number))
        return 0 if found is None or found.signature != signature else found.tries

    def resting(self, kind: str, number: int, signature: Signature, now: float, longest: float = DAY) -> bool:
        found = self.seen.get((kind, number))
        if found is None or found.signature != signature:
            return False
        wait: float = FIRST_WAIT * 2 ** min(found.tries, MOST_DOUBLINGS)
        return now - found.last < min(wait, longest)

    def unchanged(self, kind: str, number: int, signature: Signature, now: float) -> None:
        if not self.remembers:
            return
        self.seen[(kind, number)] = Rested(signature, self.tries(kind, number, signature) + 1, now)

    def forget(self, kind: str, number: int) -> None:
        self.seen.pop((kind, number), None)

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
        last: int | None = None
        for number in self.from_last(kind, numbers):
            if step is not None and step.over():
                if last is not None:
                    self.stopped_at(kind, last)
                return
            last = number
            yield number
        self.stopped_at(kind, None)

    def turn(self, kind: str, step: Step | None) -> bool:
        second_first = kind in self.reached
        self.stopped_at(kind, None if second_first or step is None or not step.stopped else 1)
        return second_first

    def failing_last(self, kind: str, numbers: Iterable[int]) -> list[int]:
        listed = list(numbers)
        seen = {number for each, number in self.seen if each == kind}
        return [number for number in listed if number not in seen] + [number for number in listed if number in seen]


def receipt_signature(row: ManagedImportReceipt) -> Signature:
    return (row.state, row.updated_at, row.metadata_hold, row.hold_facts, row.expected_metadata, row.send_attempts, row.asset_id)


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
             clock: Callable[[], float] = time.monotonic, beat: Callable[[str], None] | None = None) -> Step:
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
    return step

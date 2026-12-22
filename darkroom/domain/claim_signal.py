from __future__ import annotations

import threading

from sqlalchemy import event
from sqlalchemy.orm import Session

MARK = "browser_jobs_to_claim"


class Signal:
    def __init__(self) -> None:
        self.changed = threading.Condition()
        self.fired = 0

    def seen(self) -> int:
        with self.changed:
            return self.fired

    def fire(self) -> None:
        with self.changed:
            self.fired += 1
            self.changed.notify_all()

    def wait(self, seen: int, seconds: float) -> bool:
        with self.changed:
            return self.changed.wait_for(lambda: self.fired != seen, max(0.0, seconds))


SIGNAL = Signal()


def after_commit(opened: Session) -> None:
    opened.info[MARK] = True


def fire_when_committed(opened: Session) -> None:
    if not opened.in_nested_transaction() and opened.info.pop(MARK, False):
        SIGNAL.fire()


def forget_when_rolled_back(opened: Session) -> None:
    if not opened.in_nested_transaction():
        opened.info.pop(MARK, None)


event.listen(Session, "after_commit", fire_when_committed)
event.listen(Session, "after_rollback", forget_when_rolled_back)

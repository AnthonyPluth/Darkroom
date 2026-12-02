from __future__ import annotations

import time
from collections.abc import Callable
from typing import Final, Literal, get_args

from sqlalchemy.orm import Session

from darkroom import monitoring
from darkroom.storage.models import ImportRun

Phase = Literal["fill_pending", "measure", "judge", "decide", "canonicalise", "leave_out", "sidecars", "send_to_immich", "count", "rescan", "report"]
PHASES: Final = get_args(Phase)
SECONDS_BETWEEN_WRITES: Final = 5.0
SECONDS_BETWEEN_LOGS: Final = 60.0


class FinishProgress:

    def __init__(self, opened: Session, row: ImportRun, export_id: int, relock: Callable[[], None] = lambda: None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.opened = opened
        self.row = row
        self.export_id = export_id
        self.relock = relock
        self.clock = clock
        self.done = 0
        self.written_at = self.logged_at = clock()

    def begin(self, phase: Phase, total: int | None = None) -> None:
        total = total or None
        self.done = 0
        self.row.phase, self.row.phase_done, self.row.phase_total = phase, None if total is None else 0, total
        self.write()
        self.logged_at = self.written_at
        counts = {} if total is None else {"total": total}
        monitoring.log("finish phase", export=self.export_id, phase=phase, **counts)

    def step(self, count: int = 1) -> None:
        self.done += count
        now = self.clock()
        if self.row.phase_total is None:
            return
        if now - self.written_at >= SECONDS_BETWEEN_WRITES:
            self.row.phase_done = min(self.done, self.row.phase_total)
            self.write()
        if now - self.logged_at >= SECONDS_BETWEEN_LOGS:
            self.logged_at = now
            monitoring.log("finish progress", export=self.export_id, phase=self.row.phase or "", done=self.done, total=self.row.phase_total)

    def clear(self) -> None:
        self.row.phase = self.row.phase_done = self.row.phase_total = None

    def write(self) -> None:
        self.opened.commit()
        self.relock()
        self.written_at = self.clock()

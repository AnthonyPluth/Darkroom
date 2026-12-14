from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from darkroom import config, dates, monitoring
from darkroom.domain import backfill, hold_automatic, hold_resolutions, holds, immich_reconcile, run_requests, same_shot_resolution
from darkroom.domain.ingest import finish_export, hold_apply, offset_release, run, same_shot_apply, tick_steps
from darkroom.providers import immich
from darkroom.storage.models import Export, ManagedBackfillItem, ManagedImportIntent, ManagedImportReceipt, Person
from darkroom.storage.paths import Photos

AUTOMATIC: Final = "automatic hold resolutions"
RESOLUTIONS: Final = "hold resolutions"
OFFSETS: Final = "offset releases"
SAME_SHOT_RELEASES: Final = "same-shot releases"
SAME_SHOT_UPLOADS: Final = "same-shot uploads"
BACKFILL: Final = "backfill"
LABELS: Final = {AUTOMATIC: "Automatic decision", RESOLUTIONS: "Saved decision", OFFSETS: "Offset release", SAME_SHOT_RELEASES: "Same-shot release",
                 SAME_SHOT_UPLOADS: "Same-shot upload", BACKFILL: "Backfill"}
PHRASES: Final = {
    "recorded": "recorded",
    "verified": "Immich's copy was read back and matches",
    "sent": "sent to Immich and checked",
    "released": "released",
    "reheld": "held again for you to decide",
    "still_held": "still held",
    "not_released": "not released yet",
    "unverified": "Immich's copy could not be checked yet; Darkroom tries again",
    "unsent": "not finished in Immich yet; Darkroom tries again",
    "not_applied": "could not be carried out yet; Darkroom tries again",
    "unreadable": "the photo's copy could not be read",
    "immich_failed": "Immich could not be reached or an import was running; Darkroom tries again",
    "gone": "nothing left to carry out",
    "not_bound": "its person or Immich account changed, so nothing was sent",
    "mapped": "Immich holds it now",
    "declined": "Immich's copy is in its trash, so Darkroom leaves it there and sends nothing",
    "exception": "tried again; it still needs a look",
    "retried": "tried again; Darkroom tries again on the next backfill run",
    "postponed": "Immich could not be reached; Darkroom tries again on the next backfill run",
    "share": "the share check failed, so nothing was tried",
}
NOTHING: Final = "Nothing to run now: no step of the import tick is waiting for this photo."
FAILED: Final = "The run stopped with an error before it finished. Darkroom tries again on its next tick."
WAITING_TICK: Final = "Waiting for the import tick to finish with this photo."
WAITING_BATCH: Final = "Waiting for this person's backfill batch to finish."
WAITING_LINES: Final = {tick_steps.RECEIPT: WAITING_TICK, backfill.PERSON: WAITING_BATCH}
WAITING_ACCOUNT: Final = "Waiting for an import of this photo's Google account to finish."
GAVE_UP_ACCOUNT: Final = "An import of this photo's Google account kept running for an hour, so this run did not start. Darkroom tries again on its next tick."
GAVE_UP_BATCH: Final = "This person's backfill batch kept running for an hour, so this run did not start. Darkroom tries again on its next backfill run."
ACCOUNT_WAIT: Final = 3600.0
LINE: Final = 300

Ran = tuple[str, str, str]
Finish = tuple[str, str | None, str, str, float]


def wall() -> float:
    return dates.utc_now().timestamp()


def never(opened: Session) -> str | None:
    return None


def not_stopping() -> bool:
    return False


def nobody(person_id: int) -> bool:
    return False


@dataclass
class Runner:
    settings: config.Settings
    rest: tick_steps.Rest
    tools: run.Tools = field(default_factory=run.Tools)
    clock: Callable[[], float] = wall
    stopping: Callable[[], bool] = not_stopping
    share_problem: Callable[[Session], str | None] = never
    client: immich.Client | None = None
    backfill_tools: backfill.Tools | None = None
    left: dict[int, Finish] = field(default_factory=dict)
    batch_asked: Callable[[int], bool] = nobody
    deferred: set[int] = field(default_factory=set)
    photos: Photos = field(init=False)

    def __post_init__(self) -> None:
        self.photos = Photos(self.settings.photos_root)

    def drain(self, opened: Session) -> int:
        for left_id, finished in sorted(self.left.items()):
            self.finished(opened, left_id, *finished)
        counts = dict.fromkeys(run_requests.OUTCOMES, 0)
        ran = 0
        passed: set[int] = set()
        while not self.stopping():
            request_id = run_requests.next_queued(opened, passed)
            opened.rollback()
            if request_id is None:
                break
            passed.add(request_id)
            outcome = self.run_one(opened, request_id)
            if outcome is not None:
                ran += 1
                counts[outcome] += 1
        if ran:
            monitoring.log("run now", ran=ran, **counts)
        return ran

    def run_one(self, opened: Session, request_id: int) -> str | None:
        found = run_requests.one(opened, request_id)
        asked = None if found is None or found.state != "queued" else (found.kind, found.item_id, found.asked_at, found.result)
        opened.rollback()
        if asked is None:
            self.deferred.discard(request_id)
            return None
        kind, item_id, asked_at, shown = asked
        with self.claimed(opened, request_id, kind, item_id) as waits:
            if waits is not None:
                line, gave_up = waits
                if self.clock() - asked_at < ACCOUNT_WAIT:
                    if shown != line:
                        run_requests.waiting(opened, request_id, line, "queued")
                    return None
                if run_requests.start(opened, request_id, self.clock()) is None:
                    return None
                return self.finished(opened, request_id, "done", None, "nothing", gave_up, self.clock())
            if run_requests.start(opened, request_id, self.clock()) is None:
                return None
            return self.begun(opened, request_id, kind, item_id, asked_at if request_id in self.deferred else None)

    @contextlib.contextmanager
    def claimed(self, opened: Session, request_id: int, kind: str, item_id: int) -> Iterator[tuple[str, str] | None]:
        if kind == run_requests.HOLD:
            yield (WAITING_ACCOUNT, GAVE_UP_ACCOUNT) if self.account_busy(opened, item_id) else None
            return
        person_id = opened.scalar(select(ManagedBackfillItem.person_id).where(ManagedBackfillItem.id == item_id))
        batched = person_id is not None and self.batch_asked(person_id) and bool(backfill.retried_of(opened, [item_id]))
        opened.rollback()
        if person_id is None:
            yield None
            return
        if batched:
            self.deferred.add(request_id)
            yield WAITING_BATCH, GAVE_UP_BATCH
            return
        with tick_steps.ITEMS.if_free(backfill.PERSON, person_id) as free:
            yield None if free else (WAITING_BATCH, GAVE_UP_BATCH)

    def begun(self, opened: Session, request_id: int, kind: str, item_id: int, batched: float | None) -> str:
        with tick_steps.ITEMS.telling(lambda lock: run_requests.waiting(opened, request_id, WAITING_LINES.get(lock, WAITING_TICK))):
            try:
                state, step, outcome, line = self.carried_out(opened, kind, item_id, batched)
            except Exception as error:
                opened.rollback()
                monitoring.log("run now failed", kind=kind, error=type(error).__name__)
                state, step, outcome, line = "failed", None, "failed", FAILED
        return self.finished(opened, request_id, state, step, outcome, line[:LINE], self.clock())

    def finished(self, opened: Session, request_id: int, state: str, step: str | None, outcome: str, line: str, at: float) -> str:
        try:
            run_requests.finish(opened, request_id, state, step, outcome, line, at)
        except Exception as error:
            opened.rollback()
            monitoring.log("run now result not saved", error=type(error).__name__)
            self.left[request_id] = (state, step, outcome, line, at)
        else:
            self.left.pop(request_id, None)
            self.deferred.discard(request_id)
        return outcome

    def carried_out(self, opened: Session, kind: str, item_id: int, batched: float | None) -> tuple[str, str | None, str, str]:
        ran = self.hold(opened, item_id) if kind == run_requests.HOLD else self.backfill(opened, item_id, batched)
        if not ran:
            return "done", None, "nothing", NOTHING
        outcome = summed([summary for _, summary, _ in ran])
        return "failed" if outcome == "failed" else "done", ran[-1][0], outcome, line_of(ran)

    def hold(self, opened: Session, receipt_id: int) -> list[Ran]:
        with tick_steps.ITEMS.one_at_a_time(tick_steps.RECEIPT, receipt_id):
            ran = self.hold_steps(opened, receipt_id)
        self.rest.save(opened)
        return ran

    def account_busy(self, opened: Session, receipt_id: int) -> bool:
        account_id = account_of(opened, receipt_id)
        opened.rollback()
        if account_id is None:
            return False
        try:
            with run.account_lock(self.settings, account_id):
                return False
        except run.Busy:
            return True

    def hold_steps(self, opened: Session, receipt_id: int) -> list[Ran]:
        now = self.clock()
        ran: list[Ran] = []
        source = self.source(opened)
        if receipt_id in hold_automatic.due(opened, receipt_id):
            recorded = hold_automatic.record_held(opened, receipt_id, now)
            ran.append((AUTOMATIC, "done" if recorded else "unchanged", "recorded" if recorded else "not_applied"))
        else:
            opened.rollback()
        tried = self.resolutions(opened, receipt_id, now, source, set(), ran)
        with self.step(opened, OFFSETS):
            ran.extend((OFFSETS, offset_release.summed(outcome), outcome)
                       for _, outcome in offset_release.release_now(opened, self.settings, self.photos, receipt_id, now, self.tools, source, self.rest))
        if same_shot_resolution.release_pending(opened, now, receipt_id):
            ran.append((SAME_SHOT_RELEASES, "done", "released"))
        with self.step(opened, SAME_SHOT_UPLOADS):
            sent = same_shot_apply.send_now(opened, self.settings, self.photos, receipt_id, now, self.tools, source, self.rest)
        if sent is not None:
            ran.append((SAME_SHOT_UPLOADS, same_shot_apply.summed(sent), sent))
        self.resolutions(opened, receipt_id, now, source, tried, ran)
        return ran

    def resolutions(self, opened: Session, receipt_id: int, now: float, source: hold_apply.ImportSource, tried: set[int], ran: list[Ran]) -> set[int]:
        waiting = [number for number in hold_resolutions.due(opened, receipt_id) if number not in tried]
        opened.rollback()
        for resolution_id in waiting:
            with self.step(opened, RESOLUTIONS):
                outcome, _ = hold_apply.apply_now(opened, self.settings, self.photos, resolution_id, now, self.tools, source, self.rest)
            ran.append((RESOLUTIONS, hold_apply.summed(outcome), outcome))
            tried.add(resolution_id)
        return tried

    @contextlib.contextmanager
    def step(self, opened: Session, name: str) -> Iterator[None]:
        self.rest.begin(opened, name, None)
        try:
            yield
        finally:
            self.rest.save(opened)

    def source(self, opened: Session) -> hold_apply.ImportSource:
        pictures = finish_export.Pictures()

        def found(stack: contextlib.ExitStack, receipt: ManagedImportReceipt, export: Export, person: Person) -> hold_apply.Source:
            return finish_export.source_for_resolution(opened, self.settings, self.photos, stack, receipt, export, person, pictures)
        return found

    def backfill(self, opened: Session, row_id: int, batched: float | None) -> list[Ran] | None:
        before = opened.get(ManagedBackfillItem, row_id, populate_existing=True)
        if before is not None and batched is not None and before.checked_at >= batched:
            batch = backfill_ran(opened, before, before.since >= batched)
            opened.rollback()
            return batch
        reason = None if before is None else before.reason
        opened.rollback()
        refused = self.share_problem(opened)
        opened.rollback()
        if refused is not None:
            return [(BACKFILL, "unchanged", "share")]
        try:
            found = backfill.run_item(opened, self.settings, self.photos, row_id, self.clock(), self.client, self.backfill_tools, self.tools.notifier)
        except (immich.ImmichFailed, immich.NotConfigured, immich_reconcile.NotReady, OSError):
            opened.rollback()
            return [(BACKFILL, "failed", "postponed")]
        if found is None:
            return []
        report, after = found
        if report.handled == 0:
            return []
        if after is None:
            return [(BACKFILL, "done", "mapped")]
        return backfill_ran(opened, after, after.reason != reason)


def backfill_ran(opened: Session, after: ManagedBackfillItem, changed: bool) -> list[Ran]:
    if after.outcome in backfill.SETTLED and after.reason is None:
        return [(BACKFILL, "done", "mapped")]
    if after.outcome == backfill.DECLINED and after.reason is None:
        return [(BACKFILL, "done", "declined")]
    if backfill.retried_of(opened, [after.id]):
        return [(BACKFILL, "unchanged", "retried")]
    return [(BACKFILL, "done" if changed else "unchanged", "exception")]


def account_of(opened: Session, receipt_id: int) -> int | None:
    found = opened.execute(select(ManagedImportReceipt.resource_key, Export.account_id).join(ManagedImportIntent, ManagedImportIntent.id == ManagedImportReceipt.intent_id)
                           .join(Export, Export.id == ManagedImportIntent.export_id).where(ManagedImportReceipt.id == receipt_id, ManagedImportIntent.kind == "import")).first()
    if found is None or holds.source_of(found[0]) != "import":
        return None
    return int(found[1])


def summed(outcomes: list[str]) -> str:
    if "failed" in outcomes:
        return "failed"
    return "done" if "done" in outcomes else "unchanged"


def line_of(ran: list[Ran]) -> str:
    parts = [f"{LABELS[step]}: {PHRASES.get(raw, 'nothing changed')}." for step, _, raw in ran]
    return " ".join(parts)


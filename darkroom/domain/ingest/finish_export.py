from __future__ import annotations

import contextlib
import json
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from itertools import batched
from typing import Final, NamedTuple

from sqlalchemy import ColumnElement, func, select, update
from sqlalchemy.orm import Session

from darkroom import config, monitoring
from darkroom.domain import alerts, dedupe, events, exports, hold_automatic, holds, managed_compound, managed_ingest, managed_switch, same_shot, same_shot_resolution
from darkroom.domain.ingest import finish_progress, hold_apply, offset_release, pairing, part_ingest, part_pairing, run, same_shot_apply, tick_steps, vanished_copies
from darkroom.providers import immich
from darkroom.storage import db, paths
from darkroom.storage.models import Alert, DedupeDecision, Export, ExportPart, ImportRun, ManagedImportReceipt, Person, TakeoutEntry, TakeoutSidecar
from darkroom.storage.paths import Photos

COMMIT_HOOK: Callable[[], None] | None = None

ACTIONS: Final[dict[int, dedupe.Action]] = {1: "skip", 2: "skip", 3: "skip", 4: "review", 5: "google_only"}
UNDECIDED: Final = frozenset({part_ingest.WAITING_SIDECAR, part_ingest.WAITING_EXPORT, part_ingest.LISTED})
STILL_OPEN: Final = ("downloading", "downloaded", "importing")
GAVE_UP: Final = ("failed", "expired")
FETCH_ROWS: Final = 5000
ROWS_AT_A_TIME: Final = 200


class UploadsPending(RuntimeError):
    pass


class Row(NamedTuple):
    id: int
    name: str
    kind: str
    bytes: int
    sha1: str | None
    copy_of_id: int | None
    decision_id: int | None
    sidecar_entry_id: int | None


@dataclass(frozen=True)
class Unit:
    item: pairing.TakeoutItem
    root: TakeoutEntry
    sidecar_id: int | None
    sidecar_entry_id: int | None = None

    @property
    def path(self) -> str:
        return str(self.item.path)

    @property
    def root_id(self) -> int:
        return self.root.id

    @property
    def bytes(self) -> int:
        return self.root.bytes


class Listed(Unit):
    opened: Session
    row: Row

    def __init__(self, item: pairing.TakeoutItem, sidecar_id: int | None, opened: Session, row: Row, sidecar_entry_id: int | None = None) -> None:
        object.__setattr__(self, "item", item)
        object.__setattr__(self, "sidecar_id", sidecar_id)
        object.__setattr__(self, "sidecar_entry_id", sidecar_entry_id)
        object.__setattr__(self, "opened", opened)
        object.__setattr__(self, "row", row)

    @property
    def root(self) -> TakeoutEntry:
        found = self.opened.get(TakeoutEntry, self.row.id)
        assert found is not None
        return found

    @property
    def root_id(self) -> int:
        return self.row.id

    @property
    def bytes(self) -> int:
        return self.row.bytes


@dataclass(frozen=True)
class Canon:
    report: pairing.PairingReport
    units: tuple[Unit, ...]
    trashed: tuple[Unit, ...]


def is_listed(name: str) -> bool:
    return not name.endswith("/") and not any(part.startswith(".") for part in name.split("/")[:-1])


def listed_rows(opened: Session, export: Export) -> list[Row]:
    query = select(TakeoutEntry.id, TakeoutEntry.name, TakeoutEntry.kind, TakeoutEntry.bytes, TakeoutEntry.sha1, TakeoutEntry.copy_of_id,
                   TakeoutEntry.decision_id, TakeoutEntry.sidecar_entry_id).where(TakeoutEntry.export_id == export.id).order_by(TakeoutEntry.id)
    return [Row(*found) for found in opened.execute(query.execution_options(yield_per=FETCH_ROWS)) if is_listed(found.name)]


def canonical(opened: Session, export: Export) -> Canon:
    rows = listed_rows(opened, export)
    stored = set(opened.execute(select(TakeoutSidecar.entry_id).where(TakeoutSidecar.export_id == export.id)).scalars())
    folders: dict[Path, list[str]] = {}
    by_path = {Path(row.name): row for row in rows}
    for path in by_path:
        folders.setdefault(path.parent, []).append(path.name)
    digests = {path: row.sha1 for path, row in by_path.items() if row.kind == "media" and row.sha1 is not None}

    def reading(path: Path) -> str | None:
        row = by_path.get(path)
        if row is None or row.kind != "sidecar" or row.id not in stored:
            return None
        return opened.scalars(select(TakeoutSidecar.text).where(TakeoutSidecar.entry_id == row.id)).first()

    report = pairing.pair_names([(folder, sorted(names)) for folder, names in sorted(folders.items())], digests, reading=reading)
    owners = {path: row.id for path, row in by_path.items() if row.id in stored}
    units: list[Unit] = []
    trashed: list[Unit] = []
    roots = [row for row in rows if row.kind == "media" and row.copy_of_id is None and row.sha1 is not None]
    taken: set[int] = set()
    pending: list[tuple[pairing.TakeoutItem, Row | None]] = []
    for item in report.items:
        own = [row for path in item.copies if (row := by_path.get(path)) is not None and row.copy_of_id is None and row.id not in taken]
        found = min(own, key=lambda row: (row.name != str(item.path), row.decision_id is None, row.id)) if own else None
        if found is not None:
            taken.add(found.id)
        pending.append((item, found))
    for item, found in pending:
        if found is None:
            spare = [row for row in roots if row.id not in taken and row.sha1 == item.sha1]
            found = min(spare, key=lambda row: (row.name != str(item.path), row.decision_id is None, row.id)) if spare else None
            if found is not None:
                taken.add(found.id)
        if found is not None:
            chosen = None if item.sidecar is None or item.sidecar_from_still else owners.get(item.sidecar)
            beside = None if item.sidecar is None else by_path.get(item.sidecar)
            (trashed if item.special == pairing.TRASHED else units).append(Listed(item, chosen, opened, found, None if beside is None else beside.id))
    for row in roots:
        if row.id not in taken:
            alone = pairing.TakeoutItem(Path(row.name), row.sha1 or "", (Path(row.name),), None)
            units.append(Listed(alone, row.sidecar_entry_id, opened, row))
    return Canon(report, tuple(sorted(units, key=lambda unit: unit.root_id)), tuple(sorted(trashed, key=lambda unit: unit.root_id)))


def needs_decision(root: TakeoutEntry) -> bool:
    return root.decision_id is None and root.sha1 is not None and root.outcome in UNDECIDED


def decision_from(row: DedupeDecision, fallback: int) -> dedupe.Decision:
    return dedupe.Decision(row.source_path or "", row.account_id, fallback if row.person_id is None else row.person_id, row.tier, ACTIONS[row.tier], row.reason, row.matched_item_id, None,
                           "owner" if row.decided_by == "owner" else "auto")


def same_json(first: str | None, second: str | None) -> bool:
    if first == second:
        return True
    try:
        return first is not None and second is not None and bool(json.loads(first) == json.loads(second))
    except ValueError:
        return False


class StoredTexts:
    def __init__(self, opened: Session) -> None:
        self.opened = opened
        self.loaded: dict[int, str] = {}

    def load(self, entry_ids: Iterable[int]) -> None:
        wanted = [entry_id for entry_id in entry_ids if entry_id not in self.loaded]
        for chunk in batched(wanted, ROWS_AT_A_TIME, strict=False):
            rows = self.opened.execute(select(TakeoutSidecar.entry_id, TakeoutSidecar.text).where(TakeoutSidecar.entry_id.in_(chunk)))
            self.loaded.update({entry_id: text for entry_id, text in rows})

    def clear(self) -> None:
        self.loaded.clear()

    def get(self, entry_id: int, /) -> str | None:
        found = self.loaded.get(entry_id)
        return found if found is not None else self.opened.scalars(select(TakeoutSidecar.text).where(TakeoutSidecar.entry_id == entry_id)).first()


class Finish(part_ingest.Ingest):
    def __init__(self, opened: Session, settings: config.Settings, photos: Photos, export: Export, part: ExportPart, person: Person, now: float,
                 tools: run.Tools, stack: contextlib.ExitStack, row: ImportRun) -> None:
        super().__init__(opened, settings, photos, export, part, person, now, tools, stack)
        self.row = row
        self.before = {int(each) for each in json.loads(row.changed_people or "[]")}
        self.texts = self.stored = StoredTexts(opened)
        self.canon: Canon | None = None
        self.phases = finish_progress.FinishProgress(opened, row, export.id, self.lock)
        stack.callback(self.release_scratch)

    def commit(self) -> None:
        if COMMIT_HOOK is not None:
            COMMIT_HOOK()
        self.row.changed_people = json.dumps(sorted(self.before | self.changed))
        self.opened.commit()

    def release_scratch(self) -> None:
        super().release_scratch()
        self.stored.clear()

    def picture(self) -> Canon:
        if self.canon is None:
            self.canon = canonical(self.opened, self.export)
        return self.canon

    def text_of(self, entry_id: int | None) -> str | None:
        return None if entry_id is None else self.texts.get(entry_id)

    def entry_ids(self, *conditions: ColumnElement[bool]) -> set[int]:
        return set(self.opened.scalars(select(TakeoutEntry.id).where(TakeoutEntry.export_id == self.export.id, *conditions)))

    def loaded(self, units: Sequence[Unit]) -> list[TakeoutEntry]:
        return self.entries_by_id([unit.root_id for unit in units])

    def remeasure(self, held: Sequence[Unit]) -> None:
        for chunk in batched(held, FETCH_ROWS, strict=False):
            self.opened.execute(update(TakeoutEntry), [{"id": unit.root_id, "sidecar_entry_id": unit.sidecar_id} for unit in chunk])
        self.opened.expire_all()
        self.commit()
        self.measure_in_batches(held, restore=False)

    def unmeasured(self, units: Sequence[Unit]) -> list[Unit]:
        done = self.entry_ids(TakeoutEntry.measured_run_id == self.row.id)
        remaining = [unit for unit in units if unit.root_id not in done]
        self.phases.step(len(units) - len(remaining))
        return remaining

    def measure_in_batches(self, units: Sequence[Unit], restore: bool) -> None:
        try:
            for chunk in self.weighed_batches(self.unmeasured(units)):
                self.release_scratch()
                rows = self.loaded(chunk)
                by_id = {unit.root_id: unit for unit in chunk}
                kept = {row.id: (row.outcome, row.done_at, row.metadata_pending) for row in rows}
                self.stored.load(unit.sidecar_id for unit in chunk if unit.sidecar_id is not None)
                found = self.measure([part_ingest.Target(row, by_id[row.id].sidecar_id) for row in rows])
                for row in rows:
                    if row.id in found:
                        row.measured_run_id = self.row.id
                if restore:
                    for row in rows:
                        row.outcome, row.done_at, row.metadata_pending = kept[row.id]
                self.commit()
                self.phases.step(len(chunk))
        finally:
            self.close_archive()
            self.release_scratch()

    def refresh_peers(self, canon: Canon, held: Sequence[Unit]) -> None:
        waiting = {unit.root_id for unit in held}
        decided = self.entry_ids(TakeoutEntry.decision_id.is_not(None), TakeoutEntry.sha1.is_not(None), TakeoutEntry.captured_utc.is_(None))
        stale = [unit for unit in canon.units if unit.root_id not in waiting and unit.root_id in decided and unit.sidecar_id is not None]
        if stale:
            self.phases.begin("measure", len(stale))
            self.measure_in_batches(stale, restore=True)

    def candidate(self, unit: Unit) -> dedupe.TakeoutCandidate:
        edited_of = None if unit.item.edited_of is None else str(unit.item.edited_of)
        edited = pairing.original_name(unit.item.path) is not None
        return replace(part_pairing.candidate_of(unit.root), source_path=unit.path, is_edited=edited, edited_of=edited_of)

    def judge(self, canon: Canon, held: Sequence[Unit]) -> dict[str, dedupe.Decision]:
        candidates: dict[str, dedupe.TakeoutCandidate] = {}
        live: list[tuple[str, int | None]] = []
        for chunk in batched(canon.units, ROWS_AT_A_TIME, strict=False):
            rows = {row.id: row for row in self.loaded(chunk)}
            for unit in chunk:
                root = rows[unit.root_id]
                if root.outcome != part_ingest.FAILED or root.decision_id is not None:
                    candidates[unit.path] = self.candidate(unit)
                    live.append((unit.path, root.decision_id))
        with_peers = replace(self.index, peers=tuple(candidates.values()), decided={})
        originals: dict[str, dedupe.Decision] = {}
        for path, decision_id in live:
            if candidates[path].is_edited:
                continue
            stored = None if decision_id is None else self.opened.get(DedupeDecision, decision_id)
            if stored is None:
                originals[path] = dedupe.decide(with_peers, candidates[path], self.dedupe_settings)
            elif stored.reversed_at is None:
                originals[path] = decision_from(stored, self.index.default_person_id)
        with_originals = replace(with_peers, decided=originals)
        wanted = {unit.path for unit in held}
        return {path: originals.get(path) or dedupe.decide(with_originals, candidates[path], self.dedupe_settings) for path in candidates if path in wanted}

    def settle(self, unit: Unit, decision: dedupe.Decision) -> None:
        self.lock()
        entry = unit.root
        row = dedupe.stored_decision(self.opened, self.export.id, unit.path)
        if row is None:
            if dedupe.repeated(self.opened, decision, self.export.id):
                self.repeat(entry, decision)
                return
            try:
                row = dedupe.apply(self.opened, decision, self.export, self.now)
            except Exception as error:
                self.opened.rollback()
                self.fail(entry, "dedupe", error)
                self.commit()
                return
            self.commit()
        self.place_decided(entry, row, Path(unit.path))

    def decide_held(self, canon: Canon) -> None:
        waiting = self.entry_ids(TakeoutEntry.decision_id.is_(None), TakeoutEntry.sha1.is_not(None), TakeoutEntry.outcome.in_(sorted(UNDECIDED)))
        held = [unit for unit in canon.units if unit.root_id in waiting]
        if not held:
            return
        self.canon = None
        self.phases.begin("measure", len(held))
        self.remeasure(held)
        self.refresh_peers(canon, held)
        self.lock()
        self.phases.begin("judge")
        judged = self.judge(canon, held)
        self.phases.begin("decide", len(held))
        for chunk in self.weighed_batches(held):
            rows = {row.id: row for row in self.loaded(chunk)}
            self.stored.load(unit.sidecar_id for unit in chunk if unit.sidecar_id is not None)
            try:
                for unit in chunk:
                    if unit.path in judged and needs_decision(rows[unit.root_id]):
                        self.settle(unit, judged[unit.path])
                    self.phases.step()
            finally:
                self.close_archive()
                self.release_scratch()

    def fill_pending(self, canon: Canon) -> None:
        pending = self.entry_ids(TakeoutEntry.metadata_pending.is_(True))
        self.phases.begin("fill_pending", sum(1 for unit in canon.units if unit.root_id in pending))
        for unit in canon.units:
            if unit.root_id not in pending:
                continue
            self.phases.step()
            self.lock()
            root = unit.root
            if not root.metadata_pending:
                continue
            root.sidecar_entry_id = unit.sidecar_id
            if unit.sidecar_id is None:
                root.metadata_pending = False
                self.commit()
            else:
                self.opened.flush()
                self.stored.load([unit.sidecar_id])
                self.fill(root)
                self.stored.clear()

    def canonicalise(self, canon: Canon) -> None:
        self.lock()
        held = {source_path: decision_id for decision_id, source_path in self.opened.execute(
            select(DedupeDecision.id, DedupeDecision.source_path).where(DedupeDecision.export_id == self.export.id))}
        renamed = differ = 0
        self.phases.begin("canonicalise", len(canon.units))
        for chunk in batched(canon.units, ROWS_AT_A_TIME, strict=False):
            rows = {row.id: row for row in self.loaded(chunk)}
            for unit in chunk:
                root = rows[unit.root_id]
                row = None if root.decision_id is None else self.opened.get(DedupeDecision, root.decision_id)
                if row is not None:
                    if row.source_path != unit.path and unit.path not in held:
                        held.pop(row.source_path, None)
                        row.source_path = unit.path
                        held[unit.path] = row.id
                        self.opened.flush()
                    renamed += row.source_path != root.name
                if root.sidecar_entry_id != unit.sidecar_id and not same_json(self.text_of(root.sidecar_entry_id), self.text_of(unit.sidecar_id)):
                    differ += 1
            self.phases.step(len(chunk))
        self.row.paths_renamed, self.row.sidecars_differ = renamed, differ
        if differ:
            events.record(self.opened, self.now, "export_sidecar_choices_differ", f"export {self.export.id}", f"{differ} items")
        for ids in batched(sorted(self.entry_ids(TakeoutEntry.measured_run_id.is_not(None))), FETCH_ROWS, strict=False):
            self.opened.execute(update(TakeoutEntry).where(TakeoutEntry.id.in_(ids)).values(measured_run_id=None).execution_options(synchronize_session=False))
        self.export.stage = self.row.stage = "deduped"
        self.commit()

    def stored_bytes(self, entry: TakeoutEntry) -> bytes | None:
        text = self.stored.get(entry.id)
        return None if text is None else text.encode("utf-8")

    def sidecar_counts(self, canon: Canon) -> tuple[int, int]:
        wanted: list[int] = []
        beside = [unit for unit in canon.units if unit.sidecar_entry_id is not None]
        for chunk in batched(beside, ROWS_AT_A_TIME, strict=False):
            rows = {row.id: row for row in self.loaded(chunk)}
            wanted.extend(unit.sidecar_entry_id for unit in chunk
                          if unit.sidecar_entry_id is not None and (rows[unit.root_id].outcome != part_ingest.FAILED or rows[unit.root_id].decision_id is not None))
        numbers: dict[int, int] = {}
        for known in batched(set(wanted), FETCH_ROWS, strict=False):
            numbers.update({entry_id: number for entry_id, number in self.opened.execute(
                select(TakeoutEntry.id, TakeoutEntry.part_number).where(TakeoutEntry.id.in_(known)))})
        wanted.sort(key=lambda entry_id: (numbers[entry_id], entry_id))
        checked = self.row.sidecars_checked or 0
        if checked > len(wanted):
            checked = 0
        states: Counter[str] = Counter()
        if checked:
            states["unreadable"], states["repaired"] = self.row.sidecars_unreadable or 0, self.row.sidecars_repaired or 0
        self.phases.begin("sidecars", len(wanted))
        self.phases.step(checked)
        try:
            for ids in batched(wanted[checked:], ROWS_AT_A_TIME, strict=False):
                entries = {entry.id: entry for entry in self.entries_by_id(ids)}
                self.stored.load(ids)
                for entry_id in ids:
                    states[self.sidecar_state(entries[entry_id])] += 1
                self.stored.clear()
                checked += len(ids)
                self.row.sidecars_unreadable, self.row.sidecars_repaired, self.row.sidecars_checked = states["unreadable"], states["repaired"], checked
                self.commit()
                self.lock()
                self.phases.step(len(ids))
        finally:
            self.close_archive()
        return states["unreadable"], states["repaired"]

    def leave_out(self, canon: Canon) -> None:
        self.lock()
        self.phases.begin("leave_out")
        for chunk in batched([unit.root_id for unit in canon.trashed], FETCH_ROWS, strict=False):
            self.opened.execute(update(TakeoutEntry).where(TakeoutEntry.id.in_(chunk), TakeoutEntry.outcome.in_(sorted(UNDECIDED)))
                                .values(outcome=part_ingest.SKIPPED, done_at=self.now).execution_options(synchronize_session=False))
        undecided = self.opened.execute(select(TakeoutEntry.name).where(
            TakeoutEntry.export_id == self.export.id, TakeoutEntry.kind == "media", TakeoutEntry.copy_of_id.is_(None), TakeoutEntry.sha1.is_not(None),
            TakeoutEntry.outcome.in_(sorted(UNDECIDED))).execution_options(yield_per=FETCH_ROWS))
        still = sum(1 for name in undecided.scalars() if is_listed(name))
        if still:
            self.commit()
            raise run.StageFailed(f"{still} held items could not be decided")
        kinds = dict(canon.report.not_imported)
        if canon.trashed:
            kinds[pairing.TRASHED] = len(canon.trashed)
        media = self.opened.execute(select(TakeoutEntry.name, TakeoutEntry.outcome).where(
            TakeoutEntry.export_id == self.export.id, TakeoutEntry.kind == "media", TakeoutEntry.copy_of_id.is_(None)).execution_options(yield_per=FETCH_ROWS))
        self.row.failed = sum(1 for name, outcome in media if outcome == part_ingest.FAILED and is_listed(name))
        unrepeated = self.entry_ids(TakeoutEntry.outcome == part_ingest.SKIPPED, TakeoutEntry.decision_id.is_(None))
        self.row.repeated = sum(1 for unit in canon.units if unit.root_id in unrepeated)
        self.row.not_imported = json.dumps(kinds, sort_keys=True)
        self.row.orphan_sidecars, self.row.unpaired_media = len(canon.report.orphan_sidecars), len(canon.report.unpaired_media)
        self.row.sidecars_unreadable, self.row.sidecars_repaired = self.sidecar_counts(canon)
        self.tally()
        self.row.sidecars_checked = None
        self.export.stage = self.row.stage = "placed"
        self.commit()

    def send_to_immich(self) -> None:
        intent = managed_ingest.intent_of(self.opened, self.export)
        if intent is None:
            return
        due: list[tuple[managed_ingest.Item, ...]] = []
        try:
            reader = managed_ingest.reader_of(self.settings, self.person, intent, self.tools.immich)
            uploads = managed_ingest.Uploads(self.opened, self.photos, self.export, intent, reader, self.now, motion=self.tools.motion)
            due = uploads.due(upload_items(self.picture(), self.texts))
            if due:
                reader.check_access()
        except immich.ImmichFailed as error:
            self.opened.rollback()
            managed_ingest.alert(self.opened, self.settings, self.export, 0, max(len(due), 1), self.now, self.tools.notifier)
            raise UploadsPending(str(error)) from None
        by_root = {item.root.id: item for group in due for item in group}
        self.phases.begin("send_to_immich", len(by_root))
        for chunk in self.in_grouped_batches([[item.root for item in group] for group in due]):
            try:
                self.release_scratch()
                entries = [entry for group in chunk for entry in group]
                sources = {entry.id: self.scratch_of(entry) for entry in entries}
                with paths.pinned_inbox_files(self.photos, list(sources.values())) as pinned:
                    read = self.tools.read(list(pinned.values())) if pinned else {}
                    tags = {entry_id: read.get(pinned[source]) if source in pinned else None for entry_id, source in sources.items()}
                jobs = []
                for group in chunk:
                    items = [by_root[entry.id] for entry in group]
                    if len(items) == 2:
                        jobs.append(uploads.sending_pair(items[0], items[1], sources, tags))
                    else:
                        jobs.append(uploads.sending(items[0], sources[items[0].root.id], tags[items[0].root.id]))
                uploads.together(jobs)
            finally:
                self.close_archive()
                self.release_scratch()
            self.phases.step(sum(len(group) for group in chunk))
        managed_ingest.alert(self.opened, self.settings, self.export, uploads.held, uploads.pending, self.now, self.tools.notifier)
        same_shot.close_alert(self.opened, self.export, self.person, self.now)
        monitoring.log("managed uploads", export=self.export.id, committed=uploads.committed, held=uploads.held, pending=uploads.pending, declined=uploads.declined,
                       covered=uploads.covered)
        if uploads.pending:
            raise UploadsPending(f"{uploads.pending} uploads to Immich are not complete yet")


def live_roots(canon: Canon) -> set[int]:
    stills = {str(item.live_pair_of) for item in canon.report.items if item.live_pair_of is not None}
    return {unit.root_id for unit in canon.units if unit.item.live_pair_of is not None or unit.path in stills}


def upload_items(canon: Canon, texts: part_ingest.Texts) -> list[managed_ingest.Item]:
    live = live_roots(canon)
    grouping = managed_compound.groups(canon)
    pairs: dict[int, tuple[managed_compound.Pair, managed_compound.MemberRole]] = {}
    for each in grouping.pairs:
        pairs[each.still.root_id], pairs[each.video.root_id] = (each, "live_still"), (each, "live_video")
    sidecars = {unit.root_id: unit.sidecar_id for unit in canon.units}
    found = []
    for unit in canon.units:
        pair, role = pairs.get(unit.root_id, (None, None))
        sidecar_id = sidecars[pair.still.root_id] if pair is not None and role == "live_video" and unit.item.sidecar_from_still else unit.sidecar_id
        sidecar = None if sidecar_id is None else texts.get(sidecar_id)
        reason = grouping.held.get(unit.root_id)
        found.append(managed_ingest.Item(unit.root, unit.path, sidecar, unit.root_id in live or reason is not None, unit.item.sidecar_from_still, pair, role,
                                         reason))
    return found


def live_decisions(opened: Session, export: Export) -> set[int]:
    canon = canonical(opened, export)
    live = live_roots(canon) | managed_compound.groups(canon).held.keys()
    found: set[int] = set()
    for chunk in batched([unit.root_id for unit in canon.units if unit.root_id in live], FETCH_ROWS, strict=False):
        found.update(opened.scalars(select(TakeoutEntry.decision_id).where(TakeoutEntry.id.in_(chunk), TakeoutEntry.decision_id.is_not(None))))
    return found


def live_review_items(opened: Session, export: Export, decision_id: int) -> tuple[managed_ingest.Item, managed_ingest.Item]:
    if not complete(opened, export) or run.before(export, "placed"):
        raise managed_ingest.Refused("the Live Photo can be reviewed once all parts of the export have been processed")
    items = upload_items(canonical(opened, export), StoredTexts(opened))
    chosen = next((item for item in items if item.root.decision_id == decision_id), None)
    if chosen is None or chosen.pair is None:
        if chosen is not None and chosen.hold == "live_ambiguous":
            raise managed_ingest.Refused("live_ambiguous: the Live Photo's other half could not be identified")
        raise managed_ingest.Refused(managed_ingest.LIVE_PARTIAL)
    roots = {item.root.id: item for item in items}
    return roots[chosen.pair.still.root.id], roots[chosen.pair.video.root.id]


def complete(opened: Session, export: Export) -> bool:
    return exports.all_done(opened, export) and all(part.ingest_state == part_ingest.INGESTED for part in exports.parts_of(opened, export.id))


def retry_asked(opened: Session, export: Export) -> bool:
    last = run.latest_run(opened, export.id)
    return export.status == "failed" and last is not None and last.status == "queued"


def ready(opened: Session, export: Export) -> bool:
    if export.status not in STILL_OPEN and not retry_asked(opened, export):
        return False
    return complete(opened, export) and not part_ingest.waits_for_earlier(opened, export)


def differences_of(row: ImportRun) -> str:
    return f", {row.paths_renamed or 0} paths renamed to their canonical copy, {row.sidecars_differ or 0} sidecar choices differ"


def stages(opened: Session, settings: config.Settings, export: Export, now: float, tools: run.Tools) -> ImportRun:
    photos = Photos(settings.photos_root)
    row = run.current_run(opened, export, now)
    if export.status == "failed":
        export.status = "importing"
    opened.commit()
    export_id, run_id = export.id, row.id
    try:
        part = exports.parts_of(opened, export.id)[-1]
        person = run.owner_person(opened, export, claim=True)
        with contextlib.ExitStack() as stack:
            finishing = Finish(opened, settings, photos, export, part, person, now, tools, stack, row)
            if run.before(export, "deduped"):
                finishing.fill_pending(finishing.picture())
                finishing.decide_held(finishing.picture())
                finishing.canonicalise(finishing.picture())
            if run.before(export, "placed"):
                finishing.leave_out(finishing.picture())
            if finishing.managed and run.before(export, "counted"):
                finishing.send_to_immich()
            if run.before(export, "counted"):
                finishing.phases.begin("count")
                run.stage_count(opened, settings, export, row, now, tools)
            if run.before(export, "rescanned"):
                finishing.phases.begin("rescan")
                run.stage_rescan(opened, settings, export, row, now, tools)
            if run.before(export, "reported"):
                finishing.phases.begin("report")
                run.stage_report(opened, settings, export, row, now, tools)
            finishing.phases.clear()
    except run.ReportPending:
        monitoring.log("finish left to resume", export=export_id, stage="reported")
        found = opened.get(ImportRun, run_id)
        assert found is not None
        return found
    except UploadsPending:
        opened.rollback()
        monitoring.log("finish left to resume", export=export_id, stage="uploads")
        found = opened.get(ImportRun, run_id)
        assert found is not None
        return found
    except Exception as error:
        run.failed(opened, settings, export_id, run_id, error, now, tools)
        found = opened.get(ImportRun, run_id)
        assert found is not None
        return found
    export.status = "imported"
    row.status, row.finished = "done", now
    run.mark(opened, export, row, "done")
    events.record(opened, now, "import_done", f"export {export.id}", f"{run.summary_of(export, row)}{run.left_out_of(row)}{differences_of(row)}")
    opened.commit()
    monitoring.log("imported", export=export.id, added=row.added, review=row.review, failed=row.failed)
    return row


def finish(opened: Session, settings: config.Settings, export: Export, now: float, tools: run.Tools | None = None) -> ImportRun:
    if export.status == "imported":
        raise run.AlreadyImported("this export is already imported")
    with run.account_lock(settings, export.account_id):
        db.write_lock(opened)
        opened.refresh(export)
        if export.status == "imported":
            opened.rollback()
            raise run.AlreadyImported("this export is already imported")
        opened.expire_all()
        if export.status == "expired" or not complete(opened, export):
            opened.rollback()
            raise run.NotReady("not every part of this export has been downloaded and ingested")
        person = exports.owner_of(opened, export)
        if person is not None:
            try:
                managed_switch.check(opened, Photos(settings.photos_root), person, "ingest", export)
            except managed_switch.Refused as error:
                return run.refused_import(opened, settings, export, error, now, tools or run.Tools())
        return stages(opened, settings, export, now, tools or run.Tools())


def held_count(opened: Session, export: Export) -> int:
    rows = opened.execute(select(TakeoutEntry.id).where(TakeoutEntry.export_id == export.id, TakeoutEntry.kind == "media",
                                                        TakeoutEntry.copy_of_id.is_(None), TakeoutEntry.outcome.in_(part_ingest.HELD))).all()
    return len(rows)


def alert_unfinished(opened: Session, settings: config.Settings, now: float, tools: run.Tools) -> int:
    opened_now = 0
    for export_id in opened.execute(select(Export.id).where(Export.status.in_(GAVE_UP)).order_by(Export.id)).scalars().all():
        db.write_lock(opened)
        opened.expire_all()
        export = opened.get(Export, export_id)
        key = f"export:unfinished:{export_id}"
        if export is None or export.status not in GAVE_UP or complete(opened, export):
            opened.rollback()
            continue
        if opened.execute(select(Alert.id).where(Alert.key == key).limit(1)).first() is not None:
            opened.rollback()
            continue
        held = held_count(opened, export)
        if held:
            alerts.open_alert(opened, settings, key, "failure", f"export {export.id}", alerts.export_unfinished(str(export.id), held), None, now,
                              notifier=tools.notifier, about=alerts.account(export.account_id))
            opened_now += 1
        opened.commit()
    return opened_now


def open_exports(opened: Session) -> list[Export]:
    statuses = (*STILL_OPEN, "failed")
    found = opened.execute(select(Export).join(ExportPart, ExportPart.export_id == Export.id)
                           .where(Export.status.in_(statuses), ExportPart.ingest_state == part_ingest.INGESTED).distinct().order_by(Export.id)).scalars()
    return [export for export in found if export.status in STILL_OPEN or retry_asked(opened, export)]


def ready_exports(opened: Session) -> list[int]:
    return [export.id for export in open_exports(opened) if ready(opened, export)]


def log_waiting(opened: Session) -> int:
    waiting = [export.id for export in open_exports(opened) if complete(opened, export) and part_ingest.waits_for_earlier(opened, export)]
    for export_id in waiting:
        monitoring.log("export complete, finish waiting", export=export_id, reason="an earlier export of the account is not finished")
    return len(waiting)


def fingerprint(opened: Session, export_id: int) -> tuple[object, ...]:
    entry, sidecar = TakeoutEntry, TakeoutSidecar
    entries = opened.execute(select(func.count(entry.id), func.max(entry.id), func.count(entry.sha1), func.count(entry.decision_id), func.sum(entry.decision_id),
                                    func.count(entry.copy_of_id), func.sum(entry.copy_of_id), func.count(entry.sidecar_entry_id), func.sum(entry.sidecar_entry_id))
                             .where(entry.export_id == export_id)).one()
    sidecars = opened.execute(select(func.count(sidecar.entry_id), func.max(sidecar.entry_id), func.sum(sidecar.entry_id)).where(sidecar.export_id == export_id)).one()
    return (*entries, *sidecars)


@dataclass(frozen=True)
class Picture:
    mark: tuple[object, ...]
    units: dict[int, Unit]
    live: frozenset[int]


class Pictures:
    def __init__(self) -> None:
        self.found: dict[int, Picture] = {}
        self.built = 0

    def of(self, opened: Session, export: Export) -> Picture:
        mark = fingerprint(opened, export.id)
        cached = self.found.get(export.id)
        if cached is not None and cached.mark == mark:
            return cached
        canon = canonical(opened, export)
        self.built += 1
        found = self.found[export.id] = Picture(mark, {unit.root_id: unit for unit in canon.units}, frozenset(live_roots(canon)))
        return found


def source_for_resolution(opened: Session, settings: config.Settings, photos: Photos, stack: contextlib.ExitStack,
                          receipt: ManagedImportReceipt, export: Export, person: Person, pictures: Pictures | None = None) -> hold_apply.Source:
    stack.enter_context(run.account_lock(settings, export.account_id))
    opened.refresh(export)
    root_id = holds.number_after(receipt.resource_key, "takeout-entry:")
    picture = (pictures or Pictures()).of(opened, export)
    unit = None if root_id is None else picture.units.get(root_id)
    if (export.status not in (*STILL_OPEN, "imported") or run.before(export, "placed")
            or unit is None or unit.root.id in picture.live or unit.item.sidecar_from_still
            or not managed_ingest.wanted(opened, export, unit.root)
            or (unit.root.sha1, unit.root.bytes) != (receipt.source_sha1, receipt.expected_bytes)):
        raise hold_apply.UnreadableSource
    part = part_ingest.part_of(opened, export.id, unit.root.part_number)
    if part is None:
        raise hold_apply.UnreadableSource
    text = opened.scalars(select(TakeoutSidecar.text).where(TakeoutSidecar.export_id == export.id, TakeoutSidecar.entry_id == unit.sidecar_id)).one_or_none()
    source = stack.enter_context(part_ingest.resolution_copy(photos, export, part, person, unit.root))
    return hold_apply.Source(stack.enter_context(paths.open_inbox_file(photos, source)), Path(unit.path).name, text, entry=unit.root)


EXPORTS_REST: Final = "exports"


def finish_exports(opened: Session, settings: config.Settings, now: float, tools: run.Tools | None = None, step: tick_steps.Step | None = None,
                   rest: tick_steps.Rest | None = None) -> list[int]:
    chosen = tools or run.Tools()
    memory = rest or tick_steps.Rest(remembers=False)
    done: list[int] = []
    for export_id in memory.within(EXPORTS_REST, ready_exports(opened), step):
        export = opened.get(Export, export_id)
        if export is None:
            continue
        try:
            with step.item(export_id) if step is not None else contextlib.nullcontext():
                finish(opened, settings, export, now, chosen)
        except (run.Busy, run.AlreadyImported, run.NotReady) as error:
            monitoring.log("finish skipped", export=export_id, reason=type(error).__name__)
            memory.ended(EXPORTS_REST, export_id, "unchanged", now)
            if step is not None:
                step.count("unchanged")
            continue
        memory.ended(EXPORTS_REST, export_id, "done", now)
        if step is not None:
            step.count("done")
        done.append(export_id)
    return done


def finish_ready(opened: Session, settings: config.Settings, now: float, tools: run.Tools | None = None, beat: Callable[[str], None] | None = None,
                 rest: tick_steps.Rest | None = None, seconds: float | None = tick_steps.STEP_SECONDS) -> list[int]:
    chosen = tools or run.Tools()
    resting = rest or tick_steps.Rest(remembers=False)
    photos = Photos(settings.photos_root)
    pictures = Pictures()
    done: list[int] = []

    def source(stack: contextlib.ExitStack, receipt: ManagedImportReceipt, export: Export, person: Person) -> hold_apply.Source:
        return source_for_resolution(opened, settings, photos, stack, receipt, export, person, pictures)

    def unfinished(step: tick_steps.Step) -> None:
        step.count("considered", log_waiting(opened))
        step.count("done", alert_unfinished(opened, settings, now, chosen))

    def released(step: tick_steps.Step) -> None:
        step.count("done", same_shot_resolution.release_pending(opened, now))

    def recorded(step: tick_steps.Step) -> None:
        step.count("done", hold_automatic.record(opened, now))

    def closed(step: tick_steps.Step) -> None:
        step.count("done", offset_release.close_alerts(opened, now))
        step.count("done", hold_apply.close_declined(opened, now))

    steps: tuple[tuple[str, Callable[[tick_steps.Step], object]], ...] = (
        ("automatic hold resolutions", recorded),
        ("hold resolutions", lambda step: hold_apply.apply(opened, settings, photos, now, chosen, source, step, resting)),
        ("offset releases", lambda step: offset_release.apply(opened, settings, photos, now, chosen, source, step, resting)),
        ("vanished copies", lambda step: vanished_copies.apply(opened, settings, now, chosen, step, resting)),
        ("same-shot releases", released),
        ("same-shot uploads", lambda step: same_shot_apply.send_released(opened, settings, photos, now, chosen, source, step, resting)),
        ("finish exports", lambda step: done.extend(finish_exports(opened, settings, now, chosen, step, resting))),
        ("unfinished exports", unfinished),
        ("kept photos", lambda step: managed_ingest.send_kept(opened, settings, photos, now, chosen.immich, step, resting)),
        ("release alerts", closed),
    )
    for name, work in steps:
        tick_steps.isolated(opened, name, work, seconds, beat=beat, rest=resting, now=now)
    if pictures.built:
        monitoring.log("finish pictures built", exports=pictures.built)
    return done

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from darkroom import config, monitoring
from darkroom.domain import events, exports, managed_ingest, managed_switch, retention_gate
from darkroom.domain.ingest import place, run, unpack
from darkroom.storage import db, paths
from darkroom.storage.models import DedupeDecision, Event, Export, ExportPart, ImportRun, MediaItem, Person, ReviewItem, TakeoutEntry
from darkroom.storage.paths import Photos

DAY = 24 * 3600.0
KEEP_FOR = 14 * DAY
DROPPING_GRACE = 3600.0
VERIFIED = "cleanup_holds_verified"
REASSIGN_COPY = ", copy "
MOVES = ("media_reassigned", "review_undone")
NOT_QUEUED: Final = "not_queued"
SETTLED_PART: Final = "ingested"
SETTLED_ENTRIES: Final = ("placed", "review", "skipped", "copy", "recorded")


@dataclass
class CleanupReport:
    staging: int = 0
    parts: int = 0
    holds: int = 0
    kept: int = 0
    refused: int = 0
    failed: int = 0
    dropped: int = 0
    restored: int = 0
    taken_back: int = 0


def imported_at(opened: Session, export: Export) -> float | None:
    found = opened.execute(
        select(func.max(ImportRun.finished)).where(ImportRun.export_id == export.id, ImportRun.status == "done")
    ).scalar_one_or_none()
    return None if found is None else float(found)


def latest_done_run(opened: Session, export: Export) -> ImportRun | None:
    return opened.execute(
        select(ImportRun).where(ImportRun.export_id == export.id, ImportRun.status == "done").order_by(ImportRun.finished.desc().nulls_last(), ImportRun.id.desc()).limit(1)
    ).scalar_one_or_none()


def note_once(opened: Session, now: float, type: str, subject: str, detail: str) -> None:
    seen = opened.execute(select(Event.id).where(Event.type == type, Event.subject == subject).limit(1)).first()
    if seen is None:
        events.record(opened, now, type, subject, detail)


def staged_copy(opened: Session, photos: Photos, export: Export, source_path: str) -> Path | None:
    relative = PurePosixPath(source_path)
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        return None
    for slug in opened.execute(select(Person.slug).order_by(Person.id)).scalars():
        try:
            staging = photos.staging(slug, unpack.staging_name(export))
        except paths.OutsideRoot:
            continue
        candidate = staging.joinpath(*relative.parts)
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    return None


def hold_file(photos: Photos, export: Export, review: ReviewItem) -> Path | None:
    if review.hold_path is None:
        return None
    relative = PurePosixPath(review.hold_path)
    if relative.is_absolute() or ".." in relative.parts or len(relative.parts) != 5 or relative.parts[0] != "_inbox":
        return None
    try:
        folder = photos.review_hold(relative.parts[1], unpack.staging_name(export))
    except paths.OutsideRoot:
        return None
    hold = photos.root.joinpath(*relative.parts)
    if hold.parent != folder or hold.is_symlink() or not hold.is_file() or hold.resolve().parent != folder:
        return None
    return hold


def inbox_sha1(photos: Photos, path: Path) -> str | None:
    try:
        return paths.inbox_sha1(photos, path)
    except paths.OutsideRoot:
        return None


def hold_matches_ledger(opened: Session, photos: Photos, export: Export, review: ReviewItem, hold: Path) -> bool:
    if review.hold_sha1 is None:
        return False
    recorded = opened.execute(
        select(TakeoutEntry.id).where(TakeoutEntry.export_id == export.id, TakeoutEntry.kind == "media", TakeoutEntry.decision_id == review.decision_id,
                                      TakeoutEntry.sha1 == review.hold_sha1).limit(1)
    ).first()
    return recorded is not None and inbox_sha1(photos, hold) == review.hold_sha1


def hold_is_safe(opened: Session, photos: Photos, export: Export, review: ReviewItem, decision: DedupeDecision, per_part: bool = False) -> bool:
    hold = hold_file(photos, export, review)
    if hold is not None and per_part:
        return hold_matches_ledger(opened, photos, export, review, hold)
    if hold is None or decision.source_path is None:
        return False
    staged = staged_copy(opened, photos, export, decision.source_path)
    if staged is None:
        return False
    held = inbox_sha1(photos, hold)
    return held is not None and held == inbox_sha1(photos, staged)


def pending_reviews(opened: Session, export: Export) -> list[ReviewItem]:
    return list(opened.execute(
        select(ReviewItem).join(DedupeDecision, DedupeDecision.id == ReviewItem.decision_id)
        .where(DedupeDecision.export_id == export.id, ReviewItem.status == "pending").order_by(ReviewItem.id)
    ).scalars())


def verified_hashes(opened: Session, photos: Photos, export: Export) -> dict[str, str]:
    found = {}
    for review in pending_reviews(opened, export):
        hold = hold_file(photos, export, review)
        digest = None if hold is None else inbox_sha1(photos, hold)
        if digest is not None:
            found[str(review.id)] = digest
    return found


def saved_hashes(opened: Session, export: Export) -> dict[str, object] | None:
    saved = opened.execute(
        select(Event.detail).where(Event.type == VERIFIED, Event.subject == f"export {export.id}").order_by(Event.id).limit(1)
    ).scalar_one_or_none()
    try:
        expected = json.loads(saved) if saved else None
    except ValueError:
        return None
    return expected if isinstance(expected, dict) else None


def holds_still_match(opened: Session, photos: Photos, export: Export) -> bool:
    expected = saved_hashes(opened, export)
    if expected is None:
        return False
    for review in pending_reviews(opened, export):
        hold = hold_file(photos, export, review)
        digest = None if hold is None else inbox_sha1(photos, hold)
        if digest is None or expected.get(str(review.id)) != digest:
            return False
    return True


def unsafe_reviews(opened: Session, photos: Photos, export: Export, per_part: bool = False) -> int:
    return sum(
        1 for review, decision in opened.execute(
            select(ReviewItem, DedupeDecision).join(DedupeDecision, DedupeDecision.id == ReviewItem.decision_id)
            .where(DedupeDecision.export_id == export.id, ReviewItem.status == "pending")
        ).all()
        if not hold_is_safe(opened, photos, export, review, decision, per_part)
    )


def note_kept(opened: Session, now: float, subject: str, detail: str) -> None:
    last = opened.execute(select(Event.detail).where(Event.type == "cleanup_kept", Event.subject == subject).order_by(Event.id.desc()).limit(1)).scalar_one_or_none()
    if last != detail:
        events.record(opened, now, "cleanup_kept", subject, detail)


def switch_allows(opened: Session, photos: Photos, person: Person | None, writer: managed_switch.Writer, export: Export | None, now: float, subject: str,
                  report: CleanupReport) -> bool:
    opened.commit()
    if person is None:
        db.write_lock(opened)
        opened.expire_all()
        return True
    try:
        managed_switch.hold(opened, photos, person, writer, export)
    except managed_switch.Paused as paused:
        report.kept += 1
        note_kept(opened, now, subject, str(paused))
        opened.commit()
        monitoring.log("cleanup kept while the managed switch is on or switching on", writer=writer, state=person.managed_imports or "not_ready")
        return False
    return True


def remove(photos: Photos, path: Path, folder: bool, report: CleanupReport) -> bool:
    try:
        return paths.remove_inbox_tree(photos, path) if folder else paths.remove_inbox_file(photos, path)
    except (paths.NotInTheInbox, paths.OutsideRoot):
        report.refused += 1
        return False


def staging_trees(opened: Session, photos: Photos, export: Export) -> list[Path]:
    found = []
    for slug in opened.execute(select(Person.slug).order_by(Person.id)).scalars():
        try:
            found.append(photos.export_tree(slug, unpack.staging_name(export)))
        except paths.OutsideRoot:
            continue
    return found


def holds_verified(opened: Session, export: Export) -> bool:
    return opened.execute(select(Event.id).where(Event.type == VERIFIED, Event.subject == f"export {export.id}").limit(1)).first() is not None


def ingested_by_part(opened: Session, export: Export) -> bool:
    return opened.execute(
        select(ExportPart.id).where(ExportPart.export_id == export.id, ExportPart.ingest_state != NOT_QUEUED).limit(1)
    ).first() is not None


def unsettled(opened: Session, export: Export) -> bool:
    part = opened.execute(
        select(ExportPart.id).where(ExportPart.export_id == export.id, ExportPart.ingest_state != SETTLED_PART).limit(1)
    ).first()
    entry = opened.execute(
        select(TakeoutEntry.id).where(TakeoutEntry.export_id == export.id, TakeoutEntry.outcome.not_in(SETTLED_ENTRIES)).limit(1)
    ).first()
    return part is not None or entry is not None


def held_unaccounted(opened: Session, photos: Photos, export: Export) -> bool:
    accounted = set(opened.execute(
        select(TakeoutEntry.held_path).where(TakeoutEntry.export_id == export.id, TakeoutEntry.held_path.is_not(None))
    ).scalars())
    for slug in opened.execute(select(Person.slug).order_by(Person.id)).scalars():
        try:
            folder = photos.held(slug, unpack.staging_name(export))
        except paths.LinkRefused:
            return True
        except paths.OutsideRoot:
            continue
        if not folder.exists():
            continue
        if not folder.is_dir():
            return True
        for child in folder.iterdir():
            if child.is_symlink() or not child.is_file() or child.relative_to(photos.root).as_posix() not in accounted:
                return True
    return False


def remove_parts(opened: Session, photos: Photos, export: Export, report: CleanupReport) -> None:
    inbox = photos.inbox_root()
    for part in opened.execute(select(ExportPart).where(ExportPart.export_id == export.id).order_by(ExportPart.number)).scalars():
        if not export.inbox_dir or not part.filename:
            continue
        path = unpack.part_path(export, part)
        if not path.absolute().is_relative_to(inbox) and not path.resolve().is_relative_to(inbox):
            continue
        if remove(photos, path, False, report):
            report.parts += 1


def clean_per_part(opened: Session, photos: Photos, export: Export, person: Person | None, now: float, report: CleanupReport) -> None:
    if not switch_allows(opened, photos, person, "cleanup", export, now, f"export {export.id}", report):
        return
    try:
        if export.status != "imported":
            return
        if unsettled(opened, export) or unsafe_reviews(opened, photos, export, per_part=True) or held_unaccounted(opened, photos, export):
            report.kept += 1
            return
        remove_parts(opened, photos, export, report)
    finally:
        opened.commit()


def clean_export(opened: Session, photos: Photos, export: Export, now: float, report: CleanupReport, *, release_enabled: bool = False) -> None:
    person = exports.owner_of(opened, export)
    if place.managed_import(opened, export):
        report.kept += 1
        detail = retention_gate.cleanup_detail(opened, export.id, release_enabled=release_enabled)
        if detail is not None:
            db.write_lock(opened)
            note_kept(opened, now, f"export {export.id}", detail)
        return
    done = latest_done_run(opened, export)
    if done is not None and done.failed > 0:
        report.kept += 1
        note_once(opened, now, "cleanup_kept", f"export {export.id}", f"staging and zip parts kept: {done.failed} items could not be imported")
        return
    if ingested_by_part(opened, export):
        clean_per_part(opened, photos, export, person, now, report)
        return
    if not switch_allows(opened, photos, person, "cleanup", export, now, f"export {export.id}", report):
        return
    trees = staging_trees(opened, photos, export)
    verified = holds_verified(opened, export)
    if any(tree.exists() or tree.is_symlink() for tree in trees):
        if unsafe_reviews(opened, photos, export):
            report.kept += 1
            return
        if not verified:
            events.record(opened, now, VERIFIED, f"export {export.id}", json.dumps(verified_hashes(opened, photos, export), sort_keys=True))
            if not switch_allows(opened, photos, person, "cleanup", export, now, f"export {export.id}", report):
                return
    elif not verified or not holds_still_match(opened, photos, export):
        report.kept += 1
        return
    for tree in trees:
        if remove(photos, tree, True, report):
            report.staging += 1
    remove_parts(opened, photos, export, report)
    opened.commit()


def shared_hold(opened: Session, review: ReviewItem, cutoff: float) -> bool:
    others = opened.execute(select(ReviewItem).where(ReviewItem.hold_path == review.hold_path, ReviewItem.id != review.id)).scalars()
    return any(other.status == "pending" or other.resolved_at is None or other.resolved_at > cutoff for other in others)


def hold_owner(opened: Session, hold_path: str) -> Person | None:
    parts = PurePosixPath(hold_path).parts
    if len(parts) < 2:
        return None
    return opened.execute(select(Person).where(Person.slug == parts[1])).scalar_one_or_none()


def resolved_holds(opened: Session, cutoff: float) -> list[int]:
    return list(opened.execute(
        select(ReviewItem.id).where(ReviewItem.status != "pending", ReviewItem.resolved_at.is_not(None), ReviewItem.resolved_at <= cutoff,
                                    ReviewItem.hold_path.is_not(None)).order_by(ReviewItem.id)
    ).scalars())


def clean_holds(opened: Session, photos: Photos, now: float, report: CleanupReport) -> None:
    cutoff = now - KEEP_FOR
    for review_id in resolved_holds(opened, cutoff):
        review = opened.get(ReviewItem, review_id)
        if review is None or review.hold_path is None:
            continue
        person = hold_owner(opened, review.hold_path)
        if not switch_allows(opened, photos, person, "holds", None, now, f"review holds of {person.slug}" if person is not None else "review holds", report):
            continue
        review = opened.get(ReviewItem, review_id)
        if review is None or review.hold_path is None or review.status == "pending" or review.resolved_at is None or review.resolved_at > cutoff:
            opened.commit()
            continue
        if shared_hold(opened, review, cutoff) or managed_ingest.hold_pinned(opened, review):
            report.kept += 1
            opened.commit()
            continue
        relative = PurePosixPath(review.hold_path)
        if relative.is_absolute() or ".." in relative.parts or len(relative.parts) < 5 or relative.parts[0] != "_inbox" or relative.parts[2] != "review":
            report.refused += 1
            opened.commit()
            continue
        path = photos.root.joinpath(*relative.parts)
        try:
            removed = remove(photos, path, False, report) or not path.exists()
        except OSError as error:
            report.failed += 1
            events.record(opened, now, "cleanup_failed", f"review {review.id}", type(error).__name__)
            opened.commit()
            continue
        if removed:
            report.holds += 1
            review.hold_path = None
        opened.commit()


def same_file_elsewhere(path: Path, sha1: str, dropping: Path) -> bool:
    return path != dropping and path.is_file() and not path.is_symlink() and paths.file_sha1(path) == sha1


def copy_kept(opened: Session, photos: Photos) -> Callable[[Path, str], bool]:
    def kept(dropping: Path, sha1: str) -> bool:
        for item in opened.execute(select(MediaItem).where(MediaItem.sha1 == sha1)).scalars():
            try:
                if same_file_elsewhere(photos.inside(item.path), sha1, dropping):
                    return True
            except paths.OutsideRoot:
                continue
        held = (select(ReviewItem, Export).join(DedupeDecision, DedupeDecision.id == ReviewItem.decision_id)
                .join(Export, Export.id == DedupeDecision.export_id).where(ReviewItem.hold_path.is_not(None), ReviewItem.status == "pending"))
        for review, export in opened.execute(held).all():
            hold = hold_file(photos, export, review)
            if hold is not None and same_file_elsewhere(hold, sha1, dropping):
                return True
        return False
    return kept


def still_recorded(opened: Session, photos: Photos) -> Callable[[Path, str], bool]:
    def recorded(original: Path, sha1: str) -> bool:
        relative = str(original.relative_to(photos.root))
        return opened.execute(select(MediaItem.id).where(MediaItem.path == relative, MediaItem.sha1 == sha1).limit(1)).first() is not None
    return recorded


def move_committed(opened: Session) -> Callable[[str], bool]:
    def committed(token: str) -> bool:
        return opened.execute(
            select(Event.id).where(Event.type.in_(MOVES), Event.detail.contains(f"{REASSIGN_COPY}{token}")).limit(1)
        ).first() is not None
    return committed


def undone_count(opened: Session, review_id: int) -> int:
    return opened.execute(select(func.count(Event.id)).where(Event.type == "review_undone", Event.subject == f"review {review_id}")).scalar_one()


def undo_committed(opened: Session) -> Callable[[int, int], bool | None]:
    def committed(review_id: int, undone_before: int) -> bool | None:
        if undone_count(opened, review_id) > undone_before:
            return True
        review = opened.get(ReviewItem, review_id)
        return False if review is not None and review.status == "kept_both" else None
    return committed


def clean(opened: Session, photos: Photos, now: float, settings: config.Settings) -> CleanupReport:
    report = CleanupReport()
    cutoff = now - KEEP_FOR
    for export_id in opened.execute(select(Export.id).where(Export.status == "imported").order_by(Export.id)).scalars().all():
        export = opened.get(Export, export_id)
        finished = None if export is None else imported_at(opened, export)
        if export is None or finished is None or finished > cutoff:
            continue
        account_id = export.account_id
        opened.commit()
        try:
            with run.account_lock(settings, account_id):
                export = opened.get(Export, export_id)
                if export is not None and export.status == "imported":
                    clean_export(opened, photos, export, now, report, release_enabled=settings.managed_release)
        except run.Busy:
            report.kept += 1
        except OperationalError as error:
            if not db.is_busy(error):
                raise
            opened.rollback()
            report.kept += 1
        except OSError as error:
            opened.rollback()
            report.failed += 1
            events.record(opened, now, "cleanup_failed", f"export {export_id}", type(error).__name__)
            opened.commit()
    opened.commit()
    clean_holds(opened, photos, now, report)
    try:
        swept = paths.sweep_dropping(photos, now - DROPPING_GRACE, copy_kept(opened, photos), still_recorded(opened, photos),
                                     undo_committed(opened))
        report.dropped, report.restored = swept.dropped, swept.restored
        report.taken_back = paths.sweep_placing(photos, now - DROPPING_GRACE, move_committed(opened), copy_kept(opened, photos), still_recorded(opened, photos))
    except OSError as error:
        report.failed += 1
        events.record(opened, now, "cleanup_failed", "google-only", type(error).__name__)
    opened.flush()
    if report.staging or report.parts or report.holds or report.refused or report.failed or report.dropped or report.restored or report.taken_back:
        detail = (f"{report.staging} staging folders, {report.parts} zip parts, {report.holds} review holds removed; {report.refused} refused"
                  + (f", {report.failed} failed" if report.failed else "")
                  + (f", {report.dropped} interrupted removals cleared" if report.dropped else "")
                  + (f", {report.restored} interrupted removals put back" if report.restored else "")
                  + (f", {report.taken_back} interrupted moves taken back" if report.taken_back else ""))
        events.record(opened, now, "cleanup", "inbox", detail)
    return report

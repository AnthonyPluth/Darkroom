from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from darkroom import dates
from darkroom.domain import backfill, managed_backfill_command
from darkroom.domain.ingest import offset_release
from darkroom.storage.models import Export, ExportPart, ImportRun, Person, TakeoutEntry, Transfer, TransferCameraMove, TransferItem

IMPORTING = ("downloading", "downloaded", "importing")
DOWNLOADING = "downloading"
INGESTING = "ingesting"
LISTED = "listed"


def transfers(opened: Session) -> list[dict[str, object]]:
    moved = func.sum(case((TransferItem.state == "trashed", 1), else_=0))
    failed = func.sum(case((TransferItem.state == "refused", 1), else_=0))
    query = (select(Transfer.id, Person.name, func.count(TransferItem.id), moved, failed)
             .join(Person, Person.id == Transfer.target_person_id).join(TransferItem, TransferItem.transfer_id == Transfer.id)
             .where(Transfer.state == "active").group_by(Transfer.id, Person.name).order_by(Transfer.id))
    return [{"kind": "transfer", "id": transfer_id, "recipient": name, "moved": int(done or 0), "failed": int(refused or 0), "total": int(total)}
            for transfer_id, name, total, done, refused in opened.execute(query).all()]


def findings(opened: Session) -> list[dict[str, object]]:
    query = (select(TransferCameraMove.id, Person.name, TransferCameraMove.found, TransferCameraMove.reason)
             .join(Person, Person.id == TransferCameraMove.target_person_id).where(TransferCameraMove.state == "resolving").order_by(TransferCameraMove.id))
    return [{"kind": "finding", "id": move_id, "recipient": name, "found": found, "reason": reason} for move_id, name, found, reason in opened.execute(query).all()]


def parts_by_export(opened: Session, export_ids: Sequence[int]) -> dict[int, list[ExportPart]]:
    found: dict[int, list[ExportPart]] = defaultdict(list)
    if export_ids:
        for part in opened.execute(select(ExportPart).where(ExportPart.export_id.in_(export_ids)).order_by(ExportPart.export_id, ExportPart.number)).scalars():
            found[part.export_id].append(part)
    return found


def finishing_by_export(opened: Session, export_ids: Sequence[int]) -> dict[int, dict[str, object]]:
    if not export_ids:
        return {}
    latest = select(func.max(ImportRun.id)).where(ImportRun.export_id.in_(export_ids)).group_by(ImportRun.export_id)
    query = select(ImportRun.export_id, ImportRun.status, ImportRun.phase, ImportRun.phase_done, ImportRun.phase_total).where(ImportRun.id.in_(latest))
    return {export_id: {"phase": phase, "done": done, "total": total} for export_id, status, phase, done, total in opened.execute(query).all()
            if status == "running" and phase is not None}


def photos_by_part(opened: Session, export_ids: Sequence[int]) -> dict[tuple[int, int], tuple[int, int]]:
    if not export_ids:
        return {}
    done = func.sum(case((TakeoutEntry.outcome != LISTED, 1), else_=0))
    query = (select(TakeoutEntry.export_id, TakeoutEntry.part_number, func.count(TakeoutEntry.id), done)
             .join(ExportPart, (ExportPart.export_id == TakeoutEntry.export_id) & (ExportPart.number == TakeoutEntry.part_number))
             .where(TakeoutEntry.export_id.in_(export_ids), ExportPart.ingest_state == INGESTING, TakeoutEntry.kind == "media")
             .group_by(TakeoutEntry.export_id, TakeoutEntry.part_number))
    return {(export_id, number): (int(finished or 0), int(total)) for export_id, number, total, finished in opened.execute(query).all()}


def part_total(export: Export, parts: Sequence[ExportPart]) -> int:
    return max(export.part_count or 0, len(parts))


def import_card(export: Export, parts: Sequence[ExportPart], finishing: dict[str, object] | None, photos: dict[tuple[int, int], tuple[int, int]]) -> dict[str, object] | None:
    ingesting = next((part for part in parts if part.ingest_state == INGESTING), None)
    if finishing is None and ingesting is None:
        return None
    number = ingesting.number if finishing is None and ingesting is not None else None
    done, total = photos.get((export.id, number), (None, None)) if number is not None else (None, None)
    return {"kind": "import", "id": export.id, "created_at": dates.instant_or_none(export.created_at), "part": number, "parts": part_total(export, parts),
            "photos_done": done, "photos": total, "finishing": finishing}


def part_bytes(part: ExportPart) -> int:
    if part.status == "done":
        return (part.bytes or 0) if part.bytes_done is None else part.bytes_done
    return (part.bytes_done or 0) if part.status == DOWNLOADING else 0


def downloaded_bytes(parts: Sequence[ExportPart], total: int) -> tuple[int | None, int | None]:
    if len(parts) != total or any(part.bytes is None for part in parts):
        return None, None
    return sum(part_bytes(part) for part in parts), sum(part.bytes or 0 for part in parts)


def download_card(export: Export, parts: Sequence[ExportPart]) -> dict[str, object] | None:
    current = next((part for part in parts if part.status == DOWNLOADING), None) or next((part for part in parts if part.status != "done"), None)
    if export.status != DOWNLOADING or current is None:
        return None
    total = part_total(export, parts)
    done, size = downloaded_bytes(parts, total)
    return {"kind": "download", "id": export.id, "created_at": dates.instant_or_none(export.created_at), "part": current.number, "parts": total,
            "bytes_done": done, "bytes": size}


def exports_in_progress(opened: Session) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    found = list(opened.execute(select(Export).where(Export.status.in_(IMPORTING)).order_by(Export.id)).scalars())
    ids = [export.id for export in found]
    parts = parts_by_export(opened, ids)
    finishing = finishing_by_export(opened, ids)
    photos = photos_by_part(opened, ids)
    imports = [card for export in found if (card := import_card(export, parts[export.id], finishing.get(export.id), photos)) is not None]
    downloads = [card for export in found if (card := download_card(export, parts[export.id])) is not None]
    return imports, downloads


def backfills(opened: Session) -> list[dict[str, object]]:
    found = []
    for person in opened.execute(select(Person).where(Person.managed_backfill == backfill.ON).order_by(Person.id)).scalars():
        progress = managed_backfill_command.progress(opened, person)
        if progress.left > 0:
            exceptions = sum(count for _, count, _ in progress.exceptions)
            found.append({"kind": "backfill", "id": person.id, "name": person.name, "done": progress.mapped, "left": progress.left, "exceptions": exceptions})
    return found


def held(opened: Session) -> list[dict[str, object]]:
    released = len(offset_release.unsent_due(opened))
    return [{"kind": "held", "released": released}] if released else []


def listing(opened: Session) -> list[dict[str, object]]:
    imports, downloads = exports_in_progress(opened)
    return [*transfers(opened), *findings(opened), *imports, *backfills(opened), *held(opened), *downloads]

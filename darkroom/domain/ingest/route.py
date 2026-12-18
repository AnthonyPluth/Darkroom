from __future__ import annotations

from pathlib import Path
from typing import Literal

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from darkroom.domain import managed_intent
from darkroom.domain.ingest.staging import staging_name
from darkroom.storage import paths
from darkroom.storage.models import Export, ExportPart, ImportRun, Person, TakeoutEntry
from darkroom.storage.paths import Photos

STAGES = ("queued", "unpacked", "deduped", "placed", "counted", "rescanned", "reported", "done")
PER_PART_STATES = ("queued", "ingesting", "ingested", "refused", "failed")
PER_PART = "per_part"
WHOLE = "whole"
STARTED_STAGES = frozenset(STAGES[1:])
STARTED_STATUSES = frozenset({"unpacking", "importing"})
OLD_WAY_STAGES = STARTED_STAGES | {"unpack"}
OLD_WAY_RUNS = ("running", "done", "failed")
OLD_WAY_PARTS = ("ingesting", "ingested", "refused", "failed")
Way = Literal["managed", "old", "fresh"]


class NotReady(RuntimeError):
    pass


def staging_of(opened: Session, photos: Photos, export: Export) -> Path | None:
    owner = None if export.owner_person_id is None else opened.get(Person, export.owner_person_id)
    slugs = [owner.slug] if owner is not None else opened.execute(select(Person.slug).order_by(Person.id)).scalars()
    for slug in slugs:
        try:
            found = photos.staging(slug, staging_name(export))
        except paths.OutsideRoot:
            continue
        if found.is_dir() and not found.is_symlink():
            return found
    return None


def staged_whole(opened: Session, photos: Photos | None, export: Export) -> bool:
    if export.stage in STARTED_STAGES or export.status in STARTED_STATUSES:
        return True
    return photos is not None and staging_of(opened, photos, export) is not None


def way(opened: Session, photos: Photos | None, export: Export) -> Way:
    if managed_intent.intent_of(opened, export) is not None:
        return "managed"
    if export.stage in OLD_WAY_STAGES:
        return "old"
    found = (select(ImportRun.id).where(ImportRun.export_id == export.id, ImportRun.status.in_(OLD_WAY_RUNS)).limit(1),
             select(ExportPart.id).where(ExportPart.export_id == export.id, ExportPart.ingest_state.in_(OLD_WAY_PARTS)).limit(1),
             select(TakeoutEntry.id).where(TakeoutEntry.export_id == export.id, or_(TakeoutEntry.decision_id.is_not(None), TakeoutEntry.outcome != "listed",
                                                                                     TakeoutEntry.held_path.is_not(None))).limit(1))
    if any(opened.execute(query).first() is not None for query in found) or (photos is not None and staging_of(opened, photos, export) is not None):
        return "old"
    return "fresh"


def has_part_states(opened: Session, export: Export) -> bool:
    return opened.execute(select(ExportPart.id).where(ExportPart.export_id == export.id, ExportPart.ingest_state.in_(PER_PART_STATES)).limit(1)).first() is not None


def planned_route(opened: Session, photos: Photos | None, export: Export) -> str:
    if export.ingest_route in (PER_PART, WHOLE):
        return export.ingest_route
    return PER_PART if has_part_states(opened, export) or not staged_whole(opened, photos, export) else WHOLE

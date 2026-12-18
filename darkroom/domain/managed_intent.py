from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from darkroom.storage.models import Export, ManagedImportIntent


def intent_of(opened: Session, export: Export) -> ManagedImportIntent | None:
    return opened.execute(select(ManagedImportIntent).where(ManagedImportIntent.export_id == export.id, ManagedImportIntent.kind == "import").order_by(ManagedImportIntent.id).limit(1)).scalar_one_or_none()

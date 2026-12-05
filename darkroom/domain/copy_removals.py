from __future__ import annotations

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from darkroom.storage.models import DuplicateRemoval, ThirdCopyRemoval


def removing(opened: Session, item_ids: list[int]) -> set[int]:
    if not item_ids:
        return set()
    rows = opened.execute(select(DuplicateRemoval.kept_item_id, DuplicateRemoval.removed_item_id).where(
        DuplicateRemoval.state == "pending", or_(DuplicateRemoval.kept_item_id.in_(item_ids), DuplicateRemoval.removed_item_id.in_(item_ids)))).all()
    gone = opened.scalars(select(ThirdCopyRemoval.item_id).where(ThirdCopyRemoval.item_id.in_(item_ids), ThirdCopyRemoval.state.in_(("pending", "removed"))))
    return {item_id for row in rows for item_id in row if item_id in item_ids} | {item_id for item_id in gone if item_id in item_ids}

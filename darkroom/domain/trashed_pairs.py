from __future__ import annotations

from typing import Final

from sqlalchemy import ColumnElement, String, and_, cast, exists, or_, select
from sqlalchemy.orm import Session

from darkroom.storage.models import Event, ManagedBackfillDecision, ManagedBackfillItem

SINGLE_KEY: Final = "backfill:media-item:"
EVENT: Final = ("backfill_trashed_pair", "A half of this Live Photo is in Immich's trash, so the half Immich still has is matched as it is and "
                                         "nothing is sent, restored or trashed.")
SUBJECT: Final = "backfill "
SENT_ALONE: Final = ("split", "accept_parts", "send_alone")
HALF_ALONE: Final = "half_alone"


def recorded(opened: Session, row_id: int) -> bool:
    return bool(opened.scalar(select(exists().where(Event.subject == f"{SUBJECT}{row_id}", Event.type == EVENT[0]))))


def match_only(resource_key: str) -> ColumnElement[bool]:
    item, decision = ManagedBackfillItem, ManagedBackfillDecision
    number = resource_key.removeprefix(SINGLE_KEY)
    item_id = int(number) if resource_key.startswith(SINGLE_KEY) and number.isdigit() else -1
    left_out = exists().where(Event.subject == SUBJECT + cast(item.id, String), Event.type == EVENT[0])
    owner_sends = exists().where(decision.backfill_item_id == item.id, decision.undone_at.is_(None),
                                 or_(decision.action.in_(SENT_ALONE), and_(decision.action == HALF_ALONE, decision.decided_by_person_id.is_not(None))))
    return exists().where(item.item_id == item_id, left_out, ~owner_sends)


def matched_only(opened: Session, resource_key: str) -> bool:
    return resource_key.startswith(SINGLE_KEY) and bool(opened.scalar(select(match_only(resource_key))))

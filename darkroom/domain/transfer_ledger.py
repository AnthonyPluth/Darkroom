from __future__ import annotations

from typing import Final

from sqlalchemy import ColumnElement, String, and_, cast, exists, func, literal, or_, select
from sqlalchemy.orm import InstrumentedAttribute, Session, aliased

from darkroom.domain import backfill_live
from darkroom.storage.models import LEDGER_STATES, ManagedBackfillItem, ManagedCompound, ManagedCompoundMember, ManagedImportIntent, ManagedImportReceipt, MediaItem, TransferItem

PersonId = int | ColumnElement[int] | InstrumentedAttribute[int]
Text = str | ColumnElement[str] | InstrumentedAttribute[str]
SINGLE: Final = f"backfill:{backfill_live.MEDIA_KEY}"


def covers(person_id: PersonId, sha1: Text) -> ColumnElement[bool]:
    return or_(*(exists(select(TransferItem.id).where(TransferItem.source_person_id == person_id, TransferItem.state.in_(LEDGER_STATES), column == sha1))
                 for column in (TransferItem.source_sha1, TransferItem.video_sha1)))


def transferred(opened: Session, person_id: int, sha1: str | None) -> bool:
    if not sha1:
        return False
    return bool(opened.execute(select(covers(person_id, sha1))).scalar_one())


def not_transferred(person_id: int, sha1: ColumnElement[str] | InstrumentedAttribute[str]) -> ColumnElement[bool]:
    return and_(~covers(person_id, sha1))


def other_half_moved(person_id: PersonId, resource_key: Text, sha1: Text) -> ColumnElement[bool]:
    mine, other, compound, intent = aliased(ManagedCompoundMember), aliased(ManagedCompoundMember), aliased(ManagedCompound), aliased(ManagedImportIntent)
    return exists(select(mine.id).join(compound, compound.id == mine.compound_id).join(intent, intent.id == compound.intent_id)
                  .join(other, and_(other.compound_id == mine.compound_id, other.id != mine.id))
                  .where(mine.source_sha1 == sha1, mine.resource_key == resource_key, intent.kind == "backfill", intent.person_id == person_id,
                         compound.compound_key.startswith(backfill_live.LIVE_KEY, autoescape=True), compound.committed_at.is_(None),
                         covers(intent.person_id, other.source_sha1)))


def moved(person_id: PersonId) -> ColumnElement[bool]:
    key, row = literal(backfill_live.MEDIA_KEY, String) + cast(MediaItem.id, String), aliased(ManagedBackfillItem)
    mapped = exists(select(row.id).where(row.item_id == MediaItem.id, row.outcome == "mapped"))
    return or_(covers(person_id, MediaItem.sha1), and_(~mapped, other_half_moved(person_id, key, MediaItem.sha1)))


def moved_receipt() -> ColumnElement[bool]:
    receipt, person_id = ManagedImportReceipt, ManagedImportIntent.person_id
    key = func.replace(receipt.resource_key, SINGLE, backfill_live.MEDIA_KEY)
    return and_(ManagedImportIntent.kind == "backfill", or_(covers(person_id, receipt.source_sha1), other_half_moved(person_id, key, receipt.source_sha1)))


def moved_compound(person_id: int) -> ColumnElement[bool]:
    member = aliased(ManagedCompoundMember)
    return and_(ManagedImportIntent.kind == "backfill", ManagedCompound.compound_key.startswith(backfill_live.LIVE_KEY, autoescape=True),
                exists(select(member.id).where(member.compound_id == ManagedCompound.id, covers(person_id, member.source_sha1))))


def item_moved(opened: Session, person_id: int, item: MediaItem) -> bool:
    return transferred(opened, person_id, item.sha1) or opened.scalar(select(MediaItem.id).where(MediaItem.id == item.id, moved(person_id))) is not None


def covers_asset(person_id: int, asset_id: ColumnElement[str] | InstrumentedAttribute[str] | InstrumentedAttribute[str | None]) -> ColumnElement[bool]:
    return exists(select(TransferItem.id).where(TransferItem.source_person_id == person_id, TransferItem.state.in_(LEDGER_STATES),
                                                or_(TransferItem.source_asset_id == asset_id, TransferItem.video_asset_id == asset_id)))

from __future__ import annotations

from sqlalchemy import ColumnElement, and_, exists, or_, select
from sqlalchemy.orm import InstrumentedAttribute, Session

from darkroom.storage.models import LEDGER_STATES, TransferItem


def covers(person_id: int, sha1: ColumnElement[str] | InstrumentedAttribute[str] | str) -> ColumnElement[bool]:
    return exists(select(TransferItem.id).where(TransferItem.source_person_id == person_id, TransferItem.state.in_(LEDGER_STATES),
                                                or_(TransferItem.source_sha1 == sha1, TransferItem.video_sha1 == sha1)))


def transferred(opened: Session, person_id: int, sha1: str | None) -> bool:
    if not sha1:
        return False
    return bool(opened.execute(select(covers(person_id, sha1))).scalar_one())


def not_transferred(person_id: int, sha1: ColumnElement[str] | InstrumentedAttribute[str]) -> ColumnElement[bool]:
    return and_(~covers(person_id, sha1))


def covers_asset(person_id: int, asset_id: ColumnElement[str] | InstrumentedAttribute[str] | InstrumentedAttribute[str | None]) -> ColumnElement[bool]:
    return exists(select(TransferItem.id).where(TransferItem.source_person_id == person_id, TransferItem.state.in_(LEDGER_STATES),
                                                or_(TransferItem.source_asset_id == asset_id, TransferItem.video_asset_id == asset_id)))

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from darkroom import config
from darkroom.domain import demo, immich_reconcile, transfer_engine, transfer_library
from darkroom.providers import immich
from darkroom.storage.models import Person, Transfer, TransferItem

MOST_PER_START = 1000
RECENT = 20
NO_SUCH_TRANSFER = "no such transfer"
NO_RECIPIENT = "choose a person who has an Immich key saved in Darkroom"
TOO_MANY = f"a transfer takes at most {MOST_PER_START} photos at once"
NO_PHOTOS = "tick at least one photo"
STATES = ("planned", "verified", "trash_requested", "trashed", "refused")
NOT_ADMIN = "not_admin"
NOT_READY = "not_ready"
REFUSED = "refused"


class CannotStart(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Started:
    transfer_id: int | None
    planned: int
    reopened: int
    refused: int
    skipped: int


def counts_of(rows: list[TransferItem]) -> dict[str, int]:
    found = Counter(row.state for row in rows)
    held = sum(1 for row in rows if row.state not in transfer_engine.TERMINAL and row.reason is not None)
    return {**{state: found.get(state, 0) for state in STATES}, "held": held, "total": len(rows)}


def summary_of(opened: Session, transfer: Transfer) -> dict[str, object]:
    target = opened.get(Person, transfer.target_person_id)
    rows = list(opened.execute(select(TransferItem).where(TransferItem.transfer_id == transfer.id)).scalars())
    return {"id": transfer.id, "recipient": "" if target is None else target.name, "state": transfer.state, "started": transfer.created_at, "counts": counts_of(rows)}


def listing(opened: Session, person: Person) -> list[dict[str, object]]:
    found = opened.execute(select(Transfer).where(Transfer.source_person_id == person.id, exists(select(TransferItem.id).where(TransferItem.transfer_id == Transfer.id))).order_by(Transfer.id.desc()).limit(RECENT)).scalars()
    return [summary_of(opened, transfer) for transfer in found]


def detail(opened: Session, person: Person, transfer_id: int) -> dict[str, object]:
    transfer = opened.get(Transfer, transfer_id)
    if transfer is None or transfer.source_person_id != person.id:
        raise LookupError(NO_SUCH_TRANSFER)
    rows = list(opened.execute(select(TransferItem).where(TransferItem.transfer_id == transfer.id).order_by(TransferItem.id)).scalars())
    items = [{"id": row.id, "photo": row.source_asset_id, "live": row.video_asset_id is not None, "state": row.state, "reason": row.reason,
              "held": row.state not in transfer_engine.TERMINAL and row.reason is not None} for row in rows]
    return {"transfer": summary_of(opened, transfer), "items": items}


def ledger_sha1(opened: Session, person: Person, asset_id: str) -> str | None:
    return opened.execute(select(TransferItem.source_sha1).where(TransferItem.source_person_id == person.id, TransferItem.source_asset_id == asset_id)).scalar_one_or_none()


def checked(asset_ids: list[str]) -> list[str]:
    if not asset_ids:
        raise CannotStart(REFUSED, NO_PHOTOS)
    if len(asset_ids) > MOST_PER_START:
        raise CannotStart(REFUSED, TOO_MANY)
    return asset_ids


def recipient_of(opened: Session, person: Person, recipient_id: int) -> Person:
    allowed = {other.id for other in transfer_library.recipients(opened, person)}
    target = opened.get(Person, recipient_id) if recipient_id in allowed else None
    if target is None:
        raise CannotStart(REFUSED, NO_RECIPIENT)
    return target


def start(opened: Session, settings: config.Settings, person: Person, recipient_id: int, asset_ids: list[str], now: float,
          client: immich.Client | None = None, into: int | None = None,
          before_commit: Callable[[Transfer | None], None] | None = None) -> Started:
    wanted = checked(asset_ids)
    target = recipient_of(opened, person, recipient_id)
    if config.demo_allowed(settings):
        if target.slug == demo.NOT_ADMIN_RECIPIENT:
            raise CannotStart(NOT_ADMIN, transfer_engine.NOT_ADMIN)
        found = demo.plan_transfer(opened, person, target, wanted, now, into)
        if before_commit is not None:
            before_commit(None if found.transfer_id is None else opened.get(Transfer, found.transfer_id))
        return Started(found.transfer_id, found.planned, 0, found.refused, found.skipped)
    try:
        readers = transfer_engine.readers_of(settings, person, target, client)
        planned = transfer_engine.plan(opened, person, target, wanted, readers, now, into, before_commit)
    except transfer_engine.Refused as error:
        raise CannotStart(NOT_ADMIN if str(error) == transfer_engine.NOT_ADMIN else REFUSED, str(error)) from None
    except immich_reconcile.NotReady as error:
        raise CannotStart(NOT_READY, str(error)) from None
    transfer_library.invalidate_library(person.id)
    return Started(None if planned.transfer is None else planned.transfer.id, planned.planned, planned.reopened, planned.refused, planned.skipped)


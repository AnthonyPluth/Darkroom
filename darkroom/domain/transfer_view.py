from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from sqlalchemy import case, exists, func, or_, select
from sqlalchemy.orm import Session

from darkroom import config
from darkroom.domain import demo, immich_reconcile, transfer_engine, transfer_library
from darkroom.providers import immich
from darkroom.storage.models import Person, Transfer, TransferItem

MOST_PER_START = 1000
RECENT = 20
MOST_REASONS = 20
OTHER_REASONS = "other reasons"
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


def counts_for(opened: Session, transfer_ids: Sequence[int]) -> dict[int, dict[str, int]]:
    found = {transfer_id: dict.fromkeys((*STATES, "held", "total"), 0) for transfer_id in transfer_ids}
    if not found:
        return found
    held = case((TransferItem.state.not_in(transfer_engine.TERMINAL) & TransferItem.reason.is_not(None), 1), else_=0)
    query = (select(TransferItem.transfer_id, TransferItem.state, func.count(), func.sum(held)).where(TransferItem.transfer_id.in_(list(found)))
             .group_by(TransferItem.transfer_id, TransferItem.state))
    for transfer_id, state, number, waiting in opened.execute(query).all():
        counts = found[transfer_id]
        counts[state] += number
        counts["total"] += number
        counts["held"] += int(waiting or 0)
    return found


def summary_of(transfer: Transfer, recipient: str, counts: dict[str, int]) -> dict[str, object]:
    return {"id": transfer.id, "recipient": recipient, "state": transfer.state, "started": transfer.created_at, "counts": counts}


def names_of(opened: Session, person_ids: Sequence[int]) -> dict[int, str]:
    wanted = sorted(set(person_ids))
    return {} if not wanted else {found.id: found.name for found in opened.execute(select(Person.id, Person.name).where(Person.id.in_(wanted))).all()}


def listing(opened: Session, person: Person) -> list[dict[str, object]]:
    found = list(opened.execute(select(Transfer).where(Transfer.source_person_id == person.id, exists(select(TransferItem.id).where(TransferItem.transfer_id == Transfer.id))).order_by(Transfer.id.desc()).limit(RECENT)).scalars())
    counts = counts_for(opened, [transfer.id for transfer in found])
    names = names_of(opened, [transfer.target_person_id for transfer in found])
    return [summary_of(transfer, names.get(transfer.target_person_id, ""), counts[transfer.id]) for transfer in found]


def failures_of(opened: Session, transfer_id: int) -> list[dict[str, object]]:
    waiting = TransferItem.state.not_in(transfer_engine.TERMINAL)
    reason = TransferItem.reason.collate("C") if opened.get_bind().dialect.name == "postgresql" else TransferItem.reason
    wanted = (TransferItem.transfer_id == transfer_id, TransferItem.reason.is_not(None), or_(waiting, TransferItem.state == "refused"))
    most = (select(TransferItem.reason, waiting, func.count().label("number")).where(*wanted).group_by(TransferItem.reason, waiting)
            .order_by(func.count().desc(), reason, waiting).limit(MOST_REASONS))
    top = [(str(found), bool(held), int(number)) for found, held, number in opened.execute(most).all()]
    shown: list[dict[str, object]] = [{"reason": found, "count": number, "waiting": held} for found, held, number in top]
    totals = {bool(held): int(number) for held, number in opened.execute(select(waiting, func.count()).where(*wanted).group_by(waiting)).all()}
    for held in (False, True):
        rest = totals.get(held, 0) - sum(number for _, waits, number in top if waits == held)
        if rest > 0:
            shown.append({"reason": OTHER_REASONS, "count": rest, "waiting": held})
    return shown


def summary(opened: Session, person: Person, transfer_id: int) -> dict[str, object]:
    transfer = opened.get(Transfer, transfer_id)
    if transfer is None or transfer.source_person_id != person.id:
        raise LookupError(NO_SUCH_TRANSFER)
    recipient = names_of(opened, [transfer.target_person_id]).get(transfer.target_person_id, "")
    return summary_of(transfer, recipient, counts_for(opened, [transfer.id])[transfer.id])


def detail(opened: Session, person: Person, transfer_id: int) -> dict[str, object]:
    return {"transfer": summary(opened, person, transfer_id), "failures": failures_of(opened, transfer_id)}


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
    if into is None:
        transfer_library.invalidate_library(person.id)
    return Started(None if planned.transfer is None else planned.transfer.id, planned.planned, planned.reopened, planned.refused, planned.skipped)


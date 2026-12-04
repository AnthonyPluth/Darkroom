from __future__ import annotations

from contextlib import ExitStack, nullcontext
from typing import Final

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from darkroom import config, monitoring
from darkroom.domain import alerts, managed_ingest, managed_metadata
from darkroom.domain.ingest import hold_apply, run, tick_steps
from darkroom.providers import immich
from darkroom.storage import db
from darkroom.storage.models import Export, ManagedCompound, ManagedCompoundMember, ManagedImportIntent, ManagedImportReceipt, ManagedSameShotHold, Person
from darkroom.storage.paths import Photos

IMPORTED = "imported"
WAITING_DAY = 24 * 3600.0


def due(opened: Session, only: int | None = None) -> list[int]:
    query = (select(ManagedImportReceipt.id).join(ManagedSameShotHold, ManagedSameShotHold.receipt_id == ManagedImportReceipt.id)
             .join(ManagedImportIntent, ManagedImportIntent.id == ManagedImportReceipt.intent_id).join(Export, Export.id == ManagedImportIntent.export_id)
             .where(ManagedSameShotHold.status == "upload", ManagedImportIntent.kind == "import", Export.status == IMPORTED,
                    ManagedImportReceipt.resource_key.startswith("takeout-entry:"), ManagedImportReceipt.resource_key == ManagedImportReceipt.compound_key,
                    ManagedImportReceipt.state != "committed",
                    or_(ManagedImportReceipt.metadata_hold.is_(None), ManagedImportReceipt.metadata_hold.not_in(managed_ingest.TERMINAL)),
                    *(() if only is None else (ManagedImportReceipt.id == only,)))
             .order_by(ManagedImportReceipt.id))
    return list(opened.scalars(query))


def waiting(opened: Session, settings: config.Settings, hold: ManagedSameShotHold, receipt: ManagedImportReceipt, now: float, tools: run.Tools) -> None:
    if hold.resolved_at is None or now - hold.resolved_at < WAITING_DAY:
        return
    db.write_lock(opened)
    managed_ingest.once(opened, settings, upload_key(hold), f"receipt {receipt.id}",
                        "Darkroom could not complete the upload the owner chose for a same-shot photo. It keeps the copy and tries again.", now, tools.notifier,
                        alerts.person(hold.person_id))
    opened.commit()


def finished(opened: Session, hold: ManagedSameShotHold, receipt: ManagedImportReceipt, intent: ManagedImportIntent, person: Person, now: float) -> None:
    hold_apply.resolved(opened, receipt, intent, person, now)
    alerts.close(opened, upload_key(hold), now)


def upload_key(hold: ManagedSameShotHold) -> str:
    return f"managed:same-shot-upload:{hold.id}"


def send_one(opened: Session, settings: config.Settings, photos: Photos, receipt_id: int, now: float, tools: run.Tools, import_source: hold_apply.ImportSource,
             polls: tuple[int, bool] = (managed_metadata.POLLS, True)) -> str:
    receipt = opened.get(ManagedImportReceipt, receipt_id, populate_existing=True)
    hold = None if receipt is None else opened.execute(select(ManagedSameShotHold).where(ManagedSameShotHold.receipt_id == receipt_id)
                                                       .execution_options(populate_existing=True)).scalar_one_or_none()
    intent = None if receipt is None else opened.get(ManagedImportIntent, receipt.intent_id, populate_existing=True)
    person = None if intent is None else opened.get(Person, intent.person_id, populate_existing=True)
    if receipt is None or hold is None or intent is None or person is None or hold.status != "upload" or hold.owner_id != intent.owner_id or person.immich_user_id != intent.owner_id:
        opened.rollback()
        return "not_bound"
    try:
        with ExitStack() as stack:
            source = hold_apply.source_of(opened, photos, stack, receipt, intent, person, import_source)
            hold_apply.tags_of(source, receipt, tools.read)
            reader = managed_ingest.reader_of(settings, person, intent, tools.immich)
            if not hold_apply.send(opened, reader, source, receipt, intent, now, lambda: finished(opened, hold, receipt, intent, person, now), polls):
                waiting(opened, settings, hold, receipt, now, tools)
                return "unsent"
            return "sent"
    except (hold_apply.UnreadableSource, *hold_apply.SOURCE_ERRORS):
        opened.rollback()
        monitoring.log("photo copy for a same-shot upload could not be read", receipt=receipt_id)
        waiting(opened, settings, hold, receipt, now, tools)
        return "unreadable"
    except (immich.ImmichFailed, run.Busy) as error:
        opened.rollback()
        monitoring.log("same-shot upload not sent to Immich", receipt=receipt_id, error=type(error).__name__)
        waiting(opened, settings, hold, receipt, now, tools)
        return "immich_failed"


REST: Final = "same_shot"
COMPOUND_REST: Final = "same_shot_compound"
TURN: Final = "same_shot_turn"


def summed(outcome: str) -> str:
    return "done" if outcome == "sent" else "failed" if outcome in ("unreadable", "immich_failed") else "unchanged"


def attempt(opened: Session, settings: config.Settings, photos: Photos, receipt_id: int, now: float, tools: run.Tools,
            import_source: hold_apply.ImportSource, memory: tick_steps.Rest, step: tick_steps.Step | None = None) -> str:
    with tick_steps.ITEMS.one_at_a_time(tick_steps.RECEIPT, receipt_id):
        signature = tick_steps.receipt_signatures(opened, [receipt_id]).get(receipt_id, ())
        try:
            with step.item(receipt_id) if step is not None else nullcontext():
                outcome = send_one(opened, settings, photos, receipt_id, now, tools, import_source, memory.polls(REST, receipt_id, signature))
        except Exception:
            opened.rollback()
            memory.unchanged(REST, receipt_id, signature, now, tick_steps.HOUR, "failed")
            raise
        if outcome in ("unsent", "unreadable"):
            memory.unchanged(REST, receipt_id, tick_steps.receipt_signatures(opened, [receipt_id]).get(receipt_id, ()), now, tick_steps.HOUR)
        memory.ended(REST, receipt_id, summed(outcome), now)
    if step is not None:
        step.count(summed(outcome))
    return outcome


def send_now(opened: Session, settings: config.Settings, photos: Photos, receipt_id: int, now: float, tools: run.Tools, import_source: hold_apply.ImportSource,
             rest: tick_steps.Rest) -> str | None:
    with tick_steps.ITEMS.one_at_a_time(tick_steps.RECEIPT, receipt_id):
        if receipt_id not in due(opened, receipt_id):
            opened.rollback()
            return None
        rest.wake(REST, receipt_id, now)
        return attempt(opened, settings, photos, receipt_id, now, tools, import_source, rest)


def send_released(opened: Session, settings: config.Settings, photos: Photos, now: float, tools: run.Tools, import_source: hold_apply.ImportSource,
                  step: tick_steps.Step | None = None, rest: tick_steps.Rest | None = None) -> int:
    memory = rest or tick_steps.Rest(remembers=False)
    sent = 0

    def receipts() -> None:
        nonlocal sent
        due_now = due(opened)
        before = tick_steps.receipt_signatures(opened, due_now)
        waiting = []
        for receipt_id in due_now:
            if memory.resting(REST, receipt_id, before.get(receipt_id, ()), now, tick_steps.HOUR):
                if step is not None:
                    step.count("resting")
            else:
                waiting.append(receipt_id)
        for receipt_id in memory.within(REST, waiting, step):
            attempt(opened, settings, photos, receipt_id, now, tools, import_source, memory, step)
            sent += 1

    def compounds() -> None:
        nonlocal sent
        found: dict[int, list[int]] = {}
        for compound_id, hold_id in due_compounds(opened):
            found.setdefault(compound_id, []).append(hold_id)
        for compound_id in memory.within(COMPOUND_REST, found, step):
            for hold_id in found[compound_id]:
                with step.item(compound_id) if step is not None else nullcontext():
                    send_compound(opened, settings, photos, compound_id, hold_id, now, tools)
                sent += 1
            memory.ended(COMPOUND_REST, compound_id, "done", now)

    order = (compounds, receipts) if TURN in memory.reached else (receipts, compounds)
    for work in order:
        work()
    memory.turn(TURN, step)
    return sent


def due_compounds(opened: Session) -> list[tuple[int, int]]:
    member = ManagedCompoundMember
    query = (select(ManagedCompound.id, ManagedSameShotHold.id).join(member, member.compound_id == ManagedCompound.id)
             .join(ManagedImportReceipt, (ManagedImportReceipt.intent_id == member.intent_id) & (ManagedImportReceipt.resource_key == member.resource_key))
             .join(ManagedSameShotHold, ManagedSameShotHold.receipt_id == ManagedImportReceipt.id)
             .join(ManagedImportIntent, ManagedImportIntent.id == ManagedCompound.intent_id).join(Export, Export.id == ManagedImportIntent.export_id)
             .where(ManagedSameShotHold.status == "upload", ManagedImportIntent.kind == "import", Export.status == IMPORTED, ManagedCompound.committed_at.is_(None),
                    ManagedCompound.hold.is_(None))
             .order_by(ManagedCompound.id))
    return [(compound_id, hold_id) for compound_id, hold_id in opened.execute(query).all()]


def send_compound(opened: Session, settings: config.Settings, photos: Photos, compound_id: int, hold_id: int, now: float, tools: run.Tools) -> None:
    compound = opened.get(ManagedCompound, compound_id, populate_existing=True)
    hold = opened.get(ManagedSameShotHold, hold_id, populate_existing=True)
    if compound is None or hold is None or hold.status != "upload":
        opened.rollback()
        return
    managed_ingest.send_kept_compound(opened, settings, photos, compound, now, tools.immich)
    opened.expire_all()
    compound = opened.get(ManagedCompound, compound_id)
    receipt = opened.get(ManagedImportReceipt, hold.receipt_id)
    if compound is not None and compound.committed_at is not None:
        db.write_lock(opened)
        alerts.close(opened, upload_key(hold), now)
        opened.commit()
    elif receipt is not None:
        waiting(opened, settings, hold, receipt, now, tools)

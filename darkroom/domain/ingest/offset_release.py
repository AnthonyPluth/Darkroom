from __future__ import annotations

from contextlib import ExitStack
from typing import Final

from sqlalchemy import String, and_, cast, exists, func, or_, select, update
from sqlalchemy.orm import Session

from darkroom import config, dates, monitoring
from darkroom.domain import alerts, backfill, events, hold_resolutions, holds, managed_ingest, managed_metadata, media, xmp
from darkroom.domain.ingest import hold_apply, run
from darkroom.providers import immich
from darkroom.storage import db
from darkroom.storage.models import Alert, Event, Export, ManagedHoldResolution, ManagedImportIntent, ManagedImportReceipt, ManagedSameShotHold, Person
from darkroom.storage.paths import Photos

HOLD: Final = "unknown_offset"
RELEASED_EVENT: Final = "managed_hold_released"
RELEASED_TEXT: Final = "unknown_offset derived from Google's time"
IMPORTED: Final = "imported"
WAITING_DAY: Final = 24 * 3600.0
UNREADABLE_EVENT: Final = "managed_release_unreadable"
UNREADABLE_TEXT: Final = "the kept copy could not be read; Darkroom waits longer before each new try, up to a day"
FIRST_WAIT: Final = 60.0
MOST_DOUBLINGS: Final = 11


def derivable(raw: str | None) -> bool:
    facts = holds.facts_of(raw) or {}
    wall, google = facts.get("wall_clock"), facts.get("google_utc")
    if facts.get("place_known") is not False or not isinstance(wall, str) or isinstance(google, bool) or not isinstance(google, int | float):
        return False
    return managed_metadata.agreed_offset(wall, xmp.GoogleMetadata(None, None, float(google), None), True) is not None


def google_derivable(raw: str | None, snapshot: str, now: float) -> bool:
    facts = holds.facts_of(raw) or {}
    intended = managed_metadata.intended_of(snapshot)
    instant = managed_metadata.automatic_google_instant(facts.get("google_utc"), now)
    if intended is None or intended.role != "single" or instant is None:
        return False
    file_utc = managed_metadata.number_of(facts.get("file_utc"))
    if "wall_clock" not in facts or facts["wall_clock"] is not None:
        return False
    if facts.get("file_utc") is not None and (file_utc is None or not managed_metadata.same_moment(file_utc, instant)):
        return False
    return media.wall_clock_at(instant, intended.latitude, intended.longitude)[1] in (None, managed_metadata.GOOGLE_OFFSET)


def held_due(opened: Session, now: float | None = None) -> list[int]:
    at = dates.utc_now().timestamp() if now is None else now
    receipt = ManagedImportReceipt
    query = (select(receipt.id, receipt.hold_facts, receipt.expected_metadata).where(receipt.metadata_hold == HOLD, receipt.state == "prepared", receipt.send_attempts == 0,
                                                          receipt.send_lease_until.is_(None), receipt.resource_key == receipt.compound_key,
                                                          ~exists().where(ManagedHoldResolution.receipt_id == receipt.id,
                                                                          ManagedHoldResolution.state.in_(hold_resolutions.OPEN)))
             .order_by(receipt.id))
    return [receipt_id for receipt_id, facts, snapshot in opened.execute(query).all() if derivable(facts) or google_derivable(facts, snapshot, at)]


PENDING_PREFIX: Final = "managed:release-pending:"


def still_ours(opened: Session) -> set[int]:
    receipt = ManagedImportReceipt
    query = (select(receipt.id).where(receipt.state != "committed", or_(receipt.metadata_hold.is_(None), receipt.metadata_hold.not_in(managed_ingest.TERMINAL)),
                                      receipt.resource_key == receipt.compound_key,
                                      ~exists().where(ManagedHoldResolution.receipt_id == receipt.id, ManagedHoldResolution.state.in_(hold_resolutions.OPEN)),
                                      ~exists().where(ManagedSameShotHold.receipt_id == receipt.id)))
    return set(opened.scalars(query))


def close_alerts(opened: Session, now: float) -> int:
    keys = opened.scalars(select(Alert.key).where(Alert.key.startswith(PENDING_PREFIX), Alert.closed.is_(None))).all()
    if not keys:
        return 0
    ours = still_ours(opened)
    closed = 0
    db.write_lock(opened)
    for key in keys:
        number = key.removeprefix(PENDING_PREFIX)
        if not number.isdigit() or int(number) not in ours:
            closed += alerts.close(opened, key, now)
    opened.commit()
    return closed


def derived_unsent(raw: str, released_google: bool = False) -> bool:
    intended = managed_metadata.intended_of(raw)
    return (intended is not None and intended.role == "single"
            and ((intended.taken_from == "google" and released_google) or (intended.taken_from == "sidecar_offset" and intended.latitude is None)))


def unsent_due(opened: Session) -> list[int]:
    receipt, intent = ManagedImportReceipt, ManagedImportIntent
    released = exists().where(Event.type == managed_ingest.AUTO_GOOGLE_EVENT, Event.detail == managed_ingest.RELEASED_GOOGLE_TEXT,
                              Event.subject == "receipt " + cast(receipt.id, String))
    imported = and_(intent.kind == "import", Export.status == IMPORTED, receipt.resource_key.startswith("takeout-entry:"))
    backfilled = and_(intent.kind == backfill.KIND, receipt.resource_key.startswith(backfill.KEY))
    query = (select(receipt.id, receipt.expected_metadata, released).join(intent, intent.id == receipt.intent_id).outerjoin(Export, Export.id == intent.export_id)
             .where(or_(imported, backfilled), receipt.resource_key == receipt.compound_key,
                    receipt.state != "committed", or_(receipt.metadata_hold.is_(None), receipt.metadata_hold.not_in(managed_ingest.TERMINAL)),
                    ~exists().where(ManagedHoldResolution.receipt_id == receipt.id, ManagedHoldResolution.state.in_(hold_resolutions.OPEN)),
                    ~exists().where(ManagedSameShotHold.receipt_id == receipt.id))
             .order_by(receipt.id))
    return [receipt_id for receipt_id, snapshot, was_released in opened.execute(query).all() if derived_unsent(snapshot, bool(was_released))]


def clear(opened: Session, receipt: ManagedImportReceipt, intent: ManagedImportIntent, person: Person, intended: managed_metadata.Intended,
          tags: dict[str, object], google: xmp.GoogleMetadata, now: float) -> bool:
    db.write_lock(opened)
    table = ManagedImportReceipt
    query = (update(table).where(table.id == receipt.id, table.state == "prepared", table.send_attempts == 0, table.send_lease_until.is_(None),
                                 table.updated_at == receipt.updated_at, table.metadata_hold == HOLD, table.expected_metadata == receipt.expected_metadata,
                                 table.hold_facts == receipt.hold_facts,
                                 ~exists().where(ManagedHoldResolution.receipt_id == table.id, ManagedHoldResolution.state.in_(hold_resolutions.OPEN)),
                                 hold_apply.owner_binding(receipt, intent, person))
             .values(expected_metadata=managed_metadata.snapshot(intended), metadata_hold=None, hold_facts=managed_metadata.held_facts(tags, google, intended),
                     updated_at=now))
    if opened.connection().execute(query).rowcount != 1:
        opened.rollback()
        return False
    if intended.taken_from == "google":
        managed_ingest.record_google_time(opened, receipt.id, intended, now, released=True)
    else:
        events.record(opened, now, RELEASED_EVENT, f"receipt {receipt.id}", RELEASED_TEXT)
    hold_apply.revisit(opened, receipt, intent, person, None, now)
    opened.commit()
    return True


def refresh(opened: Session, receipt: ManagedImportReceipt, intent: ManagedImportIntent, person: Person, facts: str | None) -> None:
    if facts is None or facts == receipt.hold_facts:
        opened.rollback()
        return
    db.write_lock(opened)
    table = ManagedImportReceipt
    query = (update(table).where(table.id == receipt.id, table.state == "prepared", table.send_attempts == 0, table.send_lease_until.is_(None),
                                 table.updated_at == receipt.updated_at, table.metadata_hold == HOLD, table.expected_metadata == receipt.expected_metadata,
                                 table.hold_facts == receipt.hold_facts,
                                 ~exists().where(ManagedHoldResolution.receipt_id == table.id, ManagedHoldResolution.state.in_(hold_resolutions.OPEN)),
                                 hold_apply.owner_binding(receipt, intent, person))
             .values(hold_facts=facts))
    opened.connection().execute(query)
    opened.commit()


def rehold(opened: Session, receipt: ManagedImportReceipt, intent: ManagedImportIntent, person: Person, intended: managed_metadata.Intended, facts: str | None,
           now: float) -> None:
    db.write_lock(opened)
    table = ManagedImportReceipt
    query = (update(table).where(table.id == receipt.id, table.state == "prepared", table.send_attempts == 0, table.send_lease_until.is_(None),
                                 table.updated_at == receipt.updated_at, table.metadata_hold == HOLD, table.expected_metadata == receipt.expected_metadata,
                                 table.hold_facts == receipt.hold_facts,
                                 ~exists().where(ManagedHoldResolution.receipt_id == table.id, ManagedHoldResolution.state.in_(hold_resolutions.OPEN)),
                                 hold_apply.owner_binding(receipt, intent, person))
             .values(expected_metadata=managed_metadata.snapshot(intended), metadata_hold=intended.hold, hold_facts=facts, updated_at=now))
    if opened.connection().execute(query).rowcount == 1:
        hold_apply.revisit(opened, receipt, intent, person, intended.hold, now)
    opened.commit()


def context_of(opened: Session, receipt_id: int) -> tuple[ManagedImportReceipt, ManagedImportIntent, Person] | None:
    receipt = opened.get(ManagedImportReceipt, receipt_id, populate_existing=True)
    intent = None if receipt is None else opened.get(ManagedImportIntent, receipt.intent_id, populate_existing=True)
    person = None if intent is None else opened.get(Person, intent.person_id, populate_existing=True)
    if receipt is None or intent is None or person is None or person.immich_user_id != intent.owner_id:
        opened.rollback()
        return None
    return receipt, intent, person


def release_one(opened: Session, settings: config.Settings, photos: Photos, receipt_id: int, now: float, tools: run.Tools, import_source: hold_apply.ImportSource,
                send: bool = True) -> None:
    found = context_of(opened, receipt_id)
    if found is None:
        return
    receipt, intent, person = found
    before = managed_metadata.intended_of(receipt.expected_metadata)
    if before is None or before.role != "single" or before.hold != HOLD or receipt.metadata_hold != HOLD:
        opened.rollback()
        return
    with ExitStack() as stack:
        source = hold_apply.source_of(opened, photos, stack, receipt, intent, person, import_source)
        tags = hold_apply.tags_of(source, receipt, tools.read)
        google = xmp.GoogleMetadata.of(source.sidecar)
        intended = managed_metadata.intend(tags, google, before.kind)
        if intended.hold == HOLD:
            refresh(opened, receipt, intent, person, managed_metadata.held_facts(tags, google, intended))
            return
        if intended.hold == "unwritable" and intended.taken_utc is not None:
            rehold(opened, receipt, intent, person, intended, managed_metadata.held_facts(tags, google, intended), now)
            return
        if intended.hold is not None or intended.taken_utc is None or not clear(opened, receipt, intent, person, intended, tags, google, now):
            opened.rollback()
            return
        if not send:
            return
        reader = managed_ingest.reader_of(settings, person, intent, tools.immich)
        hold_apply.send(opened, reader, source, receipt, intent, now, lambda: hold_apply.resolved(opened, receipt, intent, person, now))


def released_at(opened: Session, receipt_id: int) -> float | None:
    return opened.scalar(select(func.min(Event.time)).where(Event.type.in_((RELEASED_EVENT, managed_ingest.AUTO_GOOGLE_EVENT)), Event.subject == f"receipt {receipt_id}"))


def waiting(opened: Session, settings: config.Settings, receipt: ManagedImportReceipt, intent: ManagedImportIntent, now: float, tools: run.Tools) -> None:
    since = released_at(opened, receipt.id)
    if since is None or now - since < WAITING_DAY:
        return
    db.write_lock(opened)
    managed_ingest.once(opened, settings, f"managed:release-pending:{receipt.id}", f"receipt {receipt.id}",
                        "Darkroom could not finish uploading a photo whose time zone it worked out from Google's time. It keeps the copy and tries again.", now,
                        tools.notifier, alerts.person(intent.person_id))
    opened.commit()


def resume_one(opened: Session, settings: config.Settings, photos: Photos, receipt_id: int, now: float, tools: run.Tools, import_source: hold_apply.ImportSource) -> None:
    found = context_of(opened, receipt_id)
    if found is None:
        alert_stuck(opened, settings, receipt_id, now, tools)
        return
    receipt, intent, person = found
    with ExitStack() as stack:
        source = hold_apply.source_of(opened, photos, stack, receipt, intent, person, import_source)
        hold_apply.tags_of(source, receipt, tools.read)
        reader = managed_ingest.reader_of(settings, person, intent, tools.immich)

        def done() -> None:
            hold_apply.resolved(opened, receipt, intent, person, now)
            alerts.close(opened, f"managed:release-pending:{receipt.id}", now)

        if not hold_apply.send(opened, reader, source, receipt, intent, now, done):
            waiting(opened, settings, receipt, intent, now, tools)


def alert_stuck(opened: Session, settings: config.Settings, receipt_id: int, now: float, tools: run.Tools) -> None:
    receipt = opened.get(ManagedImportReceipt, receipt_id, populate_existing=True)
    intent = None if receipt is None else opened.get(ManagedImportIntent, receipt.intent_id, populate_existing=True)
    if receipt is None or intent is None or receipt.state == "committed":
        opened.rollback()
        return
    waiting(opened, settings, receipt, intent, now, tools)


def resting(opened: Session, now: float) -> set[int]:
    rows = opened.execute(select(Event.subject, func.count(Event.id), func.max(Event.time)).where(Event.type == UNREADABLE_EVENT).group_by(Event.subject)).all()
    found = set()
    for subject, tries, last in rows:
        number = subject.removeprefix("receipt ")
        if number.isdigit() and now - last < min(FIRST_WAIT * 2 ** min(tries, MOST_DOUBLINGS), WAITING_DAY):
            found.add(int(number))
    return found


def unreadable(opened: Session, receipt_id: int, now: float) -> None:
    db.write_lock(opened)
    events.record(opened, now, UNREADABLE_EVENT, f"receipt {receipt_id}", UNREADABLE_TEXT)
    opened.commit()


def apply(opened: Session, settings: config.Settings, photos: Photos, now: float, tools: run.Tools, import_source: hold_apply.ImportSource) -> None:
    rested = resting(opened, now)
    opened.rollback()
    for receipt_id in held_due(opened, now):
        if receipt_id in rested:
            continue
        try:
            release_one(opened, settings, photos, receipt_id, now, tools, import_source, send=False)
        except (hold_apply.UnreadableSource, *hold_apply.SOURCE_ERRORS):
            opened.rollback()
            monitoring.log("photo copy for a derived offset could not be read", receipt=receipt_id)
            unreadable(opened, receipt_id, now)
            alert_stuck(opened, settings, receipt_id, now, tools)
        except (immich.ImmichFailed, run.Busy) as error:
            opened.rollback()
            monitoring.log("derived offset not sent to Immich", receipt=receipt_id, error=type(error).__name__)
            alert_stuck(opened, settings, receipt_id, now, tools)
    for receipt_id in unsent_due(opened):
        if receipt_id in rested:
            alert_stuck(opened, settings, receipt_id, now, tools)
            continue
        try:
            resume_one(opened, settings, photos, receipt_id, now, tools, import_source)
        except (hold_apply.UnreadableSource, *hold_apply.SOURCE_ERRORS) as error:
            opened.rollback()
            monitoring.log("derived offset not sent to Immich", receipt=receipt_id, error=type(error).__name__)
            unreadable(opened, receipt_id, now)
            alert_stuck(opened, settings, receipt_id, now, tools)
        except (immich.ImmichFailed, run.Busy) as error:
            opened.rollback()
            monitoring.log("derived offset not sent to Immich", receipt=receipt_id, error=type(error).__name__)
            alert_stuck(opened, settings, receipt_id, now, tools)

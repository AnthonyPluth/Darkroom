from __future__ import annotations

from collections import Counter
from contextlib import ExitStack, nullcontext
from typing import Final

from sqlalchemy import String, and_, cast, exists, func, or_, select, update
from sqlalchemy.orm import Session

from darkroom import config, dates, monitoring
from darkroom.domain import alerts, backfill, events, hold_resolutions, holds, managed_ingest, managed_metadata, trashed_pairs, xmp
from darkroom.domain.ingest import edited_original, hold_apply, run, tick_steps
from darkroom.providers import immich
from darkroom.storage import db
from darkroom.storage.models import Alert, Event, Export, ManagedHoldResolution, ManagedImportIntent, ManagedImportReceipt, ManagedSameShotHold, Person
from darkroom.storage.paths import Photos

HOLD: Final = "unknown_offset"
RELEASED_EVENT: Final = "managed_hold_released"
RELEASED_TEXT: Final = "unknown_offset derived from Google's time"
ORIGINAL_TEXT: Final = "capture time and offset taken from the original of this edited copy"
FILE_UTC_TEXT: Final = "unknown_offset: the file's own UTC instant is the capture time, at +00:00"
CLOCK_TEXT: Final = "unknown_offset: sent with the file's own clock time and no time zone, as Immich files a photo whose zone is unknown"
HOLDS: Final = (HOLD, "no_instant")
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


def file_instant(raw: str | None) -> bool:
    found = (holds.facts_of(raw) or {}).get("file_utc")
    return managed_metadata.number_of(found) is not None


def google_derivable(raw: str | None, snapshot: str, now: float) -> bool:
    facts = holds.facts_of(raw) or {}
    intended = managed_metadata.intended_of(snapshot)
    return intended is not None and intended.role == "single" and managed_metadata.automatic_google_instant(facts.get("google_utc"), now) is not None


def clock_only(raw: str | None, snapshot: str) -> bool:
    facts = holds.facts_of(raw) or {}
    intended = managed_metadata.intended_of(snapshot)
    return (intended is not None and intended.role == "single" and intended.kind == "IMAGE" and isinstance(facts.get("wall_clock"), str)
            and facts.get("file_utc") is None and facts.get("google_utc") is None and facts.get("place_known") is False)


def named(opened: Session, resource_key: str, raw: str | None, snapshot: str, now: float) -> bool:
    facts = holds.facts_of(raw) or {}
    intended = managed_metadata.intended_of(snapshot)
    source = holds.source_of(resource_key)
    if (intended is None or intended.role != "single" or source is None or facts.get("wall_clock") is not None or facts.get("file_utc") is not None
            or managed_metadata.automatic_google_instant(facts.get("google_utc"), now) is not None):
        return False
    return managed_metadata.pixel_name_instant(holds.name_of(opened, source, resource_key), now) is not None


def held_due(opened: Session, now: float | None = None, only: int | None = None) -> list[int]:
    at = dates.utc_now().timestamp() if now is None else now
    receipt = ManagedImportReceipt
    query = (select(receipt.id, receipt.hold_facts, receipt.expected_metadata, receipt.metadata_hold, receipt.resource_key).where(receipt.metadata_hold.in_(HOLDS), receipt.state == "prepared", receipt.send_attempts == 0,
                                                          receipt.send_lease_until.is_(None), receipt.resource_key == receipt.compound_key,
                                                          ~exists().where(ManagedHoldResolution.receipt_id == receipt.id,
                                                                          ManagedHoldResolution.state.in_(hold_resolutions.OPEN)),
                                                          *(() if only is None else (receipt.id == only,)))
             .order_by(receipt.id))
    rows = opened.execute(query).all()
    return [receipt_id for receipt_id, facts, snapshot, hold, key in rows
            if (hold == HOLD and (derivable(facts) or google_derivable(facts, snapshot, at) or file_instant(facts) or clock_only(facts, snapshot)))
            or from_original(opened, receipt_id, snapshot)
            or named(opened, key, facts, snapshot, at)]


def from_original(opened: Session, receipt_id: int, snapshot: str) -> bool:
    intended = managed_metadata.intended_of(snapshot)
    receipt = None if intended is None or intended.role != "single" else opened.get(ManagedImportReceipt, receipt_id)
    return receipt is not None and edited_original.time_of(opened, receipt) is not None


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


def derived_unsent(raw: str, released_automatically: bool = False) -> bool:
    intended = managed_metadata.intended_of(raw)
    return (intended is not None and intended.role == "single"
            and ((intended.taken_from in ("google", managed_metadata.FILENAME) and released_automatically) or (intended.taken_from == "sidecar_offset" and intended.latitude is None)
                 or intended.taken_from in (edited_original.SOURCE, managed_metadata.FILE_UTC, managed_metadata.CLOCK)))


def unsent_due(opened: Session, only: int | None = None) -> list[int]:
    receipt, intent = ManagedImportReceipt, ManagedImportIntent
    released = exists().where(Event.type.in_(managed_ingest.AUTOMATIC_EVENTS), Event.detail.in_(managed_ingest.RELEASED_AUTOMATIC_TEXTS),
                              Event.subject == "receipt " + cast(receipt.id, String))
    imported = and_(intent.kind == "import", Export.status == IMPORTED, receipt.resource_key.startswith("takeout-entry:"))
    backfilled = and_(intent.kind == backfill.KIND, receipt.resource_key.startswith(backfill.KEY))
    query = (select(receipt.id, receipt.expected_metadata, receipt.state, receipt.resource_key, released).join(intent, intent.id == receipt.intent_id).outerjoin(Export, Export.id == intent.export_id)
             .where(or_(imported, backfilled), receipt.resource_key == receipt.compound_key,
                    receipt.state != "committed", or_(receipt.metadata_hold.is_(None), receipt.metadata_hold.not_in(managed_ingest.TERMINAL)),
                    ~exists().where(ManagedHoldResolution.receipt_id == receipt.id, ManagedHoldResolution.state.in_(hold_resolutions.OPEN)),
                    ~exists().where(ManagedSameShotHold.receipt_id == receipt.id), *(() if only is None else (receipt.id == only,)))
             .order_by(receipt.id))
    return [receipt_id for receipt_id, snapshot, state, key, was_released in opened.execute(query).all()
            if derived_unsent(snapshot, bool(was_released)) and not (state == "prepared" and trashed_pairs.matched_only(opened, key))]


def released_text(source: str | None) -> str:
    return {edited_original.SOURCE: ORIGINAL_TEXT, managed_metadata.FILE_UTC: FILE_UTC_TEXT, managed_metadata.CLOCK: CLOCK_TEXT}.get(source or "", RELEASED_TEXT)


def clear(opened: Session, receipt: ManagedImportReceipt, intent: ManagedImportIntent, person: Person, intended: managed_metadata.Intended,
          tags: dict[str, object], google: xmp.GoogleMetadata, now: float) -> bool:
    db.write_lock(opened)
    if intended.taken_from == edited_original.SOURCE and edited_original.time_of(opened, receipt) != (intended.taken_utc, intended.offset):
        opened.rollback()
        return False
    table = ManagedImportReceipt
    query = (update(table).where(table.id == receipt.id, table.state == "prepared", table.send_attempts == 0, table.send_lease_until.is_(None),
                                 table.updated_at == receipt.updated_at, table.metadata_hold == receipt.metadata_hold, table.metadata_hold.in_(HOLDS),
                                 table.expected_metadata == receipt.expected_metadata, table.hold_facts == receipt.hold_facts,
                                 ~exists().where(ManagedHoldResolution.receipt_id == table.id, ManagedHoldResolution.state.in_(hold_resolutions.OPEN)),
                                 hold_apply.owner_binding(receipt, intent, person))
             .values(expected_metadata=managed_metadata.snapshot(intended), metadata_hold=None, hold_facts=managed_metadata.held_facts(tags, google, intended),
                     updated_at=now))
    if opened.connection().execute(query).rowcount != 1:
        opened.rollback()
        return False
    if intended.taken_from in ("google", managed_metadata.FILENAME):
        managed_ingest.record_automatic_time(opened, receipt.id, intended, now, released=True)
    else:
        events.record(opened, now, RELEASED_EVENT, f"receipt {receipt.id}", released_text(intended.taken_from))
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
                                 table.updated_at == receipt.updated_at, table.metadata_hold == receipt.metadata_hold, table.metadata_hold.in_(HOLDS),
                                 table.expected_metadata == receipt.expected_metadata, table.hold_facts == receipt.hold_facts,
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
                send: bool = True) -> str:
    found = context_of(opened, receipt_id)
    if found is None:
        return "not_bound"
    receipt, intent, person = found
    before = managed_metadata.intended_of(receipt.expected_metadata)
    if before is None or before.role != "single" or before.hold not in HOLDS or receipt.metadata_hold != before.hold:
        opened.rollback()
        return "not_held"
    with ExitStack() as stack:
        source = hold_apply.source_of(opened, photos, stack, receipt, intent, person, import_source)
        tags = hold_apply.tags_of(source, receipt, tools.read)
        google = xmp.GoogleMetadata.of(source.sidecar)
        intended = managed_metadata.intend(tags, google, before.kind, name=source.filename)
        if intended.hold in edited_original.HOLDS and (original := edited_original.time_of(opened, receipt)) is not None:
            intended = edited_original.intended(tags, google, before.kind, original)
        if intended.hold == HOLD and (clock := managed_metadata.clock_only(tags, google, intended)) is not None:
            intended = clock
        if intended.hold == HOLD and receipt.metadata_hold == HOLD:
            refresh(opened, receipt, intent, person, managed_metadata.held_facts(tags, google, intended))
            return "still_held"
        if intended.hold == "unwritable" and intended.taken_utc is not None:
            rehold(opened, receipt, intent, person, intended, managed_metadata.held_facts(tags, google, intended), now)
            return "reheld"
        if intended.hold is not None or intended.taken_utc is None or not clear(opened, receipt, intent, person, intended, tags, google, now):
            opened.rollback()
            return "not_released"
        if not send:
            return "released"
        reader = managed_ingest.reader_of(settings, person, intent, tools.immich)
        hold_apply.send(opened, reader, source, receipt, intent, now, lambda: hold_apply.resolved(opened, receipt, intent, person, now))
        return "released"


def released_at(opened: Session, receipt_id: int) -> float | None:
    return opened.scalar(select(func.min(Event.time)).where(Event.type.in_((RELEASED_EVENT, *managed_ingest.AUTOMATIC_EVENTS)), Event.subject == f"receipt {receipt_id}"))


def waiting(opened: Session, settings: config.Settings, receipt: ManagedImportReceipt, intent: ManagedImportIntent, now: float, tools: run.Tools) -> None:
    since = released_at(opened, receipt.id)
    if since is None or now - since < WAITING_DAY:
        return
    db.write_lock(opened)
    managed_ingest.once(opened, settings, f"managed:release-pending:{receipt.id}", f"receipt {receipt.id}",
                        "Darkroom could not finish uploading a photo whose time zone it worked out from Google's time. It keeps the copy and tries again.", now,
                        tools.notifier, alerts.person(intent.person_id))
    opened.commit()


def resume_one(opened: Session, settings: config.Settings, photos: Photos, receipt_id: int, now: float, tools: run.Tools, import_source: hold_apply.ImportSource,
               polls: tuple[int, bool] = (managed_metadata.POLLS, True)) -> str:
    found = context_of(opened, receipt_id)
    if found is None:
        alert_stuck(opened, settings, receipt_id, now, tools)
        return "not_bound"
    receipt, intent, person = found
    with ExitStack() as stack:
        source = hold_apply.source_of(opened, photos, stack, receipt, intent, person, import_source)
        hold_apply.tags_of(source, receipt, tools.read)
        reader = managed_ingest.reader_of(settings, person, intent, tools.immich)

        def done() -> None:
            hold_apply.resolved(opened, receipt, intent, person, now)
            alerts.close(opened, f"managed:release-pending:{receipt.id}", now)

        if not hold_apply.send(opened, reader, source, receipt, intent, now, done, polls):
            waiting(opened, settings, receipt, intent, now, tools)
            return "unsent"
        return "sent"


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


HELD_REST: Final = "release"
UNSENT_REST: Final = "resume"
TURN: Final = "release_turn"
UNCHANGED: Final = ("still_held", "not_released", "unsent")
DONE: Final = ("released", "reheld", "sent")


def summed(outcome: str) -> str:
    return "done" if outcome in DONE else "failed" if outcome in ("unreadable", "immich_failed") else "unchanged"


def summary_of(step: tick_steps.Step | None, counts: Counter[str], outcome: str) -> None:
    counts[outcome] += 1
    if step is not None:
        step.count(summed(outcome))


def release_attempt(opened: Session, settings: config.Settings, photos: Photos, receipt_id: int, now: float, tools: run.Tools,
                    import_source: hold_apply.ImportSource, memory: tick_steps.Rest, step: tick_steps.Step | None = None) -> str:
    with tick_steps.ITEMS.one_at_a_time(tick_steps.RECEIPT, receipt_id):
        signature = tick_steps.receipt_signatures(opened, [receipt_id]).get(receipt_id, ())
        try:
            with step.item(receipt_id) if step is not None else nullcontext():
                outcome = release_one(opened, settings, photos, receipt_id, now, tools, import_source, send=False)
        except (hold_apply.UnreadableSource, *hold_apply.SOURCE_ERRORS):
            opened.rollback()
            monitoring.log("photo copy for a derived offset could not be read", receipt=receipt_id)
            unreadable(opened, receipt_id, now)
            alert_stuck(opened, settings, receipt_id, now, tools)
            outcome = "unreadable"
        except (immich.ImmichFailed, run.Busy) as error:
            opened.rollback()
            monitoring.log("derived offset not sent to Immich", receipt=receipt_id, error=type(error).__name__)
            alert_stuck(opened, settings, receipt_id, now, tools)
            outcome = "immich_failed"
        except Exception:
            opened.rollback()
            memory.unchanged(HELD_REST, receipt_id, signature, now, outcome="failed")
            raise
        if outcome in UNCHANGED:
            memory.unchanged(HELD_REST, receipt_id, tick_steps.receipt_signatures(opened, [receipt_id]).get(receipt_id, ()), now)
        memory.ended(HELD_REST, receipt_id, summed(outcome), now)
    return outcome


def resume_attempt(opened: Session, settings: config.Settings, photos: Photos, receipt_id: int, now: float, tools: run.Tools,
                   import_source: hold_apply.ImportSource, memory: tick_steps.Rest, step: tick_steps.Step | None = None) -> str:
    with tick_steps.ITEMS.one_at_a_time(tick_steps.RECEIPT, receipt_id):
        signature = tick_steps.receipt_signatures(opened, [receipt_id]).get(receipt_id, ())
        try:
            with step.item(receipt_id) if step is not None else nullcontext():
                outcome = resume_one(opened, settings, photos, receipt_id, now, tools, import_source, memory.polls(UNSENT_REST, receipt_id, signature))
        except (hold_apply.UnreadableSource, *hold_apply.SOURCE_ERRORS) as error:
            opened.rollback()
            monitoring.log("derived offset not sent to Immich", receipt=receipt_id, error=type(error).__name__)
            unreadable(opened, receipt_id, now)
            alert_stuck(opened, settings, receipt_id, now, tools)
            outcome = "unreadable"
        except (immich.ImmichFailed, run.Busy) as error:
            opened.rollback()
            monitoring.log("derived offset not sent to Immich", receipt=receipt_id, error=type(error).__name__)
            alert_stuck(opened, settings, receipt_id, now, tools)
            outcome = "immich_failed"
        except Exception:
            opened.rollback()
            memory.unchanged(UNSENT_REST, receipt_id, signature, now, tick_steps.HOUR, "failed")
            raise
        if outcome in UNCHANGED:
            memory.unchanged(UNSENT_REST, receipt_id, tick_steps.receipt_signatures(opened, [receipt_id]).get(receipt_id, ()), now, tick_steps.HOUR)
        else:
            memory.forget(UNSENT_REST, receipt_id)
        memory.ended(UNSENT_REST, receipt_id, summed(outcome), now)
    return outcome


def release_now(opened: Session, settings: config.Settings, photos: Photos, receipt_id: int, now: float, tools: run.Tools, import_source: hold_apply.ImportSource,
                rest: tick_steps.Rest) -> list[tuple[str, str]]:
    ran: list[tuple[str, str]] = []
    with tick_steps.ITEMS.one_at_a_time(tick_steps.RECEIPT, receipt_id):
        if receipt_id in held_due(opened, now, receipt_id):
            rest.wake(HELD_REST, receipt_id, now)
            ran.append((HELD_REST, release_attempt(opened, settings, photos, receipt_id, now, tools, import_source, rest)))
        if receipt_id in unsent_due(opened, receipt_id):
            rest.wake(UNSENT_REST, receipt_id, now)
            ran.append((UNSENT_REST, resume_attempt(opened, settings, photos, receipt_id, now, tools, import_source, rest)))
    opened.rollback()
    return ran


def apply(opened: Session, settings: config.Settings, photos: Photos, now: float, tools: run.Tools, import_source: hold_apply.ImportSource,
          step: tick_steps.Step | None = None, rest: tick_steps.Rest | None = None) -> Counter[str]:
    memory = rest or tick_steps.Rest(remembers=False)
    counts: Counter[str] = Counter()
    rested = resting(opened, now)
    opened.rollback()
    def releases() -> None:
        held = held_due(opened, now)
        before = tick_steps.receipt_signatures(opened, held)
        waiting = []
        for receipt_id in held:
            if receipt_id in rested or memory.resting(HELD_REST, receipt_id, before.get(receipt_id, ()), now):
                counts["resting"] += 1
            else:
                waiting.append(receipt_id)
        tried = 0
        for receipt_id in memory.within(HELD_REST, waiting, step):
            tried += 1
            outcome = release_attempt(opened, settings, photos, receipt_id, now, tools, import_source, memory, step)
            summary_of(step, counts, outcome)
        counts["not_reached"] += len(waiting) - tried

    def sends() -> None:
        unsent = unsent_due(opened)
        before = tick_steps.receipt_signatures(opened, unsent)
        waiting = []
        for receipt_id in unsent:
            if receipt_id in rested or memory.resting(UNSENT_REST, receipt_id, before.get(receipt_id, ()), now, tick_steps.HOUR):
                counts["resting"] += 1
                alert_stuck(opened, settings, receipt_id, now, tools)
            else:
                waiting.append(receipt_id)
        tried = 0
        for receipt_id in memory.within(UNSENT_REST, waiting, step):
            tried += 1
            outcome = resume_attempt(opened, settings, photos, receipt_id, now, tools, import_source, memory, step)
            summary_of(step, counts, outcome)
        counts["not_reached"] += len(waiting) - tried

    for work in ((sends, releases) if TURN in memory.reached else (releases, sends)):
        work()
    memory.turn(TURN, step)
    if step is not None:
        step.count("resting", counts["resting"])
    if any(counts.values()):
        monitoring.log("offset releases", **{name: counts[name] for name in ("released", "still_held", "unreadable", "immich_failed", "resting", "sent", "unsent",
                                                                             "not_reached")})
    return counts

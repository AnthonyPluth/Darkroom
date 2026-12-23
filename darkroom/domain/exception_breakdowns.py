from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from typing import Final

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from darkroom import config
from darkroom.domain import backfill, backfill_decisions, exceptions, hold_resolutions, holds, managed_compound, managed_enrich, managed_ingest, managed_metadata
from darkroom.domain.ingest import offset_release, tick_steps
from darkroom.storage.models import (HOLD_ACTIONS, ManagedBackfillDecision, ManagedBackfillItem, ManagedCompound, ManagedCompoundMember, ManagedHoldResolution,
                                     ManagedImportReceipt, Person)

NEEDS_YOU: Final = "needs_you"
UNKNOWN_OFFSET: Final = offset_release.HOLD
UNUSABLE: Final = managed_ingest.UNUSABLE
NOT_SETTLED: Final = managed_ingest.NOT_SETTLED
UNUSABLE_KINDS: Final = ("other_owner", "external", "offline", "unavailable", "not_visible", "other_bytes")
DECISION_ACTIONS: Final = frozenset(action for actions in HOLD_ACTIONS.values() for action in actions)
DECISION_RESULTS: Final = ("cleared", "still_differs", "still_unusable", "rechecked")
REHOLD: Final = "rehold"
LIVE_CHOICES: Final = (backfill_decisions.NEW_LIVE, backfill_decisions.ACCEPT_PARTS)
RECEIPT_HOLDS: Final = frozenset({*HOLD_ACTIONS, *managed_metadata.REASONS, *managed_ingest.TERMINAL})
Key = tuple[tuple[str, object], ...]


def tallied(keys: Iterable[Key]) -> list[dict[str, object]]:
    counts = Counter(keys)
    return [dict(key) | {"count": number} for key, number in sorted(counts.items(), key=lambda found: (-found[1], repr(found[0])))]


def listed_holds(opened: Session, hold: str) -> list[ManagedImportReceipt]:
    items = exceptions.everything()
    return list(opened.scalars(select(ManagedImportReceipt).join(items, and_(items.c.id == ManagedImportReceipt.id, items.c.kind == "hold"))
                               .where(items.c.type == hold, items.c.state == NEEDS_YOU).order_by(ManagedImportReceipt.id)))


def listed_backfill(opened: Session, reason: str) -> list[ManagedBackfillItem]:
    items = exceptions.everything()
    return list(opened.scalars(select(ManagedBackfillItem).join(items, and_(items.c.id == ManagedBackfillItem.id, items.c.kind == "backfill"))
                               .where(items.c.type == exceptions.BACKFILL + reason, items.c.state == NEEDS_YOU).order_by(ManagedBackfillItem.id)))


def stored_facts(raw: str | None) -> tuple[str, dict[str, object] | None]:
    if raw is None:
        return "none_stored", None
    facts = holds.facts_of(raw)
    return ("stored", facts) if facts is not None else ("unreadable", None)


def role_of(receipt: ManagedImportReceipt) -> str:
    return "single" if receipt.resource_key == receipt.compound_key else "live_half"


def media_kind(receipt: ManagedImportReceipt) -> str:
    intended = managed_metadata.intended_of(receipt.expected_metadata)
    return "unreadable" if intended is None else intended.kind.lower()


def google_time(value: object, now: float) -> str:
    if value is None:
        return "none"
    if managed_metadata.automatic_google_instant(value, now) is not None:
        return "usable"
    found = managed_metadata.number_of(value)
    if found is None:
        return "unreadable"
    if found == 0:
        return "zero"
    return "before_1900" if found < managed_metadata.EARLIEST_INSTANT else "in_the_future"


def in_batches[T: (int, str, tuple[int, str])](values: Iterable[T]) -> Iterator[list[T]]:
    wanted = sorted(set(values))
    size = tick_steps.ROWS_AT_A_TIME
    for start in range(0, len(wanted), size):
        yield wanted[start:start + size]


def newest_decisions(opened: Session, receipt_ids: Sequence[int]) -> dict[int, ManagedHoldResolution]:
    found: dict[int, ManagedHoldResolution] = {}
    for batch in in_batches(receipt_ids):
        rows = opened.scalars(select(ManagedHoldResolution).where(ManagedHoldResolution.receipt_id.in_(batch)).order_by(ManagedHoldResolution.id))
        found.update({row.receipt_id: row for row in rows})
    return found


def decision_state(row: ManagedHoldResolution | None) -> str:
    if row is None:
        return "none"
    return "open" if row.state in hold_resolutions.OPEN else row.state


def release_states(opened: Session, now: float) -> dict[int, str]:
    due = offset_release.held_due(opened, now)
    memory = tick_steps.Rest()
    memory.load(opened)
    signatures = tick_steps.receipt_signatures(opened, due)
    unreadable = offset_release.resting(opened, now)
    return {number: "resting" if number in unreadable or memory.resting(offset_release.HELD_REST, number, signatures.get(number, ()), now) else "due"
            for number in due}


def unknown_offset_holds(opened: Session, now: float) -> list[dict[str, object]]:
    receipts = listed_holds(opened, UNKNOWN_OFFSET)
    decisions = newest_decisions(opened, [receipt.id for receipt in receipts])
    releases = release_states(opened, now) if receipts else {}
    keys: list[Key] = []
    for receipt in receipts:
        state, facts = stored_facts(receipt.hold_facts)
        place = None if facts is None else facts.get("place_known")
        keys.append((("facts", state),
                     ("wall_clock", None if facts is None else isinstance(facts.get("wall_clock"), str)),
                     ("file_utc", None if facts is None else managed_metadata.number_of(facts.get("file_utc")) is not None),
                     ("google_time", None if facts is None else google_time(facts.get("google_utc"), now)),
                     ("place_known", place if isinstance(place, bool) else None),
                     ("media_kind", media_kind(receipt)), ("role", role_of(receipt)),
                     ("sent_before", receipt.state != "prepared" or receipt.send_attempts > 0),
                     ("newest_decision", decision_state(decisions.get(receipt.id))),
                     ("offset_release", releases.get(receipt.id, "not_due"))))
    return tallied(keys)


def custody_of(raw: str | None) -> str:
    state, facts = stored_facts(raw)
    if facts is None:
        return "none_recorded" if state == "none_stored" else state
    kind = facts.get("kind")
    if kind is None:
        return "none_recorded"
    if facts.get("link") in managed_metadata.LINK_CAUSES:
        return str(facts["link"])
    return kind if isinstance(kind, str) and kind in UNUSABLE_KINDS else "other"


def decided_by(row: ManagedHoldResolution | None) -> str:
    if row is None:
        return "none"
    return "automatic" if row.decided_by_person_id is None else "person"


def result_of(row: ManagedHoldResolution | None) -> str | None:
    if row is None or row.result is None:
        return None
    if row.result in DECISION_RESULTS:
        return row.result
    return REHOLD if row.result.startswith(f"{REHOLD}:") else "other"


def unusable_holds(opened: Session) -> list[dict[str, object]]:
    receipts = listed_holds(opened, UNUSABLE)
    decisions = newest_decisions(opened, [receipt.id for receipt in receipts])
    keys: list[Key] = []
    for receipt in receipts:
        newest = decisions.get(receipt.id)
        action = None if newest is None else newest.action if newest.action in DECISION_ACTIONS else "other"
        keys.append((("custody", custody_of(receipt.hold_facts)), ("role", role_of(receipt)), ("media_kind", media_kind(receipt)),
                     ("decided_by", decided_by(newest)), ("action", action), ("result", result_of(newest))))
    return tallied(keys)


def unrecorded_facts(raw: str | None) -> str:
    state, facts = stored_facts(raw)
    if facts is None:
        return state
    if "differs" not in facts:
        return "no_differs"
    return "empty_differs" if facts["differs"] == [] else "unreadable"


def not_settled_none_recorded(unrecorded: Iterable[ManagedImportReceipt]) -> list[dict[str, object]]:
    return tallied((("facts", unrecorded_facts(receipt.hold_facts)), ("role", role_of(receipt))) for receipt in unrecorded)


def receipt_hold(hold: str | None) -> str | None:
    if hold is None:
        return None
    return hold if hold in RECEIPT_HOLDS else "other"


def backfill_not_settled_items(opened: Session) -> list[dict[str, object]]:
    rows = listed_backfill(opened, NOT_SETTLED)
    receipts = receipts_by_id(opened, [row.receipt_id for row in rows if row.receipt_id is not None])
    keys: list[Key] = []
    for row in rows:
        receipt = None if row.receipt_id is None else receipts.get(row.receipt_id)
        keys.append((("receipt_state", "no_receipt" if receipt is None else receipt.state), ("receipt_hold", None if receipt is None else receipt_hold(receipt.metadata_hold))))
    return tallied(keys)


def receipts_by_id(opened: Session, receipt_ids: Sequence[int]) -> dict[int, ManagedImportReceipt]:
    return {receipt.id: receipt for batch in in_batches(receipt_ids)
            for receipt in opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.id.in_(batch)))}


def written_by(receipt: ManagedImportReceipt | None) -> str:
    if receipt is None:
        return "no_receipt"
    if receipt.resource_key.startswith(backfill.KEY):
        return "copied_pair"
    return "pair_preflight" if receipt.resource_key.startswith(backfill.SOURCE) else "other"


def was_sent(receipt: ManagedImportReceipt) -> bool:
    return receipt.state != "prepared" or receipt.send_attempts > 0 or receipt.asset_id is not None


def compounds_of(opened: Session, item_ids: Sequence[int]) -> dict[int, list[ManagedCompound]]:
    keys = {f"{backfill.SOURCE}{item_id}": item_id for item_id in item_ids}
    found: dict[int, list[ManagedCompound]] = {}
    for batch in in_batches(keys):
        rows = opened.execute(select(ManagedCompoundMember.resource_key, ManagedCompound)
                              .join(ManagedCompound, and_(ManagedCompound.id == ManagedCompoundMember.compound_id,
                                                          ManagedCompound.intent_id == ManagedCompoundMember.intent_id))
                              .where(ManagedCompoundMember.resource_key.in_(batch)).order_by(ManagedCompound.id)).all()
        for key, compound in rows:
            found.setdefault(keys[key], []).append(compound)
    return found


def member_receipts(opened: Session, compounds: Iterable[ManagedCompound]) -> dict[tuple[int, str], list[ManagedImportReceipt]]:
    found: dict[tuple[int, str], list[ManagedImportReceipt]] = {}
    for batch in in_batches((compound.intent_id, compound.compound_key) for compound in compounds):
        wanted = set(batch)
        query = select(ManagedImportReceipt).where(ManagedImportReceipt.intent_id.in_(sorted({intent for intent, _ in wanted})),
                                                   ManagedImportReceipt.compound_key.in_(sorted({key for _, key in wanted})))
        for receipt in opened.scalars(query):
            if (receipt.intent_id, receipt.compound_key) in wanted:
                found.setdefault((receipt.intent_id, receipt.compound_key), []).append(receipt)
    return found


def live_choices(opened: Session, row_ids: Sequence[int]) -> dict[int, str]:
    found: dict[int, str] = {}
    for batch in in_batches(row_ids):
        query = (select(ManagedBackfillDecision.backfill_item_id, ManagedBackfillDecision.action)
                 .where(ManagedBackfillDecision.backfill_item_id.in_(batch), ManagedBackfillDecision.undone_at.is_(None),
                        ManagedBackfillDecision.action.in_(LIVE_CHOICES))
                 .order_by(ManagedBackfillDecision.id))
        found.update({int(row_id): str(action) for row_id, action in opened.execute(query).all()})
    return found


def compound_conflicts(opened: Session) -> list[dict[str, object]]:
    rows = listed_backfill(opened, managed_compound.CONFLICT)
    receipts = receipts_by_id(opened, [row.receipt_id for row in rows if row.receipt_id is not None])
    compounds = compounds_of(opened, [row.item_id for row in rows])
    members = member_receipts(opened, [compound for found in compounds.values() for compound in found])
    choices = live_choices(opened, [row.id for row in rows])
    keys: list[Key] = []
    for row in rows:
        receipt = None if row.receipt_id is None else receipts.get(row.receipt_id)
        pairs = compounds.get(row.item_id, [])
        related = ([] if receipt is None else [receipt]) + [member for compound in pairs for member in members.get((compound.intent_id, compound.compound_key), [])]
        keys.append((("written_by", written_by(receipt)),
                     ("compound_held_as_conflict", any(compound.hold == managed_compound.CONFLICT and compound.committed_at is None for compound in pairs)),
                     ("sent_before", any(was_sent(found) for found in related)), ("owner_choice", choices.get(row.id, "none"))))
    return tallied(keys)


def moved_photos(opened: Session) -> list[dict[str, object]]:
    items = exceptions.moved_items()
    found = opened.execute(select(items.c.kind, items.c.type, func.count()).group_by(items.c.kind, items.c.type).order_by(items.c.kind, items.c.type)).all()
    return [{"kind": str(kind), "type": str(found_type), "count": int(number)} for kind, found_type, number in found]


def enrichment_fill(opened: Session, settings: config.Settings) -> list[dict[str, object]]:
    return tallied((("hold", found.hold), ("upload_outcome", found.outcome or "none"), ("fill", found.reason), ("enrichment_state", found.state))
                   for person in opened.scalars(select(Person).order_by(Person.id)).all() for found in managed_enrich.standings_of(opened, settings, person))

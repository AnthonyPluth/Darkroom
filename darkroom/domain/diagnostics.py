from __future__ import annotations

from datetime import UTC, datetime, tzinfo
from typing import Final

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from darkroom import config, dates, monitoring
from darkroom.domain import (exception_breakdowns, exceptions, exports, holds, managed_backfill_command, managed_ingest, managed_metadata, managed_switch, pixel_causes,
                             pixels, transport_status)
from darkroom.storage.models import Event, Export, GoogleAccount, ManagedImportReceipt, Person, Pixel, PixelTransport

RECONCILE_EVENTS: Final = ("immich_reconciled", "immich_reconcile_failed")
LONGEST_DETAIL: Final = 300


def when(moment: float | None) -> str | None:
    return None if moment is None else datetime.fromtimestamp(moment, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def told(detail: str | None) -> str | None:
    return None if detail is None else monitoring.scrub(detail)[:LONGEST_DETAIL]


def exception_counts(opened: Session, settings: config.Settings, now: float | None = None) -> dict[str, object]:
    at = dates.utc_now().timestamp() if now is None else now
    items = exceptions.everything()
    found = opened.execute(select(items.c.kind, items.c.type, items.c.state, items.c.source, func.count())
                           .group_by(items.c.kind, items.c.type, items.c.state, items.c.source)
                           .order_by(items.c.kind, items.c.type, items.c.state, items.c.source)).all()
    groups = [{"kind": str(kind), "type": str(kind_of), "state": str(state), "source": str(source), "count": int(number)} for kind, kind_of, state, source, number in found]
    totals: dict[str, int] = {}
    for group in groups:
        totals[str(group["state"])] = totals.get(str(group["state"]), 0) + int(str(group["count"]))
    return {"total": sum(totals.values()), "by_state": totals, "groups": groups, "not_settled_differences": hold_differences(opened),
            "not_settled_none_recorded": exception_breakdowns.not_settled_none_recorded(unrecorded_not_settled(opened)),
            "backfill_not_settled_items": exception_breakdowns.backfill_not_settled_items(opened),
            "unknown_offset_holds": exception_breakdowns.unknown_offset_holds(opened, at), "unusable_holds": exception_breakdowns.unusable_holds(opened),
            "compound_conflicts": exception_breakdowns.compound_conflicts(opened), "enrichment_fill": exception_breakdowns.enrichment_fill(opened, settings),
            "moved_photos": exception_breakdowns.moved_photos(opened)}


DIFFERENCES: Final = ("capture_time", "offset", "place", "description")
TRISTATE: Final = (True, False, None)
TIME_GAPS: Final = ((60.0, "under_1_minute"), (3600.0, "under_1_hour"), (86400.0, "under_1_day"))


def gap_bucket(facts: dict[str, object]) -> str:
    shown, wanted = facts.get("immich_taken"), facts.get("intended_taken")
    if shown is None:
        return "none_in_immich"
    if wanted is None:
        return "none_intended"
    seen = managed_metadata.instant_of(shown) if isinstance(shown, str) else None
    meant = managed_metadata.instant_of(wanted) if isinstance(wanted, str) else None
    if seen is None or meant is None:
        return "unreadable"
    gap = abs(seen - meant)
    return next((name for limit, name in TIME_GAPS if gap < limit), "1_day_or_more")


def whole_minutes(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def offset_bucket(facts: dict[str, object]) -> str:
    shown, wanted = facts.get("immich_offset"), facts.get("intended_offset")
    if shown is None:
        return "none_in_immich"
    if wanted is None:
        return "none_intended"
    seen, meant = whole_minutes(shown), whole_minutes(wanted)
    if seen is None or meant is None:
        return "unreadable"
    return f"{(seen - meant) / 60:+g}_hours"


def difference_names(facts: dict[str, object]) -> list[str]:
    differs = facts.get("differs")
    if not isinstance(differs, list):
        return []
    return sorted({name if name in DIFFERENCES else "other" for name in differs})


def sent_has(intended: managed_metadata.Intended | None) -> tuple[bool | None, bool | None]:
    if intended is None:
        return None, None
    return intended.latitude is not None and intended.longitude is not None, managed_metadata.normalized(intended.description) is not None


def hold_differences(opened: Session) -> list[dict[str, object]]:
    items = exceptions.everything()
    found = opened.execute(select(ManagedImportReceipt.hold_facts, ManagedImportReceipt.expected_metadata)
                           .join(items, and_(items.c.id == ManagedImportReceipt.id, items.c.kind == "hold"))
                           .where(items.c.type == managed_ingest.NOT_SETTLED, items.c.state == "needs_you")).all()
    counts: dict[tuple[str, str, str, int, int], int] = {}
    for raw, expected in found:
        facts = holds.facts_of(raw) or {}
        names = difference_names(facts)
        place, description = sent_has(managed_metadata.intended_of(expected))
        key = ("+".join(names) or "none_recorded", gap_bucket(facts) if "capture_time" in names else "", offset_bucket(facts) if "offset" in names else "",
               TRISTATE.index(place), TRISTATE.index(description))
        counts[key] = counts.get(key, 0) + 1
    return [{"differs": differs, "time_gap": gap or None, "offset_shift": shift or None, "google_has_place": TRISTATE[place],
             "google_has_description": TRISTATE[description], "count": number}
            for (differs, gap, shift, place, description), number in sorted(counts.items())]


def unrecorded_not_settled(opened: Session) -> list[ManagedImportReceipt]:
    return [receipt for receipt in exception_breakdowns.listed_holds(opened, managed_ingest.NOT_SETTLED)
            if not difference_names(holds.facts_of(receipt.hold_facts) or {})]


def placed_view(opened: Session, pixel: Pixel, now: float) -> dict[str, object]:
    return {cause: {"copies": tally.copies, "bytes": tally.bytes} for cause, tally in pixel_causes.placed_copies(opened, pixel, now).items()}


def pruned_view(opened: Session, pixel: Pixel) -> dict[str, object]:
    pruned = pixel_causes.pruned_copies(opened, pixel)
    return {"removed": pruned.removed, "last_removed": when(pruned.last_removed), "held_back": pruned.held_back}


def takeout_view(opened: Session, account_id: int, now: float, zone: tzinfo) -> dict[str, object]:
    statuses = opened.execute(select(Export.status, func.count(Export.id)).where(Export.account_id == account_id).group_by(Export.status).order_by(Export.status)).all()
    return {"newest_export_created": when(exports.last_export_at(opened, account_id)),
            "newest_imported_export_created": when(pixel_causes.newest_import(opened, account_id, now)),
            "exports_by_status": {status: number for status, number in statuses},
            "next_export_due": when(exports.next_export_at(opened.get_one(GoogleAccount, account_id), now, zone))}


def pixel_summaries(opened: Session, now: float, zone: tzinfo = UTC) -> list[dict[str, object]]:
    seen = transport_status.overview(opened, now)
    out: list[dict[str, object]] = []
    for pixel in pixels.listing(opened):
        view = seen.pixels.get(pixel.id)
        out.append({"pixel_id": pixel.id, "name": pixel.name, "people_ids": pixels.people_of(opened, pixel.id), "paired": bool(pixel.syncthing_device_id),
                    "last_sync": when(pixel.last_sync), "queue": pixels.queue_counts(opened, pixel.id), "syncthing_state": None if view is None else view.state,
                    "placed_copies": placed_view(opened, pixel, now), "pruned_copies": pruned_view(opened, pixel),
                    "takeout": takeout_view(opened, pixel.google_account_id, now, zone)})
    return out


def syncthing_state(opened: Session, now: float) -> dict[str, object]:
    seen = transport_status.overview(opened, now)
    rows = {row.pixel_id: row for row in opened.execute(select(PixelTransport)).scalars()}
    listed: list[dict[str, object]] = []
    for pixel in pixels.listing(opened):
        row, view = rows.get(pixel.id), seen.pixels.get(pixel.id)
        listed.append({"pixel_id": pixel.id, "name": pixel.name, "device_known": bool(pixel.syncthing_device_id),
                       "state": None if view is None else view.state,
                       "approved": None if row is None else row.paired, "connected": None if row is None else row.connected,
                       "synced": None if row is None else row.synced, "completion": None if row is None else row.completion,
                       "remote_state": None if row is None else row.remote_state, "need_items": None if row is None else row.need_items,
                       "need_bytes": None if row is None else row.need_bytes,
                       "last_seen": when(None if row is None else row.last_seen), "error": None if row is None else row.error,
                       "updated": when(None if row is None else row.updated),
                       "unwritten_copies": 0 if view is None else view.copies, "unaccounted_files": 0 if view is None else view.files})
    card = seen.card
    return {"transport": {"state": card.state, "paused": card.state == "share_check_failed", "reason": told(card.reason), "since": when(card.since)},
            "pixels": listed}


def last_event(opened: Session, types: tuple[str, ...], subject: str) -> Event | None:
    return opened.execute(select(Event).where(Event.type.in_(types), Event.subject == subject).order_by(Event.id.desc()).limit(1)).scalars().first()


def event_view(found: Event | None) -> dict[str, object] | None:
    return None if found is None else {"time": when(found.time), "outcome": "failed" if found.type == "immich_reconcile_failed" else "reconciled",
                                       "detail": told(found.detail)}


def immich_person(opened: Session, person: Person) -> dict[str, object]:
    progress = managed_backfill_command.progress(opened, person)
    return {"person_id": person.id, "name": person.name, "key_saved": managed_switch.has_key(person), "imports": progress.imports_state,
            "reconciled_until": when(person.immich_reconciled_until),
            "last_reconcile": event_view(last_event(opened, RECONCILE_EVENTS, person.slug)),
            "last_failure": event_view(last_event(opened, ("immich_reconcile_failed",), person.slug)),
            "backfill": {"on": progress.on, "mapped": progress.mapped, "already_in_immich": progress.duplicates, "left": progress.left,
                         "declined": progress.declined, "left_out": progress.left_out, "last_run": when(progress.last_run),
                         "exceptions": [{"reason": reason, "count": count} for reason, count, _text in progress.exceptions],
                         "moved": [{"reason": reason, "count": count} for reason, count in progress.moved]}}


def immich_people(opened: Session) -> list[dict[str, object]]:
    return [immich_person(opened, person) for person in opened.execute(select(Person).order_by(Person.id)).scalars()]

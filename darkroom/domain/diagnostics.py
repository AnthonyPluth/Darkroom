from __future__ import annotations

from datetime import UTC, datetime
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from darkroom import monitoring
from darkroom.domain import exceptions, managed_backfill_command, managed_switch, pixels, transport_status
from darkroom.storage.models import Event, Person, PixelTransport

RECONCILE_EVENTS: Final = ("immich_reconciled", "immich_reconcile_failed")
LONGEST_DETAIL: Final = 300


def when(moment: float | None) -> str | None:
    return None if moment is None else datetime.fromtimestamp(moment, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def told(detail: str | None) -> str | None:
    return None if detail is None else monitoring.scrub(detail)[:LONGEST_DETAIL]


def exception_counts(opened: Session) -> dict[str, object]:
    items = exceptions.everything()
    found = opened.execute(select(items.c.kind, items.c.type, items.c.state, items.c.source, func.count())
                           .group_by(items.c.kind, items.c.type, items.c.state, items.c.source)
                           .order_by(items.c.kind, items.c.type, items.c.state, items.c.source)).all()
    groups = [{"kind": str(kind), "type": str(kind_of), "state": str(state), "source": str(source), "count": int(number)} for kind, kind_of, state, source, number in found]
    totals: dict[str, int] = {}
    for group in groups:
        totals[str(group["state"])] = totals.get(str(group["state"]), 0) + int(str(group["count"]))
    return {"total": sum(totals.values()), "by_state": totals, "groups": groups}


def pixel_summaries(opened: Session, now: float) -> list[dict[str, object]]:
    seen = transport_status.overview(opened, now)
    out: list[dict[str, object]] = []
    for pixel in pixels.listing(opened):
        view = seen.pixels.get(pixel.id)
        out.append({"pixel_id": pixel.id, "name": pixel.name, "people_ids": pixels.people_of(opened, pixel.id), "paired": bool(pixel.syncthing_device_id),
                    "last_sync": when(pixel.last_sync), "queue": pixels.queue_counts(opened, pixel.id), "syncthing_state": None if view is None else view.state})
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
                         "exceptions": [{"reason": reason, "count": count} for reason, count, _text in progress.exceptions]}}


def immich_people(opened: Session) -> list[dict[str, object]]:
    return [immich_person(opened, person) for person in opened.execute(select(Person).order_by(Person.id)).scalars()]

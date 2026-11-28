from __future__ import annotations

from collections.abc import Mapping

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from darkroom.domain import accounts, browser_jobs, exports, index, transport_status
from darkroom.domain.ingest import part_ingest, run
from darkroom.storage.models import Alert, Export, GoogleAccount, ImportRun, MediaItem, Person, Pixel, PixelPerson, known_contents, on_unraid


IMPORTING_STATUSES = ("downloading", "downloaded", "importing")


def open_alerts(opened: Session) -> list[Alert]:
    return list(opened.execute(select(Alert).where(Alert.closed.is_(None)).order_by(Alert.opened, Alert.id)).scalars())


def alert_dict(alert: Alert) -> dict[str, object]:
    return {"id": alert.id, "kind": alert.kind, "subject": alert.subject, "message": alert.message, "link": alert.link, "opened": alert.opened}


def photo_counts(opened: Session) -> dict[int, tuple[int, int, int]]:
    phone = (MediaItem.source == "phone") & known_contents() & on_unraid()
    query = (select(MediaItem.person_id, func.count(MediaItem.id),
                    func.sum(case((MediaItem.gps_source != "none", 1), else_=0)),
                    func.sum(case((MediaItem.time_source == "unknown", 1), else_=0)))
             .where(phone).group_by(MediaItem.person_id))
    return {person_id: (int(total), int(with_gps or 0), int(unknown or 0)) for person_id, total, with_gps, unknown in opened.execute(query).all()}


def last_import(opened: Session, account_ids: set[int]) -> float | None:
    if not account_ids:
        return None
    query = (select(func.max(ImportRun.finished)).join(Export, Export.id == ImportRun.export_id)
             .where(Export.account_id.in_(account_ids), ImportRun.finished.is_not(None)))
    return opened.execute(query).scalar_one()


def account_state(account: GoogleAccount) -> dict[str, object]:
    return {"id": account.id, "email": account.email, "session_state": account.session_state, "session_checked": account.session_checked,
            "schedule_end": browser_jobs.schedule_end_of(account)}


def person_status(opened: Session, person: Person, counts: tuple[int, int, int], alerts_open: list[Alert], unmatched: Mapping[str, int | None],
                  skipped: int, syncthing: Mapping[int, dict[str, object]]) -> dict[str, object]:
    serving = accounts.accounts_serving(opened, person.id)
    people_accounts = [account for account in accounts.listing(opened) if account.id in serving]
    emails = {account.email for account in people_accounts}
    served_pixels = list(opened.execute(select(Pixel).join(PixelPerson, PixelPerson.pixel_id == Pixel.id).where(PixelPerson.person_id == person.id).order_by(Pixel.id)).scalars())
    concerning = [alert_dict(alert) for alert in alerts_open if alert.subject == person.slug or alert.subject in emails]
    return {
        "id": person.id,
        "slug": person.slug,
        "name": person.name,
        "indexed": counts[0],
        "with_gps": counts[1],
        "unknown_time": counts[2],
        "index_skipped": skipped,
        "accounts": [account_state(account) for account in people_accounts],
        "pixels": [{"id": pixel.id, "name": pixel.name, "google_account_id": pixel.google_account_id, "last_sync": pixel.last_sync,
                    "syncthing": syncthing.get(pixel.id)} for pixel in served_pixels],
        "last_import": last_import(opened, serving),
        "unmatched": unmatched.get(person.slug),
        "alerts": concerning,
    }


def importing(opened: Session, now: float) -> list[dict[str, object]]:
    found = []
    for export in opened.execute(select(Export).where(Export.status.in_(IMPORTING_STATUSES)).order_by(Export.id)).scalars():
        if exports.finishing(opened, export.id) is not None or any(part.ingest_state == part_ingest.INGESTING for part in exports.parts_of(opened, export.id)):
            found.append(exports.as_dict(opened, export, now))
    return found


def overview(opened: Session, now: float = 0.0) -> dict[str, object]:
    counts = photo_counts(opened)
    alerts_open = open_alerts(opened)
    unmatched = run.unmatched_by_person(opened)
    skipped = index.skipped_by_person(opened)
    seen = transport_status.overview(opened, now)
    per_pixel = transport_status.pixel_dicts(opened, seen)
    people = [person_status(opened, person, counts.get(person.id, (0, 0, 0)), alerts_open, unmatched, skipped.get(person.id, 0), per_pixel)
              for person in opened.execute(select(Person).order_by(Person.id)).scalars()]
    return {"worker_last_seen": browser_jobs.worker_last_seen(opened), "people": people, "importing": importing(opened, now), "alerts": [alert_dict(alert) for alert in alerts_open],
            "syncthing": transport_status.card_dict(opened, seen)}

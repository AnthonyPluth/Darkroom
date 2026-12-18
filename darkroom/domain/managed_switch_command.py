from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from sqlalchemy.orm import Session

from darkroom import config, monitoring
from darkroom.domain import enrich_gate, immich_reconcile, managed_switch, writer_locks
from darkroom.providers import immich
from darkroom.storage import db
from darkroom.storage.models import Person
from darkroom.storage.paths import Photos

LIVE_UNAVAILABLE: Final = "Immich could not be asked about this person's user and key: {reason}; nothing was changed"
LIVE_REFUSED: Final = "Immich did not accept this person's user and key: {reason}; nothing was changed"
CHANGED: Final = "this person's Immich user or key changed while it was being checked; nothing was changed, so it is checked again on the next import tick"
SIDE_EFFECT: Final = "New iPhone photos are not copied to originals/immich or queued for the Pixels until the switch is on."
ENABLED: Final = "Immich-managed imports are being switched on"
RETRY_AFTER: Final = 300.0
ADMIN_KEY: Final = "This Immich key belongs to an administrator, so its permissions are not checked (the owner's decision on #620): if it lacks one Darkroom needs, uploads will fail later instead of being refused now."
CHECK_TRIES: Final = 3
UNKNOWN_WAITING: Final = "waiting for a reason this version of Darkroom does not know"
NOTHING_RECORDED: Final = "nothing recorded yet; the next import tick checks."


@dataclass(frozen=True)
class Result:
    ok: bool
    lines: tuple[str, ...]


@dataclass(frozen=True)
class Refusal:
    code: str
    text: str


def live_check(settings: config.Settings, person: Person, client: immich.Client | None = None) -> str | None:
    found = live_refusal(settings, person, client)
    return None if found is None else found.text


def live_refusal(settings: config.Settings, person: Person, client: immich.Client | None = None) -> Refusal | None:
    try:
        key = immich_reconcile.person_key(settings, person)
    except (immich_reconcile.NotReady, immich.ImmichFailed) as error:
        return Refusal("immich_unavailable", LIVE_REFUSED.format(reason=error))
    try:
        immich.ManagedReader(client or immich.Client.at(settings), key, person.immich_user_id or "", access="import").check_access()
    except (immich.Unavailable, immich.NotConfigured) as error:
        return Refusal("immich_unavailable", LIVE_UNAVAILABLE.format(reason=error))
    except (immich_reconcile.NotReady, immich.ImmichFailed) as error:
        return Refusal("key_refused", LIVE_REFUSED.format(reason=error))
    return None


def administrator_note(settings: config.Settings, person: Person, client: immich.Client | None = None) -> tuple[str, ...]:
    try:
        key = immich_reconcile.person_key(settings, person)
        administrator = immich.ManagedReader(client or immich.Client.at(settings), key, person.immich_user_id or "", access="import").is_administrator()
    except (immich_reconcile.NotReady, immich.ImmichFailed):
        return ()
    return (ADMIN_KEY,) if administrator else ()


def duration(seconds: float) -> str:
    minutes = max(int(seconds // 60), 0)
    days, rest = divmod(minutes, 1440)
    hours, minutes = divmod(rest, 60)
    if days:
        return f"{days} d {hours} h"
    return f"{hours} h {minutes} min" if hours else f"{minutes} min"


@dataclass(frozen=True)
class Reason:
    code: str | None
    text: str
    exports: tuple[int, ...]


@dataclass(frozen=True)
class Facts:
    state: managed_switch.State | None
    since: float | None
    key_saved: bool
    waiting: Reason | None
    side_effect: str | None
    given_up: tuple[int, ...]


def reason_of(opened: Session, photos: Photos, person: Person, accounts: set[int]) -> Reason:
    code = person.managed_switch_waiting
    if code is None:
        return Reason(None, NOTHING_RECORDED, ())
    exports = managed_switch.old_way_exports(opened, photos, person, accounts) if code == "old_way_export" else ()
    return Reason(code, managed_switch.WAITING_REASONS.get(code, UNKNOWN_WAITING), exports)


def facts(opened: Session, settings: config.Settings, person: Person) -> Facts:
    state = managed_switch.state_of(person)
    key_saved = managed_switch.has_key(person)
    if state is None:
        return Facts(None, None, key_saved, None, None, ())
    photos, accounts = Photos(settings.photos_root), writer_locks.accounts_of(opened, person)
    waiting = reason_of(opened, photos, person, accounts) if state != "on" else (None if key_saved else Reason("no_key", managed_switch.WAITING_REASONS["no_key"], ()))
    given_up = managed_switch.old_way_exports(opened, photos, person, accounts, given_up=True) if state != "on" else ()
    since = None if state == "not_ready" else person.managed_imports_since
    return Facts(state, since, key_saved, waiting, SIDE_EFFECT if state == "pausing" else None, given_up)


def locked_credentials(opened: Session, person: Person) -> tuple[managed_switch.State | None, tuple[str | None, str | None]]:
    db.write_lock(opened)
    opened.refresh(person)
    return managed_switch.state_of(person), (person.immich_user_id, person.immich_api_key_sealed)


def recently_refused(person: Person, now: float) -> bool:
    return person.managed_switch_waiting in ("key_refused", "immich_unavailable") and person.managed_imports_since is not None and now - person.managed_imports_since < RETRY_AFTER


def enable(opened: Session, settings: config.Settings, person: Person, now: float, client: immich.Client | None = None) -> Result:
    validated: tuple[str | None, str | None] | None = None
    for _ in range(CHECK_TRIES):
        state, credentials = locked_credentials(opened, person)
        if state != "not_ready":
            opened.rollback()
            return Result(True, ())
        missing = managed_switch.prerequisite_missing(person)
        if missing is not None:
            if person.managed_switch_waiting != missing:
                managed_switch.note_not_ready(opened, person.id, missing, now)
            else:
                opened.rollback()
            return Result(False, (f"{person.slug}: {managed_switch.WAITING_REASONS[missing]}",))
        if recently_refused(person, now):
            opened.rollback()
            return Result(False, (f"{person.slug}: {managed_switch.WAITING_REASONS[str(person.managed_switch_waiting)]}",))
        if validated == credentials:
            break
        opened.rollback()
        probe = Person(slug=person.slug, immich_user_id=credentials[0], immich_api_key_sealed=credentials[1])
        if not enrich_gate.may_use(opened, settings, person, now):
            return Result(False, (f"{person.slug}: {enrich_gate.ENDED_TEXT}",))
        refused = live_refusal(settings, probe, client)
        if refused is not None:
            managed_switch.note_not_ready(opened, person.id, refused.code, now)
            return Result(False, (f"{person.slug}: {refused.text}",))
        validated = credentials
    else:
        opened.rollback()
        return Result(False, (f"{person.slug}: {CHANGED}",))
    unmet = managed_switch.request(opened, person, now)
    if unmet is not None:
        return Result(False, (f"{person.slug}: {unmet}",))
    opened.refresh(person)
    return Result(True, (f"{person.slug}: {ENABLED}",))


def enable_waiting(opened: Session, settings: config.Settings, now: float, client: immich.Client | None = None) -> int:
    enabled = 0
    for person in managed_switch.not_ready(opened):
        slug = person.slug
        try:
            done = enable(opened, settings, person, now, client)
        except Exception as error:
            opened.rollback()
            monitoring.log("managed imports not enabled this tick", person=slug, error=type(error).__name__)
            continue
        if done.ok and managed_switch.state_of(person) != "not_ready":
            enabled += 1
    return enabled

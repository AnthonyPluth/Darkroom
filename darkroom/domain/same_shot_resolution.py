from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Final

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

from darkroom import config
from darkroom.domain import alerts, backfill, events, hold_resolutions, holds, immich_reconcile, managed_metadata, same_shot
from darkroom.providers import immich
from darkroom.storage import db
from darkroom.storage.models import (DedupeDecision, Export, ManagedAssetOrigin, ManagedAssetVersion, ManagedBackfillItem, ManagedCompoundMember, ManagedImportIntent,
                                     ManagedImportReceipt, ManagedPixelSource, ManagedSameShotHold, MediaItem, Person)

RESOLVED_EVENT: Final = "same_shot_resolved"
ACTIONS: Final = ("upload", "represented", "undo")
NOT_PENDING: Final = "this hold is not waiting for a decision"
NOT_HELD: Final = "this photo is no longer held as a same shot"
SENT: Final = "already sent, so it can't be undone: Darkroom never takes a photo back out of Immich"
NOTHING_TO_UNDO: Final = "this hold has no decision to undo"
NEEDS_ASSET: Final = "an Immich asset is required, one of the hold's candidates"
NO_ASSET: Final = "this action takes no Immich asset"
NOT_A_CANDIDATE: Final = "that asset is not one of this hold's candidates"
CROWDED: Final = "the window held too many assets to list candidates, so only upload can resolve it"
NOT_MANAGED: Final = "that candidate was trashed, offline or in an external library when the hold was made, so only upload can resolve it"
GONE: Final = "that asset is missing, trashed, offline, external or not this person's now, so it can't stand for the photo; upload is still possible"
CHANGED: Final = "that asset holds other bytes than when the hold was made, so it can't stand for the photo; upload is still possible"
DEPENDED: Final = "a Pixel copy or a backfill mapping already depends on this decision, so it can't be undone"
BULK_CHANGED: Final = "this hold no longer meets the bulk conditions, so it is left for you"
UNAVAILABLE: Final = "Immich could not be asked, so nothing changed; try again"
TIER2_ACTION: Final = "represented"
TIER2_NEEDS_ACTION: Final = "--tier2 applies only with --action represented"
TIER2_NO_HOLD: Final = "--tier2 resolves every eligible hold, so it takes no --hold or --asset"
HOLD_OR_TIER2: Final = "give either --hold or --tier2"


Guard = Callable[[Session, Person, ManagedSameShotHold, str], bool]
ReadBack = Callable[[config.Settings, immich.Client | None, Person, ManagedSameShotHold, str, dict[str, object]], tuple[immich.Asset, int]]


class Refused(ValueError):
    pass


class Conflict(ValueError):
    pass


class NoSuchHold(LookupError):
    pass


class Unavailable(RuntimeError):
    pass


def source_key(hold: ManagedSameShotHold) -> str:
    return f"{same_shot.DECISION_PREFIX}{hold.id}"


def stored_of(hold: ManagedSameShotHold) -> dict[str, object]:
    try:
        stored = json.loads(hold.candidates)
    except ValueError:
        return {}
    return stored if isinstance(stored, dict) else {}


def candidates_of(hold: ManagedSameShotHold) -> dict[str, dict[str, object]]:
    found = stored_of(hold).get("candidates")
    return {str(each["asset_id"]): each for each in found if isinstance(each, dict) and "asset_id" in each} if isinstance(found, list) else {}


def crowded(hold: ManagedSameShotHold) -> bool:
    return stored_of(hold).get("crowded") is True


def held_of(opened: Session, person_id: int, hold_id: int) -> ManagedSameShotHold:
    found = opened.execute(select(ManagedSameShotHold).where(ManagedSameShotHold.id == hold_id, ManagedSameShotHold.person_id == person_id)
                           .execution_options(populate_existing=True)).scalar_one_or_none()
    if found is None:
        raise NoSuchHold(hold_id)
    return found


def receipt_of(opened: Session, hold: ManagedSameShotHold) -> ManagedImportReceipt:
    return opened.execute(select(ManagedImportReceipt).where(ManagedImportReceipt.id == hold.receipt_id).execution_options(populate_existing=True)).scalar_one()


def unsent_held(receipt: ManagedImportReceipt) -> bool:
    return receipt.metadata_hold == same_shot.HOLD and hold_resolutions.unsent(receipt)


def pending_query(person: Person) -> Select[ManagedSameShotHold]:
    return select(ManagedSameShotHold).where(ManagedSameShotHold.person_id == person.id, ManagedSameShotHold.status == "pending").order_by(ManagedSameShotHold.id)


def pending_total(opened: Session, person: Person) -> int:
    return int(opened.scalar(select(func.count(ManagedSameShotHold.id)).where(ManagedSameShotHold.person_id == person.id, ManagedSameShotHold.status == "pending")) or 0)


def listing(opened: Session, person: Person, limit: int | None = None, detailed: bool = False) -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    query = pending_query(person) if limit is None else pending_query(person).limit(limit)
    for hold in opened.execute(query).scalars().all():
        receipt = receipt_of(opened, hold)
        row: dict[str, object] = {"id": hold.id, "taken": taken_at(receipt), "edited": stored_of(hold).get("edited") is True, "crowded": crowded(hold),
                                  "source": holds.source_of(receipt.resource_key),
                                  "candidates": [{key: each[key] for key in ("asset_id", "library", "kind", "camera", "size", "more_pixels") if key in each}
                                                 | ({"locked": locked(opened, person, hold, each)} if detailed else {}) for each in candidates_of(hold).values()]}
        if detailed:
            row["bulk"] = tier2_asset(opened, person, hold) is not None
        found.append(row)
    return found


def taken_at(receipt: ManagedImportReceipt) -> str | None:
    intended = managed_metadata.intended_of(receipt.expected_metadata)
    if intended is None or intended.taken_utc is None:
        return None
    zone = UTC if intended.offset is None else timezone(timedelta(minutes=intended.offset))
    return datetime.fromtimestamp(intended.taken_utc, zone).isoformat(timespec="seconds")


def lines(rows: list[dict[str, object]], immich_url: str) -> list[str]:
    if not rows:
        return ["no same-shot holds are waiting"]
    out = []
    for row in rows:
        flags = [name for name in ("edited", "crowded") if row[name]]
        out.append(f"hold {row['id']}: taken {row['taken'] or 'at an unknown time'}{', ' + ', '.join(flags) if flags else ''}")
        candidates = row["candidates"]
        assert isinstance(candidates, list)
        for each in candidates:
            facts = [f"{label} {'yes' if each[key] else 'no'}" for label, key in (("same camera", "camera"), ("same size", "size"), ("Takeout has more pixels", "more_pixels"))]
            out.append(f"  candidate {each['asset_id']} ({each['library']}; {', '.join(facts)}): {immich_url}/photos/{each['asset_id']}")
    return out


def decided(opened: Session, hold: ManagedSameShotHold, receipt: ManagedImportReceipt, action: str, by: int | None, now: float) -> None:
    suffix = "" if by is None else f", by person {by}"
    events.record(opened, now, RESOLVED_EVENT, f"receipt {receipt.id}", f"hold {hold.id} {action}{suffix}")


def upload(opened: Session, person: Person, hold_id: int, by: int | None, now: float) -> ManagedSameShotHold:
    db.write_lock(opened)
    hold = held_of(opened, person.id, hold_id)
    receipt = receipt_of(opened, hold)
    if hold.status != "pending":
        raise Conflict(NOT_PENDING)
    if not unsent_held(receipt):
        raise Conflict(NOT_HELD)
    hold.status, hold.resolved_at, hold.resolved_by = "upload", now, by
    receipt.metadata_hold, receipt.updated_at = None, now
    decided(opened, hold, receipt, "upload", by, now)
    return hold


def read_back(settings: config.Settings, client: immich.Client | None, person: Person, hold: ManagedSameShotHold, asset_id: str,
              candidate: dict[str, object]) -> tuple[immich.Asset, int]:
    try:
        reader = immich.ManagedReader(client or immich.Client.at(settings), immich_reconcile.person_key(settings, person), hold.owner_id, access="read_or_import")
        reader.check_access()
        found = reader.get_asset(asset_id)
        if found.sha1 != candidate.get("sha1") or found.kind != candidate.get("kind"):
            raise Conflict(CHANGED)
        size = sum(len(chunk) for chunk in reader.original_chunks(asset_id, found.sha1))
    except (immich.NotCustody, immich.NotVisible):
        raise Conflict(GONE) from None
    except immich.ChecksumMismatch:
        raise Conflict(CHANGED) from None
    except (immich.ImmichFailed, immich_reconcile.NotReady) as failure:
        if getattr(failure, "status", None) == 404:
            raise Conflict(GONE) from None
        raise Unavailable(UNAVAILABLE) from None
    return found, size


def represent(opened: Session, settings: config.Settings, client: immich.Client | None, person: Person, hold_id: int, asset_id: object, by: int | None,
              now: float, guard: Guard | None = None, read: ReadBack | None = None) -> ManagedSameShotHold:
    if not isinstance(asset_id, str) or not asset_id:
        raise Refused(NEEDS_ASSET)
    hold = held_of(opened, person.id, hold_id)
    if hold.status != "pending":
        raise Conflict(NOT_PENDING)
    if crowded(hold):
        raise Conflict(CROWDED)
    candidate = candidates_of(hold).get(asset_id)
    if candidate is None:
        raise Refused(NOT_A_CANDIDATE)
    if candidate.get("library") != "managed":
        raise Conflict(NOT_MANAGED)
    owner = hold.owner_id
    opened.commit()
    found, size = (read or read_back)(settings, client, person, hold, asset_id, candidate)
    db.write_lock(opened)
    hold = held_of(opened, person.id, hold_id)
    receipt = receipt_of(opened, hold)
    current = opened.get(Person, person.id, populate_existing=True)
    if hold.status != "pending" or not unsent_held(receipt) or current is None or current.immich_user_id != owner or hold.owner_id != owner:
        opened.rollback()
        raise Conflict(NOT_PENDING if hold.status != "pending" else NOT_HELD)
    if guard is not None and not guard(opened, current, hold, found.id):
        opened.rollback()
        raise Conflict(BULK_CHANGED)
    snapshot = json.dumps({"origin": "takeout", "same_shot_hold": hold.id, "owner_decision": True}, sort_keys=True)
    try:
        version = backfill.version_of(opened, current, found.id, found.sha1, size, found.kind, found.live_video_id, snapshot, now)
    except immich.NotCustody:
        opened.rollback()
        raise Conflict(CHANGED) from None
    opened.add(ManagedAssetOrigin(version_id=version.id, person_id=version.person_id, owner_id=version.owner_id, asset_id=version.asset_id, sha1=version.sha1,
                                  kind="takeout", source_key=source_key(hold), intent_id=receipt.intent_id, evidence_snapshot=snapshot, recorded_at=now))
    hold.status, hold.resolved_at, hold.resolved_by, hold.asset_id = "represented", now, by, found.id
    opened.flush()
    decided(opened, hold, receipt, "represented", by, now)
    return hold


def depended_on(opened: Session, version_id: int) -> bool:
    pixel = opened.execute(select(ManagedPixelSource.id).where(ManagedPixelSource.version_id == version_id).limit(1)).first()
    mapped = opened.execute(select(ManagedBackfillItem.id).where(ManagedBackfillItem.version_id == version_id).limit(1)).first()
    return pixel is not None or mapped is not None


def compound_unsent(opened: Session, receipt: ManagedImportReceipt) -> bool:
    member = ManagedCompoundMember
    compound_ids = select(member.compound_id).where(member.intent_id == receipt.intent_id, member.resource_key == receipt.resource_key)
    keys = select(member.resource_key).where(member.intent_id == receipt.intent_id, member.compound_id.in_(compound_ids))
    others = opened.execute(select(ManagedImportReceipt).where(ManagedImportReceipt.intent_id == receipt.intent_id, ManagedImportReceipt.id != receipt.id,
                                                              ManagedImportReceipt.resource_key.in_(keys))
                            .execution_options(populate_existing=True)).scalars()
    return all(hold_resolutions.unsent(each) for each in others)


def locked(opened: Session, person: Person, hold: ManagedSameShotHold, candidate: dict[str, object]) -> bool:
    version = opened.execute(select(ManagedAssetVersion.id).where(ManagedAssetVersion.person_id == person.id, ManagedAssetVersion.owner_id == hold.owner_id,
                                                                  ManagedAssetVersion.asset_id == candidate.get("asset_id"), ManagedAssetVersion.sha1 == candidate.get("sha1"))).scalar_one_or_none()
    return version is not None and depended_on(opened, version)


def undo(opened: Session, person: Person, hold_id: int, by: int | None, now: float) -> ManagedSameShotHold:
    db.write_lock(opened)
    hold = held_of(opened, person.id, hold_id)
    receipt = receipt_of(opened, hold)
    if hold.status == "upload":
        if receipt.metadata_hold is not None or not hold_resolutions.unsent(receipt) or not compound_unsent(opened, receipt):
            raise Conflict(SENT)
        receipt.metadata_hold, receipt.updated_at = same_shot.HOLD, now
    elif hold.status == "represented":
        origin = opened.execute(select(ManagedAssetOrigin).where(ManagedAssetOrigin.source_key == source_key(hold), ManagedAssetOrigin.kind == "takeout",
                                                                 ManagedAssetOrigin.person_id == person.id)).scalar_one_or_none()
        if origin is not None:
            if depended_on(opened, origin.version_id):
                raise Conflict(DEPENDED)
            opened.delete(origin)
    else:
        raise Conflict(NOTHING_TO_UNDO)
    hold.status, hold.resolved_at, hold.resolved_by, hold.asset_id = "pending", None, None, None
    opened.flush()
    decided(opened, hold, receipt, "undo", by, now)
    return hold


def settle_alert(opened: Session, settings: config.Settings, hold: ManagedSameShotHold, now: float, notifier: alerts.Notifier | None = None) -> None:
    receipt = receipt_of(opened, hold)
    intent = opened.get(ManagedImportIntent, receipt.intent_id)
    export = None if intent is None or intent.kind != "import" or intent.export_id is None else opened.get(Export, intent.export_id)
    person = opened.get(Person, hold.person_id)
    if export is not None and person is not None:
        same_shot.alert(opened, settings, export, person, now, notifier)


def act(opened: Session, settings: config.Settings, client: immich.Client | None, person: Person, hold_id: int, action: object, asset_id: object, by: int | None,
        now: float, notifier: alerts.Notifier | None = None, guard: Guard | None = None, read: ReadBack | None = None) -> ManagedSameShotHold:
    if not isinstance(action, str) or action not in ACTIONS:
        raise Refused(f"the action must be one of {', '.join(ACTIONS)}")
    if action != "represented" and asset_id is not None:
        raise Refused(NO_ASSET)
    held_of(opened, person.id, hold_id)
    if action == "represented":
        hold = represent(opened, settings, client, person, hold_id, asset_id, by, now, guard, read)
    elif action == "upload":
        hold = upload(opened, person, hold_id, by, now)
    else:
        hold = undo(opened, person, hold_id, by, now)
    opened.commit()
    settle_alert(opened, settings, hold, now, notifier)
    return hold


@dataclass(frozen=True)
class Bulk:
    resolved: int = 0
    left: int = 0
    unavailable: int = 0


def tier2_asset(opened: Session, person: Person, hold: ManagedSameShotHold) -> str | None:
    receipt = receipt_of(opened, hold)
    intent = opened.get(ManagedImportIntent, receipt.intent_id)
    item_id = None if intent is None or intent.kind != backfill.KIND else int(receipt.resource_key.removeprefix(backfill.KEY)) if (
        receipt.resource_key.startswith(backfill.KEY) and receipt.resource_key.removeprefix(backfill.KEY).isdecimal()) else None
    stored = candidates_of(hold)
    if item_id is None or hold.status != "pending" or not unsent_held(receipt) or crowded(hold) or stored_of(hold).get("edited") is True or len(stored) != 1:
        return None
    (asset_id, candidate), = stored.items()
    if candidate.get("library") != "managed" or candidate.get("more_pixels") is not False:
        return None
    item = opened.get(MediaItem, item_id, populate_existing=True)
    if item is None or item.person_id != person.id or item.source != "takeout":
        return None
    decisions = opened.scalars(select(DedupeDecision).where(DedupeDecision.takeout_item_id == item.id, DedupeDecision.reversed_at.is_(None))
                              .execution_options(populate_existing=True)).all()
    if any(each.decided_by != "auto" for each in decisions):
        return None
    phones = [each.matched_item_id for each in decisions if each.tier == 2 and each.matched_item_id is not None]
    for phone_id in phones:
        phone = opened.get(MediaItem, phone_id, populate_existing=True)
        mapped = opened.execute(select(ManagedBackfillItem).where(ManagedBackfillItem.item_id == phone_id, ManagedBackfillItem.person_id == person.id,
                                                                 ManagedBackfillItem.outcome == "mapped").execution_options(populate_existing=True)).scalar_one_or_none()
        version = None if mapped is None or mapped.version_id is None else opened.get(ManagedAssetVersion, mapped.version_id, populate_existing=True)
        if (phone is not None and phone.person_id == person.id and phone.source == "phone" and version is not None and version.asset_id == asset_id
                and version.state == "bytes_verified" and version.owner_id == hold.owner_id and version.sha1 == phone.sha1):
            return asset_id
    return None


def tier2(opened: Session, settings: config.Settings, client: immich.Client | None, person: Person, by: int | None, now: float,
          notifier: alerts.Notifier | None = None, read: ReadBack | None = None, only: Collection[int] | None = None) -> Bulk:
    pending = [each for each in opened.scalars(select(ManagedSameShotHold.id).where(ManagedSameShotHold.person_id == person.id, ManagedSameShotHold.status == "pending")
                                               .order_by(ManagedSameShotHold.id)).all() if only is None or each in only]
    resolved = left = unavailable = 0

    def rechecked(locked: Session, current: Person, hold: ManagedSameShotHold, asset: str) -> bool:
        return tier2_asset(locked, current, hold) == asset
    for hold_id in pending:
        asset_id = tier2_asset(opened, person, held_of(opened, person.id, hold_id))
        if asset_id is None:
            left += 1
            continue
        try:
            act(opened, settings, client, person, hold_id, TIER2_ACTION, asset_id, by, now, notifier, rechecked, read)
            resolved += 1
        except Unavailable:
            opened.rollback()
            unavailable += 1
        except (Refused, Conflict):
            opened.rollback()
            left += 1
    return Bulk(resolved, left, unavailable)

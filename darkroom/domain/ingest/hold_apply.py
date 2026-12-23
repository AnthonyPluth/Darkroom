from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Final

from sqlalchemy import ColumnElement, String, and_, cast, exists, func, or_, select
from sqlalchemy.orm import Session

from darkroom import config, monitoring
from darkroom.domain import alerts, backfill, events, hold_automatic, hold_resolutions, holds, managed_ingest, managed_manifest, managed_metadata, managed_upload, media, xmp
from darkroom.domain.ingest import hold_readback, run, tick_steps, unpack
from darkroom.providers import exiftool, immich
from darkroom.storage import db, paths
from darkroom.storage.models import (Alert, DedupeDecision, Export, ManagedCompound, ManagedCompoundMember, ManagedHoldResolution, ManagedImportIntent, ManagedImportReceipt,
                                     MediaItem, Person, ReviewItem, TakeoutEntry)
from darkroom.storage.paths import Photos

SOURCE_ERRORS = (OSError, paths.OutsideRoot, unpack.UnpackFailed, exiftool.Missing, exiftool.Unreadable)


class UnreadableSource(Exception):
    pass


class NotSendable(UnreadableSource):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Source:
    handle: BinaryIO = field(repr=False)
    filename: str = field(repr=False)
    sidecar: str | None = field(repr=False)
    entry: TakeoutEntry | None = None
    item: MediaItem | None = None
    corrects: bool = True


ImportSource = Callable[[ExitStack, ManagedImportReceipt, Export, Person], Source]


def kept_source(opened: Session, photos: Photos, stack: ExitStack, receipt: ManagedImportReceipt, export: Export) -> Source:
    review_id = holds.number_after(receipt.resource_key, managed_ingest.KEPT)
    review = None if review_id is None else opened.get(ReviewItem, review_id, populate_existing=True)
    decision = None if review is None else opened.get(DedupeDecision, review.decision_id, populate_existing=True)
    if (review is None or decision is None or decision.export_id != export.id or decision.reversed_at is not None or review.status != "kept_both"
            or review.hold_path is None or review.hold_sha1 != receipt.source_sha1 or review.sidecar_from_still):
        raise UnreadableSource
    handle = stack.enter_context(paths.open_inbox_file(photos, photos.root / review.hold_path))
    return Source(handle, Path(decision.source_path or review.hold_path).name, review.sidecar_json)


def backfill_source(opened: Session, photos: Photos, stack: ExitStack, receipt: ManagedImportReceipt, intent: ManagedImportIntent, person: Person) -> Source:
    item_id = holds.number_after(receipt.resource_key, backfill.KEY)
    item = None if item_id is None else opened.get(MediaItem, item_id, populate_existing=True)
    phone = item is not None and backfill.phone_original(person, item)
    if (item is None or (item.source != "takeout" and not phone) or item.export_id != intent.export_id
            or (item.sidecar_from_still and not backfill.sent_alone(opened, item.id))):
        raise UnreadableSource
    if (item.sha1, item.bytes) != (receipt.source_sha1, receipt.expected_bytes):
        raise NotSendable(backfill.CHANGED)
    if (refused := backfill.checked(opened, person, item, receipt.id)) is not None:
        raise NotSendable(refused)
    if not phone and backfill.takeout_held(opened, person, item):
        raise UnreadableSource
    handle = stack.enter_context(paths.open_library_file(photos, person.slug, item.path, backfill.read_folders(person, item)))
    return Source(handle, Path(item.path).name, item.sidecar_json, item=item, corrects=not item.sidecar_from_still)


def source_of(opened: Session, photos: Photos, stack: ExitStack, receipt: ManagedImportReceipt, intent: ManagedImportIntent, person: Person,
              import_source: ImportSource) -> Source:
    kind = holds.source_of(receipt.resource_key)
    if kind == "backfill" and intent.kind == backfill.KIND and managed_manifest.resource_of(intent.resource_manifest) == "media_item":
        return backfill_source(opened, photos, stack, receipt, intent, person)
    export = None if intent.export_id is None else opened.get(Export, intent.export_id, populate_existing=True)
    if export is None or intent.kind != "import" or managed_manifest.resource_of(intent.resource_manifest) != "takeout_entry":
        raise UnreadableSource
    if kind == "kept":
        return kept_source(opened, photos, stack, receipt, export)
    if kind == "import":
        return import_source(stack, receipt, export, person)
    raise UnreadableSource


def tags_of(source: Source, receipt: ManagedImportReceipt, read: xmp.Reader) -> dict[str, object]:
    pinned = paths.OPEN_FILES / str(source.handle.fileno())
    if media.sha1_of(pinned) != (receipt.source_sha1, receipt.expected_bytes) or not managed_ingest.nameable(source.filename):
        raise UnreadableSource
    tags = read([pinned]).get(pinned)
    if tags is None or "Error" in tags:
        raise UnreadableSource
    return tags


def send(opened: Session, reader: immich.ManagedReader, source: Source, receipt: ManagedImportReceipt, intent: ManagedImportIntent, now: float,
         on_commit: Callable[[], None], polls: tuple[int, bool] = (managed_metadata.POLLS, True)) -> bool:
    def original() -> immich.UploadSource:
        source.handle.seek(0)
        return immich.UploadSource(source.handle, receipt.expected_bytes, receipt.source_sha1)

    if holds.source_of(receipt.resource_key) == "backfill" or source.item is not None:
        backfilled(opened, source, receipt, intent)
    report = managed_metadata.complete_receipt(opened, reader, managed_metadata.Resource(receipt.id, original, source.filename, motion_clip_as_mp4=True), now, time.sleep,
                                               polls=polls[0], last=polls[1])
    if report.outcome == "verified":
        report = managed_metadata.commit_compound(opened, reader, intent.id, receipt.compound_key, now, on_commit=on_commit)
    if report.outcome == "pending":
        managed_ingest.gave_up(opened, managed_upload.fresh(opened, receipt.id), now)
    return report.outcome == "verified"


def backfilled(opened: Session, source: Source, receipt: ManagedImportReceipt, intent: ManagedImportIntent) -> None:
    person = opened.get(Person, intent.person_id, populate_existing=True)
    if source.item is None or person is None:
        raise UnreadableSource
    if (refused := backfill.gate(opened, person, source.item.id, receipt.source_sha1, receipt.expected_bytes, receipt.id)) is not None:
        raise NotSendable(refused)


def revisit(opened: Session, receipt: ManagedImportReceipt, intent: ManagedImportIntent, person: Person, hold: str | None, now: float) -> None:
    item_id = holds.backfill_item(receipt.resource_key)
    if intent.kind == backfill.KIND and item_id is not None:
        backfill.revisit_resolution(opened, person, intent, receipt, item_id, hold, now)


def revisit_members(opened: Session, receipt: ManagedImportReceipt, intent: ManagedImportIntent, person: Person, now: float) -> None:
    for member in opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.intent_id == intent.id,
                                                                    ManagedImportReceipt.compound_key == receipt.compound_key)).all():
        revisit(opened, member, intent, person, None, now)


def resolved(opened: Session, receipt: ManagedImportReceipt, intent: ManagedImportIntent, person: Person, now: float) -> None:
    revisit_members(opened, receipt, intent, person, now)
    close_held(opened, receipt, intent, now)


def held_again(opened: Session, receipt: ManagedImportReceipt, intent: ManagedImportIntent, person: Person, hold: str, now: float) -> None:
    revisit(opened, receipt, intent, person, hold, now)
    if hold == managed_ingest.DECLINED:
        close_held(opened, receipt, intent, now)


def close_held(opened: Session, receipt: ManagedImportReceipt, intent: ManagedImportIntent, now: float) -> int:
    if intent.kind != "import" or intent.export_id is None:
        return 0
    closed = 0
    review_id = holds.number_after(receipt.resource_key, managed_ingest.KEPT)
    if review_id is not None:
        closed += alerts.close(opened, f"managed:kept:{review_id}", now)
    model = ManagedImportReceipt
    resolution = ManagedHoldResolution
    unfinished = exists().where(resolution.receipt_id == model.id, resolution.state == "applied", resolution.result.in_(("cleared", "rechecked")))
    terminal = select(model.id).where(model.intent_id == intent.id, model.state != "committed",
                                      or_(model.metadata_hold.in_(managed_ingest.HELD), unfinished)).limit(1)
    compound = select(ManagedCompound.id).where(ManagedCompound.intent_id == intent.id, ManagedCompound.hold.is_not(None)).limit(1)
    if not opened.execute(terminal).first() and not opened.execute(compound).first():
        closed += alerts.close(opened, f"managed:held:{intent.export_id}", now)
    return closed


def close_declined(opened: Session, now: float) -> int:
    model = ManagedImportReceipt
    held = exists().where(Alert.key == "managed:held:" + cast(ManagedImportIntent.export_id, String), Alert.closed.is_(None))
    kept = exists().where(Alert.key == "managed:kept:" + func.substr(model.resource_key, len(managed_ingest.KEPT) + 1), Alert.closed.is_(None))
    query = (select(model.id, ManagedImportIntent.id).join(ManagedImportIntent, ManagedImportIntent.id == model.intent_id)
             .where(model.metadata_hold == managed_ingest.DECLINED, model.state != "committed", ManagedImportIntent.kind == "import",
                    ManagedImportIntent.export_id.is_not(None), or_(held, and_(model.resource_key.startswith(managed_ingest.KEPT), kept)))
             .order_by(model.id))
    found = opened.execute(query).all()
    opened.rollback()
    closed = 0
    for receipt_id, intent_id in found:
        db.write_lock(opened)
        receipt = opened.get(ManagedImportReceipt, receipt_id, populate_existing=True)
        intent = opened.get(ManagedImportIntent, intent_id, populate_existing=True)
        if receipt is not None and intent is not None and receipt.metadata_hold == managed_ingest.DECLINED and receipt.state != "committed":
            closed += close_held(opened, receipt, intent, now)
        opened.commit()
    return closed


def linked_video(opened: Session, receipt: ManagedImportReceipt) -> str | None:
    found = opened.execute(select(ManagedImportReceipt.asset_id, ManagedImportReceipt.expected_metadata)
                           .where(ManagedImportReceipt.intent_id == receipt.intent_id, ManagedImportReceipt.compound_key == receipt.compound_key,
                                  ManagedImportReceipt.id != receipt.id)).all()
    videos = [asset_id for asset_id, snapshot in found if getattr(managed_metadata.intended_of(snapshot), "role", None) == "live_video"]
    return videos[0] if len(videos) == 1 and len(found) == 1 else None


def owner_binding(receipt: ManagedImportReceipt, intent: ManagedImportIntent, person: Person, half: bool = False) -> ColumnElement[bool]:
    member = ManagedCompoundMember
    membership = exists().where(member.intent_id == intent.id, member.resource_key == receipt.resource_key)
    single = membership if half else ~membership
    bound = (select(ManagedImportIntent.id).join(Person, Person.id == ManagedImportIntent.person_id)
             .where(ManagedImportIntent.id == intent.id, ManagedImportIntent.person_id == person.id, ManagedImportIntent.owner_id == intent.owner_id,
                    ManagedImportIntent.resource_manifest == intent.resource_manifest, ManagedImportIntent.kind == intent.kind,
                    ManagedImportIntent.export_id == intent.export_id, Person.immich_user_id == intent.owner_id,
                    Person.immich_api_key_sealed == person.immich_api_key_sealed, single))
    if intent.kind != "import":
        bound = bound.where(Person.managed_backfill == backfill.ON)
    return bound.exists()


def post_upload(opened: Session, settings: config.Settings, row: ManagedHoldResolution, receipt: ManagedImportReceipt, intent: ManagedImportIntent,
                person: Person, now: float, tools: run.Tools, polls: tuple[int, bool] = (managed_metadata.POLLS, True), photos: Photos | None = None) -> bool:
    kind = holds.source_of(receipt.resource_key)
    manifest = managed_manifest.resource_of(intent.resource_manifest)
    if ((kind == "backfill" and (intent.kind != backfill.KIND or manifest != "media_item"))
            or (kind in ("import", "kept") and (intent.kind != "import" or manifest != "takeout_entry" or intent.export_id is None)) or kind is None):
        return False
    intended = managed_metadata.intended_of(receipt.expected_metadata)
    half = intended is not None and intended.role in hold_resolutions.LIVE_ROLES and receipt.resource_key != receipt.compound_key
    if intended is None or not (half or (intended.role == "single" and receipt.resource_key == receipt.compound_key)):
        return False
    bound = owner_binding(receipt, intent, person, half)
    allowed = opened.scalar(select(bound))
    opened.commit()
    if not allowed:
        return False
    automatic = hold_automatic.decided(opened, row)
    opened.commit()
    reader = managed_ingest.reader_of(settings, person, intent, tools.immich)
    if row.state == "recorded":
        video_id = linked_video(opened, receipt) if intended.role == "live_still" else None
        opened.commit()
        result = hold_readback.inspect(reader, receipt, intended, row.action, time.sleep, automatic, polls[0], polls[1], video_id)
        if result is None or not hold_readback.apply(opened, row, receipt, result, bound, now):
            return False
        if result.hold is not None:
            held_again(opened, receipt, intent, person, result.hold, now)
            hold_automatic.on_finding(opened, receipt.id, now)
            opened.commit()
            return True
        opened.commit()
    report = managed_metadata.commit_compound(opened, reader, intent.id, receipt.compound_key, now,
                                              current=lambda: bool(opened.scalar(select(bound))),
                                              on_commit=lambda: resolved(opened, receipt, intent, person, now))
    if half and report.outcome == "pending" and send_rest(opened, settings, photos, receipt, intent, person, now, tools):
        report = managed_metadata.commit_compound(opened, reader, intent.id, receipt.compound_key, now,
                                                  current=lambda: bool(opened.scalar(select(bound))),
                                                  on_commit=lambda: resolved(opened, receipt, intent, person, now))
    if report.outcome == "unusable":
        db.write_lock(opened)
        if opened.scalar(select(bound)):
            current = opened.get(ManagedHoldResolution, row.id, populate_existing=True)
            if current is not None and current.state in ("applied", "superseded") and current.result in ("cleared", "rechecked"):
                current.state, current.result = "superseded", "still_unusable"
                events.record(opened, now, hold_resolutions.APPLIED_EVENT, f"receipt {receipt.id}", current.result)
            seen = opened.scalar(select(ManagedImportReceipt.metadata_hold).where(ManagedImportReceipt.id == receipt.id))
            held_again(opened, receipt, intent, person, managed_ingest.DECLINED if seen == managed_ingest.DECLINED else managed_ingest.UNUSABLE, now)
        opened.commit()
    return report.outcome in ("verified", "unusable")


def send_rest(opened: Session, settings: config.Settings, photos: Photos | None, receipt: ManagedImportReceipt, intent: ManagedImportIntent, person: Person,
              now: float, tools: run.Tools) -> bool:
    if intent.kind == backfill.KIND:
        db.write_lock(opened)
        revisit_members(opened, receipt, intent, person, now)
        opened.commit()
        return False
    if photos is None or intent.kind != "import" or intent.export_id is None:
        return False
    compound = opened.execute(select(ManagedCompound).where(ManagedCompound.intent_id == intent.id, ManagedCompound.compound_key == receipt.compound_key,
                                                            ManagedCompound.committed_at.is_(None), ManagedCompound.hold.is_(None))
                              .execution_options(populate_existing=True)).scalar_one_or_none()
    model = ManagedImportReceipt
    unsent = select(model.id).where(model.intent_id == intent.id, model.compound_key == receipt.compound_key, model.metadata_hold.is_(None),
                                    model.state.in_(("prepared", "outcome_unknown", "returned"))).limit(1)
    if compound is None or opened.execute(unsent).first() is None:
        opened.commit()
        return False
    managed_ingest.send_kept_compound(opened, settings, photos, compound, now, tools.immich)
    opened.expire_all()
    return True


def apply_one(opened: Session, settings: config.Settings, photos: Photos, row: ManagedHoldResolution, receipt: ManagedImportReceipt, now: float,
              tools: run.Tools, import_source: ImportSource, polls: tuple[int, bool] = (managed_metadata.POLLS, True)) -> str:
    intent = opened.get(ManagedImportIntent, receipt.intent_id, populate_existing=True)
    person = None if intent is None else opened.get(Person, intent.person_id, populate_existing=True)
    if intent is None or person is None or person.immich_user_id != intent.owner_id:
        return "not_bound"
    if row.action in hold_resolutions.POST_UPLOAD:
        if not post_upload(opened, settings, row, receipt, intent, person, now, tools, polls, photos):
            alert_waiting(opened, settings, row, receipt, now, tools, "pending", "Darkroom could not verify the Immich copy for a hold resolution. It tries again.")
            return "unverified"
        return "verified"
    with ExitStack() as stack:
        source = source_of(opened, photos, stack, receipt, intent, person, import_source)
        tags = tags_of(source, receipt, tools.read)
        google = xmp.GoogleMetadata.of(source.sidecar)
        if not hold_resolutions.apply(opened, row, receipt, tags, google, now, source.filename, source.corrects):
            if row.action == "use_google" and google.taken_utc is None:
                alert_waiting(opened, settings, row, receipt, now, tools, "google",
                              "Darkroom could not find Google's capture time to apply the hold resolution. It keeps the copy and tries again.")
            return "not_applied"
        reader = managed_ingest.reader_of(settings, person, intent, tools.immich)
        if not send(opened, reader, source, receipt, intent, now, lambda: resolved(opened, receipt, intent, person, now), polls):
            alert_waiting(opened, settings, row, receipt, now, tools, "pending",
                          "Darkroom could not complete the upload from a hold resolution. It keeps the copy and tries again.")
            return "unsent"
        return "sent"


def alert_waiting(opened: Session, settings: config.Settings, row: ManagedHoldResolution, receipt: ManagedImportReceipt, now: float, tools: run.Tools,
                  reason: str, message: str, at_once: bool = False) -> None:
    if not at_once and now - row.decided_at < hold_resolutions.DAY_SECONDS:
        return
    db.write_lock(opened)
    current = opened.get(ManagedHoldResolution, row.id, populate_existing=True)
    if current is not None and current.state in hold_resolutions.OPEN:
        intent = opened.get(ManagedImportIntent, receipt.intent_id, populate_existing=True)
        about = alerts.NOBODY if intent is None else alerts.person(intent.person_id)
        managed_ingest.once(opened, settings, f"managed:resolution-{reason}:{row.id}", f"receipt {receipt.id}", message, now, tools.notifier, about)
    opened.commit()


def not_sendable(opened: Session, settings: config.Settings, row: ManagedHoldResolution, receipt: ManagedImportReceipt, now: float, tools: run.Tools,
                 reason: str) -> str:
    sentence, ends = backfill.GATE.get(reason, backfill.GATE[backfill.NOT_CHOSEN])
    monitoring.log("hold resolution not sent: the photo no longer qualifies", receipt=receipt.id, ends=ends)
    if not ends:
        alert_waiting(opened, settings, row, receipt, now, tools, "refused", f"{WAITING_TEXT} {sentence[:1].upper()}{sentence[1:]} {WAITING_AFTER}")
        return "not_sendable"
    if not hold_resolutions.supersede(opened, row.id, now):
        alert_waiting(opened, settings, row, receipt, now, tools, "stopped", f"{TRIED_TEXT} {sentence[:1].upper()}{sentence[1:]} {TRIED_AFTER}", at_once=True)
        return "not_sendable"
    db.write_lock(opened)
    intent = opened.get(ManagedImportIntent, receipt.intent_id, populate_existing=True)
    person = None if intent is None else opened.get(Person, intent.person_id, populate_existing=True)
    item_id = holds.backfill_item(receipt.resource_key)
    if person is not None and item_id is not None and reason != backfill.NOT_OWNED:
        backfill.reopen(opened, person, item_id, now)
    about = alerts.NOBODY if intent is None else alerts.person(intent.person_id)
    managed_ingest.once(opened, settings, f"managed:resolution-ended:{row.id}", f"receipt {receipt.id}",
                        f"{ENDED_TEXT} {sentence[:1].upper()}{sentence[1:]} {ENDED_AFTER}", now, tools.notifier, about)
    opened.commit()
    return "ended"


WAITING_TEXT: Final = "Darkroom has not sent the photo your hold decision is for."
WAITING_AFTER: Final = "Your decision stays, and Darkroom tries again."
ENDED_TEXT: Final = "Darkroom did not send the photo your hold decision was for."
ENDED_AFTER: Final = "Your decision is closed and the photo is held again, so you can decide again in Exceptions."
TRIED_TEXT: Final = "Darkroom stopped sending the photo your hold decision is for after an upload whose outcome is unknown, so Immich may already hold it."
TRIED_AFTER: Final = "Darkroom sends nothing more for it and keeps your decision as it is. Check the photo in Immich."
DONE: Final = ("verified", "sent")
REST: Final = "resolution"


def signatures(opened: Session, resolution_ids: list[int]) -> dict[int, tick_steps.Signature]:
    model = ManagedHoldResolution
    rows = opened.execute(select(model.id, model.state, model.result, model.receipt_id).where(model.id.in_(resolution_ids))).all() if resolution_ids else []
    receipts = tick_steps.receipt_signatures(opened, [receipt_id for _, _, _, receipt_id in rows])
    return {number: (state, result, *receipts.get(receipt_id, ())) for number, state, result, receipt_id in rows}


def summed(outcome: str) -> str:
    return "done" if outcome in DONE else "failed" if outcome in ("unreadable", "immich_failed") else "unchanged"


def receipt_of(opened: Session, resolution_id: int) -> int | None:
    return opened.scalar(select(ManagedHoldResolution.receipt_id).where(ManagedHoldResolution.id == resolution_id))


def attempt(opened: Session, settings: config.Settings, photos: Photos, resolution_id: int, now: float, tools: run.Tools,
            import_source: ImportSource, resting: tick_steps.Rest, step: tick_steps.Step | None = None) -> tuple[str, str]:
    receipt_id = receipt_of(opened, resolution_id)
    with tick_steps.ITEMS.one_at_a_time(tick_steps.RECEIPT, receipt_id) if receipt_id is not None else nullcontext():
        signature = signatures(opened, [resolution_id]).get(resolution_id, ())
        try:
            with step.item(resolution_id) if step is not None else nullcontext():
                outcome, action = apply_resolution(opened, settings, photos, resolution_id, now, tools, import_source, resting.polls(REST, resolution_id, signature))
        except Exception:
            opened.rollback()
            resting.unchanged(REST, resolution_id, signature, now, tick_steps.HOUR, "failed")
            raise
        if outcome in DONE:
            resting.forget(REST, resolution_id)
        elif outcome not in ("immich_failed", "gone"):
            resting.unchanged(REST, resolution_id, signatures(opened, [resolution_id]).get(resolution_id, ()), now, tick_steps.HOUR)
        resting.ended(REST, resolution_id, summed(outcome), now)
    if step is not None:
        step.count(summed(outcome))
    return outcome, action


def apply_now(opened: Session, settings: config.Settings, photos: Photos, resolution_id: int, now: float, tools: run.Tools, import_source: ImportSource,
              rest: tick_steps.Rest) -> tuple[str, str]:
    receipt_id = receipt_of(opened, resolution_id)
    with tick_steps.ITEMS.one_at_a_time(tick_steps.RECEIPT, receipt_id) if receipt_id is not None else nullcontext():
        rest.wake(REST, resolution_id, now)
        return attempt(opened, settings, photos, resolution_id, now, tools, import_source, rest)


def apply(opened: Session, settings: config.Settings, photos: Photos, now: float, tools: run.Tools, import_source: ImportSource,
          step: tick_steps.Step | None = None, rest: tick_steps.Rest | None = None) -> Counter[str]:
    resting = rest or tick_steps.Rest(remembers=False)
    due = hold_resolutions.due(opened)
    before = signatures(opened, due)
    results: Counter[str] = Counter()
    waiting = []
    for resolution_id in resting.failing_last(REST, due):
        if resting.resting(REST, resolution_id, before.get(resolution_id, ()), now, tick_steps.HOUR):
            results["resting"] += 1
        else:
            waiting.append(resolution_id)
    tried = 0
    for resolution_id in resting.within(REST, waiting, step):
        tried += 1
        outcome, action = attempt(opened, settings, photos, resolution_id, now, tools, import_source, resting, step)
        results[f"{action}_{outcome}"] += 1
    if tried < len(waiting):
        results["not_reached"] += len(waiting) - tried
    if step is not None:
        step.count("resting", results["resting"])
    if any(results.values()):
        monitoring.log("hold resolutions applied", **dict(sorted(results.items())))
    return results


def apply_resolution(opened: Session, settings: config.Settings, photos: Photos, resolution_id: int, now: float, tools: run.Tools,
                     import_source: ImportSource, polls: tuple[int, bool]) -> tuple[str, str]:
    found = hold_resolutions.pending(opened, resolution_id)
    if found is None:
        return "gone", "any"
    row, receipt = found
    action = row.action
    try:
        return apply_one(opened, settings, photos, row, receipt, now, tools, import_source, polls), action
    except NotSendable as refused:
        opened.rollback()
        return not_sendable(opened, settings, row, receipt, now, tools, refused.reason), action
    except (UnreadableSource, *SOURCE_ERRORS):
        opened.rollback()
        monitoring.log("photo copy for a hold resolution could not be read", receipt=receipt.id)
        alert_waiting(opened, settings, row, receipt, now, tools, "source",
                      "Darkroom could not read the photo's copy to apply the hold resolution. It keeps the copy and tries again.")
        return "unreadable", action
    except (immich.ImmichFailed, run.Busy) as error:
        opened.rollback()
        monitoring.log("hold resolution not sent to Immich", receipt=receipt.id, error=type(error).__name__)
        message = ("Darkroom could not verify the Immich copy for a hold resolution. It tries again." if row.action in hold_resolutions.POST_UPLOAD else
                   "Darkroom could not complete the upload from a hold resolution. It keeps the copy and tries again.")
        alert_waiting(opened, settings, row, receipt, now, tools, "pending", message)
        return "immich_failed", action

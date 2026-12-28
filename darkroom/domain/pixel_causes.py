from __future__ import annotations

from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass
from typing import Final, Literal

from sqlalchemy import ColumnElement, and_, func, select
from sqlalchemy.orm import Session, load_only

from darkroom import dates
from darkroom.domain import pixel_folder, pixel_source, pixels
from darkroom.storage.models import (DedupeDecision, Event, Export, ManagedAssetOrigin, ManagedAssetVersion, ManagedBackfillDecision, ManagedPixelSource, MediaItem,
                                     Person, Pixel, PixelCopy)

Cause = Literal["contents_changed", "ready", "source_unrecorded", "prune_refused", "seen_before_same_file", "seen_before_other_file", "seen_export_date_unusable",
                "not_seen_since_export", "no_export_since"]
CAUSES: Final[dict[Cause, str]] = {
    "contents_changed": "the photo's file is no longer the one that was copied, or its checksum isn't known",
    "ready": "confirmed and nothing known blocks it, so the next tend deletes it, unless that tend leaves the whole Pixel alone: its Syncthing state is held or checking, or the "
             "share check failed",
    "source_unrecorded": "confirmed, but the copy came from Immich and Darkroom has no verified Immich original on record for it now, so the tend holds it",
    "prune_refused": "confirmed, but the last tend that tried would not delete the file: a link, a mount, a folder it can't open or a changed file is in its place; every tend "
                     "tries again",
    "seen_before_same_file": "always sent, and its only matches are from before it was placed, at least one of them on the same bytes: Google already had this very file, and no "
                             "export since has shown it again",
    "seen_before_other_file": "the same, but no match is on the same bytes: Google had the photo as a different file",
    "seen_export_date_unusable": "always sent, and matched after it was placed, but in an export whose recorded creation time is impossible, so it doesn't prove that Google has "
                                 "the photo since",
    "not_seen_since_export": "no confirming match, though an export created after the copy was placed has been imported: Takeout had its chance to show the photo",
    "no_export_since": "no confirming match, and no imported export was created after the copy was placed: Takeout has not had its chance yet",
}
SAME_BYTES_TIER: Final = 1
REFUSED_EVENT: Final = "pixel_prune_refused"
ROWS_AT_ONCE: Final = 500


@dataclass(frozen=True)
class Match:
    observed_at: float
    decided_at: float
    tier: int


@dataclass(frozen=True)
class Evidence:
    matches: dict[int, list[Match]]
    unsourced: Collection[int]
    refused: Collection[int]
    newest_import: float | None


@dataclass
class Tally:
    copies: int = 0
    bytes: int = 0


@dataclass(frozen=True)
class Pruned:
    removed: int
    last_removed: float | None
    held_back: int


def placed_in(pixel: Pixel) -> ColumnElement[bool]:
    return and_(PixelCopy.pixel_id == pixel.id, PixelCopy.state == "placed")


def confirming(opened: Session, pixel: Pixel) -> dict[int, list[Match]]:
    rows = opened.execute(
        select(PixelCopy.id, pixel_folder.observed_at(), DedupeDecision.decided_at, DedupeDecision.tier).select_from(PixelCopy)
        .join(MediaItem, and_(MediaItem.id == PixelCopy.item_id, MediaItem.person_id == PixelCopy.person_id))
        .join(DedupeDecision, and_(DedupeDecision.matched_item_id == PixelCopy.item_id, DedupeDecision.person_id == PixelCopy.person_id))
        .join(Export, Export.id == DedupeDecision.export_id)
        .where(placed_in(pixel), DedupeDecision.account_id == pixel.google_account_id, pixel_folder.automatic_confirmation())
    )
    found: dict[int, list[Match]] = {}
    for copy_id, observed_at, decided_at, tier in rows:
        found.setdefault(copy_id, []).append(Match(float(observed_at), decided_at, tier))
    return found


def returning_home(opened: Session, pixel: Pixel) -> set[int]:
    versions = select(ManagedPixelSource.version_id).join(PixelCopy, PixelCopy.id == ManagedPixelSource.copy_id).where(placed_in(pixel))
    account_id = pixel.google_account_id
    exported = opened.execute(pixel_source.exported_origins().where(ManagedAssetOrigin.version_id.in_(versions), Export.account_id == account_id)).all()
    chosen = opened.execute(pixel_source.chosen_origins().where(ManagedAssetVersion.id.in_(versions), ManagedBackfillDecision.account_id == account_id)).all()
    phones = opened.execute(select(ManagedAssetOrigin.version_id).where(ManagedAssetOrigin.version_id.in_(versions), ManagedAssetOrigin.kind == "phone")).scalars()
    return {version_id for version_id, _account in (*exported, *chosen)} - set(phones)


def unsourced(opened: Session, pixel: Pixel) -> set[int]:
    converted = set(opened.execute(select(ManagedPixelSource.copy_id).join(PixelCopy, PixelCopy.id == ManagedPixelSource.copy_id).where(placed_in(pixel))).scalars())
    home = returning_home(opened, pixel)
    recorded = opened.execute(
        select(PixelCopy, ManagedPixelSource, MediaItem, ManagedAssetVersion, Person)
        .join(ManagedPixelSource, and_(ManagedPixelSource.copy_id == PixelCopy.id, ManagedPixelSource.generation == PixelCopy.requeued))
        .join(MediaItem, MediaItem.id == PixelCopy.item_id).join(ManagedAssetVersion, ManagedAssetVersion.id == ManagedPixelSource.version_id)
        .join(Person, Person.id == PixelCopy.person_id)
        .where(placed_in(pixel), ManagedPixelSource.google_account_id == pixel.google_account_id)
        .options(load_only(ManagedPixelSource.sha1, ManagedPixelSource.bytes), load_only(MediaItem.sha1, MediaItem.bytes),
                 load_only(ManagedAssetVersion.person_id, ManagedAssetVersion.owner_id, ManagedAssetVersion.state, ManagedAssetVersion.library_id,
                           ManagedAssetVersion.sha1, ManagedAssetVersion.bytes))
        .execution_options(yield_per=ROWS_AT_ONCE)
    )
    current = {row.id for row, source, item, version, person in recorded
               if pixel_source.of_the_copy(row, source, item) and pixel_source.in_custody(version, person, row.person_id, row.sha1, row.bytes) and version.id not in home}
    return converted - current


def newest_events(opened: Session, pixel: Pixel, kind: ColumnElement[bool]) -> dict[int, int]:
    rows = opened.execute(select(Event.detail, func.max(Event.id)).where(Event.subject == f"pixel {pixel.id}", Event.detail.startswith("copy "), kind)
                          .group_by(Event.detail))
    newest: dict[int, int] = {}
    for detail, event_id in rows:
        found = pixels.COPY_DETAIL.match(str(detail))
        if found is not None:
            copy_id = int(found.group(1))
            newest[copy_id] = max(newest.get(copy_id, 0), event_id)
    return newest


def refused(opened: Session, pixel: Pixel) -> set[int]:
    refusals = newest_events(opened, pixel, Event.type == REFUSED_EVENT)
    others = newest_events(opened, pixel, Event.type != REFUSED_EVENT) if refusals else {}
    return {copy_id for copy_id, event_id in refusals.items() if event_id > others.get(copy_id, 0)}


def newest_import(opened: Session, account_id: int, now: float) -> float | None:
    created = opened.execute(select(Export.created_at).where(Export.account_id == account_id, Export.status == "imported", Export.created_at.is_not(None))).scalars()
    return max((moment for moment in created if moment is not None and dates.plausibly_created(moment, now)), default=None)


def seen_before(row: PixelCopy, matches: Sequence[Match]) -> Cause:
    placed_at = row.placed_at or 0.0
    if any(match.observed_at == pixel_folder.NEVER_AFTER_PLACING and match.decided_at >= placed_at for match in matches):
        return "seen_export_date_unusable"
    return "seen_before_same_file" if any(match.tier == SAME_BYTES_TIER for match in matches) else "seen_before_other_file"


def cause_of(row: PixelCopy, item: MediaItem, evidence: Evidence) -> Cause:
    if not pixel_folder.same_contents(row, item):
        return "contents_changed"
    matches = evidence.matches.get(row.id, [])
    if pixel_folder.confirmed_by(row, [match.observed_at for match in matches]):
        if row.id in evidence.unsourced:
            return "source_unrecorded"
        return "prune_refused" if row.id in evidence.refused else "ready"
    if matches:
        return seen_before(row, matches)
    exported_since = evidence.newest_import is not None and row.placed_at is not None and evidence.newest_import > row.placed_at
    return "not_seen_since_export" if exported_since else "no_export_since"


def classified(opened: Session, pixel: Pixel, now: float) -> Iterator[tuple[PixelCopy, Cause]]:
    evidence = Evidence(confirming(opened, pixel), unsourced(opened, pixel), refused(opened, pixel), newest_import(opened, pixel.google_account_id, now))
    rows = opened.execute(select(PixelCopy, MediaItem).join(MediaItem, MediaItem.id == PixelCopy.item_id).where(placed_in(pixel)).order_by(PixelCopy.id)
                          .options(load_only(MediaItem.sha1)).execution_options(yield_per=ROWS_AT_ONCE))
    for row, item in rows:
        yield row, cause_of(row, item, evidence)


def placed_copies(opened: Session, pixel: Pixel, now: float) -> dict[Cause, Tally]:
    tallies = {cause: Tally() for cause in CAUSES}
    for row, cause in classified(opened, pixel, now):
        tallies[cause].copies += 1
        tallies[cause].bytes += row.bytes
    return tallies


def pruned_copies(opened: Session, pixel: Pixel) -> Pruned:
    pruned = and_(PixelCopy.pixel_id == pixel.id, PixelCopy.state == "pruned")
    removed, last = opened.execute(select(func.count(PixelCopy.id), func.max(PixelCopy.pruned_at)).where(pruned, PixelCopy.placed_at.is_not(None))).one()
    held_back = opened.execute(select(func.count(PixelCopy.id)).where(pruned, PixelCopy.placed_at.is_(None))).scalar_one()
    return Pruned(removed, last, held_back)

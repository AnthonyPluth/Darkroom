from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from darkroom.domain.ingest import pairing, sidecar
from darkroom.domain.pixel_folder import GIGABYTE
from darkroom.storage.models import (DedupeDecision, Export, GoogleAccount, ManagedAssetVersion, ManagedBackfillItem, ManagedCompoundMember, MediaItem, Person, Pixel,
                                     PixelCopy, PixelPerson, ReviewItem, TakeoutEntry, TakeoutSidecar)

MINIMUM_BYTES: Final = GIGABYTE
GOOGLE_VIDEO_LIMIT_BYTES: Final = 10 * 1000**3
SUPPORTED_SUFFIXES: Final = frozenset({".3g2", ".3gp", ".avi", ".m2ts", ".m4v", ".mkv", ".mov", ".mp4", ".mpg", ".mts", ".wmv"})
SETTLED_OUTCOMES: Final = frozenset({"placed", "recorded", "skipped"})
OWN_UPLOAD_ORIGINS: Final = frozenset({"mobile_upload", "web_upload", "drive_upload"})
SHOWN_POSITIONS: Final = 10
CHUNK: Final = 500

REASONS: Final = {
    "format": "not a video format Google Photos backs up",
    "below_minimum": "smaller than the 1 GiB minimum",
    "over_google_limit": "larger than Google's 10 GB video backup limit",
    "edited": "an edited copy, or an original that has an edited copy",
    "live_photo": "part of a Live Photo or a motion photo",
    "trash_or_archive": "in Google Photos' Trash or Archive when exported",
    "album": "in an album (skipped in the first release)",
    "shared": "from a shared album, partner sharing or an origin Darkroom cannot tell",
    "no_sidecar": "Google's metadata file for it was not read",
    "not_settled": "pending review, waiting, failed or with unresolved metadata in its import",
    "ambiguous": "more than one Google item or Immich asset has the same bytes",
    "other_person": "another person's Immich library has the same bytes",
    "not_in_immich": "no verified original of this person in Immich has the same bytes and size",
    "no_pixel": "no Pixel serves this person and backs up to this account",
    "over_pixel_cap": "larger than the room left under the folder cap of every Pixel for this account",
}


@dataclass(frozen=True)
class Candidate:
    entry_id: int
    bytes: int
    taken: str
    duration_ms: int | None
    pixels: tuple[int, ...]


@dataclass(frozen=True)
class Room:
    pixel_id: int
    free_bytes: int


@dataclass
class AccountReport:
    account_id: int
    pixels: tuple[Room, ...]
    candidates: list[Candidate] = field(default_factory=list)
    refused: dict[str, list[int]] = field(default_factory=lambda: defaultdict(list))
    not_imported: int = 0


@dataclass(frozen=True)
class Entry:
    id: int
    export_id: int
    name: str
    kind: str
    bytes: int
    sha1: str | None
    is_video: bool
    is_edited: bool
    outcome: str
    metadata_pending: bool
    sidecar_entry_id: int | None
    decision_id: int | None
    captured_local: str | None
    duration_ms: int | None

    @property
    def path(self) -> Path:
        return Path(self.name)


def accounts_of(opened: Session, person: Person) -> list[GoogleAccount]:
    owned = select(Export.account_id).join(GoogleAccount, GoogleAccount.id == Export.account_id).where(
        or_(Export.owner_person_id == person.id, (Export.owner_person_id.is_(None)) & (GoogleAccount.default_person_id == person.id)))
    return list(opened.scalars(select(GoogleAccount).where(or_(GoogleAccount.id.in_(owned), GoogleAccount.default_person_id == person.id)).order_by(GoogleAccount.id)))


def exports_of(opened: Session, person: Person, account: GoogleAccount) -> list[Export]:
    mine = Export.owner_person_id == person.id
    if account.default_person_id == person.id:
        mine = or_(mine, Export.owner_person_id.is_(None))
    return list(opened.scalars(select(Export).where(Export.account_id == account.id, mine).order_by(Export.id)))


def entries_of(opened: Session, export_ids: Sequence[int]) -> list[Entry]:
    if not export_ids:
        return []
    rows = opened.execute(select(TakeoutEntry.id, TakeoutEntry.export_id, TakeoutEntry.name, TakeoutEntry.kind, TakeoutEntry.bytes, TakeoutEntry.sha1, TakeoutEntry.is_video,
                                 TakeoutEntry.is_edited, TakeoutEntry.outcome, TakeoutEntry.metadata_pending, TakeoutEntry.sidecar_entry_id, TakeoutEntry.decision_id,
                                 TakeoutEntry.captured_local, TakeoutEntry.duration_ms)
                          .where(TakeoutEntry.export_id.in_(export_ids), TakeoutEntry.kind == "media").order_by(TakeoutEntry.id))
    return [Entry(row.id, row.export_id, row.name, row.kind, row.bytes, row.sha1, row.is_video, row.is_edited, row.outcome, row.metadata_pending, row.sidecar_entry_id,
                  row.decision_id, row.captured_local, row.duration_ms) for row in rows]


def chunks(values: Iterable[str]) -> Iterable[list[str]]:
    listed = sorted(set(values))
    for start in range(0, len(listed), CHUNK):
        yield listed[start:start + CHUNK]


def folder_key(entry: Entry) -> tuple[int, str]:
    return entry.export_id, pairing.folded(str(entry.path.parent))


def live_still_keys(entries: Iterable[Entry]) -> set[tuple[int, str, str]]:
    return {(*folder_key(entry), pairing.folded(entry.path.stem)) for entry in entries if not entry.is_video}


def edited_originals(entries: Iterable[Entry]) -> set[tuple[int, str, str]]:
    found = set()
    for entry in entries:
        if entry.is_edited:
            original = pairing.original_name(Path(entry.path.name))
            if original is not None:
                found.add((*folder_key(entry), pairing.folded(original)))
    return found


def folder_reason(entry: Entry) -> str | None:
    folder = entry.path.parent
    if pairing.special_of(folder) is not None:
        return "trash_or_archive"
    if pairing.album_of(folder) is not None:
        return "album"
    return None


def pending_reviews(opened: Session, decision_ids: Iterable[int]) -> set[int]:
    wanted = sorted(set(decision_ids))
    if not wanted:
        return set()
    return set(opened.scalars(select(ReviewItem.decision_id).where(ReviewItem.decision_id.in_(wanted), ReviewItem.status == "pending")))


def known_decisions(opened: Session, decision_ids: Iterable[int]) -> set[int]:
    wanted = sorted(set(decision_ids))
    return set(opened.scalars(select(DedupeDecision.id).where(DedupeDecision.id.in_(wanted)))) if wanted else set()


def origins(opened: Session, sidecar_ids: Iterable[int]) -> dict[int, str]:
    wanted = sorted(set(sidecar_ids))
    found: dict[int, str] = {}
    for start in range(0, len(wanted), CHUNK):
        for entry_id, raw in opened.execute(select(TakeoutSidecar.entry_id, TakeoutSidecar.text).where(TakeoutSidecar.entry_id.in_(wanted[start:start + CHUNK]))):
            parsed = sidecar.parse(raw)
            found[entry_id] = "unreadable" if parsed is None else parsed.origin
    return found


@dataclass(frozen=True)
class Immich:
    own: dict[str, set[str]]
    others: set[str]
    linked: set[str]
    compound: set[str]
    covered: set[str]


def immich_facts(opened: Session, person: Person, wanted: dict[str, int]) -> Immich:
    own: dict[str, set[str]] = defaultdict(set)
    others: set[str] = set()
    compound: set[str] = set()
    covered: set[str] = set()
    for shas in chunks(wanted):
        for version in opened.scalars(select(ManagedAssetVersion).where(ManagedAssetVersion.sha1.in_(shas))):
            if version.person_id != person.id:
                others.add(version.sha1)
            elif (version.state == "bytes_verified" and version.library_id is None and version.kind == "VIDEO" and version.bytes == wanted[version.sha1]
                  and person.immich_user_id is not None and version.owner_id == person.immich_user_id):
                own[version.sha1].add(version.asset_id)
        compound.update(opened.scalars(select(ManagedCompoundMember.source_sha1).where(ManagedCompoundMember.source_sha1.in_(shas))))
        covered.update(opened.scalars(select(MediaItem.sha1).join(ManagedBackfillItem, ManagedBackfillItem.item_id == MediaItem.id)
                                      .where(MediaItem.sha1.in_(shas), ManagedBackfillItem.motion.is_not(None))))
    assets = sorted({asset for found in own.values() for asset in found})
    linked: set[str] = set()
    for start in range(0, len(assets), CHUNK):
        linked.update(opened.scalars(select(ManagedAssetVersion.linked_video_asset_id).where(ManagedAssetVersion.linked_video_asset_id.in_(assets[start:start + CHUNK]))))
    return Immich(dict(own), others, {sha for sha, found in own.items() if found & linked}, compound, covered)


def rooms(opened: Session, person: Person, account: GoogleAccount, cap_bytes: int) -> tuple[Room, ...]:
    pixels = list(opened.scalars(select(Pixel.id).join(PixelPerson, PixelPerson.pixel_id == Pixel.id)
                                 .where(Pixel.google_account_id == account.id, PixelPerson.person_id == person.id).order_by(Pixel.id)))
    found = []
    for pixel_id in pixels:
        used = opened.scalar(select(func.coalesce(func.sum(PixelCopy.bytes), 0)).where(PixelCopy.pixel_id == pixel_id, PixelCopy.state.in_(("queued", "placed")))) or 0
        found.append(Room(pixel_id, cap_bytes - int(used)))
    return tuple(found)


def first_reason(entry: Entry) -> str | None:
    if entry.path.suffix.lower() not in SUPPORTED_SUFFIXES:
        return "format"
    if entry.bytes < MINIMUM_BYTES:
        return "below_minimum"
    if entry.bytes > GOOGLE_VIDEO_LIMIT_BYTES:
        return "over_google_limit"
    return None


def report_account(opened: Session, person: Person, account: GoogleAccount, cap_bytes: int) -> AccountReport:
    exports = exports_of(opened, person, account)
    imported = [export.id for export in exports if export.status == "imported"]
    found = AccountReport(account.id, rooms(opened, person, account, cap_bytes))
    found.not_imported = opened.scalar(select(func.count(TakeoutEntry.id)).where(TakeoutEntry.export_id.in_([e.id for e in exports if e.status != "imported"]),
                                                                                   TakeoutEntry.kind == "media", TakeoutEntry.is_video)) or 0
    entries = entries_of(opened, imported)
    stills = live_still_keys(entries)
    originals_with_edits = edited_originals(entries)
    by_sha: dict[str, list[Entry]] = defaultdict(list)
    for entry in entries:
        if entry.sha1:
            by_sha[entry.sha1].append(entry)
    videos = [entry for entry in entries if entry.is_video]
    passed: list[Entry] = []
    for entry in videos:
        reason = first_reason(entry)
        if reason is None and (entry.is_edited or (*folder_key(entry), pairing.folded(entry.path.name)) in originals_with_edits):
            reason = "edited"
        if reason is None and (*folder_key(entry), pairing.folded(entry.path.stem)) in stills:
            reason = "live_photo"
        if reason is None:
            reason = folder_reason(entry)
        if reason is None and not entry.sha1:
            reason = "not_settled"
        if reason is None and entry.sha1:
            group = by_sha[entry.sha1]
            reasons = {folder_reason(other) for other in group}
            if "album" in reasons:
                reason = "album"
            elif "trash_or_archive" in reasons:
                reason = "trash_or_archive"
            elif len(group) > 1:
                reason = "ambiguous"
        if reason is None:
            passed.append(entry)
        else:
            found.refused[reason].append(entry.id)
    sidecars = origins(opened, [entry.sidecar_entry_id for entry in passed if entry.sidecar_entry_id is not None])
    decisions = [entry.decision_id for entry in passed if entry.decision_id is not None]
    pending = pending_reviews(opened, decisions)
    decided = known_decisions(opened, decisions)
    immich = immich_facts(opened, person, {entry.sha1: entry.bytes for entry in passed if entry.sha1})
    for entry in passed:
        sha = str(entry.sha1)
        reason = None
        if entry.sidecar_entry_id is None:
            reason = "no_sidecar"
        elif sidecars.get(entry.sidecar_entry_id) not in OWN_UPLOAD_ORIGINS:
            reason = "shared"
        elif (entry.outcome not in SETTLED_OUTCOMES or entry.metadata_pending or entry.decision_id is None
              or entry.decision_id in pending or entry.decision_id not in decided):
            reason = "not_settled"
        elif sha in immich.compound or sha in immich.covered or sha in immich.linked:
            reason = "live_photo"
        elif sha in immich.others:
            reason = "other_person"
        elif len(immich.own.get(sha, set())) > 1:
            reason = "ambiguous"
        elif not immich.own.get(sha):
            reason = "not_in_immich"
        elif not found.pixels:
            reason = "no_pixel"
        if reason is not None:
            found.refused[reason].append(entry.id)
            continue
        fitting = tuple(room.pixel_id for room in found.pixels if room.free_bytes >= entry.bytes)
        if not fitting:
            found.refused["over_pixel_cap"].append(entry.id)
            continue
        found.candidates.append(Candidate(entry.id, entry.bytes, (entry.captured_local or "")[:10] or "date unknown", entry.duration_ms, fitting))
    found.candidates.sort(key=lambda candidate: (-candidate.bytes, candidate.entry_id))
    return found


def report(opened: Session, person: Person, cap_bytes: int, account: GoogleAccount | None = None) -> list[AccountReport]:
    chosen = [account] if account is not None else accounts_of(opened, person)
    return [report_account(opened, person, each, cap_bytes) for each in chosen]


def cap_bytes(cap_gib: int) -> int:
    return cap_gib * GIGABYTE


def gib(count: int) -> str:
    return f"{count / GIGABYTE:.2f} GiB"


def duration(milliseconds: int | None) -> str:
    if milliseconds is None:
        return "length unknown"
    seconds = milliseconds // 1000
    return f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


READ_ONLY_NOTE: Final = ("This report only reads Darkroom's database: it queues, stages, uploads, trashes and deletes nothing, "
                         "in Immich, on a Pixel or in Google Photos, and writes no file and no database row.")
RULE_NOTE: Final = ("A candidate is a standalone video from a finished Takeout of this account, at least 1 GiB and at most 10 GB, with no album, sharing or edit, "
                    "and exactly one verified original of this person in Immich with the same SHA-1 and size.")
OWNER_NOTE: Final = ("Before anything else, the owner confirms in Google One's storage manager that the item counts toward the account's storage, "
                     "and locates the one item in Google Photos by its date, length and size. The re-upload steps are not built yet.")


def lines(person: Person, reports: Sequence[AccountReport], cap_gib: int) -> list[str]:
    out = [f"Video re-upload candidates for {person.slug}", READ_ONLY_NOTE, RULE_NOTE]
    if not reports:
        out.append("No Google account has Takeout exports for this person.")
    for found in reports:
        out.append("")
        pixels = ", ".join(f"Pixel {room.pixel_id} ({gib(max(room.free_bytes, 0))} free of the {cap_gib} GiB cap)" for room in found.pixels) or "no Pixel"
        out.append(f"Account {found.account_id}: {pixels}")
        out.append(f"Candidates, largest first: {len(found.candidates)}")
        for candidate in found.candidates:
            where = ", ".join(f"Pixel {pixel}" for pixel in candidate.pixels)
            out.append(f"  t{candidate.entry_id}  {candidate.taken}  {gib(candidate.bytes)} ({candidate.bytes} bytes)  {duration(candidate.duration_ms)}  fits {where}")
        refused = sum(len(ids) for ids in found.refused.values())
        out.append(f"Not candidates: {refused}")
        for code, text in REASONS.items():
            ids = found.refused.get(code)
            if ids:
                shown = ", ".join(f"t{entry_id}" for entry_id in ids[:SHOWN_POSITIONS])
                more = f" and {len(ids) - SHOWN_POSITIONS} more" if len(ids) > SHOWN_POSITIONS else ""
                out.append(f"  {code} {len(ids)}: {text} ({shown}{more})")
        if found.not_imported:
            out.append(f"Videos in exports not imported yet, not considered: {found.not_imported}")
    out.extend(("", OWNER_NOTE, "t<n> is Darkroom's own Takeout entry number, never a file name."))
    return out

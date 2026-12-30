from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Final, Literal, Protocol

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from darkroom.domain import managed_metadata, media, xmp
from darkroom.domain.ingest import pairing
from darkroom.storage import db
from darkroom.storage.models import ManagedCompound, ManagedCompoundMember, ManagedImportReceipt, TakeoutEntry

Hold = Literal["live_partial", "live_ambiguous", "embedded_motion"]
MemberRole = Literal["live_still", "live_video"]
KIND: Final = "live_photo"
CONFLICT: Final = "compound_conflict"
UNUSABLE: Final = "unusable"
TAKEOUT_LIVE: Final = "takeout-live:"
TAKEOUT_ENTRY: Final = "takeout-entry:"
EMBEDDED_MOTION_TAGS: Final = frozenset({"MotionPhoto", "MicroVideo", "MotionPhotoVideo", "EmbeddedVideoFile", "EmbeddedVideoType"})
COVERED: Final = "covered"
DIFFERS: Final = "differs"
NOT_EXTRACTED: Final = "not_extracted"
MOTIONS: Final = (COVERED, DIFFERS, NOT_EXTRACTED)
REASONS: Final[dict[Hold, str]] = {
    "live_partial": "one half of the Live Photo is not going to Immich, so the other half is kept in the inbox",
    "live_ambiguous": "the Live Photo's halves cannot be told apart, so they are kept in the inbox",
    "embedded_motion": "the still carries its own motion video, which Immich's handling of is not verified, so the Live Photo is kept in the inbox",
}


class Refused(RuntimeError):
    pass


class Member(Protocol):
    @property
    def item(self) -> pairing.TakeoutItem: ...

    @property
    def root(self) -> TakeoutEntry: ...

    @property
    def root_id(self) -> int: ...


class Canonical(Protocol):
    @property
    def report(self) -> pairing.PairingReport: ...

    @property
    def units(self) -> Sequence[Member]: ...

    @property
    def trashed(self) -> Sequence[Member]: ...


@dataclass(frozen=True)
class Pair:
    still: Member
    video: Member

    @property
    def key(self) -> str:
        return f"{TAKEOUT_LIVE}{self.still.root_id}"


@dataclass(frozen=True)
class Grouping:
    pairs: tuple[Pair, ...]
    held: Mapping[int, Hold] = field(default_factory=dict)


@dataclass(frozen=True)
class Planned:
    resource_key: str
    role: MemberRole
    sha1: str
    bytes: int
    intended: managed_metadata.Intended = field(repr=False)


@dataclass(frozen=True)
class Frozen:
    compound_id: int
    hold: str | None
    receipts: Mapping[str, int]


def is_video(member: Member) -> bool:
    return member.item.path.suffix.lower() in media.VIDEO_SUFFIXES


def ambiguous(canon: Canonical) -> set[int]:
    by_copy = {copy: item for item in canon.report.items for copy in item.copies}
    index = pairing.stills_by_stem(by_copy)
    by_path = {unit.item.path: unit for unit in canon.units}
    found: set[int] = set()
    for unit in canon.units:
        if not is_video(unit) or unit.item.live_pair_of is not None:
            continue
        stills = pairing.live_candidates(unit.item, index)
        if len(stills) > 1:
            found |= {unit.root_id, *(by_path[path].root_id for path in stills if path in by_path)}
    return found


def groups(canon: Canonical) -> Grouping:
    by_path = {unit.item.path: unit for unit in canon.units}
    trashed = {unit.root_id for unit in canon.trashed}
    claims: dict[Path, list[Member]] = {}
    for unit in (*canon.units, *canon.trashed):
        if is_video(unit) and unit.item.live_pair_of is not None:
            claims.setdefault(unit.item.live_pair_of, []).append(unit)
    tangled = ambiguous(canon)
    partial: set[int] = set()
    candidates: list[Pair] = []
    for path, videos in sorted(claims.items()):
        still = by_path.get(path)
        alive = [video for video in videos if video.root_id not in trashed]
        if len(videos) > 1:
            tangled |= {video.root_id for video in alive} | ({still.root_id} if still is not None else set())
        elif still is None:
            partial |= {video.root_id for video in alive}
        elif not alive:
            partial.add(still.root_id)
        else:
            candidates.append(Pair(still, alive[0]))
    pairs = []
    for pair in candidates:
        if {pair.still.root_id, pair.video.root_id} & tangled:
            tangled |= {pair.still.root_id, pair.video.root_id}
        else:
            pairs.append(pair)
    held: dict[int, Hold] = {root: "live_partial" for root in partial - tangled}
    held |= {root: "live_ambiguous" for root in tangled}
    return Grouping(tuple(sorted(pairs, key=lambda pair: pair.still.root_id)), held)


def embedded_motion(tags: Mapping[str, object]) -> bool:
    for key, value in tags.items():
        group, _, name = key.rpartition(":")
        if group == "Trailer" or (name in EMBEDDED_MOTION_TAGS and value not in (None, 0, "0", "", False)):
            return True
    return False


def motion(embedded: tuple[str, int] | None, video: tuple[str | None, int]) -> str:
    if embedded is None:
        return NOT_EXTRACTED
    return COVERED if embedded == video else DIFFERS


def takeout_key(entry: TakeoutEntry) -> str:
    return f"{TAKEOUT_ENTRY}{entry.id}"


def planned(member: Member, role: MemberRole, tags: dict[str, object] | None, sidecar: str | None, borrowed: bool) -> Planned | None:
    if tags is None or "Error" in tags or member.root.sha1 is None:
        return None
    kind: managed_metadata.Kind = "VIDEO" if is_video(member) else "IMAGE"
    intended = managed_metadata.intend(tags, xmp.GoogleMetadata.of(sidecar), kind, role, corrects=not borrowed, name=Path(member.root.name).name)
    return Planned(takeout_key(member.root), role, member.root.sha1, member.root.bytes, intended)


def checked(members: Sequence[Planned]) -> tuple[Planned, Planned]:
    by_role = {member.role: member for member in members}
    if len(members) != 2 or set(by_role) != {"live_still", "live_video"} or len({member.resource_key for member in members}) != 2:
        raise Refused("a Live Photo is exactly one still and one video")
    still, video = by_role["live_still"], by_role["live_video"]
    for member, kind in ((still, "IMAGE"), (video, "VIDEO")):
        if member.intended.role != member.role or member.intended.kind != kind or len(member.sha1) != 40 or member.bytes <= 0 or not member.resource_key:
            raise Refused("a half of the Live Photo does not match its role")
    return still, video


def frozen(opened: Session, compound: ManagedCompound) -> Frozen:
    member = ManagedCompoundMember
    keys = list(opened.execute(select(member.resource_key).where(member.compound_id == compound.id)).scalars())
    receipt = ManagedImportReceipt
    found = opened.execute(select(receipt.resource_key, receipt.id).where(receipt.intent_id == compound.intent_id, receipt.compound_key == compound.compound_key,
                                                                          receipt.resource_key.in_(keys))).all()
    return Frozen(compound.id, compound.hold, {key: receipt_id for key, receipt_id in found})


def freeze(opened: Session, intent_id: int, compound_key: str, members: Sequence[Planned], now: float, wanted: Callable[[], bool]) -> Frozen:
    db.write_lock(opened)
    try:
        result = freeze_locked(opened, intent_id, compound_key, members, now, wanted)
    except Refused:
        opened.rollback()
        raise
    opened.commit()
    return result


def zoned_like_still(still: Planned, video: Planned) -> Planned:
    offset = still.intended.offset
    if still.intended.hold is not None or offset is None:
        return video
    return replace(video, intended=managed_metadata.at_offset(video.intended, offset))


def held_before(still: Planned, video: Planned) -> str | None:
    return next((half.intended.hold for half in (still, video) if half.intended.hold in managed_metadata.HELD_BEFORE_UPLOAD), None)


def freeze_locked(opened: Session, intent_id: int, compound_key: str, members: Sequence[Planned], now: float, wanted: Callable[[], bool]) -> Frozen:
    still, video = checked(members)
    video = zoned_like_still(still, video)
    if not compound_key:
        raise Refused("a Live Photo needs a compound key")
    existing = opened.execute(select(ManagedCompound).where(ManagedCompound.intent_id == intent_id, ManagedCompound.compound_key == compound_key)
                              .execution_options(populate_existing=True)).scalar_one_or_none()
    if existing is not None:
        return frozen(opened, existing)
    keys = [still.resource_key, video.resource_key]
    receipt, member = ManagedImportReceipt, ManagedCompoundMember
    taken = opened.execute(select(receipt.id).where(receipt.intent_id == intent_id, or_(receipt.resource_key.in_(keys), receipt.compound_key.in_([*keys, compound_key])))
                           .limit(1)).first()
    named = opened.execute(select(member.id).where(member.intent_id == intent_id, member.resource_key.in_(keys)).limit(1)).first()
    if taken is not None or named is not None:
        raise Refused("a half of the Live Photo already has a receipt or belongs to another compound")
    if not wanted():
        raise Refused("a half of the Live Photo is no longer wanted")
    compound = ManagedCompound(intent_id=intent_id, compound_key=compound_key, kind=KIND, hold=held_before(still, video), frozen_at=now)
    opened.add(compound)
    opened.flush()
    for half in (still, video):
        opened.add(ManagedCompoundMember(compound_id=compound.id, intent_id=intent_id, resource_key=half.resource_key, role=half.role, source_sha1=half.sha1,
                                         expected_bytes=half.bytes))
        opened.add(ManagedImportReceipt(intent_id=intent_id, resource_key=half.resource_key, compound_key=compound_key, source_sha1=half.sha1,
                                        expected_bytes=half.bytes, expected_metadata=managed_metadata.snapshot(half.intended), updated_at=now))
    opened.flush()
    return frozen(opened, compound)


def freeze_again(opened: Session, compound_id: int, members: Sequence[Planned], now: float, unsent: Callable[[], bool]) -> Frozen:
    still, video = checked(members)
    video = zoned_like_still(still, video)
    db.write_lock(opened)
    compound = opened.get(ManagedCompound, compound_id, populate_existing=True)
    if compound is None or compound.hold is not None or compound.committed_at is not None or not unsent():
        opened.rollback()
        raise Refused("the frozen Live Photo is held, was sent, or its owner chose no other files for it")
    member, receipt = ManagedCompoundMember, ManagedImportReceipt
    written = []
    for half in (still, video):
        written.append(opened.connection().execute(update(member).where(member.compound_id == compound.id, member.resource_key == half.resource_key, member.role == half.role)
                                                   .values(source_sha1=half.sha1, expected_bytes=half.bytes)).rowcount)
        written.append(opened.connection().execute(update(receipt).where(
            receipt.intent_id == compound.intent_id, receipt.compound_key == compound.compound_key, receipt.resource_key == half.resource_key, receipt.state == "prepared",
            receipt.send_attempts == 0, receipt.send_lease_until.is_(None), receipt.asset_id.is_(None)).values(
                source_sha1=half.sha1, expected_bytes=half.bytes, expected_metadata=managed_metadata.snapshot(half.intended), metadata_hold=None, hold_facts=None,
                updated_at=now)).rowcount)
    if written != [1, 1, 1, 1]:
        opened.rollback()
        raise Refused("the frozen Live Photo's rows are not one unsent still and one unsent video")
    compound.hold, compound.frozen_at = held_before(still, video), now
    opened.flush()
    result = frozen(opened, compound)
    opened.commit()
    return result


def settled(opened: Session, intent_id: int, compound_key: str) -> ManagedCompound | None:
    query = select(ManagedCompound).where(ManagedCompound.intent_id == intent_id, ManagedCompound.compound_key == compound_key)
    found = opened.execute(query.execution_options(populate_existing=True)).scalar_one_or_none()
    if found is not None:
        opened.expunge(found)
    opened.commit()
    return found


def set_hold(opened: Session, intent_id: int, compound_key: str, reason: str) -> None:
    opened.commit()
    db.write_lock(opened)
    opened.connection().execute(update(ManagedCompound).where(ManagedCompound.intent_id == intent_id, ManagedCompound.compound_key == compound_key,
                                                              ManagedCompound.committed_at.is_(None), ManagedCompound.hold.is_(None)).values(hold=reason))
    opened.commit()


def release_conflict(opened: Session, compound_id: int) -> bool:
    done = opened.execute(update(ManagedCompound).where(ManagedCompound.id == compound_id, ManagedCompound.hold == CONFLICT, ManagedCompound.committed_at.is_(None))
                          .values(hold=None).execution_options(synchronize_session=False))
    return bool(getattr(done, "rowcount", 0))

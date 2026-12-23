from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from darkroom.domain.ingest import pairing
from darkroom.storage.models import DedupeDecision, Export, ManagedCompound, ManagedCompoundMember, ManagedImportIntent, TakeoutEntry

LIVE_KEY: Final = "backfill-live:"
MEDIA_KEY: Final = "media-item:"
SEVERAL_STILLS: Final = "several_stills"
SEVERAL_VIDEOS: Final = "several_videos"
CONFLICTING_PAIRS: Final = "conflicting_pairs"
OTHER_HALF_NOT_A_SOURCE: Final = "other_half_not_a_source"
ROWS: Final = 1000


@dataclass(frozen=True)
class Pair:
    still: int
    video: int
    export: int

    @property
    def key(self) -> str:
        return f"{LIVE_KEY}{self.still}"

    @property
    def items(self) -> tuple[int, int]:
        return self.still, self.video


@dataclass(frozen=True)
class Groups:
    pairs: dict[int, Pair]
    holds: dict[int, str]
    causes: dict[int, str] = field(default_factory=dict)


def item_id(key: str) -> int | None:
    value = key.removeprefix(MEDIA_KEY)
    return int(value) if value != key and value.isascii() and value.isdecimal() and len(value) < 20 else None


def frozen(opened: Session, person_id: int, owner_id: str, wanted: Collection[int]) -> Groups:
    member, compound, intent = ManagedCompoundMember, ManagedCompound, ManagedImportIntent
    pending = select(member.compound_id).join(intent, intent.id == member.intent_id).where(
        intent.kind == "backfill", intent.person_id == person_id, intent.owner_id == owner_id,
        member.resource_key.in_([f"{MEDIA_KEY}{item}" for item in wanted]))
    rows = opened.execute(select(member.compound_id, member.resource_key, member.role, intent.export_id)
                          .join(compound, compound.id == member.compound_id).join(intent, intent.id == compound.intent_id)
                          .where(compound.compound_key.startswith(LIVE_KEY), compound.id.in_(pending))).all()
    found: dict[tuple[int, int], dict[str, int]] = defaultdict(dict)
    holds: dict[int, str] = {}
    for compound_id, resource, role, export_id in rows:
        item = item_id(resource)
        if item is not None:
            holds[item] = "live_photo"
            if export_id is not None:
                found[(compound_id, export_id)][role] = item
    pairs = {}
    for (_, export_id), members in found.items():
        if set(members) == {"live_still", "live_video"}:
            pair = Pair(members["live_still"], members["live_video"], export_id)
            pairs.update(dict.fromkeys(pair.items, pair))
    return Groups(pairs, holds)


def recorded(opened: Session, person_id: int, candidates: Collection[int], sources: Collection[int], export_id: int | None = None) -> Groups:
    decision = DedupeDecision
    eligible = (select(decision.export_id).where(decision.takeout_item_id.in_(candidates), decision.person_id == person_id)
                if export_id is None else [export_id])
    finished = select(Export.id).where(Export.id.in_(eligible), Export.status == "imported")
    decisions: dict[int, dict[str, int | None]] = defaultdict(dict)
    rows = (select(decision.export_id, decision.source_path, decision.takeout_item_id, decision.person_id, decision.reversed_at)
            .where(decision.export_id.in_(finished), decision.source_path.is_not(None)))
    for owner, source, item, decided_for, reversed_at in opened.execute(rows.execution_options(yield_per=ROWS)):
        decisions[owner][str(source)] = item if reversed_at is None and decided_for == person_id and item in sources else None
    names: dict[int, set[str]] = defaultdict(set)
    ledger = select(TakeoutEntry.export_id, TakeoutEntry.name).where(TakeoutEntry.export_id.in_(finished), TakeoutEntry.kind == "media")
    for owner, name in opened.execute(ledger.execution_options(yield_per=ROWS)):
        if owner in decisions and name not in decisions[owner]:
            names[owner].add(name)
    proposals: dict[int, set[Pair]] = defaultdict(set)
    holds: dict[int, str] = {}
    causes: dict[int, str] = {}

    def hold(items: Collection[int], reason: str, cause: str, replace: bool = True) -> None:
        for item in items:
            if replace or item not in holds:
                holds[item], causes[item] = reason, cause

    for export in sorted(decisions):
        entries = decisions.pop(export)
        groups = {video: stills for video, stills in pairing.live_groups([*entries, *names.pop(export, ())]).items()
                  if pairing.special_of(video.parent) != "trash"}
        halves = {path for video, stills in groups.items() for path in (video, *stills)}
        decided = {path: item for name, item in entries.items() if (path := Path(name)) in halves}
        roles = {path: item for path, item in decided.items() if item is not None}
        claims: dict[Path, list[Path]] = defaultdict(list)
        for path, stills in groups.items():
            if len(stills) > 1:
                hold([item for ambiguous in (*stills, path) if (item := roles.get(ambiguous)) is not None], "live_ambiguous", SEVERAL_STILLS)
            for still in stills:
                claims[still].append(path)
        for still, videos in claims.items():
            ids = [roles[path] for path in (still, *videos) if path in roles]
            if len(videos) != 1:
                hold(ids, "live_ambiguous", SEVERAL_VIDEOS)
            elif len(ids) == 2:
                still_id, video_id = roles[still], roles[videos[0]]
                if still_id != video_id:
                    pair = Pair(still_id, video_id, export)
                    for item in pair.items:
                        proposals[item].add(pair)
            elif still in decided and videos[0] in decided:
                hold(ids, "live_partial", OTHER_HALF_NOT_A_SOURCE, replace=False)
    result = {}
    for item, possibilities in proposals.items():
        if len({pair.items for pair in possibilities}) != 1:
            hold([item], "live_ambiguous", CONFLICTING_PAIRS)
    for item, possibilities in proposals.items():
        pair = min(possibilities, key=lambda candidate: candidate.export)
        if any(holds.get(half) == "live_ambiguous" for half in pair.items):
            continue
        result[item] = pair
    return Groups(result, holds, causes)

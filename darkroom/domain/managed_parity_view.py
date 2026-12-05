from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlencode

from sqlalchemy import String, literal, or_, select
from sqlalchemy import cast as sql_cast
from sqlalchemy.orm import Session

from darkroom.domain import backfill, exceptions, holds, managed_parity, managed_parity_command
from darkroom.providers import immich
from darkroom.storage.models import DedupeDecision, ManagedBackfillItem, ManagedHoldResolution, ManagedImportIntent, ManagedImportReceipt, Person, ReviewItem

WEB_LIMIT: Final = 200
TTL_SECONDS: Final = 60.0
UNKNOWN: Final = "Held for a reason this version of Darkroom does not know"
EXCEPTIONS: Final = "Exceptions"
EXPORTS_PAGE: Final = ("/exports", "Exports")

MISMATCH_TEXT: Final[dict[str, str]] = {
    "not_verified": "Darkroom recorded the photo but never confirmed it in Immich",
    "gone": "Immich has no such photo that you can read",
    "trashed": "The photo is in Immich's trash",
    "offline": "Immich shows the photo as offline",
    "external": "The photo is in an external library, not in Immich's own storage",
    "other_owner": "The photo belongs to another Immich user",
    "unavailable": "Immich shows the photo as unavailable",
    "unreadable": "Immich's answer for the photo could not be understood",
    "checksum_differs": "Immich holds a different file than the one Darkroom sent",
    "read_back_differs": "The file read back from Immich is not the one Darkroom sent",
    "type_differs": "Immich holds the photo as another kind of file than recorded",
    "receipt_differs": "Darkroom's own records of the photo disagree with each other",
    "no_origin": "Darkroom cannot say where the photo in Immich came from",
    "link_broken": "A Live Photo's still is not linked to its video in Immich",
    "compound_differs": "A Live Photo's records are not exactly its still and its video",
}
EXCEPTION_TITLE: Final[dict[str, str]] = {
    "backfill": "Older photos not matched to Immich",
    "holds": "Decisions waiting to be applied",
    "in progress": "Still being sent",
    "pending enrichment": "Immich's copy lacks details",
    "held": "Held photos",
    "compounds": "Live Photos",
    "review": "Waiting in Review",
    "exports": "Google exports",
    "unmapped": "Not matched to Immich yet",
}
HELD_TEXT: Final[dict[str, str]] = {
    "unknown_offset": "The time zone is not known, so the photo waits for you",
    "no_instant": "Nothing says when the photo was taken, so it waits for you",
    "unwritable": "Google's description cannot be written into the file, so nothing was sent",
    "mismatch": "Immich shows different details than Darkroom sent",
    "not_enriched": "Immich already had the photo and its copy lacks something Google knows",
    "not_linked": "A Live Photo's still is not linked to its video",
    "not_extracted": "Immich has not read the photo's details yet",
    "not_settled": "Immich's details for the photo did not match for a day",
    "unusable": "Immich's copy is in the trash, offline, in an external library or someone else's",
}
CODE_TEXT: Final[dict[str, str]] = {
    "same_shot": "Held by an earlier version as a same shot; it now uploads like any other photo, so the next run sends it",
    "resolution_recorded": "You decided a held photo's details, and the decision is not applied yet",
    "pending_enrichment": HELD_TEXT["not_enriched"],
    "compound_open": "A Live Photo is waiting to be sent as one",
    "in_progress": "Not sent yet: the import is still running or waiting for Immich",
    "review_pending": "A photo is waiting in Review, so it is not in Immich yet",
    "export_unfinished": "A Google export is not finished importing, so its photos may not be in Immich",
    "entry_unsettled": "A photo of a Google export failed or is still waiting, so it is not in Immich",
    "no_receipt": "A photo was held before sending and exists only in the inbox",
    "unmapped_unhashed": "A file has not been read yet, so Darkroom cannot say whether Immich has it",
    "unmapped_google_only": "A photo only in Google's copy has no match in Immich yet",
    "unmapped_phone": "A phone original has no match in Immich yet",
    "missing": "The file is no longer in the person's folder",
    "changed": "The file is not the one Darkroom recorded",
    "unreadable": "The file's details could not be read",
    "name_refused": "Immich does not take a file with this name",
    "live_photo": "A Live Photo whose video cannot be found from Google's records",
    "live_partial": "One half of a Live Photo is missing or already used by another photo",
    "live_ambiguous": "A Live Photo's records do not point to exactly one still and one video",
    "embedded_motion": "Held by an earlier version because the photo contains its own motion video, and the next run sends it",
    "compound_conflict": "Immich already holds conflicting parts of a Live Photo",
    "no_gps": "Skipped earlier because it has no location, and the next run sends it",
    "unusable_recheck": "Found unusable by an earlier version, and the next run checks whether it is only in Immich's trash",
    "pending": "Immich could not be reached or has not finished, and Darkroom tries again",
    "not_in_immich": "A phone original is not recorded as stored in Immich",
    "no_source_account": "Sent, but its Google account is not known, so it never goes to a Pixel",
    "pixel_refused": "Matched, but its Pixel copies could not be moved to Immich's file",
    **HELD_TEXT,
}
GROUP_CODE_TEXT: Final[dict[tuple[str, str], str]] = {
    ("backfill", "export_unfinished"): "Its Google export failed or expired before it was imported",
    ("backfill", "same_shot"): "Held by an earlier version as a same shot; the next run uploads it like any other photo",
}
ELSEWHERE: Final[dict[tuple[str, str], tuple[str, str]]] = {("exports", "export_unfinished"): EXPORTS_PAGE, ("exports", "entry_unsettled"): EXPORTS_PAGE}
TYPE_OF: Final[dict[tuple[str, str], str]] = {("review", "review_pending"): exceptions.POSSIBLE_DUPLICATE, ("pending enrichment", "pending_enrichment"): "not_enriched",
                                              **{("held", hold): hold for hold in holds.ACTIONS},
                                              **{("backfill", reason): exceptions.BACKFILL + reason for reason in backfill.REASONS}}
IN_FLIGHT: Final = ("holds", "resolution_recorded")


Key = tuple[int, str, str]


Spot = tuple[str, str, str | None]


@dataclass(frozen=True)
class Tabs:
    spots: dict[tuple[str, str], tuple[Spot, ...]]


def key_of(person: Person) -> Key:
    return person.id, str(person.immich_user_id), person.immich_api_key_sealed or ""


@dataclass(frozen=True)
class Link:
    path: str
    label: str


@dataclass(frozen=True)
class Line:
    code: str
    text: str
    count: int
    link: Link | None = None


@dataclass(frozen=True)
class Section:
    group: str
    title: str
    count: int
    lines: tuple[Line, ...]


@dataclass(frozen=True)
class View:
    receipts: int
    versions: int
    compounds: int
    backfill_on: bool
    imports_state: str
    checked: int
    at_parity: int
    capped: bool
    stopped: bool
    mismatch_total: int
    mismatches: tuple[Line, ...]
    exception_total: int
    sections: tuple[Section, ...]
    checked_at: float


def describe(group: str, code: str) -> str:
    base = code.split(":", 1)[0]
    if base == "compound_held":
        return f"A Live Photo is held: {describe('backfill', code.split(':', 1)[1]).lower()}" if ":" in code else "A Live Photo is held"
    return GROUP_CODE_TEXT.get((group, code)) or CODE_TEXT.get(code) or UNKNOWN


def exceptions_path(state: str, kind: str | None, person_id: int | None, source: str | None = None) -> str:
    query = urlencode([(key, value) for key, value in (("state", None if state == "needs_you" else state), ("type", kind),
                                                       ("person", None if person_id is None else str(person_id)), ("source", source)) if value is not None])
    return f"/exceptions?{query}" if query else "/exceptions"


def tabs_of(opened: Session, person_id: int) -> Tabs:
    items = exceptions.everything()
    where = {(str(kind), int(number)): (str(state), str(found), None if source is None else str(source))
             for kind, number, state, found, source in opened.execute(select(items.c.kind, items.c.id, items.c.state, items.c.type, items.c.source)
                                                                     .where(items.c.person_id == person_id, items.c.id.is_not(None)))}
    photos: dict[tuple[str, str], set[tuple[str, int]]] = {}
    for key, photo in photos_of(opened, person_id):
        photos.setdefault(key, set()).add(photo)
    return Tabs({key: tuple(sorted({where[photo] for photo in found if photo in where}, key=str)) for key, found in photos.items()})


def photos_of(opened: Session, person_id: int) -> list[tuple[tuple[str, str], tuple[str, int]]]:
    row, receipt, intent = ManagedBackfillItem, ManagedImportReceipt, ManagedImportIntent
    item_id = sql_cast(row.item_id, String)
    keys = (literal(holds.BACKFILL_SINGLE, String) + item_id, literal(holds.BACKFILL_HALF, String) + item_id)
    found: list[tuple[tuple[str, str], tuple[str, int]]] = []
    found += [(("backfill", str(reason)), ("backfill", number))
              for number, reason in opened.execute(select(row.id, row.reason).where(row.person_id == person_id, row.reason.is_not(None)))]
    found += [(("backfill", str(reason)), ("hold", number))
              for reason, number in opened.execute(select(row.reason, receipt.id).join(receipt, or_(receipt.id == row.receipt_id, receipt.resource_key.in_(keys)))
                                                   .where(row.person_id == person_id, row.reason.is_not(None)))]
    found += [(("pending enrichment", "pending_enrichment") if hold == "not_enriched" else ("held", str(hold)), ("hold", number))
              for number, hold in opened.execute(select(receipt.id, receipt.metadata_hold).join(intent, intent.id == receipt.intent_id)
                                                 .where(intent.person_id == person_id, intent.kind == "import", receipt.state != managed_parity.RECEIPT_COMMITTED,
                                                        receipt.metadata_hold.is_not(None), managed_parity.not_declined()))]
    found += [(IN_FLIGHT, ("hold", number))
              for number in opened.scalars(select(ManagedHoldResolution.receipt_id).join(receipt, receipt.id == ManagedHoldResolution.receipt_id)
                                           .join(intent, intent.id == receipt.intent_id).where(intent.person_id == person_id, ManagedHoldResolution.state == "recorded"))]
    found += [(("review", "review_pending"), ("review", number))
              for number in opened.scalars(select(ReviewItem.id).join(DedupeDecision, DedupeDecision.id == ReviewItem.decision_id)
                                           .where(DedupeDecision.person_id == person_id, ReviewItem.status == "pending"))]
    return found


def narrowest(spots: tuple[Spot, ...], person_id: int | None) -> Link:
    state = next(state for state in exceptions.STATES if any(spot[0] == state for spot in spots))
    here = [spot for spot in spots if spot[0] == state]
    kinds, sources = {spot[1] for spot in here}, {spot[2] for spot in here}
    return Link(exceptions_path(state, kinds.pop() if len(kinds) == 1 else None, person_id, sources.pop() if len(sources) == 1 else None), EXCEPTIONS)


def link_of(group: str, code: str, person_id: int | None = None, tabs: Tabs | None = None) -> Link | None:
    if (group, code) in ELSEWHERE:
        return Link(*ELSEWHERE[(group, code)])
    if tabs is not None:
        spots = tabs.spots.get((group, code), ())
        return narrowest(spots, person_id) if spots else None
    if (group, code) == IN_FLIGHT:
        return Link(exceptions_path("on_it", None, person_id), EXCEPTIONS)
    kind = TYPE_OF.get((group, code))
    return None if kind is None else Link(exceptions_path("needs_you", kind, person_id), EXCEPTIONS)


def build(found: managed_parity_command.Facts, at: float, person_id: int | None = None, tabs: Tabs | None = None) -> View:
    report = found.report
    mismatches = tuple(Line(code, MISMATCH_TEXT.get(code, UNKNOWN), count) for code, count in sorted(report.mismatches.items()))
    grouped: dict[str, list[Line]] = {}
    for row in found.listed:
        grouped.setdefault(row.group, []).append(Line(row.code, describe(row.group, row.code), row.count, link_of(row.group, row.code, person_id, tabs)))
    sections = tuple(Section(group, EXCEPTION_TITLE.get(group, group), sum(line.count for line in lines), tuple(lines)) for group, lines in grouped.items())
    return View(found.receipts, found.versions, found.compounds, found.backfill_on, found.imports_state, sum(report.checked.values()), sum(report.verified.values()),
                report.capped is not None, report.stopped is not None, len(report.bad), mismatches, found.left() if found.waiting is None else found.waiting, sections, at)


class Cache:
    def __init__(self, ttl: float = TTL_SECONDS) -> None:
        self.ttl = ttl
        self.guard = threading.Lock()
        self.held: dict[Key, View] = {}
        self.running: dict[Key, threading.Lock] = {}

    def clear(self) -> None:
        with self.guard:
            self.held.clear()
            self.running.clear()

    def fresh(self, key: Key, at: float) -> View | None:
        with self.guard:
            found = self.held.get(key)
        return found if found is not None and 0 <= at - found.checked_at < self.ttl else None

    def get(self, key: Key, at: float, compute: Callable[[], View]) -> View:
        found = self.fresh(key, at)
        if found is not None:
            return found
        with self.guard:
            turn = self.running.setdefault(key, threading.Lock())
        with turn:
            found = self.fresh(key, at)
            if found is not None:
                return found
            made = compute()
            if not made.stopped:
                with self.guard:
                    self.held = {other: view for other, view in self.held.items() if 0 <= at - view.checked_at < self.ttl}
                    self.held[key] = made
            return made


def web_facts(opened: Session, person: Person, reader: immich.ManagedReader) -> managed_parity_command.Facts:
    return managed_parity_command.facts(opened, person, reader, None, WEB_LIMIT, False, True)

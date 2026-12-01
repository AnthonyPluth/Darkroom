from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

from sqlalchemy.orm import Session

from darkroom.domain import managed_parity_command
from darkroom.providers import immich
from darkroom.storage.models import Person

WEB_LIMIT: Final = 200
TTL_SECONDS: Final = 60.0
UNKNOWN: Final = "Held for a reason this version of Darkroom does not know"
SAME_SHOT_PAGE: Final = ("/same-shot", "Same-shot photos")
REVIEW_PAGE: Final = ("/review", "Review")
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
    "same-shot": "Same shot as a photo Immich already has",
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
    "same_shot": "Looks like a photo Immich already has, with a different file, so nothing was sent",
    "same_shot_edited": "An edited copy of a shot Immich already has, so nothing was sent",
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
    "embedded_motion": "The photo already contains its own motion video",
    "compound_conflict": "Immich already holds conflicting parts of a Live Photo",
    "no_gps": "Skipped earlier because it has no location, and the next run sends it",
    "pending": "Immich could not be reached or has not finished, and Darkroom tries again",
    "not_in_immich": "A phone original is not recorded as stored in Immich",
    "no_source_account": "Sent, but its Google account is not known, so it never goes to a Pixel",
    "pixel_refused": "Matched, but its Pixel copies could not be moved to Immich's file",
    **HELD_TEXT,
}
GROUP_CODE_TEXT: Final[dict[tuple[str, str], str]] = {
    ("backfill", "export_unfinished"): "Its Google export failed or expired before it was imported",
    ("backfill", "same_shot"): "Looks like a photo Immich already has, with a different file, so nothing was uploaded",
    ("same-shot", "same_shot"): "The same shot as a photo Immich already has, with a different file",
    ("same-shot", "same_shot_edited"): "An edited copy of a shot Immich already has",
}
LINKS: Final[dict[str, tuple[str, str]]] = {
    "same_shot": SAME_SHOT_PAGE,
    "same_shot_edited": SAME_SHOT_PAGE,
    "resolution_recorded": REVIEW_PAGE,
    "review_pending": REVIEW_PAGE,
    "export_unfinished": EXPORTS_PAGE,
    "entry_unsettled": EXPORTS_PAGE,
    **{code: REVIEW_PAGE for code in ("unknown_offset", "no_instant", "unwritable", "not_enriched", "pending_enrichment", "not_settled", "unusable")},
}


Key = tuple[int, str, str]


def key_of(person: Person) -> Key:
    sealed = person.immich_api_key_sealed or ""
    return person.id, str(person.immich_user_id), hashlib.sha256(sealed.encode()).hexdigest()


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


def link_of(code: str) -> Link | None:
    found = LINKS.get(code.split(":", 1)[0] if code.startswith("compound_held") else code)
    return None if found is None else Link(*found)


def build(found: managed_parity_command.Facts, at: float) -> View:
    report = found.report
    mismatches = tuple(Line(code, MISMATCH_TEXT.get(code, UNKNOWN), count) for code, count in sorted(report.mismatches.items()))
    grouped: dict[str, list[Line]] = {}
    for row in found.listed:
        grouped.setdefault(row.group, []).append(Line(row.code, describe(row.group, row.code), row.count, link_of(row.code)))
    sections = tuple(Section(group, EXCEPTION_TITLE.get(group, group), sum(line.count for line in lines), tuple(lines)) for group, lines in grouped.items())
    return View(found.receipts, found.versions, found.compounds, found.backfill_on, found.imports_state, sum(report.checked.values()), sum(report.verified.values()),
                report.capped is not None, report.stopped is not None, len(report.bad), mismatches, found.left(), sections, at)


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
    return managed_parity_command.facts(opened, person, reader, None, WEB_LIMIT, False)

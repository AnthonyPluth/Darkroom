from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from darkroom import config
from darkroom.domain import immich_reconcile, managed_backfill_command, managed_parity, managed_switch
from darkroom.providers import immich
from darkroom.storage.models import ManagedAssetVersion, ManagedCompound, ManagedImportIntent, ManagedImportReceipt, Person

COMPLETE: Final = 0
NOT_COMPLETE: Final = 1
NOT_RUN: Final = 2
PARTIAL: Final = 3
NO_KEY: Final = "this person has no Immich user and key saved, so nothing can be compared with Immich"
REFUSED: Final = "Immich did not accept this person's user and key: {reason}; nothing was compared"
BAD_AFTER: Final = "--after must be r, v or c and a number, as a previous run printed it"
STOPPED: Final = "Immich stopped answering; nothing after this point was compared. Run again with --after {token}"
PARTIAL_NOTE: Final = "This run started after {token}, so it covers only part of the library and is not parity."
BYTES_NOTE: Final = "Read-back: every verified asset's original was downloaded again and its SHA-1 and size compared; nothing was stored."
READ_ONLY_NOTE: Final = "This command only reads: it uploads, trashes, updates and deletes nothing in Immich and writes no file and no database row."
UNITS: Final = (("r", "Committed receipts (sent or mapped by an import or the backfill)"), ("v", "Other mapped versions (phone originals and owner decisions)"),
                ("c", "Live Photo compounds"))


@dataclass(frozen=True)
class Refusal:
    code: str
    text: str
    failure: immich.ImmichFailed | None = None


@dataclass(frozen=True)
class Outcome:
    code: int
    lines: tuple[str, ...]
    refused: bool = False


@dataclass(frozen=True)
class Facts:
    backfill_on: bool
    imports_state: str
    report: managed_parity.Report
    listed: tuple[managed_parity.Listed, ...]
    started_after: managed_parity.Cursor | None
    versions: int
    receipts: int
    compounds: int
    waiting: int | None = None

    def mismatched(self) -> int:
        return sum(self.report.mismatches.values())

    def left(self) -> int:
        return sum(row.count for row in self.listed)

    def complete(self) -> bool:
        return (self.started_after is None and self.report.stopped is None and self.report.capped is None and self.report.read_back and not self.mismatched()
                and not self.left())


def counts(opened: Session, person: Person) -> tuple[int, int, int]:
    versions = opened.scalar(select(func.count(ManagedAssetVersion.id)).where(ManagedAssetVersion.person_id == person.id)) or 0
    receipts = opened.scalar(select(func.count(ManagedImportReceipt.id)).join(ManagedImportIntent, ManagedImportIntent.id == ManagedImportReceipt.intent_id)
                             .where(ManagedImportIntent.person_id == person.id)) or 0
    compounds = opened.scalar(select(func.count(ManagedCompound.id)).join(ManagedImportIntent, ManagedImportIntent.id == ManagedCompound.intent_id)
                              .where(ManagedImportIntent.person_id == person.id)) or 0
    return versions, receipts, compounds


def reader_for(settings: config.Settings, person: Person, client: immich.Client | None = None) -> immich.ManagedReader:
    key = immich_reconcile.person_key(settings, person)
    return immich.ManagedReader(client or immich.Client.at(settings), key, str(person.immich_user_id), access="read_or_import")


def open_reader(settings: config.Settings, person: Person, client: immich.Client | None = None) -> immich.ManagedReader | Refusal:
    if not immich.is_canonical_id(person.immich_user_id) or not managed_switch.has_key(person):
        return Refusal("no_key", NO_KEY)
    try:
        reader = reader_for(settings, person, client)
        reader.check_access()
    except (immich_reconcile.NotReady, immich.ImmichFailed) as refusal:
        return Refusal("refused", REFUSED.format(reason=refusal), refusal if isinstance(refusal, immich.ImmichFailed) else None)
    return reader


def facts(opened: Session, person: Person, reader: immich.ManagedReader, started_after: managed_parity.Cursor | None = None, limit: int | None = None,
          read_back: bool = True, distinct: bool = False) -> Facts:
    report = managed_parity.run(opened, person, reader, started_after, read_back, limit)
    rows = managed_parity.listed(opened, person)
    versions, receipts, compounds = counts(opened, person)
    return Facts(managed_backfill_command.is_on(person), managed_backfill_command.imports_state(person), report, rows, started_after, versions, receipts, compounds,
                 managed_parity.waiting_photos(opened, person, rows) if distinct else None)


def compare(opened: Session, settings: config.Settings, person: Person, after: str | None = None, client: immich.Client | None = None) -> Outcome:
    cursor = None
    if after is not None:
        cursor = managed_parity.Cursor.parse(after)
        if cursor is None:
            return Outcome(NOT_RUN, (f"{person.slug}: {BAD_AFTER}",), True)
    reader = open_reader(settings, person, client)
    if isinstance(reader, Refusal):
        return Outcome(NOT_RUN, (f"{person.slug}: {reader.text}",), True)
    found = facts(opened, person, reader, cursor)
    return Outcome(code_of(found), tuple(status_lines(person, found)))


def code_of(found: Facts) -> int:
    if found.report.stopped is not None:
        return NOT_RUN
    if found.started_after is not None or found.report.capped is not None:
        return PARTIAL
    return COMPLETE if found.complete() else NOT_COMPLETE


def status_lines(person: Person, found: Facts) -> list[str]:
    report = found.report
    lines = [f"{person.slug}: Immich parity report",
             f"Backfill: {'on' if found.backfill_on else 'off'}; Immich-managed imports: {found.imports_state}",
             f"Recorded: {found.receipts} receipts, {found.versions} versions, {found.compounds} compounds"]
    if found.started_after is not None:
        lines.append(PARTIAL_NOTE.format(token=found.started_after.token()))
    lines.append("Compared with Immich now:")
    for group, name in UNITS:
        lines.append(f"  {name}: {report.verified[group]} at parity of {report.checked[group]} checked")
    lines.append(f"  Originals read back and matched: {report.read_back_done}")
    lines.append(f"Mismatches (Darkroom believes the asset is in Immich, Immich disagrees): {found.mismatched()}")
    for code, count in sorted(report.mismatches.items()):
        shown = ", ".join(report.samples[code])
        more = f" and {count - len(report.samples[code])} more" if count > len(report.samples[code]) else ""
        lines.append(f"  {code}: {count} ({managed_parity.MISMATCHES[code]}); {shown}{more}")
    lines.append(f"Exceptions (not mapped, or held for a decision): {found.left()}")
    for row in found.listed:
        lines.append(f"  {row.group}: {row.code}: {row.count} ({row.text})")
    if report.stopped is not None:
        lines.append(STOPPED.format(token=report.stopped.token()))
    lines.append(BYTES_NOTE)
    lines.append(READ_ONLY_NOTE)
    lines.append("Parity: complete" if found.complete() else "Parity: not complete" if found.started_after is None else "Parity: not known (partial run)")
    return lines

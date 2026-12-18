from __future__ import annotations

from typing import Any

from sqlalchemy import BigInteger, Boolean, CheckConstraint, ColumnElement, Float, ForeignKey, ForeignKeyConstraint, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


Bytes = Integer().with_variant(BigInteger(), "postgresql")


def one_of(column: str, values: tuple[str, ...], name: str) -> CheckConstraint:
    return CheckConstraint(f"{column} IN ({', '.join(repr(v) for v in values)})", name=name)


PEOPLE_ENRICHMENT_KEY = ("(managed_enrichment IS NULL AND immich_key_form IS NULL) OR "
                         "(managed_enrichment IS NOT NULL AND immich_key_form = 'all' AND immich_api_key_sealed IS NOT NULL AND immich_key_set_at IS NOT NULL)")
PEOPLE_KEY_ENDED = ("(immich_key_ended_at IS NULL AND immich_key_ended_reason IS NULL) OR "
                    "(immich_key_ended_at IS NOT NULL AND immich_key_ended_reason IS NOT NULL AND immich_api_key_sealed IS NULL)")


class Person(Base):
    __tablename__ = "people"
    __table_args__ = (one_of("managed_imports", ("pausing", "on", "stopped"), "ck_people_managed_imports"),
                      one_of("managed_enrichment", ("on", "paused"), "ck_people_managed_enrichment"),
                      one_of("immich_key_form", ("all",), "ck_people_immich_key_form"),
                      one_of("immich_key_ended_reason", ("removed", "opted_out", "sign_in_ended", "owner_changed", "refused", "key_unreadable"),
                             "ck_people_immich_key_ended_reason"),
                      CheckConstraint(PEOPLE_ENRICHMENT_KEY, name="ck_people_enrichment_key"),
                      CheckConstraint(PEOPLE_KEY_ENDED, name="ck_people_immich_key_ended"))
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    slug: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    email: Mapped[str | None] = mapped_column(String)
    immich_user_id: Mapped[str | None] = mapped_column(String)
    immich_library_id: Mapped[str | None] = mapped_column(String)
    immich_api_key_sealed: Mapped[str | None] = mapped_column(Text)
    originals_path: Mapped[str] = mapped_column(String, nullable=False)
    google_only_path: Mapped[str] = mapped_column(String, nullable=False)
    legacy_path: Mapped[str | None] = mapped_column(String)
    immich_reconciled_until: Mapped[float | None] = mapped_column(Float)
    created: Mapped[float] = mapped_column(Float, nullable=False)
    managed_imports: Mapped[str | None] = mapped_column(String)
    managed_imports_since: Mapped[float | None] = mapped_column(Float)
    managed_switch_waiting: Mapped[str | None] = mapped_column(String)
    managed_backfill: Mapped[str | None] = mapped_column(String)
    managed_backfill_skip_gps: Mapped[bool | None] = mapped_column(Boolean)
    managed_enrichment: Mapped[str | None] = mapped_column(String)
    immich_key_form: Mapped[str | None] = mapped_column(String)
    immich_key_set_at: Mapped[float | None] = mapped_column(Float)
    immich_key_verified_at: Mapped[float | None] = mapped_column(Float)
    immich_key_ended_at: Mapped[float | None] = mapped_column(Float)
    immich_key_ended_reason: Mapped[str | None] = mapped_column(String)


class GoogleAccount(Base):
    __tablename__ = "google_accounts"
    __table_args__ = (one_of("session_state", ("unknown", "ok", "needs_sign_in"), "ck_google_accounts_session_state"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    default_person_id: Mapped[int] = mapped_column(ForeignKey("people.id", ondelete="RESTRICT"), nullable=False)
    profile_path: Mapped[str | None] = mapped_column(String)
    session_state: Mapped[str] = mapped_column(String, nullable=False, default="unknown", server_default="unknown")
    session_checked: Mapped[float | None] = mapped_column(Float)
    schedule_created: Mapped[float | None] = mapped_column(Float)
    schedule_end: Mapped[float | None] = mapped_column(Float)
    created: Mapped[float] = mapped_column(Float, nullable=False)


class Pixel(Base):
    __tablename__ = "pixels"
    __table_args__ = {"sqlite_autoincrement": True}
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    syncthing_device_id: Mapped[str | None] = mapped_column(String)
    google_account_id: Mapped[int] = mapped_column(ForeignKey("google_accounts.id", ondelete="CASCADE"), nullable=False)
    last_sync: Mapped[float | None] = mapped_column(Float)
    created: Mapped[float] = mapped_column(Float, nullable=False)


class PixelPerson(Base):
    __tablename__ = "pixel_people"
    pixel_id: Mapped[int] = mapped_column(ForeignKey("pixels.id", ondelete="CASCADE"), primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id", ondelete="CASCADE"), primary_key=True)


class PixelTransport(Base):
    __tablename__ = "pixel_transport"
    pixel_id: Mapped[int] = mapped_column(ForeignKey("pixels.id", ondelete="CASCADE"), primary_key=True)
    paired: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    connected: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    synced: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    last_seen: Mapped[float | None] = mapped_column(Float)
    completion: Mapped[float | None] = mapped_column(Float)
    error: Mapped[str | None] = mapped_column(String)
    updated: Mapped[float] = mapped_column(Float, nullable=False)
    checking_since: Mapped[float | None] = mapped_column(Float)
    checked_copies: Mapped[int | None] = mapped_column(Integer)
    copies_to_check: Mapped[int | None] = mapped_column(Integer)


class Export(Base):
    __tablename__ = "exports"
    __table_args__ = (
        one_of("kind", ("initial", "incremental", "manual"), "ck_exports_kind"),
        one_of("status", ("announced", "downloading", "downloaded", "unpacking", "importing", "imported", "failed", "expired"), "ck_exports_status"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("google_accounts.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    google_id: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[float | None] = mapped_column(Float)
    ready_at: Mapped[float | None] = mapped_column(Float)
    expires_at: Mapped[float | None] = mapped_column(Float)
    part_count: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String, nullable=False, default="announced", server_default="announced")
    stage: Mapped[str | None] = mapped_column(String)
    inbox_dir: Mapped[str | None] = mapped_column(String)
    download_tries: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    download_interruptions: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    owner_person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    ingest_route: Mapped[str | None] = mapped_column(String)


INTENT_KINDS = ("import", "backfill", "transfer")


class ManagedImportIntent(Base):
    __tablename__ = "managed_import_intents"
    __table_args__ = (
        UniqueConstraint("person_id", "owner_id", "export_id", name="uq_managed_import_intents_owner_export"),
        CheckConstraint("schema_version = 1", name="ck_managed_import_intents_schema_version"),
        CheckConstraint("length(owner_id) > 0", name="ck_managed_import_intents_owner"),
        one_of("kind", INTENT_KINDS, "ck_managed_import_intents_kind"),
        CheckConstraint("kind != 'import' OR export_id IS NOT NULL", name="ck_managed_import_intents_export"),
        Index("ix_managed_import_intents_catalog_binding", "id", "person_id", "owner_id", unique=True),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id", ondelete="RESTRICT"), nullable=False)
    export_id: Mapped[int | None] = mapped_column(ForeignKey("exports.id", ondelete="RESTRICT"))
    kind: Mapped[str] = mapped_column(String, nullable=False, default="import", server_default="import")
    owner_id: Mapped[str] = mapped_column(String, nullable=False)
    resource_manifest: Mapped[str] = mapped_column(Text, nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    created_at: Mapped[float] = mapped_column(Float, nullable=False)


class ManagedImportReceipt(Base):
    __tablename__ = "managed_import_receipts"
    __table_args__ = (
        UniqueConstraint("intent_id", "resource_key", "source_sha1", name="uq_managed_import_receipts_resource"),
        one_of("state", ("prepared", "outcome_unknown", "returned", "bytes_verified", "metadata_verified", "committed"), "ck_managed_import_receipts_state"),
        CheckConstraint("expected_bytes >= 0 AND (verified_bytes IS NULL OR verified_bytes >= 0)", name="ck_managed_import_receipts_bytes"),
        CheckConstraint("length(source_sha1) = 40", name="ck_managed_import_receipts_source_sha1"),
        CheckConstraint("length(resource_key) > 0 AND length(compound_key) > 0 AND (asset_id IS NULL OR length(asset_id) > 0)",
                        name="ck_managed_import_receipts_identity"),
        CheckConstraint("upload_outcome IS NULL OR upload_outcome IN ('created', 'duplicate')", name="ck_managed_import_receipts_outcome"),
        CheckConstraint("(state IN ('prepared', 'outcome_unknown') AND asset_id IS NULL AND upload_outcome IS NULL) OR "
                        "(state IN ('returned', 'bytes_verified', 'metadata_verified', 'committed') AND asset_id IS NOT NULL AND upload_outcome IS NOT NULL)",
                        name="ck_managed_import_receipts_asset"),
        CheckConstraint("(state IN ('prepared', 'outcome_unknown', 'returned') AND verified_sha1 IS NULL AND verified_bytes IS NULL AND bytes_verified_at IS NULL) OR "
                        "(state IN ('bytes_verified', 'metadata_verified', 'committed') AND verified_sha1 IS NOT NULL AND verified_sha1 = source_sha1 "
                        "AND verified_bytes IS NOT NULL AND verified_bytes = expected_bytes AND bytes_verified_at IS NOT NULL)",
                        name="ck_managed_import_receipts_verified_bytes"),
        CheckConstraint("(state IN ('prepared', 'outcome_unknown', 'returned', 'bytes_verified') AND metadata_evidence IS NULL AND metadata_verified_at IS NULL) OR "
                        "(state IN ('metadata_verified', 'committed') AND metadata_evidence IS NOT NULL AND metadata_verified_at IS NOT NULL)",
                        name="ck_managed_import_receipts_metadata"),
        CheckConstraint("(state = 'committed' AND committed_at IS NOT NULL) OR (state != 'committed' AND committed_at IS NULL)",
                        name="ck_managed_import_receipts_commit"),
        Index("ix_managed_import_receipts_intent_state", "intent_id", "state"),
        Index("ix_managed_import_receipts_catalog_binding", "id", "intent_id", "asset_id", "source_sha1", "state", unique=True),
        Index("ix_managed_import_receipts_resource_key", "resource_key"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    intent_id: Mapped[int] = mapped_column(ForeignKey("managed_import_intents.id", ondelete="RESTRICT"), nullable=False)
    resource_key: Mapped[str] = mapped_column(String, nullable=False)
    compound_key: Mapped[str] = mapped_column(String, nullable=False)
    source_sha1: Mapped[str] = mapped_column(String, nullable=False)
    expected_bytes: Mapped[int] = mapped_column(Bytes, nullable=False)
    expected_metadata: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(String, nullable=False, default="prepared", server_default="prepared")
    asset_id: Mapped[str | None] = mapped_column(String)
    upload_outcome: Mapped[str | None] = mapped_column(String)
    verified_sha1: Mapped[str | None] = mapped_column(String)
    verified_bytes: Mapped[int | None] = mapped_column(Bytes)
    bytes_verified_at: Mapped[float | None] = mapped_column(Float)
    metadata_evidence: Mapped[str | None] = mapped_column(Text)
    metadata_verified_at: Mapped[float | None] = mapped_column(Float)
    committed_at: Mapped[float | None] = mapped_column(Float)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False)
    send_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    send_lease_until: Mapped[float | None] = mapped_column(Float)
    metadata_hold: Mapped[str | None] = mapped_column(String)
    hold_facts: Mapped[str | None] = mapped_column(Text)


TRANSFER_STATES = ("active", "finished")
TRANSFER_ITEM_STATES = ("planned", "verified", "trash_requested", "trashed", "refused")
LEDGER_STATES = ("trash_requested", "trashed")


class Transfer(Base):
    __tablename__ = "transfers"
    __table_args__ = (
        one_of("state", TRANSFER_STATES, "ck_transfers_state"),
        CheckConstraint("source_person_id != target_person_id", name="ck_transfers_people"),
        Index("ix_transfers_state", "state"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_person_id: Mapped[int] = mapped_column(ForeignKey("people.id", ondelete="RESTRICT"), nullable=False)
    target_person_id: Mapped[int] = mapped_column(ForeignKey("people.id", ondelete="RESTRICT"), nullable=False)
    state: Mapped[str] = mapped_column(String, nullable=False, default="active", server_default="active")
    refusal: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[float] = mapped_column(Float, nullable=False)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False)


class TransferItem(Base):
    __tablename__ = "transfer_items"
    __table_args__ = (
        UniqueConstraint("source_person_id", "source_asset_id", name="uq_transfer_items_source"),
        one_of("state", TRANSFER_ITEM_STATES, "ck_transfer_items_state"),
        CheckConstraint("length(source_sha1) = 40 AND (video_sha1 IS NULL OR length(video_sha1) = 40)", name="ck_transfer_items_sha1"),
        CheckConstraint("(video_asset_id IS NULL) = (video_sha1 IS NULL)", name="ck_transfer_items_pair"),
        CheckConstraint("state != 'refused' OR reason IS NOT NULL", name="ck_transfer_items_reason"),
        CheckConstraint("state NOT IN ('trash_requested', 'trashed') OR trash_requested_at IS NOT NULL", name="ck_transfer_items_requested"),
        CheckConstraint("state != 'trashed' OR trashed_at IS NOT NULL", name="ck_transfer_items_trashed"),
        Index("ix_transfer_items_transfer_state", "transfer_id", "state"),
        Index("ix_transfer_items_ledger", "source_person_id", "source_sha1"),
        Index("ix_transfer_items_ledger_video", "source_person_id", "video_sha1"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    transfer_id: Mapped[int] = mapped_column(ForeignKey("transfers.id", ondelete="RESTRICT"), nullable=False)
    source_person_id: Mapped[int] = mapped_column(ForeignKey("people.id", ondelete="RESTRICT"), nullable=False)
    source_asset_id: Mapped[str] = mapped_column(String, nullable=False)
    source_sha1: Mapped[str] = mapped_column(String, nullable=False)
    video_asset_id: Mapped[str | None] = mapped_column(String)
    video_sha1: Mapped[str | None] = mapped_column(String)
    state: Mapped[str] = mapped_column(String, nullable=False, default="planned", server_default="planned")
    still_receipt_id: Mapped[int | None] = mapped_column(ForeignKey("managed_import_receipts.id", ondelete="RESTRICT"))
    video_receipt_id: Mapped[int | None] = mapped_column(ForeignKey("managed_import_receipts.id", ondelete="RESTRICT"))
    reason: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    trash_requested_at: Mapped[float | None] = mapped_column(Float)
    trashed_at: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[float] = mapped_column(Float, nullable=False)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False)


CAMERA_MOVE_STATES = ("resolving", "done", "failed")


class TransferHiddenCamera(Base):
    __tablename__ = "transfer_hidden_cameras"
    __table_args__ = (UniqueConstraint("person_id", "camera_id", name="uq_transfer_hidden_cameras"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id", ondelete="CASCADE"), nullable=False)
    camera_id: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[float] = mapped_column(Float, nullable=False)


class TransferCameraMove(Base):
    __tablename__ = "transfer_camera_moves"
    __table_args__ = (
        one_of("state", CAMERA_MOVE_STATES, "ck_transfer_camera_moves_state"),
        CheckConstraint("source_person_id != target_person_id", name="ck_transfer_camera_moves_people"),
        CheckConstraint("state != 'failed' OR reason IS NOT NULL", name="ck_transfer_camera_moves_reason"),
        Index("ix_transfer_camera_moves_state", "state"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_person_id: Mapped[int] = mapped_column(ForeignKey("people.id", ondelete="RESTRICT"), nullable=False)
    target_person_id: Mapped[int] = mapped_column(ForeignKey("people.id", ondelete="RESTRICT"), nullable=False)
    camera_id: Mapped[str] = mapped_column(String, nullable=False)
    since: Mapped[str | None] = mapped_column(String)
    until: Mapped[str | None] = mapped_column(String)
    variants: Mapped[str] = mapped_column(Text, nullable=False, default="[]", server_default="[]")
    state: Mapped[str] = mapped_column(String, nullable=False, default="resolving", server_default="resolving")
    cursor: Mapped[str | None] = mapped_column(String)
    transfer_id: Mapped[int | None] = mapped_column(ForeignKey("transfers.id", ondelete="RESTRICT"))
    found: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    rounds: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    fresh: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    waiting_since: Mapped[float | None] = mapped_column(Float)
    reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[float] = mapped_column(Float, nullable=False)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False)


COMPOUND_HOLDS = ("unknown_offset", "no_instant", "unwritable", "compound_conflict", "unusable")
COMPOUND_ROLES = ("live_still", "live_video")


class ManagedCompound(Base):
    __tablename__ = "managed_compounds"
    __table_args__ = (
        UniqueConstraint("intent_id", "compound_key", name="uq_managed_compounds_key"),
        UniqueConstraint("id", "intent_id", name="uq_managed_compounds_intent_binding"),
        CheckConstraint("length(compound_key) > 0", name="ck_managed_compounds_key"),
        one_of("kind", ("live_photo",), "ck_managed_compounds_kind"),
        CheckConstraint(f"hold IS NULL OR hold IN ({', '.join(repr(hold) for hold in COMPOUND_HOLDS)})", name="ck_managed_compounds_hold"),
        CheckConstraint("committed_at IS NULL OR hold IS NULL", name="ck_managed_compounds_committed"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    intent_id: Mapped[int] = mapped_column(ForeignKey("managed_import_intents.id", ondelete="RESTRICT"), nullable=False)
    compound_key: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    hold: Mapped[str | None] = mapped_column(String)
    frozen_at: Mapped[float] = mapped_column(Float, nullable=False)
    committed_at: Mapped[float | None] = mapped_column(Float)


class ManagedCompoundMember(Base):
    __tablename__ = "managed_compound_members"
    __table_args__ = (
        ForeignKeyConstraint(["compound_id", "intent_id"], ["managed_compounds.id", "managed_compounds.intent_id"], ondelete="RESTRICT",
                             name="fk_managed_compound_members_compound"),
        UniqueConstraint("intent_id", "resource_key", name="uq_managed_compound_members_resource"),
        UniqueConstraint("compound_id", "role", name="uq_managed_compound_members_role"),
        Index("ix_managed_compound_members_source_sha1", "source_sha1"),
        one_of("role", COMPOUND_ROLES, "ck_managed_compound_members_role"),
        CheckConstraint("length(resource_key) > 0", name="ck_managed_compound_members_resource"),
        CheckConstraint("length(source_sha1) = 40", name="ck_managed_compound_members_source_sha1"),
        CheckConstraint("expected_bytes >= 0", name="ck_managed_compound_members_bytes"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    compound_id: Mapped[int] = mapped_column(Integer, nullable=False)
    intent_id: Mapped[int] = mapped_column(Integer, nullable=False)
    resource_key: Mapped[str] = mapped_column(String, nullable=False)
    role: Mapped[str] = mapped_column(String, nullable=False)
    source_sha1: Mapped[str] = mapped_column(String, nullable=False)
    expected_bytes: Mapped[int] = mapped_column(Bytes, nullable=False)


class ManagedCoveredEntry(Base):
    __tablename__ = "managed_covered_entries"
    __table_args__ = (
        UniqueConstraint("intent_id", "resource_key", name="uq_managed_covered_entries_resource"),
        CheckConstraint("length(resource_key) > 0", name="ck_managed_covered_entries_resource"),
        CheckConstraint("length(source_sha1) = 40", name="ck_managed_covered_entries_source_sha1"),
        CheckConstraint("expected_bytes > 0", name="ck_managed_covered_entries_bytes"),
        one_of("motion", ("covered",), "ck_managed_covered_entries_motion"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    intent_id: Mapped[int] = mapped_column(ForeignKey("managed_import_intents.id", ondelete="RESTRICT"), nullable=False)
    resource_key: Mapped[str] = mapped_column(String, nullable=False)
    source_sha1: Mapped[str] = mapped_column(String, nullable=False)
    expected_bytes: Mapped[int] = mapped_column(Bytes, nullable=False)
    still_receipt_id: Mapped[int] = mapped_column(ForeignKey("managed_import_receipts.id", ondelete="RESTRICT"), nullable=False)
    motion: Mapped[str] = mapped_column(String, nullable=False)
    covered_at: Mapped[float] = mapped_column(Float, nullable=False)


class ManagedAssetVersion(Base):
    __tablename__ = "managed_asset_versions"
    __table_args__ = (
        UniqueConstraint("person_id", "owner_id", "asset_id", "sha1", name="uq_managed_asset_versions_identity"),
        UniqueConstraint("id", "person_id", "owner_id", "asset_id", "sha1", name="uq_managed_asset_versions_binding"),
        CheckConstraint("length(owner_id) > 0 AND length(asset_id) > 0 AND length(sha1) = 40", name="ck_managed_asset_versions_identity"),
        CheckConstraint("bytes IS NULL OR bytes >= 0", name="ck_managed_asset_versions_bytes"),
        CheckConstraint("library_id IS NULL OR length(library_id) > 0", name="ck_managed_asset_versions_library"),
        CheckConstraint("linked_video_asset_id IS NULL OR length(linked_video_asset_id) > 0", name="ck_managed_asset_versions_link"),
        one_of("kind", ("IMAGE", "VIDEO"), "ck_managed_asset_versions_kind"),
        one_of("state", ("observed", "bytes_verified", "missing", "trashed", "offline", "external", "superseded"), "ck_managed_asset_versions_state"),
        CheckConstraint("state != 'bytes_verified' OR (library_id IS NULL AND bytes IS NOT NULL AND bytes_verified_at IS NOT NULL)",
                        name="ck_managed_asset_versions_verified"),
        CheckConstraint("state != 'external' OR library_id IS NOT NULL", name="ck_managed_asset_versions_external"),
        Index("ix_managed_asset_versions_owner_state", "person_id", "owner_id", "state"),
        Index("ix_managed_asset_versions_pixel_binding", "id", "person_id", "owner_id", "asset_id", "sha1", "bytes", unique=True),
        Index("ix_managed_asset_versions_sha1", "sha1"),
        Index("ix_managed_asset_versions_linked_video", "linked_video_asset_id"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id", ondelete="RESTRICT"), nullable=False)
    owner_id: Mapped[str] = mapped_column(String, nullable=False)
    asset_id: Mapped[str] = mapped_column(String, nullable=False)
    sha1: Mapped[str] = mapped_column(String, nullable=False)
    bytes: Mapped[int | None] = mapped_column(Bytes)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    state: Mapped[str] = mapped_column(String, nullable=False, default="observed", server_default="observed")
    library_id: Mapped[str | None] = mapped_column(String)
    linked_video_asset_id: Mapped[str | None] = mapped_column(String)
    metadata_snapshot: Mapped[str] = mapped_column(Text, nullable=False)
    seen_at: Mapped[float] = mapped_column(Float, nullable=False)
    bytes_verified_at: Mapped[float | None] = mapped_column(Float)


ORIGIN_OWNER_DECISION = "substr(source_key, 1, 10) = 'same-shot:'"
ORIGIN_LINK = ("(receipt_id IS NULL AND receipt_state IS NULL AND (intent_id IS NULL OR (kind = 'takeout' AND " + ORIGIN_OWNER_DECISION + "))) OR "
               "(receipt_id IS NOT NULL AND intent_id IS NOT NULL AND receipt_state IS NOT NULL AND receipt_state = 'committed')")
ORIGIN_TAKEOUT = "kind != 'takeout' OR receipt_id IS NOT NULL OR (intent_id IS NOT NULL AND " + ORIGIN_OWNER_DECISION + ")"


class ManagedAssetOrigin(Base):
    __tablename__ = "managed_asset_origins"
    __table_args__ = (
        UniqueConstraint("version_id", "kind", "source_key", name="uq_managed_asset_origins_source"),
        ForeignKeyConstraint(["version_id", "person_id", "owner_id", "asset_id", "sha1"],
                             ["managed_asset_versions.id", "managed_asset_versions.person_id", "managed_asset_versions.owner_id",
                              "managed_asset_versions.asset_id", "managed_asset_versions.sha1"], ondelete="RESTRICT", name="fk_managed_asset_origins_version"),
        ForeignKeyConstraint(["intent_id", "person_id", "owner_id"],
                             ["managed_import_intents.id", "managed_import_intents.person_id", "managed_import_intents.owner_id"],
                             ondelete="RESTRICT", name="fk_managed_asset_origins_intent_owner"),
        ForeignKeyConstraint(["receipt_id", "intent_id", "asset_id", "sha1", "receipt_state"],
                             ["managed_import_receipts.id", "managed_import_receipts.intent_id", "managed_import_receipts.asset_id",
                              "managed_import_receipts.source_sha1", "managed_import_receipts.state"], ondelete="RESTRICT", name="fk_managed_asset_origins_receipt"),
        one_of("kind", ("phone", "takeout", "legacy", "other"), "ck_managed_asset_origins_kind"),
        CheckConstraint("length(source_key) > 0", name="ck_managed_asset_origins_source"),
        CheckConstraint(ORIGIN_LINK, name="ck_managed_asset_origins_receipt"),
        CheckConstraint(ORIGIN_TAKEOUT, name="ck_managed_asset_origins_takeout"),
        CheckConstraint("kind != 'phone' OR receipt_id IS NULL", name="ck_managed_asset_origins_phone"),
        Index("ix_managed_asset_origins_receipt", "receipt_id", "intent_id"),
        Index("ix_managed_asset_origins_intent", "intent_id", "person_id", "owner_id"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    version_id: Mapped[int] = mapped_column(Integer, nullable=False)
    person_id: Mapped[int] = mapped_column(Integer, nullable=False)
    owner_id: Mapped[str] = mapped_column(String, nullable=False)
    asset_id: Mapped[str] = mapped_column(String, nullable=False)
    sha1: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    source_key: Mapped[str] = mapped_column(String, nullable=False)
    intent_id: Mapped[int | None] = mapped_column(Integer)
    receipt_id: Mapped[int | None] = mapped_column(Integer)
    receipt_state: Mapped[str | None] = mapped_column(String)
    evidence_snapshot: Mapped[str] = mapped_column(Text, nullable=False)
    recorded_at: Mapped[float] = mapped_column(Float, nullable=False)


SAME_SHOT_STATUSES = ("pending", "upload", "represented", "void")


class ManagedSameShotHold(Base):
    __tablename__ = "managed_same_shot_holds"
    __table_args__ = (
        UniqueConstraint("receipt_id", name="uq_managed_same_shot_holds_receipt"),
        one_of("status", SAME_SHOT_STATUSES, "ck_managed_same_shot_holds_status"),
        CheckConstraint("length(owner_id) > 0", name="ck_managed_same_shot_holds_owner"),
        CheckConstraint("(status = 'pending' AND resolved_at IS NULL AND resolved_by IS NULL AND asset_id IS NULL) OR "
                        "(status != 'pending' AND resolved_at IS NOT NULL)", name="ck_managed_same_shot_holds_resolution"),
        CheckConstraint("asset_id IS NULL OR (status = 'represented' AND length(asset_id) > 0)", name="ck_managed_same_shot_holds_asset"),
        Index("ix_managed_same_shot_holds_person_status", "person_id", "status"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id", ondelete="RESTRICT"), nullable=False)
    owner_id: Mapped[str] = mapped_column(String, nullable=False)
    receipt_id: Mapped[int] = mapped_column(ForeignKey("managed_import_receipts.id", ondelete="RESTRICT"), nullable=False)
    found_at: Mapped[float] = mapped_column(Float, nullable=False)
    candidates: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="pending", server_default="pending")
    resolved_at: Mapped[float | None] = mapped_column(Float)
    resolved_by: Mapped[int | None] = mapped_column(ForeignKey("people.id", ondelete="SET NULL"))
    asset_id: Mapped[str | None] = mapped_column(String)


HOLD_ACTIONS = {
    "unknown_offset": ("offset", "use_google", "skip"),
    "no_instant": ("capture_time", "skip"),
    "unwritable": ("drop_description", "skip"),
    "not_enriched": ("accept", "record_offset", "recheck"),
    "not_settled": ("recheck", "accept"),
    "unusable": ("recheck", "skip"),
}
HOLD_RESOLUTION_STATES = ("recorded", "applied", "undone", "superseded")
HOLD_RESOLUTION_OFFSET_ACTIONS = ("offset", "capture_time", "record_offset")
HOLD_RESOLUTION_OPEN = "state IN ('recorded', 'applied')"
HOLD_RESOLUTION_PAIRS = " OR ".join(f"(hold = {hold!r} AND action IN ({', '.join(repr(action) for action in actions)}))" for hold, actions in HOLD_ACTIONS.items())
HOLD_RESOLUTION_OFFSET = (f"(action IN ({', '.join(repr(action) for action in HOLD_RESOLUTION_OFFSET_ACTIONS)}) AND offset_minutes IS NOT NULL "
                          "AND offset_minutes >= -720 AND offset_minutes <= 840 AND (offset_minutes / 15) * 15 = offset_minutes) OR "
                          f"(action NOT IN ({', '.join(repr(action) for action in HOLD_RESOLUTION_OFFSET_ACTIONS)}) AND offset_minutes IS NULL)")
HOLD_RESOLUTION_TAKEN = "(action = 'capture_time' AND taken_local IS NOT NULL AND length(taken_local) = 19) OR (action != 'capture_time' AND taken_local IS NULL)"
HOLD_RESOLUTION_STATE = ("(state = 'recorded' AND applied_at IS NULL AND result IS NULL AND undone_at IS NULL) OR "
                         "(state = 'applied' AND applied_at IS NOT NULL AND result IS NOT NULL AND undone_at IS NULL) OR "
                         "(state = 'undone' AND undone_at IS NOT NULL) OR (state = 'superseded' AND undone_at IS NULL)")
HOLD_RESOLUTION_RESULT = ("result IS NULL OR result IN ('cleared', 'still_differs', 'still_unusable', 'rechecked') OR "
                          "(substr(result, 1, 7) = 'rehold:' AND length(result) > 7)")


class ManagedHoldResolution(Base):
    __tablename__ = "managed_hold_resolutions"
    __table_args__ = (
        one_of("hold", tuple(HOLD_ACTIONS), "ck_managed_hold_resolutions_hold"),
        one_of("state", HOLD_RESOLUTION_STATES, "ck_managed_hold_resolutions_state"),
        CheckConstraint(HOLD_RESOLUTION_PAIRS, name="ck_managed_hold_resolutions_action"),
        CheckConstraint(HOLD_RESOLUTION_OFFSET, name="ck_managed_hold_resolutions_offset"),
        CheckConstraint(HOLD_RESOLUTION_TAKEN, name="ck_managed_hold_resolutions_taken"),
        CheckConstraint(HOLD_RESOLUTION_STATE, name="ck_managed_hold_resolutions_state_shape"),
        CheckConstraint(HOLD_RESOLUTION_RESULT, name="ck_managed_hold_resolutions_result"),
        Index("ix_managed_hold_resolutions_receipt", "receipt_id"),
        Index("uq_managed_hold_resolutions_open", "receipt_id", unique=True, sqlite_where=text(HOLD_RESOLUTION_OPEN), postgresql_where=text(HOLD_RESOLUTION_OPEN)),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    receipt_id: Mapped[int] = mapped_column(ForeignKey("managed_import_receipts.id", ondelete="RESTRICT"), nullable=False)
    hold: Mapped[str] = mapped_column(String, nullable=False)
    action: Mapped[str] = mapped_column(String, nullable=False)
    offset_minutes: Mapped[int | None] = mapped_column(Integer)
    taken_local: Mapped[str | None] = mapped_column(String)
    state: Mapped[str] = mapped_column(String, nullable=False, default="recorded", server_default="recorded")
    result: Mapped[str | None] = mapped_column(String)
    previous_metadata: Mapped[str | None] = mapped_column(Text)
    decided_by_person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id", ondelete="SET NULL"))
    decided_at: Mapped[float] = mapped_column(Float, nullable=False)
    applied_at: Mapped[float | None] = mapped_column(Float)
    undone_at: Mapped[float | None] = mapped_column(Float)


BACKFILL_OUTCOMES = ("mapped", "exception", "covered", "declined", "owner_declined")
BACKFILL_MAPPED = "outcome IN ('exception', 'declined', 'owner_declined') OR version_id IS NOT NULL"
BACKFILL_REASON = "outcome IN ('mapped', 'covered', 'declined', 'owner_declined') OR reason IS NOT NULL"
BACKFILL_DECLINED = "outcome != 'declined' OR (reason IS NULL AND version_id IS NULL)"
BACKFILL_OWNER_DECLINED = "outcome != 'owner_declined' OR (reason IS NULL AND version_id IS NULL)"
BACKFILL_DECISION_OPEN = "undone_at IS NULL AND action = 'leave_out'"
BACKFILL_DECISION_LIVE = ("companion", "split", "half_alone", "accept_parts", "new_live")
BACKFILL_DECISION_MORE = ("send_new", "send_to_immich", "source_account", "off_pixels", "retry_pixels", "send_alone")
BACKFILL_DECISION_ACTIONS = ("leave_out", "send_as_is", "capture_time", "safe_name", *BACKFILL_DECISION_LIVE, *BACKFILL_DECISION_MORE)
BACKFILL_DECISION_ACCOUNT = "(action = 'source_account' AND account_id IS NOT NULL) OR (action != 'source_account' AND account_id IS NULL)"
BACKFILL_DECISION_COMPANION = ("(action = 'companion' AND companion_id IS NOT NULL AND companion_id != backfill_item_id) OR "
                               "(action != 'companion' AND companion_id IS NULL)")
BACKFILL_DECISION_SENT = ("(action = 'send_as_is' AND prior_sha1 IS NOT NULL AND prior_bytes IS NOT NULL AND sha1 IS NOT NULL AND length(sha1) = 40 "
                          "AND bytes IS NOT NULL AND bytes > 0) OR "
                          "(action IN ('send_new', 'send_to_immich', 'source_account', 'off_pixels', 'retry_pixels', 'send_alone') "
                          "AND prior_sha1 IS NULL AND prior_bytes IS NULL AND sha1 IS NOT NULL AND bytes IS NOT NULL) OR "
                          "(action NOT IN ('send_as_is', 'send_new', 'send_to_immich', 'source_account', 'off_pixels', 'retry_pixels', 'send_alone') "
                          "AND prior_sha1 IS NULL AND prior_bytes IS NULL AND sha1 IS NULL AND bytes IS NULL)")
BACKFILL_DECISION_TIME = ("(action = 'capture_time' AND offset_minutes IS NOT NULL AND offset_minutes >= -720 AND offset_minutes <= 840 "
                          "AND (offset_minutes / 15) * 15 = offset_minutes AND taken_local IS NOT NULL AND length(taken_local) = 19) OR "
                          "(action != 'capture_time' AND offset_minutes IS NULL AND taken_local IS NULL)")
BACKFILL_DECISION_NAME = "(action = 'safe_name' AND upload_name IS NOT NULL AND length(upload_name) > 0) OR (action != 'safe_name' AND upload_name IS NULL)"
BACKFILL_DECISION_UNDONE = "(undone_at IS NOT NULL OR undone_by_person_id IS NULL) AND (action = 'leave_out' OR undone_at IS NULL)"


class ManagedBackfillItem(Base):
    __tablename__ = "managed_backfill_items"
    __table_args__ = (
        UniqueConstraint("item_id", name="uq_managed_backfill_items_item"),
        one_of("outcome", BACKFILL_OUTCOMES, "ck_managed_backfill_items_outcome"),
        CheckConstraint(BACKFILL_MAPPED, name="ck_managed_backfill_items_mapped"),
        CheckConstraint(BACKFILL_REASON, name="ck_managed_backfill_items_reason"),
        CheckConstraint("outcome != 'covered' OR (covered_by_item_id IS NOT NULL AND motion IS NOT NULL AND motion = 'covered' AND reason IS NULL)", name="ck_managed_backfill_items_covered"),
        CheckConstraint("motion IS NULL OR motion IN ('covered', 'differs', 'not_extracted')", name="ck_managed_backfill_items_motion"),
        CheckConstraint(BACKFILL_DECLINED, name="ck_managed_backfill_items_declined"),
        CheckConstraint(BACKFILL_OWNER_DECLINED, name="ck_managed_backfill_items_owner_declined"),
        Index("ix_managed_backfill_items_person_outcome", "person_id", "outcome"),
        Index("ix_managed_backfill_items_covered_by_item", "covered_by_item_id"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id", ondelete="CASCADE"), nullable=False)
    item_id: Mapped[int] = mapped_column(ForeignKey("media_items.id", ondelete="CASCADE"), nullable=False)
    outcome: Mapped[str] = mapped_column(String, nullable=False)
    reason: Mapped[str | None] = mapped_column(String)
    version_id: Mapped[int | None] = mapped_column(ForeignKey("managed_asset_versions.id", ondelete="RESTRICT"))
    receipt_id: Mapped[int | None] = mapped_column(ForeignKey("managed_import_receipts.id", ondelete="RESTRICT"))
    checked_at: Mapped[float] = mapped_column(Float, nullable=False)
    since: Mapped[float] = mapped_column(Float, nullable=False)
    covered_by_item_id: Mapped[int | None] = mapped_column(ForeignKey("media_items.id", ondelete="CASCADE"))
    motion: Mapped[str | None] = mapped_column(String)


class ManagedBackfillDecision(Base):
    __tablename__ = "managed_backfill_decisions"
    __table_args__ = (
        one_of("action", BACKFILL_DECISION_ACTIONS, "ck_managed_backfill_decisions_action"),
        CheckConstraint(BACKFILL_DECISION_UNDONE, name="ck_managed_backfill_decisions_undone"),
        CheckConstraint(BACKFILL_DECISION_SENT, name="ck_managed_backfill_decisions_sent"),
        CheckConstraint(BACKFILL_DECISION_TIME, name="ck_managed_backfill_decisions_time"),
        CheckConstraint(BACKFILL_DECISION_NAME, name="ck_managed_backfill_decisions_name"),
        CheckConstraint(BACKFILL_DECISION_COMPANION, name="ck_managed_backfill_decisions_companion"),
        CheckConstraint(BACKFILL_DECISION_ACCOUNT, name="ck_managed_backfill_decisions_account"),
        Index("ix_managed_backfill_decisions_item", "backfill_item_id", "id"),
        Index("uq_managed_backfill_decisions_open", "backfill_item_id", unique=True, sqlite_where=text(BACKFILL_DECISION_OPEN),
              postgresql_where=text(BACKFILL_DECISION_OPEN)),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    backfill_item_id: Mapped[int] = mapped_column(ForeignKey("managed_backfill_items.id", ondelete="CASCADE"), nullable=False)
    action: Mapped[str] = mapped_column(String, nullable=False)
    prior_reason: Mapped[str] = mapped_column(String, nullable=False)
    prior_since: Mapped[float] = mapped_column(Float, nullable=False)
    decided_by_person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id", ondelete="SET NULL"))
    decided_at: Mapped[float] = mapped_column(Float, nullable=False)
    undone_at: Mapped[float | None] = mapped_column(Float)
    undone_by_person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id", ondelete="SET NULL"))
    prior_sha1: Mapped[str | None] = mapped_column(String)
    prior_bytes: Mapped[int | None] = mapped_column(Bytes)
    sha1: Mapped[str | None] = mapped_column(String)
    bytes: Mapped[int | None] = mapped_column(Bytes)
    offset_minutes: Mapped[int | None] = mapped_column(Integer)
    taken_local: Mapped[str | None] = mapped_column(String)
    upload_name: Mapped[str | None] = mapped_column(String)
    companion_id: Mapped[int | None] = mapped_column(ForeignKey("managed_backfill_items.id", ondelete="CASCADE", name="fk_managed_backfill_decisions_companion"))
    account_id: Mapped[int | None] = mapped_column(ForeignKey("google_accounts.id", ondelete="CASCADE", name="fk_managed_backfill_decisions_account"))


class ManagedEnrichmentGap(Base):
    __tablename__ = "managed_enrichment_gaps"
    __table_args__ = (
        UniqueConstraint("receipt_id", name="uq_managed_enrichment_gaps_receipt"),
        CheckConstraint("length(asset_id) > 0 AND length(differs) > 2 AND length(facts) > 2", name="ck_managed_enrichment_gaps_shape"),
        Index("ix_managed_enrichment_gaps_person", "person_id", "filled_at"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    receipt_id: Mapped[int] = mapped_column(ForeignKey("managed_import_receipts.id", ondelete="RESTRICT"), nullable=False)
    resolution_id: Mapped[int] = mapped_column(ForeignKey("managed_hold_resolutions.id", ondelete="RESTRICT"), nullable=False)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id", ondelete="RESTRICT"), nullable=False)
    asset_id: Mapped[str] = mapped_column(String, nullable=False)
    differs: Mapped[str] = mapped_column(Text, nullable=False)
    facts: Mapped[str] = mapped_column(Text, nullable=False)
    recorded_at: Mapped[float] = mapped_column(Float, nullable=False)
    filled_at: Mapped[float | None] = mapped_column(Float)


ENRICHMENT_STATES = ("planned", "outcome_unknown", "written", "verified", "mismatch", "conflict", "nothing_to_fill", "refused", "cancelled")
ENRICHMENT_HOLDS = ("not_enriched", "not_settled")
ENRICHMENT_OPEN = "state IN ('planned', 'outcome_unknown', 'written')"
ENRICHMENT_KEPT = "state != 'cancelled'"
ENRICHMENT_SENT = ("outcome_unknown", "written", "verified", "mismatch", "conflict")
ENRICHMENT_BASELINE = (f"state NOT IN ({', '.join(repr(state) for state in ENRICHMENT_SENT)}) OR "
                       "(before_snapshot IS NOT NULL AND written_fields IS NOT NULL AND send_attempts > 0)")


class ManagedEnrichment(Base):
    __tablename__ = "managed_enrichments"
    __table_args__ = (
        one_of("state", ENRICHMENT_STATES, "ck_managed_enrichments_state"),
        one_of("source_kind", ("receipt",), "ck_managed_enrichments_source_kind"),
        one_of("hold", ENRICHMENT_HOLDS, "ck_managed_enrichments_hold"),
        CheckConstraint("length(sha1) = 40 AND length(plan_key) = 64 AND length(asset_id) > 0 AND length(owner_id) > 0 AND length(plan) > 2",
                        name="ck_managed_enrichments_identity"),
        CheckConstraint("send_attempts >= 0 AND send_attempts <= 3", name="ck_managed_enrichments_attempts"),
        CheckConstraint(ENRICHMENT_BASELINE, name="ck_managed_enrichments_baseline"),
        Index("uq_managed_enrichments_open", "person_id", "owner_id", "asset_id", "sha1", unique=True,
              sqlite_where=text(ENRICHMENT_OPEN), postgresql_where=text(ENRICHMENT_OPEN)),
        Index("uq_managed_enrichments_plan", "person_id", "owner_id", "asset_id", "sha1", "plan_key", unique=True,
              sqlite_where=text(ENRICHMENT_KEPT), postgresql_where=text(ENRICHMENT_KEPT)),
        Index("ix_managed_enrichments_state", "state", "person_id"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id", ondelete="RESTRICT"), nullable=False)
    owner_id: Mapped[str] = mapped_column(String, nullable=False)
    asset_id: Mapped[str] = mapped_column(String, nullable=False)
    sha1: Mapped[str] = mapped_column(String, nullable=False)
    source_kind: Mapped[str] = mapped_column(String, nullable=False)
    receipt_id: Mapped[int] = mapped_column(ForeignKey("managed_import_receipts.id", ondelete="RESTRICT"), nullable=False)
    source_key: Mapped[str] = mapped_column(String, nullable=False)
    hold: Mapped[str] = mapped_column(String, nullable=False)
    plan: Mapped[str] = mapped_column(Text, nullable=False)
    plan_key: Mapped[str] = mapped_column(String, nullable=False)
    state: Mapped[str] = mapped_column(String, nullable=False)
    seen_snapshot: Mapped[str | None] = mapped_column(Text)
    before_snapshot: Mapped[str | None] = mapped_column(Text)
    after_snapshot: Mapped[str | None] = mapped_column(Text)
    written_fields: Mapped[str | None] = mapped_column(Text)
    result: Mapped[str | None] = mapped_column(Text)
    send_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    send_lease_until: Mapped[float | None] = mapped_column(Float)
    retry_after: Mapped[float | None] = mapped_column(Float)
    planned_at: Mapped[float] = mapped_column(Float, nullable=False)
    written_at: Mapped[float | None] = mapped_column(Float)
    verified_at: Mapped[float | None] = mapped_column(Float)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False)


class ManagedEnrichmentReceipt(Base):
    __tablename__ = "managed_enrichment_receipts"
    __table_args__ = (Index("ix_managed_enrichment_receipts_receipt", "receipt_id"),)
    enrichment_id: Mapped[int] = mapped_column(ForeignKey("managed_enrichments.id", ondelete="RESTRICT"), primary_key=True)
    receipt_id: Mapped[int] = mapped_column(ForeignKey("managed_import_receipts.id", ondelete="RESTRICT"), primary_key=True)
    linked_at: Mapped[float] = mapped_column(Float, nullable=False)
    handed_back_at: Mapped[float | None] = mapped_column(Float)


PART_INGEST_STATES = ("not_queued", "queued", "ingesting", "ingested", "refused", "failed")
INGEST_REFUSALS = ("missing", "not_plain", "empty", "not_a_zip", "damaged", "symlink_entry", "outside", "file_and_folder", "device_entry", "unreadable_entry",
                   "name_too_long", "duplicate_name", "too_many_entries", "too_large", "zip_bomb", "sidecars_too_big", "size_lies", "listing_differs", "bytes_differ")
INGEST_FAILURES = ("files", "database", "metadata", "placing", "memory", "unexpected")
INGEST_FAILURE_TYPE_LIMIT = 64
ENTRY_KINDS = ("media", "sidecar", "other")
ENTRY_OUTCOMES = ("listed", "placed", "review", "skipped", "copy", "waiting_sidecar", "waiting_export", "failed", "recorded")
Crc32 = Integer().with_variant(BigInteger(), "postgresql")


class ExportPart(Base):
    __tablename__ = "export_parts"
    __table_args__ = (
        UniqueConstraint("export_id", "number", name="uq_export_parts_number"),
        one_of("status", ("pending", "downloading", "done", "failed", "corrupt"), "ck_export_parts_status"),
        one_of("ingest_state", PART_INGEST_STATES, "ck_export_parts_ingest_state"),
        CheckConstraint(f"ingest_refusal IS NULL OR ingest_refusal IN ({', '.join(repr(v) for v in INGEST_REFUSALS)})", name="ck_export_parts_ingest_refusal"),
        CheckConstraint(f"ingest_failure IS NULL OR ingest_failure IN ({', '.join(repr(v) for v in INGEST_FAILURES)})", name="ck_export_parts_ingest_failure"),
        CheckConstraint(f"ingest_failure_type IS NULL OR length(ingest_failure_type) BETWEEN 1 AND {INGEST_FAILURE_TYPE_LIMIT}", name="ck_export_parts_ingest_failure_type"),
        CheckConstraint("entries IS NULL OR entries >= 0", name="ck_export_parts_entries"),
        CheckConstraint("entries_done >= 0 AND held >= 0 AND failed_items >= 0", name="ck_export_parts_ingest_counts"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    export_id: Mapped[int] = mapped_column(ForeignKey("exports.id", ondelete="CASCADE"), nullable=False)
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    filename: Mapped[str | None] = mapped_column(String)
    bytes: Mapped[int | None] = mapped_column(Bytes)
    downloads_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    sign_in_prompts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    status: Mapped[str] = mapped_column(String, nullable=False, default="pending", server_default="pending")
    bytes_done: Mapped[int | None] = mapped_column(Bytes)
    ingest_state: Mapped[str] = mapped_column(String, nullable=False, default="not_queued", server_default="not_queued")
    ingest_queued_at: Mapped[float | None] = mapped_column(Float)
    ingest_refusal: Mapped[str | None] = mapped_column(String)
    ingest_failure: Mapped[str | None] = mapped_column(String)
    ingest_failure_type: Mapped[str | None] = mapped_column(String)
    ingested_at: Mapped[float | None] = mapped_column(Float)
    entries: Mapped[int | None] = mapped_column(Integer)
    entries_done: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    held: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    failed_items: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    free_state: Mapped[str | None] = mapped_column(String)
    free_started_at: Mapped[float | None] = mapped_column(Float)
    freed_at: Mapped[float | None] = mapped_column(Float)
    bytes_freed: Mapped[int | None] = mapped_column(Bytes)
    free_kept_at: Mapped[float | None] = mapped_column(Float)
    free_kept_key: Mapped[str | None] = mapped_column(String)
    release_point_id: Mapped[int | None] = mapped_column(ForeignKey("recovery_points.id"))


class TakeoutEntry(Base):
    __tablename__ = "takeout_entries"
    __table_args__ = (
        UniqueConstraint("export_id", "part_number", "name", name="uq_takeout_entries_part_name"),
        ForeignKeyConstraint(["export_id", "part_number"], ["export_parts.export_id", "export_parts.number"], ondelete="CASCADE", name="fk_takeout_entries_part"),
        Index("ix_takeout_entries_export_outcome", "export_id", "outcome"),
        Index("ix_takeout_entries_export_sha1", "export_id", "sha1"),
        one_of("kind", ENTRY_KINDS, "ck_takeout_entries_kind"),
        one_of("outcome", ENTRY_OUTCOMES, "ck_takeout_entries_outcome"),
        CheckConstraint("crc32 BETWEEN 0 AND 4294967295", name="ck_takeout_entries_crc32"),
        CheckConstraint("bytes >= 0", name="ck_takeout_entries_bytes"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    export_id: Mapped[int] = mapped_column(Integer, nullable=False)
    part_number: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    bytes: Mapped[int] = mapped_column(Bytes, nullable=False)
    crc32: Mapped[int] = mapped_column(Crc32, nullable=False)
    outcome: Mapped[str] = mapped_column(String, nullable=False, default="listed", server_default="listed")
    metadata_pending: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    sha1: Mapped[str | None] = mapped_column(String)
    phash: Mapped[str | None] = mapped_column(String)
    captured_utc: Mapped[float | None] = mapped_column(Float)
    captured_local: Mapped[str | None] = mapped_column(String)
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    make: Mapped[str | None] = mapped_column(String)
    model: Mapped[str | None] = mapped_column(String)
    is_video: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    is_edited: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    edited_of: Mapped[str | None] = mapped_column(String)
    copy_of_id: Mapped[int | None] = mapped_column(ForeignKey("takeout_entries.id", ondelete="SET NULL"))
    sidecar_entry_id: Mapped[int | None] = mapped_column(ForeignKey("takeout_entries.id", ondelete="SET NULL"))
    decision_id: Mapped[int | None] = mapped_column(ForeignKey("dedupe_decisions.id", ondelete="SET NULL"))
    item_id: Mapped[int | None] = mapped_column(ForeignKey("media_items.id", ondelete="SET NULL"))
    held_path: Mapped[str | None] = mapped_column(String)
    held_state: Mapped[str | None] = mapped_column(String)
    held_freed_at: Mapped[float | None] = mapped_column(Float)
    held_release_point_id: Mapped[int | None] = mapped_column(ForeignKey("recovery_points.id"))
    listed_at: Mapped[float] = mapped_column(Float, nullable=False)
    done_at: Mapped[float | None] = mapped_column(Float)
    measured_run_id: Mapped[int | None] = mapped_column(Integer)


class TakeoutSidecar(Base):
    __tablename__ = "takeout_sidecars"
    __table_args__ = (
        UniqueConstraint("export_id", "part_number", "folder", "name", name="uq_takeout_sidecars_part_folder_name"),
        ForeignKeyConstraint(["export_id", "part_number"], ["export_parts.export_id", "export_parts.number"], ondelete="CASCADE", name="fk_takeout_sidecars_part"),
        UniqueConstraint("entry_id", name="uq_takeout_sidecars_entry"),
        Index("ix_takeout_sidecars_export_folder", "export_id", "folder"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    export_id: Mapped[int] = mapped_column(Integer, nullable=False)
    part_number: Mapped[int] = mapped_column(Integer, nullable=False)
    entry_id: Mapped[int] = mapped_column(ForeignKey("takeout_entries.id", ondelete="CASCADE"), nullable=False)
    folder: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)


class MediaItem(Base):
    __tablename__ = "media_items"
    __table_args__ = (
        UniqueConstraint("person_id", "path", name="uq_media_items_person_path"),
        Index("ix_media_items_person_sha1", "person_id", "sha1"),
        Index("ix_media_items_person_captured", "person_id", "captured_utc"),
        Index("ix_media_items_pixel_source_binding", "id", "person_id", unique=True),
        one_of("source", ("phone", "takeout"), "ck_media_items_source"),
        one_of("time_source", ("exif_offset", "gps_lookup", "sidecar", "unknown", "quicktime_utc", "sidecar_offset"), "ck_media_items_time_source"),
        one_of("gps_source", ("exif", "google", "none"), "ck_media_items_gps_source"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id", ondelete="CASCADE"), nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)
    path: Mapped[str] = mapped_column(String, nullable=False)
    sha1: Mapped[str] = mapped_column(String, nullable=False)
    bytes: Mapped[int] = mapped_column(Bytes, nullable=False)
    mtime: Mapped[float | None] = mapped_column(Float)
    phash: Mapped[str | None] = mapped_column(String)
    dhash: Mapped[str | None] = mapped_column(String)
    captured_utc: Mapped[float | None] = mapped_column(Float)
    immich_taken_utc: Mapped[float | None] = mapped_column(Float)
    captured_local: Mapped[str | None] = mapped_column(String)
    offset_minutes: Mapped[int | None] = mapped_column(Integer)
    time_source: Mapped[str] = mapped_column(String, nullable=False, default="unknown", server_default="unknown")
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    make: Mapped[str | None] = mapped_column(String)
    model: Mapped[str | None] = mapped_column(String)
    lat: Mapped[float | None] = mapped_column(Float)
    lon: Mapped[float | None] = mapped_column(Float)
    gps_source: Mapped[str] = mapped_column(String, nullable=False, default="none", server_default="none")
    confirmed_in_google: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    sidecar_json: Mapped[str | None] = mapped_column(Text)
    sidecar_from_still: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0")
    export_id: Mapped[int | None] = mapped_column(ForeignKey("exports.id", ondelete="SET NULL"))
    indexed_at: Mapped[float] = mapped_column(Float, nullable=False)


UNKNOWN_SHA1 = ""


def known_contents() -> ColumnElement[bool]:
    return MediaItem.sha1 != UNKNOWN_SHA1


def made_for(sha1: Any, size: Any) -> ColumnElement[bool]:
    decision = ManagedBackfillDecision
    return decision.action.not_in(BACKFILL_DECISION_MORE) | ((decision.sha1 == sha1) & (decision.bytes == size))


CATALOGUE_FOLDER = "immich-catalogue"


def on_unraid() -> ColumnElement[bool]:
    return ~(MediaItem.path.like(f"%/{CATALOGUE_FOLDER}/%") & ~MediaItem.path.like("%/originals/%"))


class LegacyFile(Base):
    __tablename__ = "legacy_files"
    __table_args__ = (
        UniqueConstraint("person_id", "path", name="uq_legacy_files_person_path"),
        one_of("status", ("matched", "unmatched", "failed"), "ck_legacy_files_status"),
        CheckConstraint("tier IS NULL OR tier BETWEEN 1 AND 5", name="ck_legacy_files_tier"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id", ondelete="CASCADE"), nullable=False)
    path: Mapped[str] = mapped_column(String, nullable=False)
    bytes: Mapped[int] = mapped_column(Bytes, nullable=False)
    mtime: Mapped[float] = mapped_column(Float, nullable=False)
    sha1: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    tier: Mapped[int | None] = mapped_column(Integer)
    matched_item_id: Mapped[int | None] = mapped_column(ForeignKey("media_items.id", ondelete="SET NULL"))
    original_item_id: Mapped[int | None] = mapped_column(ForeignKey("media_items.id", ondelete="SET NULL"))
    seen_at: Mapped[float] = mapped_column(Float, nullable=False)
    queued_at: Mapped[float | None] = mapped_column(Float)


class IndexSkip(Base):
    __tablename__ = "index_skips"
    __table_args__ = (UniqueConstraint("person_id", "path", name="uq_index_skips_person_path"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id", ondelete="CASCADE"), nullable=False)
    path: Mapped[str] = mapped_column(String, nullable=False)
    bytes: Mapped[int] = mapped_column(Bytes, nullable=False)
    mtime: Mapped[float] = mapped_column(Float, nullable=False)
    reason: Mapped[str] = mapped_column(String, nullable=False)
    skipped_at: Mapped[float] = mapped_column(Float, nullable=False)


class ImmichAsset(Base):
    __tablename__ = "immich_assets"
    __table_args__ = (
        UniqueConstraint("person_id", "asset_id", name="uq_immich_assets_person_asset"),
        one_of("status", ("stored", "waiting", "ignored", "failed", "cataloged"), "ck_immich_assets_status"),
        one_of("kind", ("photo", "live_video"), "ck_immich_assets_kind"),
        Index("ix_immich_assets_original_item", "original_item_id"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id", ondelete="CASCADE"), nullable=False)
    asset_id: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    sha1: Mapped[str] = mapped_column(String, nullable=False)
    linked_asset_id: Mapped[str | None] = mapped_column(String)
    original_item_id: Mapped[int | None] = mapped_column(ForeignKey("media_items.id", ondelete="SET NULL"))
    seen_at: Mapped[float] = mapped_column(Float, nullable=False)
    queued_at: Mapped[float | None] = mapped_column(Float)
    pixel_refusal: Mapped[str | None] = mapped_column(String)
    pixel_checked_at: Mapped[float | None] = mapped_column(Float)
    pixel_proved_at: Mapped[float | None] = mapped_column(Float)


class DedupeDecision(Base):
    __tablename__ = "dedupe_decisions"
    __table_args__ = (
        CheckConstraint("tier BETWEEN 1 AND 5", name="ck_dedupe_decisions_tier"),
        one_of("decided_by", ("auto", "owner"), "ck_dedupe_decisions_decided_by"),
        UniqueConstraint("export_id", "source_path", name="uq_dedupe_decisions_export_source"),
        Index("ix_dedupe_decisions_takeout_item", "takeout_item_id"),
        Index("ix_dedupe_decisions_matched_item", "matched_item_id"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    export_id: Mapped[int] = mapped_column(ForeignKey("exports.id", ondelete="CASCADE"), nullable=False)
    account_id: Mapped[int] = mapped_column(ForeignKey("google_accounts.id", ondelete="CASCADE"), nullable=False)
    source_path: Mapped[str | None] = mapped_column(String)
    person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id", ondelete="SET NULL"))
    takeout_item_id: Mapped[int | None] = mapped_column(ForeignKey("media_items.id", ondelete="SET NULL"))
    matched_item_id: Mapped[int | None] = mapped_column(ForeignKey("media_items.id", ondelete="SET NULL"))
    tier: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    decided_by: Mapped[str] = mapped_column(String, nullable=False)
    decided_at: Mapped[float] = mapped_column(Float, nullable=False)
    reversed_at: Mapped[float | None] = mapped_column(Float)


class PixelCopy(Base):
    __tablename__ = "pixel_copies"
    __table_args__ = (
        UniqueConstraint("pixel_id", "item_id", name="uq_pixel_copies_pixel_item"),
        Index("ix_pixel_copies_pixel_state", "pixel_id", "state"),
        Index("ix_pixel_copies_item", "item_id"),
        Index("ix_pixel_copies_source_binding", "id", "pixel_id", "item_id", "person_id", unique=True),
        one_of("state", ("queued", "placed", "pruned"), "ck_pixel_copies_state"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    pixel_id: Mapped[int] = mapped_column(ForeignKey("pixels.id", ondelete="CASCADE"), nullable=False)
    item_id: Mapped[int] = mapped_column(ForeignKey("media_items.id", ondelete="CASCADE"), nullable=False)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id", ondelete="CASCADE"), nullable=False)
    state: Mapped[str] = mapped_column(String, nullable=False, default="queued", server_default="queued")
    name: Mapped[str | None] = mapped_column(String)
    bytes: Mapped[int] = mapped_column(Bytes, nullable=False)
    sha1: Mapped[str] = mapped_column(String, nullable=False)
    queued_at: Mapped[float] = mapped_column(Float, nullable=False)
    placed_at: Mapped[float | None] = mapped_column(Float)
    pruned_at: Mapped[float | None] = mapped_column(Float)
    requeued: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    always_send: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    seen_again_at: Mapped[float | None] = mapped_column(Float)
    checked_at: Mapped[float | None] = mapped_column(Float)
    checked_identity: Mapped[str | None] = mapped_column(String)


class ManagedPixelSource(Base):
    __tablename__ = "managed_pixel_sources"
    __table_args__ = (
        UniqueConstraint("copy_id", "generation", "google_account_id", name="uq_managed_pixel_sources_generation"),
        ForeignKeyConstraint(["copy_id", "pixel_id", "item_id", "person_id"],
                             ["pixel_copies.id", "pixel_copies.pixel_id", "pixel_copies.item_id", "pixel_copies.person_id"],
                             ondelete="RESTRICT", name="fk_managed_pixel_sources_copy"),
        ForeignKeyConstraint(["item_id", "person_id"], ["media_items.id", "media_items.person_id"],
                             ondelete="RESTRICT", name="fk_managed_pixel_sources_item"),
        ForeignKeyConstraint(["version_id", "person_id", "owner_id", "asset_id", "sha1", "bytes"],
                             ["managed_asset_versions.id", "managed_asset_versions.person_id", "managed_asset_versions.owner_id",
                              "managed_asset_versions.asset_id", "managed_asset_versions.sha1", "managed_asset_versions.bytes"],
                             ondelete="RESTRICT", name="fk_managed_pixel_sources_version"),
        CheckConstraint("generation >= 0 AND bytes >= 0", name="ck_managed_pixel_sources_counts"),
        CheckConstraint("length(destination_email) > 0", name="ck_managed_pixel_sources_destination"),
        Index("ix_managed_pixel_sources_version", "version_id"),
        Index("ix_managed_pixel_sources_item", "item_id", "person_id"),
        Index("ix_managed_pixel_sources_account", "google_account_id"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    copy_id: Mapped[int] = mapped_column(Integer, nullable=False)
    pixel_id: Mapped[int] = mapped_column(Integer, nullable=False)
    item_id: Mapped[int] = mapped_column(Integer, nullable=False)
    person_id: Mapped[int] = mapped_column(Integer, nullable=False)
    version_id: Mapped[int] = mapped_column(Integer, nullable=False)
    owner_id: Mapped[str] = mapped_column(String, nullable=False)
    asset_id: Mapped[str] = mapped_column(String, nullable=False)
    sha1: Mapped[str] = mapped_column(String, nullable=False)
    bytes: Mapped[int] = mapped_column(Bytes, nullable=False)
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    google_account_id: Mapped[int] = mapped_column(ForeignKey("google_accounts.id", ondelete="RESTRICT"), nullable=False)
    destination_email: Mapped[str] = mapped_column(String, nullable=False)
    copy_snapshot: Mapped[str] = mapped_column(Text, nullable=False)
    recorded_at: Mapped[float] = mapped_column(Float, nullable=False)


class DuplicateRemoval(Base):
    __tablename__ = "duplicate_removals"
    __table_args__ = (
        Index("ix_duplicate_removals_person_state", "person_id", "state"),
        one_of("state", ("pending", "removed", "refused"), "ck_duplicate_removals_state"),
        one_of("rule", ("identical", "phone_better", "takeout_better"), "ck_duplicate_removals_rule"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id", ondelete="CASCADE"), nullable=False)
    decision_id: Mapped[int | None] = mapped_column(ForeignKey("dedupe_decisions.id", ondelete="CASCADE"))
    kept_item_id: Mapped[int | None] = mapped_column(ForeignKey("media_items.id", ondelete="SET NULL"))
    removed_item_id: Mapped[int | None] = mapped_column(ForeignKey("media_items.id", ondelete="SET NULL"))
    kept_path: Mapped[str] = mapped_column(String, nullable=False)
    kept_sha1: Mapped[str] = mapped_column(String, nullable=False)
    removed_path: Mapped[str] = mapped_column(String, nullable=False)
    removed_sha1: Mapped[str] = mapped_column(String, nullable=False)
    removed_source: Mapped[str] = mapped_column(String, nullable=False)
    rule: Mapped[str] = mapped_column(String, nullable=False)
    tier: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String, nullable=False)
    reason: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[float] = mapped_column(Float, nullable=False)
    removed_at: Mapped[float | None] = mapped_column(Float)


THIRD_COPY_STATES = ("pending", "removed", "refused")


class ThirdCopyRemoval(Base):
    __tablename__ = "third_copy_removals"
    __table_args__ = (
        one_of("state", THIRD_COPY_STATES, "ck_third_copy_removals_state"),
        CheckConstraint("length(sha1) = 40 AND bytes > 0 AND length(path) > 0 AND length(asset_id) > 0 AND length(owner_id) > 0",
                        name="ck_third_copy_removals_identity"),
        CheckConstraint("google_tier IS NULL OR google_tier IN (1, 2)", name="ck_third_copy_removals_tier"),
        CheckConstraint("(state = 'removed') = (removed_at IS NOT NULL)", name="ck_third_copy_removals_removed"),
        CheckConstraint("state != 'refused' OR reason IS NOT NULL", name="ck_third_copy_removals_reason"),
        Index("ix_third_copy_removals_person_state", "person_id", "state"),
        Index("ix_third_copy_removals_item", "item_id"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id", ondelete="RESTRICT"), nullable=False)
    item_id: Mapped[int | None] = mapped_column(ForeignKey("media_items.id", ondelete="SET NULL"))
    group_key: Mapped[str] = mapped_column(String, nullable=False)
    path: Mapped[str] = mapped_column(String, nullable=False)
    sha1: Mapped[str] = mapped_column(String, nullable=False)
    bytes: Mapped[int] = mapped_column(Bytes, nullable=False)
    version_id: Mapped[int | None] = mapped_column(ForeignKey("managed_asset_versions.id", ondelete="RESTRICT"))
    owner_id: Mapped[str] = mapped_column(String, nullable=False)
    asset_id: Mapped[str] = mapped_column(String, nullable=False)
    immich_evidence: Mapped[str] = mapped_column(Text, nullable=False)
    google_decision_id: Mapped[int | None] = mapped_column(ForeignKey("dedupe_decisions.id", ondelete="SET NULL"))
    google_tier: Mapped[int | None] = mapped_column(Integer)
    google_evidence: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(String, nullable=False, default="pending", server_default="pending")
    reason: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[float] = mapped_column(Float, nullable=False)
    removed_at: Mapped[float | None] = mapped_column(Float)


class ThirdCopyCheck(Base):
    __tablename__ = "third_copy_checks"
    __table_args__ = (Index("ix_third_copy_checks_person_checked", "person_id", "checked_at"),)
    item_id: Mapped[int] = mapped_column(ForeignKey("media_items.id", ondelete="CASCADE"), primary_key=True, autoincrement=False)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id", ondelete="CASCADE"), nullable=False)
    checked_at: Mapped[float] = mapped_column(Float, nullable=False)
    reason: Mapped[str | None] = mapped_column(String)


class TickAttempt(Base):
    __tablename__ = "tick_attempts"
    __table_args__ = (
        CheckConstraint("outcome IS NULL OR outcome IN ('done', 'unchanged', 'failed', 'not_reached')", name="ck_tick_attempts_outcome"),
        CheckConstraint("tries >= 0 AND (signature IS NULL) = (tries = 0) AND (signature IS NULL) = (next_try_at IS NULL) AND (signature IS NULL) = (waited_from IS NULL)",
                        name="ck_tick_attempts_wait"),
        CheckConstraint("signature IS NULL OR length(signature) = 64", name="ck_tick_attempts_signature"),
    )
    kind: Mapped[str] = mapped_column(String, primary_key=True)
    number: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    step: Mapped[str | None] = mapped_column(String)
    outcome: Mapped[str | None] = mapped_column(String)
    signature: Mapped[str | None] = mapped_column(String(64))
    tries: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    last_try_at: Mapped[float | None] = mapped_column(Float)
    waited_from: Mapped[float | None] = mapped_column(Float)
    next_try_at: Mapped[float | None] = mapped_column(Float)
    tick_started_at: Mapped[float | None] = mapped_column(Float)
    step_started_at: Mapped[float | None] = mapped_column(Float)


RUN_REQUEST_OPEN = "state IN ('queued', 'running')"


class RunRequest(Base):
    __tablename__ = "run_requests"
    __table_args__ = (
        one_of("kind", ("hold", "backfill"), "ck_run_requests_kind"),
        one_of("state", ("queued", "running", "done", "failed"), "ck_run_requests_state"),
        CheckConstraint("outcome IS NULL OR outcome IN ('done', 'unchanged', 'failed', 'nothing')", name="ck_run_requests_outcome"),
        CheckConstraint("(state = 'queued') = (started_at IS NULL) AND (state IN ('done', 'failed')) = (finished_at IS NOT NULL) "
                        "AND (state IN ('done', 'failed')) = (outcome IS NOT NULL)", name="ck_run_requests_times"),
        CheckConstraint("result IS NULL OR length(result) <= 300", name="ck_run_requests_result"),
        Index("ix_run_requests_item", "kind", "item_id", "id"),
        Index("ix_run_requests_state", "state", "id"),
        Index("uq_run_requests_open", "kind", "item_id", unique=True, sqlite_where=text(RUN_REQUEST_OPEN), postgresql_where=text(RUN_REQUEST_OPEN)),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    item_id: Mapped[int] = mapped_column(Integer, nullable=False)
    asked_by_person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id", ondelete="SET NULL"))
    asked_at: Mapped[float] = mapped_column(Float, nullable=False)
    state: Mapped[str] = mapped_column(String, nullable=False, default="queued", server_default="queued")
    step: Mapped[str | None] = mapped_column(String)
    outcome: Mapped[str | None] = mapped_column(String)
    result: Mapped[str | None] = mapped_column(String)
    started_at: Mapped[float | None] = mapped_column(Float)
    finished_at: Mapped[float | None] = mapped_column(Float)


class ReviewItem(Base):
    __tablename__ = "review_items"
    __table_args__ = (one_of("status", ("pending", "kept_both", "skipped", "undone"), "ck_review_items_status"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    decision_id: Mapped[int] = mapped_column(ForeignKey("dedupe_decisions.id", ondelete="CASCADE"), nullable=False, unique=True)
    status: Mapped[str] = mapped_column(String, nullable=False, default="pending", server_default="pending")
    hold_path: Mapped[str | None] = mapped_column(String)
    resolved_at: Mapped[float | None] = mapped_column(Float)
    sidecar_json: Mapped[str | None] = mapped_column(Text)
    hold_sha1: Mapped[str | None] = mapped_column(String)
    sidecar_from_still: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    hold_free_state: Mapped[str | None] = mapped_column(String)
    hold_release_point_id: Mapped[int | None] = mapped_column(ForeignKey("recovery_points.id"))


class ImportRun(Base):
    __tablename__ = "import_runs"
    __table_args__ = (Index("ix_import_runs_export", "export_id", "id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    export_id: Mapped[int] = mapped_column(ForeignKey("exports.id", ondelete="CASCADE"), nullable=False)
    started: Mapped[float] = mapped_column(Float, nullable=False)
    finished: Mapped[float | None] = mapped_column(Float)
    stage: Mapped[str | None] = mapped_column(String)
    added: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    skipped_t1: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    skipped_t2: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    skipped_t3: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    review: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    missing_gps: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    unmatched_by_person: Mapped[str | None] = mapped_column(Text)
    failed: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    repeated: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    not_imported: Mapped[str | None] = mapped_column(Text)
    orphan_sidecars: Mapped[int | None] = mapped_column(Integer)
    unpaired_media: Mapped[int | None] = mapped_column(Integer)
    sidecars_unreadable: Mapped[int | None] = mapped_column(Integer)
    sidecars_repaired: Mapped[int | None] = mapped_column(Integer)
    paths_renamed: Mapped[int | None] = mapped_column(Integer)
    sidecars_differ: Mapped[int | None] = mapped_column(Integer)
    changed_people: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String, nullable=False, default="running", server_default="running")
    error: Mapped[str | None] = mapped_column(Text)
    phase: Mapped[str | None] = mapped_column(String)
    phase_done: Mapped[int | None] = mapped_column(Integer)
    phase_total: Mapped[int | None] = mapped_column(Integer)
    sidecars_checked: Mapped[int | None] = mapped_column(Integer)


class BrowserJob(Base):
    __tablename__ = "browser_jobs"
    __table_args__ = (one_of("status", ("queued", "running", "waiting_for_user", "done", "failed"), "ck_browser_jobs_status"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("google_accounts.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="queued", server_default="queued")
    payload: Mapped[str | None] = mapped_column(Text)
    result: Mapped[str | None] = mapped_column(Text)
    created: Mapped[float] = mapped_column(Float, nullable=False)
    started: Mapped[float | None] = mapped_column(Float)
    heartbeat: Mapped[float | None] = mapped_column(Float)
    finished: Mapped[float | None] = mapped_column(Float)
    failure_dir: Mapped[str | None] = mapped_column(String)
    message: Mapped[str | None] = mapped_column(Text)


class Alert(Base):
    __tablename__ = "alerts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    subject: Mapped[str] = mapped_column(String, nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    link: Mapped[str | None] = mapped_column(String)
    opened: Mapped[float] = mapped_column(Float, nullable=False)
    last_sent: Mapped[float | None] = mapped_column(Float)
    sent_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    closed: Mapped[float | None] = mapped_column(Float)
    person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id", ondelete="SET NULL"))
    account_id: Mapped[int | None] = mapped_column(ForeignKey("google_accounts.id", ondelete="SET NULL"))
    push_due: Mapped[float | None] = mapped_column(Float)
    __table_args__ = (Index("ix_alerts_key", "key"),)


class Event(Base):
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    time: Mapped[float] = mapped_column(Float, nullable=False)
    type: Mapped[str] = mapped_column(String, nullable=False)
    subject: Mapped[str] = mapped_column(String, nullable=False)
    detail: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (Index("ix_events_time", "time"), Index("ix_events_subject_type", "subject", "type"), Index("ix_events_subject", "subject", "time"))


class AuthPending(Base):
    __tablename__ = "auth_pending"
    __table_args__ = (one_of("kind", ("web",), "ck_auth_pending_kind"),)
    state: Mapped[str] = mapped_column(String, primary_key=True)
    nonce: Mapped[str] = mapped_column(String, nullable=False)
    verifier: Mapped[str] = mapped_column(String, nullable=False)
    next: Mapped[str | None] = mapped_column(String)
    kind: Mapped[str] = mapped_column(String, nullable=False, default="web", server_default="web")
    created: Mapped[float] = mapped_column(Float, nullable=False)


class User(Base):
    __tablename__ = "users"
    sub: Mapped[str] = mapped_column(String, primary_key=True)
    email: Mapped[str | None] = mapped_column(String)
    email_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    name: Mapped[str | None] = mapped_column(String)
    groups: Mapped[str | None] = mapped_column(Text)
    last_seen: Mapped[float | None] = mapped_column(Float)
    access_ended_at: Mapped[float | None] = mapped_column(Float)
    access_refused_at: Mapped[float | None] = mapped_column(Float)


class AuthSession(Base):
    __tablename__ = "auth_sessions"
    token_hash: Mapped[str] = mapped_column(String, primary_key=True)
    sub: Mapped[str] = mapped_column(ForeignKey("users.sub", ondelete="CASCADE"), nullable=False)
    created: Mapped[float] = mapped_column(Float, nullable=False)
    expires: Mapped[float | None] = mapped_column(Float)
    refresh_token_sealed: Mapped[str | None] = mapped_column(Text)
    last_checked: Mapped[float | None] = mapped_column(Float)
    cookie_renewed: Mapped[float | None] = mapped_column(Float)


OAUTH_AUTH_METHODS = ("none", "client_secret_post", "client_secret_basic")
OAUTH_TOKEN_KINDS = ("access", "refresh")


class OAuthClient(Base):
    __tablename__ = "oauth_clients"
    __table_args__ = (one_of("auth_method", OAUTH_AUTH_METHODS, "ck_oauth_clients_auth_method"),)
    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str | None] = mapped_column(String)
    redirect_uris: Mapped[str] = mapped_column(Text, nullable=False)
    auth_method: Mapped[str] = mapped_column(String, nullable=False)
    secret_hash: Mapped[str | None] = mapped_column(String)
    created: Mapped[float] = mapped_column(Float, nullable=False)
    last_used: Mapped[float | None] = mapped_column(Float)


class OAuthGrant(Base):
    __tablename__ = "oauth_grants"
    __table_args__ = (Index("ix_oauth_grants_client_id", "client_id"), {"sqlite_autoincrement": True})
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client_id: Mapped[str] = mapped_column(ForeignKey("oauth_clients.id", ondelete="CASCADE"), nullable=False)
    sub: Mapped[str | None] = mapped_column(String)
    email: Mapped[str | None] = mapped_column(String)
    scope: Mapped[str] = mapped_column(String, nullable=False)
    resource: Mapped[str] = mapped_column(String, nullable=False)
    created: Mapped[float] = mapped_column(Float, nullable=False)
    last_used: Mapped[float | None] = mapped_column(Float)
    revoked: Mapped[float | None] = mapped_column(Float)
    revoked_reason: Mapped[str | None] = mapped_column(String)


class OAuthCode(Base):
    __tablename__ = "oauth_codes"
    __table_args__ = (Index("ix_oauth_codes_grant_id", "grant_id"),)
    code_hash: Mapped[str] = mapped_column(String, primary_key=True)
    client_id: Mapped[str] = mapped_column(ForeignKey("oauth_clients.id", ondelete="CASCADE"), nullable=False)
    grant_id: Mapped[int] = mapped_column(ForeignKey("oauth_grants.id", ondelete="CASCADE"), nullable=False)
    redirect_uri: Mapped[str] = mapped_column(Text, nullable=False)
    code_challenge: Mapped[str] = mapped_column(String, nullable=False)
    resource: Mapped[str] = mapped_column(String, nullable=False)
    created: Mapped[float] = mapped_column(Float, nullable=False)
    used: Mapped[float | None] = mapped_column(Float)


class OAuthToken(Base):
    __tablename__ = "oauth_tokens"
    __table_args__ = (one_of("kind", OAUTH_TOKEN_KINDS, "ck_oauth_tokens_kind"), Index("ix_oauth_tokens_grant_id", "grant_id"))
    token_hash: Mapped[str] = mapped_column(String, primary_key=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    grant_id: Mapped[int] = mapped_column(ForeignKey("oauth_grants.id", ondelete="CASCADE"), nullable=False)
    created: Mapped[float] = mapped_column(Float, nullable=False)
    expires: Mapped[float] = mapped_column(Float, nullable=False)
    consumed: Mapped[float | None] = mapped_column(Float)
    replaced_by: Mapped[str | None] = mapped_column(String)


class OAuthConsent(Base):
    __tablename__ = "oauth_consents"
    token_hash: Mapped[str] = mapped_column(String, primary_key=True)
    params: Mapped[str] = mapped_column(Text, nullable=False)
    created: Mapped[float] = mapped_column(Float, nullable=False)


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String, primary_key=True)
    value: Mapped[str | None] = mapped_column(Text)


class StoredSetting(Base):
    __tablename__ = "stored_settings"
    __table_args__ = (CheckConstraint("(value IS NULL) <> (value_sealed IS NULL)", name="ck_stored_settings_one_value"),)
    name: Mapped[str] = mapped_column(String, primary_key=True)
    value: Mapped[str | None] = mapped_column(Text)
    value_sealed: Mapped[str | None] = mapped_column(Text)
    updated: Mapped[float] = mapped_column(Float, nullable=False)


ATTESTATION_KINDS = ("restore_rehearsal", "remote_deletion_boundary")
REHEARSAL_DATABASES = ("sqlite", "postgresql")
ATTESTATION_SHAPE = ("(kind = 'restore_rehearsal' AND rehearsed_on IS NOT NULL AND immich_version IS NOT NULL AND darkroom_version IS NOT NULL AND database_kind IS NOT NULL "
                     "AND boundary_text_sha256 IS NULL) OR "
                     "(kind = 'remote_deletion_boundary' AND rehearsed_on IS NULL AND immich_version IS NULL AND darkroom_version IS NULL AND database_kind IS NULL "
                     "AND boundary_text_sha256 IS NOT NULL)")
ATTESTATION_DIGEST = "boundary_text_sha256 IS NULL OR (length(boundary_text_sha256) = 64 AND ltrim(boundary_text_sha256, '0123456789abcdef') = '')"
ACTIVE_ATTESTATION = "withdrawn_at IS NULL"


class RetentionAttestation(Base):
    __tablename__ = "retention_attestations"
    __table_args__ = (
        one_of("kind", ATTESTATION_KINDS, "ck_retention_attestations_kind"),
        one_of("database_kind", REHEARSAL_DATABASES, "ck_retention_attestations_database_kind"),
        CheckConstraint(ATTESTATION_SHAPE, name="ck_retention_attestations_shape"),
        CheckConstraint(ATTESTATION_DIGEST, name="ck_retention_attestations_boundary_digest"),
        CheckConstraint("length(evidence_url) > 0", name="ck_retention_attestations_evidence"),
        Index("uq_retention_attestations_active_kind", "kind", unique=True, sqlite_where=text(ACTIVE_ATTESTATION), postgresql_where=text(ACTIVE_ATTESTATION)),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    recorded_at: Mapped[float] = mapped_column(Float, nullable=False)
    evidence_url: Mapped[str] = mapped_column(String, nullable=False)
    rehearsed_on: Mapped[str | None] = mapped_column(String)
    immich_version: Mapped[str | None] = mapped_column(String)
    darkroom_version: Mapped[str | None] = mapped_column(String)
    database_kind: Mapped[str | None] = mapped_column(String)
    boundary_text_sha256: Mapped[str | None] = mapped_column(String)
    withdrawn_at: Mapped[float | None] = mapped_column(Float)


RECOVERY_POINT_STATES = ("open", "succeeded", "failed", "abandoned")
RECOVERY_POINT_FAILURES = ("reported_failed", "scopes_missing", "not_finished", "immich_unreachable")
MANIFEST_SOURCES = ("receipt", "version")
HEX_DIGEST = "length({column}) = {size} AND ltrim({column}, '0123456789abcdef') = ''"
RECOVERY_POINT_SHAPE = ("(state = 'open' AND finished_at IS NULL AND taken_at IS NULL AND kept_until IS NULL AND scopes IS NULL AND failure IS NULL) OR "
                        "(state = 'succeeded' AND finished_at IS NOT NULL AND taken_at IS NOT NULL AND kept_until IS NOT NULL AND scopes IS NOT NULL AND failure IS NULL) OR "
                        "(state IN ('failed', 'abandoned') AND failure IS NOT NULL)")
RECOVERY_POINT_TIMES = "taken_at IS NULL OR (finished_at IS NOT NULL AND opened_at <= taken_at AND taken_at <= finished_at)"
RECOVERY_POINT_FAILURE_CODES = f"failure IS NULL OR failure IN ({', '.join(repr(v) for v in RECOVERY_POINT_FAILURES)})"


class RecoveryPoint(Base):
    __tablename__ = "recovery_points"
    __table_args__ = (
        one_of("state", RECOVERY_POINT_STATES, "ck_recovery_points_state"),
        CheckConstraint(RECOVERY_POINT_SHAPE, name="ck_recovery_points_shape"),
        CheckConstraint(RECOVERY_POINT_TIMES, name="ck_recovery_points_times"),
        CheckConstraint(RECOVERY_POINT_FAILURE_CODES, name="ck_recovery_points_failure"),
        CheckConstraint("manifest_count >= 0", name="ck_recovery_points_manifest_count"),
        CheckConstraint(HEX_DIGEST.format(column="manifest_sha256", size=64), name="ck_recovery_points_manifest_digest"),
        Index("ix_recovery_points_state_opened", "state", "opened_at"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    opened_at: Mapped[float] = mapped_column(Float, nullable=False)
    state: Mapped[str] = mapped_column(String, nullable=False)
    manifest_count: Mapped[int] = mapped_column(Integer, nullable=False)
    manifest_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    finished_at: Mapped[float | None] = mapped_column(Float)
    taken_at: Mapped[float | None] = mapped_column(Float)
    kept_until: Mapped[float | None] = mapped_column(Float)
    scopes: Mapped[str | None] = mapped_column(String)
    tool: Mapped[str | None] = mapped_column(String(32))
    snapshot_ref: Mapped[str | None] = mapped_column(String(128))
    failure: Mapped[str | None] = mapped_column(String)


class RecoveryPointAsset(Base):
    __tablename__ = "recovery_point_assets"
    __table_args__ = (
        one_of("source", MANIFEST_SOURCES, "ck_recovery_point_assets_source"),
        CheckConstraint("length(owner_id) > 0 AND length(asset_id) > 0", name="ck_recovery_point_assets_identity"),
        CheckConstraint(HEX_DIGEST.format(column="sha1", size=40), name="ck_recovery_point_assets_sha1"),
    )
    recovery_point_id: Mapped[int] = mapped_column(ForeignKey("recovery_points.id", ondelete="CASCADE"), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String, primary_key=True)
    asset_id: Mapped[str] = mapped_column(String, primary_key=True)
    sha1: Mapped[str] = mapped_column(String(40), nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)

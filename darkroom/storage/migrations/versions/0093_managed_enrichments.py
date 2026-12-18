from alembic import op
import sqlalchemy as sa


revision = "0093"
down_revision = "0092"
branch_labels = None
depends_on = None

STATES = ("planned", "outcome_unknown", "written", "verified", "mismatch", "conflict", "nothing_to_fill", "refused", "cancelled")
SENT = ("outcome_unknown", "written", "verified", "mismatch", "conflict")
OPEN = "state IN ('planned', 'outcome_unknown', 'written')"
KEPT = "state != 'cancelled'"


def quoted(values: tuple[str, ...]) -> str:
    return ", ".join(repr(value) for value in values)


def begin_sqlite_ddl(connection: sa.Connection) -> None:
    if connection.dialect.name != "sqlite":
        return
    driver = connection.connection.driver_connection
    assert driver is not None
    if not driver.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def upgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    op.create_table(
        "managed_enrichments",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("person_id", sa.Integer(), nullable=False),
        sa.Column("owner_id", sa.String(), nullable=False),
        sa.Column("asset_id", sa.String(), nullable=False),
        sa.Column("sha1", sa.String(), nullable=False),
        sa.Column("source_kind", sa.String(), nullable=False),
        sa.Column("receipt_id", sa.Integer(), nullable=False),
        sa.Column("source_key", sa.String(), nullable=False),
        sa.Column("hold", sa.String(), nullable=False),
        sa.Column("plan", sa.Text(), nullable=False),
        sa.Column("plan_key", sa.String(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("seen_snapshot", sa.Text(), nullable=True),
        sa.Column("before_snapshot", sa.Text(), nullable=True),
        sa.Column("after_snapshot", sa.Text(), nullable=True),
        sa.Column("written_fields", sa.Text(), nullable=True),
        sa.Column("result", sa.Text(), nullable=True),
        sa.Column("send_attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("send_lease_until", sa.Float(), nullable=True),
        sa.Column("retry_after", sa.Float(), nullable=True),
        sa.Column("planned_at", sa.Float(), nullable=False),
        sa.Column("written_at", sa.Float(), nullable=True),
        sa.Column("verified_at", sa.Float(), nullable=True),
        sa.Column("updated_at", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["person_id"], ["people.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["receipt_id"], ["managed_import_receipts.id"], ondelete="RESTRICT"),
        sa.CheckConstraint(f"state IN ({quoted(STATES)})", name="ck_managed_enrichments_state"),
        sa.CheckConstraint("source_kind IN ('receipt')", name="ck_managed_enrichments_source_kind"),
        sa.CheckConstraint("hold IN ('not_enriched', 'not_settled')", name="ck_managed_enrichments_hold"),
        sa.CheckConstraint("length(sha1) = 40 AND length(plan_key) = 64 AND length(asset_id) > 0 AND length(owner_id) > 0 AND length(plan) > 2",
                           name="ck_managed_enrichments_identity"),
        sa.CheckConstraint("send_attempts >= 0 AND send_attempts <= 3", name="ck_managed_enrichments_attempts"),
        sa.CheckConstraint(f"state NOT IN ({quoted(SENT)}) OR (before_snapshot IS NOT NULL AND written_fields IS NOT NULL AND send_attempts > 0)",
                           name="ck_managed_enrichments_baseline"),
    )
    op.create_index("ix_managed_enrichments_state", "managed_enrichments", ["state", "person_id"])
    op.create_index("uq_managed_enrichments_open", "managed_enrichments", ["person_id", "owner_id", "asset_id", "sha1"], unique=True,
                    sqlite_where=sa.text(OPEN), postgresql_where=sa.text(OPEN))
    op.create_index("uq_managed_enrichments_plan", "managed_enrichments", ["person_id", "owner_id", "asset_id", "sha1", "plan_key"], unique=True,
                    sqlite_where=sa.text(KEPT), postgresql_where=sa.text(KEPT))
    op.create_table(
        "managed_enrichment_receipts",
        sa.Column("enrichment_id", sa.Integer(), nullable=False),
        sa.Column("receipt_id", sa.Integer(), nullable=False),
        sa.Column("linked_at", sa.Float(), nullable=False),
        sa.Column("handed_back_at", sa.Float(), nullable=True),
        sa.PrimaryKeyConstraint("enrichment_id", "receipt_id"),
        sa.ForeignKeyConstraint(["enrichment_id"], ["managed_enrichments.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["receipt_id"], ["managed_import_receipts.id"], ondelete="RESTRICT"),
    )
    op.create_index("ix_managed_enrichment_receipts_receipt", "managed_enrichment_receipts", ["receipt_id"])


def downgrade() -> None:
    connection = op.get_bind()
    begin_sqlite_ddl(connection)
    tables = sa.inspect(connection).get_table_names()
    if "managed_enrichments" in tables and connection.exec_driver_sql("SELECT 1 FROM managed_enrichments LIMIT 1").first() is not None:
        raise RuntimeError("enrichment plans are kept: their rows are the before and after record of what was planned for Immich")
    if "managed_enrichment_receipts" in tables:
        op.drop_index("ix_managed_enrichment_receipts_receipt", table_name="managed_enrichment_receipts")
        op.drop_table("managed_enrichment_receipts")
    if "managed_enrichments" in tables:
        op.drop_index("uq_managed_enrichments_plan", table_name="managed_enrichments")
        op.drop_index("uq_managed_enrichments_open", table_name="managed_enrichments")
        op.drop_index("ix_managed_enrichments_state", table_name="managed_enrichments")
        op.drop_table("managed_enrichments")

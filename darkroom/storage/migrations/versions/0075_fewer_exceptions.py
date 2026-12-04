from alembic import op
import sqlalchemy as sa


revision = "0075"
down_revision = "0074"
branch_labels = None
depends_on = None

TABLE = "managed_backfill_items"
GAPS = "managed_enrichment_gaps"
TRASHED_FACTS = '{"kind": "trashed"}'
RULES = {
    "ck_managed_backfill_items_outcome": ("outcome IN ('mapped', 'exception', 'covered')", "outcome IN ('mapped', 'exception', 'covered', 'declined')"),
    "ck_managed_backfill_items_mapped": ("outcome = 'exception' OR version_id IS NOT NULL", "outcome IN ('exception', 'declined') OR version_id IS NOT NULL"),
    "ck_managed_backfill_items_reason": ("outcome IN ('mapped', 'covered') OR reason IS NOT NULL", "outcome IN ('mapped', 'covered', 'declined') OR reason IS NOT NULL"),
}
DECLINED = "ck_managed_backfill_items_declined"
DECLINED_RULE = "outcome != 'declined' OR (reason IS NULL AND version_id IS NULL)"


def begin_sqlite_ddl(connection: sa.Connection) -> None:
    if connection.dialect.name != "sqlite":
        return
    driver = connection.connection.driver_connection
    assert driver is not None
    if not driver.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def rules(position: int, declined: bool) -> None:
    if op.get_bind().dialect.name == "postgresql":
        if not declined:
            op.drop_constraint(DECLINED, TABLE, type_="check")
        for name, texts in RULES.items():
            op.drop_constraint(name, TABLE, type_="check")
            op.create_check_constraint(name, TABLE, texts[position])
        if declined:
            op.create_check_constraint(DECLINED, TABLE, DECLINED_RULE)
        return
    with op.batch_alter_table(TABLE, schema=None, recreate="always") as batch_op:
        if not declined:
            batch_op.drop_constraint(DECLINED, type_="check")
        for name, texts in RULES.items():
            batch_op.drop_constraint(name, type_="check")
            batch_op.create_check_constraint(name, texts[position])
        if declined:
            batch_op.create_check_constraint(DECLINED, DECLINED_RULE)


def upgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    rules(1, True)
    op.create_table(
        GAPS,
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("receipt_id", sa.Integer(), nullable=False),
        sa.Column("resolution_id", sa.Integer(), nullable=False),
        sa.Column("person_id", sa.Integer(), nullable=False),
        sa.Column("asset_id", sa.String(), nullable=False),
        sa.Column("differs", sa.Text(), nullable=False),
        sa.Column("facts", sa.Text(), nullable=False),
        sa.Column("recorded_at", sa.Float(), nullable=False),
        sa.Column("filled_at", sa.Float(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["receipt_id"], ["managed_import_receipts.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["resolution_id"], ["managed_hold_resolutions.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["person_id"], ["people.id"], ondelete="RESTRICT"),
        sa.UniqueConstraint("receipt_id", name="uq_managed_enrichment_gaps_receipt"),
        sa.CheckConstraint("length(asset_id) > 0 AND length(differs) > 2 AND length(facts) > 2", name="ck_managed_enrichment_gaps_shape"),
    )
    op.create_index("ix_managed_enrichment_gaps_person", GAPS, ["person_id", "filled_at"])
    op.execute("UPDATE managed_import_receipts SET metadata_hold = 'declined' "
               f"WHERE metadata_hold = 'unusable' AND hold_facts = '{TRASHED_FACTS}' AND state != 'committed' "
               "AND NOT EXISTS (SELECT 1 FROM managed_hold_resolutions WHERE managed_hold_resolutions.receipt_id = managed_import_receipts.id "
               "AND managed_hold_resolutions.state IN ('recorded', 'applied'))")
    op.execute(f"UPDATE {TABLE} SET reason = 'unusable_recheck' WHERE outcome = 'exception' AND reason = 'unusable'")


def downgrade() -> None:
    connection = op.get_bind()
    begin_sqlite_ddl(connection)
    found = sa.inspect(connection)
    items = sa.table(TABLE, sa.column("id"), sa.column("outcome"))
    if connection.execute(sa.select(items.c.id).where(items.c.outcome == "declined").limit(1)).first() is not None:
        raise RuntimeError("photos declined in Immich are kept as declined; roll the schema forward instead of downgrading past 0075")
    if GAPS in found.get_table_names():
        gaps = sa.table(GAPS, sa.column("id"))
        if connection.execute(sa.select(gaps.c.id).limit(1)).first() is not None:
            raise RuntimeError("the recorded enrichment gaps are kept; roll the schema forward instead of downgrading past 0075")
        op.drop_index("ix_managed_enrichment_gaps_person", table_name=GAPS)
        op.drop_table(GAPS)
    op.execute(f"UPDATE {TABLE} SET reason = 'unusable' WHERE outcome = 'exception' AND reason = 'unusable_recheck'")
    op.execute(f"UPDATE managed_import_receipts SET metadata_hold = 'unusable' WHERE metadata_hold = 'declined' AND hold_facts = '{TRASHED_FACTS}'")
    rules(0, False)

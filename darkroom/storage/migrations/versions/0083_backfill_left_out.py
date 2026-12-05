from alembic import op
import sqlalchemy as sa


revision = "0083"
down_revision = "0082"
branch_labels = None
depends_on = None

TABLE = "managed_backfill_items"
DECISIONS = "managed_backfill_decisions"
RULES = {
    "ck_managed_backfill_items_outcome": ("outcome IN ('mapped', 'exception', 'covered', 'declined')",
                                          "outcome IN ('mapped', 'exception', 'covered', 'declined', 'owner_declined')"),
    "ck_managed_backfill_items_mapped": ("outcome IN ('exception', 'declined') OR version_id IS NOT NULL",
                                         "outcome IN ('exception', 'declined', 'owner_declined') OR version_id IS NOT NULL"),
    "ck_managed_backfill_items_reason": ("outcome IN ('mapped', 'covered', 'declined') OR reason IS NOT NULL",
                                         "outcome IN ('mapped', 'covered', 'declined', 'owner_declined') OR reason IS NOT NULL"),
}
OWNER_DECLINED = "ck_managed_backfill_items_owner_declined"
OWNER_DECLINED_RULE = "outcome != 'owner_declined' OR (reason IS NULL AND version_id IS NULL)"
OPEN = "undone_at IS NULL"


def begin_sqlite_ddl(connection: sa.Connection) -> None:
    if connection.dialect.name != "sqlite":
        return
    driver = connection.connection.driver_connection
    assert driver is not None
    if not driver.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def rules(position: int, owner_declined: bool) -> None:
    if op.get_bind().dialect.name == "postgresql":
        if not owner_declined:
            op.drop_constraint(OWNER_DECLINED, TABLE, type_="check")
        for name, texts in RULES.items():
            op.drop_constraint(name, TABLE, type_="check")
            op.create_check_constraint(name, TABLE, texts[position])
        if owner_declined:
            op.create_check_constraint(OWNER_DECLINED, TABLE, OWNER_DECLINED_RULE)
        return
    with op.batch_alter_table(TABLE, schema=None, recreate="always") as batch_op:
        if not owner_declined:
            batch_op.drop_constraint(OWNER_DECLINED, type_="check")
        for name, texts in RULES.items():
            batch_op.drop_constraint(name, type_="check")
            batch_op.create_check_constraint(name, texts[position])
        if owner_declined:
            batch_op.create_check_constraint(OWNER_DECLINED, OWNER_DECLINED_RULE)


def upgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    rules(1, True)
    op.create_table(
        DECISIONS,
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("backfill_item_id", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("prior_reason", sa.String(), nullable=False),
        sa.Column("prior_since", sa.Float(), nullable=False),
        sa.Column("decided_by_person_id", sa.Integer(), nullable=True),
        sa.Column("decided_at", sa.Float(), nullable=False),
        sa.Column("undone_at", sa.Float(), nullable=True),
        sa.Column("undone_by_person_id", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["backfill_item_id"], [f"{TABLE}.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["decided_by_person_id"], ["people.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["undone_by_person_id"], ["people.id"], ondelete="SET NULL"),
        sa.CheckConstraint("action IN ('leave_out')", name="ck_managed_backfill_decisions_action"),
        sa.CheckConstraint("undone_at IS NOT NULL OR undone_by_person_id IS NULL", name="ck_managed_backfill_decisions_undone"),
    )
    op.create_index("ix_managed_backfill_decisions_item", DECISIONS, ["backfill_item_id", "id"])
    op.create_index("uq_managed_backfill_decisions_open", DECISIONS, ["backfill_item_id"], unique=True, sqlite_where=sa.text(OPEN), postgresql_where=sa.text(OPEN))


def downgrade() -> None:
    connection = op.get_bind()
    begin_sqlite_ddl(connection)
    items = sa.table(TABLE, sa.column("id"), sa.column("outcome"))
    if connection.execute(sa.select(items.c.id).where(items.c.outcome == "owner_declined").limit(1)).first() is not None:
        raise RuntimeError("photos left out of Immich by their owner are kept as left out; roll the schema forward instead of downgrading past 0083")
    if DECISIONS in sa.inspect(connection).get_table_names():
        decisions = sa.table(DECISIONS, sa.column("id"))
        if connection.execute(sa.select(decisions.c.id).limit(1)).first() is not None:
            raise RuntimeError("the owner's backfill decisions are kept; roll the schema forward instead of downgrading past 0083")
        op.drop_index("uq_managed_backfill_decisions_open", table_name=DECISIONS)
        op.drop_index("ix_managed_backfill_decisions_item", table_name=DECISIONS)
        op.drop_table(DECISIONS)
    rules(0, False)

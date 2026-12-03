from alembic import op
import sqlalchemy as sa


revision = "0074"
down_revision = "0073"
branch_labels = None
depends_on = None

TABLE = "managed_backfill_items"
OUTCOME = "ck_managed_backfill_items_outcome"
REASON = "ck_managed_backfill_items_reason"
COVERED = "ck_managed_backfill_items_covered"
MOTION = "ck_managed_backfill_items_motion"
FOREIGN = "fk_managed_backfill_items_covered_by_item_id_media_items"
OUTCOME_BEFORE = "outcome IN ('mapped', 'exception')"
OUTCOME_AFTER = "outcome IN ('mapped', 'exception', 'covered')"
REASON_BEFORE = "outcome = 'mapped' OR reason IS NOT NULL"
REASON_AFTER = "outcome IN ('mapped', 'covered') OR reason IS NOT NULL"
COVERED_RULE = "outcome != 'covered' OR (covered_by_item_id IS NOT NULL AND motion IS NOT NULL AND motion = 'covered' AND reason IS NULL)"
MOTION_RULE = "motion IS NULL OR motion IN ('covered', 'differs', 'not_extracted')"


def begin_sqlite_ddl(connection: sa.Connection) -> None:
    if connection.dialect.name != "sqlite":
        return
    driver = connection.connection.driver_connection
    assert driver is not None
    if not driver.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def upgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    if op.get_bind().dialect.name == "postgresql":
        op.add_column(TABLE, sa.Column("covered_by_item_id", sa.Integer(), nullable=True))
        op.add_column(TABLE, sa.Column("motion", sa.String(), nullable=True))
        op.create_foreign_key(FOREIGN, TABLE, "media_items", ["covered_by_item_id"], ["id"], ondelete="CASCADE")
        for name in (OUTCOME, REASON):
            op.drop_constraint(name, TABLE, type_="check")
        for name, rule in ((OUTCOME, OUTCOME_AFTER), (REASON, REASON_AFTER), (COVERED, COVERED_RULE), (MOTION, MOTION_RULE)):
            op.create_check_constraint(name, TABLE, rule)
        return
    with op.batch_alter_table(TABLE, schema=None, recreate="always") as batch_op:
        batch_op.add_column(sa.Column("covered_by_item_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("motion", sa.String(), nullable=True))
        batch_op.create_foreign_key(FOREIGN, "media_items", ["covered_by_item_id"], ["id"], ondelete="CASCADE")
        for name in (OUTCOME, REASON):
            batch_op.drop_constraint(name, type_="check")
        for name, rule in ((OUTCOME, OUTCOME_AFTER), (REASON, REASON_AFTER), (COVERED, COVERED_RULE), (MOTION, MOTION_RULE)):
            batch_op.create_check_constraint(name, rule)


def downgrade() -> None:
    connection = op.get_bind()
    begin_sqlite_ddl(connection)
    if "motion" not in {column["name"] for column in sa.inspect(connection).get_columns(TABLE)}:
        return
    items = sa.table(TABLE, sa.column("id"), sa.column("outcome"), sa.column("motion"), sa.column("covered_by_item_id"))
    kept = sa.select(items.c.id).where(sa.or_(items.c.outcome == "covered", items.c.motion.is_not(None), items.c.covered_by_item_id.is_not(None))).limit(1)
    if connection.execute(kept).first() is not None:
        raise RuntimeError("motion photos the backfill settled are kept; roll the schema forward instead of downgrading past 0074")
    if connection.dialect.name == "postgresql":
        for name in (MOTION, COVERED, REASON, OUTCOME):
            op.drop_constraint(name, TABLE, type_="check")
        op.drop_constraint(FOREIGN, TABLE, type_="foreignkey")
        op.create_check_constraint(OUTCOME, TABLE, OUTCOME_BEFORE)
        op.create_check_constraint(REASON, TABLE, REASON_BEFORE)
        op.drop_column(TABLE, "motion")
        op.drop_column(TABLE, "covered_by_item_id")
        return
    with op.batch_alter_table(TABLE, schema=None, recreate="always") as batch_op:
        for name in (MOTION, COVERED, REASON, OUTCOME):
            batch_op.drop_constraint(name, type_="check")
        batch_op.drop_constraint(FOREIGN, type_="foreignkey")
        batch_op.create_check_constraint(OUTCOME, OUTCOME_BEFORE)
        batch_op.create_check_constraint(REASON, REASON_BEFORE)
        batch_op.drop_column("motion")
        batch_op.drop_column("covered_by_item_id")

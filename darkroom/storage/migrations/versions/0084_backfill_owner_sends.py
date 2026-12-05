from alembic import op
import sqlalchemy as sa


revision = "0084"
down_revision = "0083"
branch_labels = None
depends_on = None

TABLE = "managed_backfill_decisions"
OPEN_INDEX = "uq_managed_backfill_decisions_open"
ACTION = "ck_managed_backfill_decisions_action"
UNDONE = "ck_managed_backfill_decisions_undone"
SENT = "ck_managed_backfill_decisions_sent"
TIME = "ck_managed_backfill_decisions_time"
NAME = "ck_managed_backfill_decisions_name"
OPEN_BEFORE = "undone_at IS NULL"
OPEN_AFTER = "undone_at IS NULL AND action = 'leave_out'"
ACTION_BEFORE = "action IN ('leave_out')"
ACTION_AFTER = "action IN ('leave_out', 'send_as_is', 'capture_time', 'safe_name')"
UNDONE_BEFORE = "undone_at IS NOT NULL OR undone_by_person_id IS NULL"
UNDONE_AFTER = "(undone_at IS NOT NULL OR undone_by_person_id IS NULL) AND (action = 'leave_out' OR undone_at IS NULL)"
SENT_RULE = ("(action = 'send_as_is' AND prior_sha1 IS NOT NULL AND prior_bytes IS NOT NULL AND sha1 IS NOT NULL AND length(sha1) = 40 "
             "AND bytes IS NOT NULL AND bytes > 0) OR "
             "(action != 'send_as_is' AND prior_sha1 IS NULL AND prior_bytes IS NULL AND sha1 IS NULL AND bytes IS NULL)")
TIME_RULE = ("(action = 'capture_time' AND offset_minutes IS NOT NULL AND offset_minutes >= -720 AND offset_minutes <= 840 "
             "AND (offset_minutes / 15) * 15 = offset_minutes AND taken_local IS NOT NULL AND length(taken_local) = 19) OR "
             "(action != 'capture_time' AND offset_minutes IS NULL AND taken_local IS NULL)")
NAME_RULE = "(action = 'safe_name' AND upload_name IS NOT NULL AND length(upload_name) > 0) OR (action != 'safe_name' AND upload_name IS NULL)"
COLUMNS = ("prior_sha1", "prior_bytes", "sha1", "bytes", "offset_minutes", "taken_local", "upload_name")


def begin_sqlite_ddl(connection: sa.Connection) -> None:
    if connection.dialect.name != "sqlite":
        return
    driver = connection.connection.driver_connection
    assert driver is not None
    if not driver.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def columns() -> list[sa.Column[object]]:
    count = sa.Integer().with_variant(sa.BigInteger(), "postgresql")
    return [sa.Column("prior_sha1", sa.String(), nullable=True), sa.Column("prior_bytes", count, nullable=True), sa.Column("sha1", sa.String(), nullable=True),
            sa.Column("bytes", count, nullable=True), sa.Column("offset_minutes", sa.Integer(), nullable=True), sa.Column("taken_local", sa.String(), nullable=True),
            sa.Column("upload_name", sa.String(), nullable=True)]


def upgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    op.drop_index(OPEN_INDEX, table_name=TABLE)
    with op.batch_alter_table(TABLE, schema=None, recreate="always" if op.get_bind().dialect.name == "sqlite" else "auto") as batch_op:
        for column in columns():
            batch_op.add_column(column)
        batch_op.drop_constraint(ACTION, type_="check")
        batch_op.drop_constraint(UNDONE, type_="check")
        batch_op.create_check_constraint(ACTION, ACTION_AFTER)
        batch_op.create_check_constraint(UNDONE, UNDONE_AFTER)
        batch_op.create_check_constraint(SENT, SENT_RULE)
        batch_op.create_check_constraint(TIME, TIME_RULE)
        batch_op.create_check_constraint(NAME, NAME_RULE)
    op.create_index(OPEN_INDEX, TABLE, ["backfill_item_id"], unique=True, sqlite_where=sa.text(OPEN_AFTER), postgresql_where=sa.text(OPEN_AFTER))


def downgrade() -> None:
    connection = op.get_bind()
    begin_sqlite_ddl(connection)
    decisions = sa.table(TABLE, sa.column("id"), sa.column("action"))
    if connection.execute(sa.select(decisions.c.id).where(decisions.c.action != "leave_out").limit(1)).first() is not None:
        raise RuntimeError("the owner's decisions to send backfill photos are kept; roll the schema forward instead of downgrading past 0084")
    op.drop_index(OPEN_INDEX, table_name=TABLE)
    with op.batch_alter_table(TABLE, schema=None, recreate="always" if connection.dialect.name == "sqlite" else "auto") as batch_op:
        for name in (NAME, TIME, SENT, UNDONE, ACTION):
            batch_op.drop_constraint(name, type_="check")
        for column in COLUMNS:
            batch_op.drop_column(column)
        batch_op.create_check_constraint(ACTION, ACTION_BEFORE)
        batch_op.create_check_constraint(UNDONE, UNDONE_BEFORE)
    op.create_index(OPEN_INDEX, TABLE, ["backfill_item_id"], unique=True, sqlite_where=sa.text(OPEN_BEFORE), postgresql_where=sa.text(OPEN_BEFORE))

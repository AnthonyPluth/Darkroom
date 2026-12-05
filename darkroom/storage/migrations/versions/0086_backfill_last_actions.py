from alembic import op
import sqlalchemy as sa


revision = "0086"
down_revision = "0085"
branch_labels = None
depends_on = None

TABLE = "managed_backfill_decisions"
ACTION = "ck_managed_backfill_decisions_action"
ACCOUNT = "ck_managed_backfill_decisions_account"
FOREIGN = "fk_managed_backfill_decisions_account"
SENT = "ck_managed_backfill_decisions_sent"
ACTION_BEFORE = "action IN ('leave_out', 'send_as_is', 'capture_time', 'safe_name', 'companion', 'split', 'half_alone', 'accept_parts', 'new_live')"
ACTION_AFTER = ("action IN ('leave_out', 'send_as_is', 'capture_time', 'safe_name', 'companion', 'split', 'half_alone', 'accept_parts', 'new_live', "
                "'send_new', 'send_to_immich', 'source_account', 'off_pixels', 'retry_pixels', 'send_alone')")
ACCOUNT_RULE = "(action = 'source_account' AND account_id IS NOT NULL) OR (action != 'source_account' AND account_id IS NULL)"
MORE = ("send_new", "send_to_immich", "source_account", "off_pixels", "retry_pixels", "send_alone")
SENT_BEFORE = ("(action = 'send_as_is' AND prior_sha1 IS NOT NULL AND prior_bytes IS NOT NULL AND sha1 IS NOT NULL AND length(sha1) = 40 "
               "AND bytes IS NOT NULL AND bytes > 0) OR "
               "(action != 'send_as_is' AND prior_sha1 IS NULL AND prior_bytes IS NULL AND sha1 IS NULL AND bytes IS NULL)")
SENT_AFTER = ("(action = 'send_as_is' AND prior_sha1 IS NOT NULL AND prior_bytes IS NOT NULL AND sha1 IS NOT NULL AND length(sha1) = 40 "
              "AND bytes IS NOT NULL AND bytes > 0) OR "
              "(action IN ('send_new', 'send_to_immich', 'source_account', 'off_pixels', 'retry_pixels', 'send_alone') "
              "AND prior_sha1 IS NULL AND prior_bytes IS NULL AND sha1 IS NOT NULL AND bytes IS NOT NULL) OR "
              "(action NOT IN ('send_as_is', 'send_new', 'send_to_immich', 'source_account', 'off_pixels', 'retry_pixels', 'send_alone') "
              "AND prior_sha1 IS NULL AND prior_bytes IS NULL AND sha1 IS NULL AND bytes IS NULL)")


def begin_sqlite_ddl(connection: sa.Connection) -> None:
    if connection.dialect.name != "sqlite":
        return
    driver = connection.connection.driver_connection
    assert driver is not None
    if not driver.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def upgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    with op.batch_alter_table(TABLE, schema=None, recreate="always" if op.get_bind().dialect.name == "sqlite" else "auto") as batch_op:
        batch_op.add_column(sa.Column("account_id", sa.Integer(), nullable=True))
        batch_op.create_foreign_key(FOREIGN, "google_accounts", ["account_id"], ["id"], ondelete="CASCADE")
        batch_op.drop_constraint(ACTION, type_="check")
        batch_op.drop_constraint(SENT, type_="check")
        batch_op.create_check_constraint(ACTION, ACTION_AFTER)
        batch_op.create_check_constraint(ACCOUNT, ACCOUNT_RULE)
        batch_op.create_check_constraint(SENT, SENT_AFTER)


def downgrade() -> None:
    connection = op.get_bind()
    begin_sqlite_ddl(connection)
    decisions = sa.table(TABLE, sa.column("id"), sa.column("action"))
    if connection.execute(sa.select(decisions.c.id).where(decisions.c.action.in_(MORE)).order_by(decisions.c.id).limit(1)).first() is not None:
        raise RuntimeError("the owner's last backfill choices are kept; roll the schema forward instead of downgrading past 0086")
    with op.batch_alter_table(TABLE, schema=None, recreate="always" if connection.dialect.name == "sqlite" else "auto") as batch_op:
        batch_op.drop_constraint(SENT, type_="check")
        batch_op.drop_constraint(ACCOUNT, type_="check")
        batch_op.drop_constraint(ACTION, type_="check")
        batch_op.drop_constraint(FOREIGN, type_="foreignkey")
        batch_op.drop_column("account_id")
        batch_op.create_check_constraint(ACTION, ACTION_BEFORE)
        batch_op.create_check_constraint(SENT, SENT_BEFORE)

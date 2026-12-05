from alembic import op
import sqlalchemy as sa


revision = "0085"
down_revision = "0084"
branch_labels = None
depends_on = None

TABLE = "managed_backfill_decisions"
ACTION = "ck_managed_backfill_decisions_action"
COMPANION = "ck_managed_backfill_decisions_companion"
FOREIGN = "fk_managed_backfill_decisions_companion_id_managed_backfill_items"
ACTION_BEFORE = "action IN ('leave_out', 'send_as_is', 'capture_time', 'safe_name')"
ACTION_AFTER = "action IN ('leave_out', 'send_as_is', 'capture_time', 'safe_name', 'companion', 'split', 'half_alone', 'accept_parts', 'new_live')"
COMPANION_RULE = ("(action = 'companion' AND companion_id IS NOT NULL AND companion_id != backfill_item_id) OR "
                  "(action != 'companion' AND companion_id IS NULL)")
LIVE = ("companion", "split", "half_alone", "accept_parts", "new_live")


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
        batch_op.add_column(sa.Column("companion_id", sa.Integer(), nullable=True))
        batch_op.create_foreign_key(FOREIGN, "managed_backfill_items", ["companion_id"], ["id"], ondelete="CASCADE")
        batch_op.drop_constraint(ACTION, type_="check")
        batch_op.create_check_constraint(ACTION, ACTION_AFTER)
        batch_op.create_check_constraint(COMPANION, COMPANION_RULE)


def downgrade() -> None:
    connection = op.get_bind()
    begin_sqlite_ddl(connection)
    decisions = sa.table(TABLE, sa.column("id"), sa.column("action"))
    if connection.execute(sa.select(decisions.c.id).where(decisions.c.action.in_(LIVE)).limit(1)).first() is not None:
        raise RuntimeError("the owner's Live Photo choices for backfill photos are kept; roll the schema forward instead of downgrading past 0085")
    with op.batch_alter_table(TABLE, schema=None, recreate="always" if connection.dialect.name == "sqlite" else "auto") as batch_op:
        batch_op.drop_constraint(COMPANION, type_="check")
        batch_op.drop_constraint(ACTION, type_="check")
        batch_op.drop_constraint(FOREIGN, type_="foreignkey")
        batch_op.drop_column("companion_id")
        batch_op.create_check_constraint(ACTION, ACTION_BEFORE)

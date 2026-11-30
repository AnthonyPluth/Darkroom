from alembic import op
import sqlalchemy as sa


revision = "0071"
down_revision = "0070"
branch_labels = None
depends_on = None

TABLE = "managed_hold_resolutions"
NAME = "ck_managed_hold_resolutions_action"
REST = ("OR (hold = 'no_instant' AND action IN ('capture_time', 'skip')) "
        "OR (hold = 'unwritable' AND action IN ('drop_description', 'skip')) OR (hold = 'not_enriched' AND action IN ('accept', 'record_offset', 'recheck')) "
        "OR (hold = 'not_settled' AND action IN ('recheck', 'accept')) OR (hold = 'unusable' AND action IN ('recheck', 'skip'))")
BEFORE = "(hold = 'unknown_offset' AND action IN ('offset', 'skip')) " + REST
AFTER = "(hold = 'unknown_offset' AND action IN ('offset', 'use_google', 'skip')) " + REST


def begin_sqlite_ddl(connection: sa.Connection) -> None:
    if connection.dialect.name != "sqlite":
        return
    driver = connection.connection.driver_connection
    assert driver is not None
    if not driver.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def rule(text: str) -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.drop_constraint(NAME, TABLE, type_="check")
        op.create_check_constraint(NAME, TABLE, text)
        return
    with op.batch_alter_table(TABLE, schema=None, recreate="always") as batch_op:
        batch_op.drop_constraint(NAME, type_="check")
        batch_op.create_check_constraint(NAME, text)


def upgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    rule(AFTER)


def downgrade() -> None:
    connection = op.get_bind()
    begin_sqlite_ddl(connection)
    if TABLE not in sa.inspect(connection).get_table_names():
        return
    resolutions = sa.table(TABLE, sa.column("id"), sa.column("action"))
    if connection.execute(sa.select(resolutions.c.id).where(resolutions.c.action == "use_google").limit(1)).first() is not None:
        raise RuntimeError("the owner's use-Google's-time decisions are kept; roll the schema forward instead of downgrading past 0071")
    rule(BEFORE)

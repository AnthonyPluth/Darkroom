import time

from alembic import op
import sqlalchemy as sa


revision = "0070"
down_revision = "0069"
branch_labels = None
depends_on = None


def begin_sqlite_ddl(connection: sa.Connection) -> None:
    if connection.dialect.name != "sqlite":
        return
    driver = connection.connection.driver_connection
    assert driver is not None
    if not driver.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def upgrade() -> None:
    connection = op.get_bind()
    begin_sqlite_ddl(connection)
    people = sa.table("people", sa.column("managed_imports", sa.String), sa.column("managed_switch_waiting", sa.String))
    connection.execute(sa.update(people).where(people.c.managed_imports == "stopped").values(managed_imports="on", managed_switch_waiting=None))
    alerts = sa.table("alerts", sa.column("kind", sa.String), sa.column("closed", sa.Float), sa.column("sent_count", sa.Integer), sa.column("push_due", sa.Float))
    now = time.time()
    still_open = sa.and_(alerts.c.kind == "managed_stopped", alerts.c.closed.is_(None))
    connection.execute(sa.update(alerts).where(still_open, alerts.c.sent_count > 0).values(closed=now, push_due=now))
    connection.execute(sa.update(alerts).where(still_open).values(closed=now))


def downgrade() -> None:
    pass

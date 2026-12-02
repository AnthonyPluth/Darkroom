from alembic import op
import sqlalchemy as sa


revision = "0068"
down_revision = "0067"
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
    begin_sqlite_ddl(op.get_bind())
    op.add_column("people", sa.Column("managed_backfill_skip_gps", sa.Boolean(), nullable=True))


def downgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    op.drop_column("people", "managed_backfill_skip_gps")

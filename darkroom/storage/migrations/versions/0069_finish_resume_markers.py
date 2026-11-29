from alembic import op
import sqlalchemy as sa


revision = "0069"
down_revision = "0068"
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
    op.add_column("takeout_entries", sa.Column("measured_run_id", sa.Integer(), nullable=True))
    op.add_column("import_runs", sa.Column("sidecars_checked", sa.Integer(), nullable=True))


def downgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    op.drop_column("import_runs", "sidecars_checked")
    op.drop_column("takeout_entries", "measured_run_id")

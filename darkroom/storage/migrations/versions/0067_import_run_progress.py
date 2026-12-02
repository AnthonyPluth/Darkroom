from alembic import op
import sqlalchemy as sa


revision = "0067"
down_revision = "0066"
branch_labels = None
depends_on = None

COLUMNS = (("phase", sa.String()), ("phase_done", sa.Integer()), ("phase_total", sa.Integer()))


def begin_sqlite_ddl(connection: sa.Connection) -> None:
    if connection.dialect.name != "sqlite":
        return
    driver = connection.connection.driver_connection
    assert driver is not None
    if not driver.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def upgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    for name, kind in COLUMNS:
        op.add_column("import_runs", sa.Column(name, kind, nullable=True))


def downgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    for name, _ in reversed(COLUMNS):
        op.drop_column("import_runs", name)

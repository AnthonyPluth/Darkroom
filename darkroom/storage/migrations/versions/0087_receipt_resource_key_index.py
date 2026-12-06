from alembic import op
import sqlalchemy as sa


revision = "0087"
down_revision = "0086"
branch_labels = None
depends_on = None

TABLE = "managed_import_receipts"
INDEX = "ix_managed_import_receipts_resource_key"


def begin_sqlite_ddl(connection: sa.Connection) -> None:
    if connection.dialect.name != "sqlite":
        return
    driver = connection.connection.driver_connection
    assert driver is not None
    if not driver.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def upgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    op.create_index(INDEX, TABLE, ["resource_key"])


def downgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    op.drop_index(INDEX, table_name=TABLE)

from alembic import op
import sqlalchemy as sa


revision = "0076"
down_revision = "0075"
branch_labels = None
depends_on = None

COLUMNS = ("pixel_refusal", "pixel_checked_at", "pixel_proved_at")


def begin_sqlite_ddl(connection: sa.Connection) -> None:
    if connection.dialect.name != "sqlite":
        return
    driver = connection.connection.driver_connection
    assert driver is not None
    if not driver.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def upgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    with op.batch_alter_table("immich_assets", schema=None) as batch_op:
        batch_op.add_column(sa.Column("pixel_refusal", sa.String(), nullable=True))
        batch_op.add_column(sa.Column("pixel_checked_at", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("pixel_proved_at", sa.Float(), nullable=True))


def downgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    with op.batch_alter_table("immich_assets", schema=None) as batch_op:
        for column in reversed(COLUMNS):
            batch_op.drop_column(column)

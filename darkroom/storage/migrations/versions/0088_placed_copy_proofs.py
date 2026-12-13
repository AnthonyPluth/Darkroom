from alembic import op
import sqlalchemy as sa


revision = "0088"
down_revision = "0087"
branch_labels = None
depends_on = None

COPY_COLUMNS = ("checked_at", "checked_identity")
TRANSPORT_COLUMNS = ("checking_since", "checked_copies", "copies_to_check")


def begin_sqlite_ddl(connection: sa.Connection) -> None:
    if connection.dialect.name != "sqlite":
        return
    driver = connection.connection.driver_connection
    assert driver is not None
    if not driver.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def upgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    with op.batch_alter_table("pixel_copies", schema=None) as batch_op:
        batch_op.add_column(sa.Column("checked_at", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("checked_identity", sa.String(), nullable=True))
    with op.batch_alter_table("pixel_transport", schema=None) as batch_op:
        batch_op.add_column(sa.Column("checking_since", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("checked_copies", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("copies_to_check", sa.Integer(), nullable=True))


def downgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    for column in reversed(TRANSPORT_COLUMNS):
        op.execute(f"ALTER TABLE pixel_transport DROP COLUMN {column}")
    for column in reversed(COPY_COLUMNS):
        op.execute(f"ALTER TABLE pixel_copies DROP COLUMN {column}")

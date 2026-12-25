from alembic import op
import sqlalchemy as sa


revision = "0099"
down_revision = "0098"
branch_labels = None
depends_on = None

TABLE = "pixel_transport"


def begin_sqlite_ddl(connection: sa.Connection) -> None:
    if connection.dialect.name != "sqlite":
        return
    driver = connection.connection.driver_connection
    assert driver is not None
    if not driver.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def upgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    with op.batch_alter_table(TABLE, schema=None) as batch_op:
        batch_op.add_column(sa.Column("remote_state", sa.String(), nullable=True))
        batch_op.add_column(sa.Column("need_items", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("need_bytes", sa.Integer().with_variant(sa.BigInteger(), "postgresql"), nullable=True))


def downgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    with op.batch_alter_table(TABLE, schema=None) as batch_op:
        batch_op.drop_column("need_bytes")
        batch_op.drop_column("need_items")
        batch_op.drop_column("remote_state")

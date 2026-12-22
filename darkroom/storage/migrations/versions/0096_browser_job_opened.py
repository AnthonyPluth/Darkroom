from alembic import op
import sqlalchemy as sa


revision = "0096"
down_revision = "0095"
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
    with op.batch_alter_table("browser_jobs", schema=None) as batch_op:
        batch_op.add_column(sa.Column("browser_opened", sa.Float(), nullable=True))


def downgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    op.execute("ALTER TABLE browser_jobs DROP COLUMN browser_opened")

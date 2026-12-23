from alembic import op
import sqlalchemy as sa


revision = "0098"
down_revision = "0097"
branch_labels = None
depends_on = None

PASSWORDS = "google_passwords"
SAVER_NAMED = "ck_google_passwords_saved_by"


def begin_sqlite_ddl(connection: sa.Connection) -> None:
    if connection.dialect.name != "sqlite":
        return
    driver = connection.connection.driver_connection
    assert driver is not None
    if not driver.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def upgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    op.execute(sa.delete(sa.table(PASSWORDS)))
    with op.batch_alter_table(PASSWORDS, schema=None) as batch_op:
        batch_op.add_column(sa.Column("saved_by", sa.String(), nullable=False))
        batch_op.create_check_constraint(SAVER_NAMED, "length(saved_by) > 0")


def downgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    with op.batch_alter_table(PASSWORDS, schema=None) as batch_op:
        batch_op.drop_constraint(SAVER_NAMED, type_="check")
        batch_op.drop_column("saved_by")

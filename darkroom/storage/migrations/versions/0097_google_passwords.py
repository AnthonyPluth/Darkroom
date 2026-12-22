from alembic import op
import sqlalchemy as sa


revision = "0097"
down_revision = "0096"
branch_labels = None
depends_on = None

PASSWORDS = "google_passwords"


def begin_sqlite_ddl(connection: sa.Connection) -> None:
    if connection.dialect.name != "sqlite":
        return
    driver = connection.connection.driver_connection
    assert driver is not None
    if not driver.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def upgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    op.create_table(
        PASSWORDS,
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("password_sealed", sa.Text(), nullable=False),
        sa.Column("saved_at", sa.Float(), nullable=False),
        sa.Column("refused_at", sa.Float(), nullable=True),
        sa.Column("unconfirmed", sa.Integer(), server_default="0", nullable=False),
        sa.PrimaryKeyConstraint("account_id"),
        sa.ForeignKeyConstraint(["account_id"], ["google_accounts.id"], ondelete="CASCADE"),
        sa.CheckConstraint("length(password_sealed) > 0", name="ck_google_passwords_sealed"),
        sa.CheckConstraint("unconfirmed >= 0", name="ck_google_passwords_unconfirmed"),
    )


def downgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    op.drop_table(PASSWORDS)

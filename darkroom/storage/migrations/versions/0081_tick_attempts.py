from alembic import op
import sqlalchemy as sa


revision = "0081"
down_revision = "0080"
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
    op.create_table(
        "tick_attempts",
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("number", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("step", sa.String(), nullable=True),
        sa.Column("outcome", sa.String(), nullable=True),
        sa.Column("signature", sa.String(length=64), nullable=True),
        sa.Column("tries", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_try_at", sa.Float(), nullable=True),
        sa.Column("waited_from", sa.Float(), nullable=True),
        sa.Column("next_try_at", sa.Float(), nullable=True),
        sa.Column("tick_started_at", sa.Float(), nullable=True),
        sa.Column("step_started_at", sa.Float(), nullable=True),
        sa.PrimaryKeyConstraint("kind", "number"),
        sa.CheckConstraint("outcome IS NULL OR outcome IN ('done', 'unchanged', 'failed', 'not_reached')", name="ck_tick_attempts_outcome"),
        sa.CheckConstraint("tries >= 0 AND (signature IS NULL) = (tries = 0) AND (signature IS NULL) = (next_try_at IS NULL) AND (signature IS NULL) = (waited_from IS NULL)",
                           name="ck_tick_attempts_wait"),
        sa.CheckConstraint("signature IS NULL OR length(signature) = 64", name="ck_tick_attempts_signature"),
    )


def downgrade() -> None:
    connection = op.get_bind()
    begin_sqlite_ddl(connection)
    if "tick_attempts" in sa.inspect(connection).get_table_names():
        op.drop_table("tick_attempts")

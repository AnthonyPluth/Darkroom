from alembic import op
import sqlalchemy as sa


revision = "0082"
down_revision = "0081"
branch_labels = None
depends_on = None

OPEN = "state IN ('queued', 'running')"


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
        "run_requests",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("item_id", sa.Integer(), nullable=False),
        sa.Column("asked_by_person_id", sa.Integer(), nullable=True),
        sa.Column("asked_at", sa.Float(), nullable=False),
        sa.Column("state", sa.String(), server_default="queued", nullable=False),
        sa.Column("step", sa.String(), nullable=True),
        sa.Column("outcome", sa.String(), nullable=True),
        sa.Column("result", sa.String(), nullable=True),
        sa.Column("started_at", sa.Float(), nullable=True),
        sa.Column("finished_at", sa.Float(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["asked_by_person_id"], ["people.id"], ondelete="SET NULL"),
        sa.CheckConstraint("kind IN ('hold', 'backfill')", name="ck_run_requests_kind"),
        sa.CheckConstraint("state IN ('queued', 'running', 'done', 'failed')", name="ck_run_requests_state"),
        sa.CheckConstraint("outcome IS NULL OR outcome IN ('done', 'unchanged', 'failed', 'nothing')", name="ck_run_requests_outcome"),
        sa.CheckConstraint("(state = 'queued') = (started_at IS NULL) AND (state IN ('done', 'failed')) = (finished_at IS NOT NULL) "
                           "AND (state IN ('done', 'failed')) = (outcome IS NOT NULL)", name="ck_run_requests_times"),
        sa.CheckConstraint("result IS NULL OR length(result) <= 300", name="ck_run_requests_result"),
    )
    op.create_index("ix_run_requests_item", "run_requests", ["kind", "item_id", "id"])
    op.create_index("ix_run_requests_state", "run_requests", ["state", "id"])
    op.create_index("uq_run_requests_open", "run_requests", ["kind", "item_id"], unique=True, sqlite_where=sa.text(OPEN), postgresql_where=sa.text(OPEN))


def downgrade() -> None:
    connection = op.get_bind()
    begin_sqlite_ddl(connection)
    if "run_requests" in sa.inspect(connection).get_table_names():
        op.drop_index("uq_run_requests_open", table_name="run_requests")
        op.drop_index("ix_run_requests_state", table_name="run_requests")
        op.drop_index("ix_run_requests_item", table_name="run_requests")
        op.drop_table("run_requests")

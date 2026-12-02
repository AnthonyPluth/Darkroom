from alembic import op
import sqlalchemy as sa


revision = "0073"
down_revision = "0072"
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
        "transfer_hidden_cameras",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("person_id", sa.Integer(), nullable=False),
        sa.Column("camera_id", sa.String(), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["person_id"], ["people.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("person_id", "camera_id", name="uq_transfer_hidden_cameras"),
    )
    op.create_table(
        "transfer_camera_moves",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("source_person_id", sa.Integer(), nullable=False),
        sa.Column("target_person_id", sa.Integer(), nullable=False),
        sa.Column("camera_id", sa.String(), nullable=False),
        sa.Column("since", sa.String(), nullable=True),
        sa.Column("until", sa.String(), nullable=True),
        sa.Column("variants", sa.Text(), server_default="[]", nullable=False),
        sa.Column("state", sa.String(), server_default="resolving", nullable=False),
        sa.Column("cursor", sa.String(), nullable=True),
        sa.Column("transfer_id", sa.Integer(), nullable=True),
        sa.Column("found", sa.Integer(), server_default="0", nullable=False),
        sa.Column("rounds", sa.Integer(), server_default="1", nullable=False),
        sa.Column("fresh", sa.Integer(), server_default="0", nullable=False),
        sa.Column("waiting_since", sa.Float(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.Column("updated_at", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["source_person_id"], ["people.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["target_person_id"], ["people.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["transfer_id"], ["transfers.id"], ondelete="RESTRICT"),
        sa.CheckConstraint("state IN ('resolving', 'done', 'failed')", name="ck_transfer_camera_moves_state"),
        sa.CheckConstraint("source_person_id != target_person_id", name="ck_transfer_camera_moves_people"),
        sa.CheckConstraint("state != 'failed' OR reason IS NOT NULL", name="ck_transfer_camera_moves_reason"),
    )
    op.create_index("ix_transfer_camera_moves_state", "transfer_camera_moves", ["state"])


def downgrade() -> None:
    connection = op.get_bind()
    begin_sqlite_ddl(connection)
    found = sa.inspect(connection)
    if "transfer_camera_moves" in found.get_table_names():
        if connection.execute(sa.text("SELECT id FROM transfer_camera_moves LIMIT 1")).first() is not None:
            raise RuntimeError("camera moves are kept as the record of what was planned; roll the schema forward instead of downgrading past 0073")
        op.drop_table("transfer_camera_moves")
    if "transfer_hidden_cameras" in found.get_table_names():
        op.drop_table("transfer_hidden_cameras")

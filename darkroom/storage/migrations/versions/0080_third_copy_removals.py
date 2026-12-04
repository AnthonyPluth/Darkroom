from alembic import op
import sqlalchemy as sa


revision = "0080"
down_revision = "0078"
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
        "third_copy_removals",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("person_id", sa.Integer(), nullable=False),
        sa.Column("item_id", sa.Integer(), nullable=True),
        sa.Column("group_key", sa.String(), nullable=False),
        sa.Column("path", sa.String(), nullable=False),
        sa.Column("sha1", sa.String(), nullable=False),
        sa.Column("bytes", sa.Integer().with_variant(sa.BigInteger(), "postgresql"), nullable=False),
        sa.Column("version_id", sa.Integer(), nullable=True),
        sa.Column("owner_id", sa.String(), nullable=False),
        sa.Column("asset_id", sa.String(), nullable=False),
        sa.Column("immich_evidence", sa.Text(), nullable=False),
        sa.Column("google_decision_id", sa.Integer(), nullable=True),
        sa.Column("google_tier", sa.Integer(), nullable=False),
        sa.Column("google_evidence", sa.Text(), nullable=False),
        sa.Column("state", sa.String(), server_default="pending", nullable=False),
        sa.Column("reason", sa.String(), nullable=True),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.Column("removed_at", sa.Float(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["person_id"], ["people.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["item_id"], ["media_items.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["version_id"], ["managed_asset_versions.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["google_decision_id"], ["dedupe_decisions.id"], ondelete="SET NULL"),
        sa.CheckConstraint("state IN ('pending', 'removed', 'refused')", name="ck_third_copy_removals_state"),
        sa.CheckConstraint("length(sha1) = 40 AND bytes > 0 AND length(path) > 0 AND length(asset_id) > 0 AND length(owner_id) > 0",
                           name="ck_third_copy_removals_identity"),
        sa.CheckConstraint("google_tier IN (1, 2)", name="ck_third_copy_removals_tier"),
        sa.CheckConstraint("(state = 'removed') = (removed_at IS NOT NULL)", name="ck_third_copy_removals_removed"),
        sa.CheckConstraint("state != 'refused' OR reason IS NOT NULL", name="ck_third_copy_removals_reason"),
    )
    op.create_index("ix_third_copy_removals_person_state", "third_copy_removals", ["person_id", "state"])
    op.create_index("ix_third_copy_removals_item", "third_copy_removals", ["item_id"])
    op.create_table(
        "third_copy_checks",
        sa.Column("item_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("person_id", sa.Integer(), nullable=False),
        sa.Column("checked_at", sa.Float(), nullable=False),
        sa.Column("reason", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("item_id"),
        sa.ForeignKeyConstraint(["item_id"], ["media_items.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["person_id"], ["people.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_third_copy_checks_person_checked", "third_copy_checks", ["person_id", "checked_at"])


def downgrade() -> None:
    connection = op.get_bind()
    begin_sqlite_ddl(connection)
    if "third_copy_removals" not in sa.inspect(connection).get_table_names():
        return
    if connection.execute(sa.select(sa.table("third_copy_removals", sa.column("id")).c.id).limit(1)).first() is not None:
        raise RuntimeError("third copy removals are the record of files Darkroom deleted; roll the schema forward instead of downgrading past 0080")
    op.drop_index("ix_third_copy_checks_person_checked", table_name="third_copy_checks")
    op.drop_table("third_copy_checks")
    op.drop_index("ix_third_copy_removals_item", table_name="third_copy_removals")
    op.drop_index("ix_third_copy_removals_person_state", table_name="third_copy_removals")
    op.drop_table("third_copy_removals")

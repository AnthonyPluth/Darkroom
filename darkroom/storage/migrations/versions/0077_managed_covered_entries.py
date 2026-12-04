from alembic import op
import sqlalchemy as sa


revision = "0077"
down_revision = "0076"
branch_labels = None
depends_on = None

TABLE = "managed_covered_entries"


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
        TABLE,
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("intent_id", sa.Integer(), nullable=False),
        sa.Column("resource_key", sa.String(), nullable=False),
        sa.Column("source_sha1", sa.String(), nullable=False),
        sa.Column("expected_bytes", sa.Integer().with_variant(sa.BigInteger(), "postgresql"), nullable=False),
        sa.Column("still_receipt_id", sa.Integer(), nullable=False),
        sa.Column("motion", sa.String(), nullable=False),
        sa.Column("covered_at", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["intent_id"], ["managed_import_intents.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["still_receipt_id"], ["managed_import_receipts.id"], ondelete="RESTRICT"),
        sa.UniqueConstraint("intent_id", "resource_key", name="uq_managed_covered_entries_resource"),
        sa.CheckConstraint("length(resource_key) > 0", name="ck_managed_covered_entries_resource"),
        sa.CheckConstraint("length(source_sha1) = 40", name="ck_managed_covered_entries_source_sha1"),
        sa.CheckConstraint("expected_bytes > 0", name="ck_managed_covered_entries_bytes"),
        sa.CheckConstraint("motion IN ('covered')", name="ck_managed_covered_entries_motion"),
    )


def downgrade() -> None:
    connection = op.get_bind()
    begin_sqlite_ddl(connection)
    if TABLE not in sa.inspect(connection).get_table_names():
        return
    if connection.execute(sa.select(sa.table(TABLE, sa.column("id")).c.id).limit(1)).first() is not None:
        raise RuntimeError("motion videos a managed import covered are kept; roll the schema forward instead of downgrading past 0077")
    op.drop_table(TABLE)

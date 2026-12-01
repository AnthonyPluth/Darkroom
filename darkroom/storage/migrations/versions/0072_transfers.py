from alembic import op
import sqlalchemy as sa


revision = "0072"
down_revision = "0071"
branch_labels = None
depends_on = None

TABLE = "managed_import_intents"
KIND = "ck_managed_import_intents_kind"
EXPORT = "ck_managed_import_intents_export"
KIND_BEFORE, KIND_AFTER = "kind IN ('import', 'backfill')", "kind IN ('import', 'backfill', 'transfer')"
EXPORT_BEFORE, EXPORT_AFTER = "kind = 'backfill' OR export_id IS NOT NULL", "kind != 'import' OR export_id IS NOT NULL"


def begin_sqlite_ddl(connection: sa.Connection) -> None:
    if connection.dialect.name != "sqlite":
        return
    driver = connection.connection.driver_connection
    assert driver is not None
    if not driver.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def dependents() -> list[str]:
    found = sa.inspect(op.get_bind())
    referring = {name: {fk["referred_table"] for fk in found.get_foreign_keys(name)} - {name} for name in found.get_table_names()}
    reached = {TABLE}
    while grown := {name for name, parents in referring.items() if parents & reached} - reached:
        reached |= grown
    pending = reached - {TABLE}
    order: list[str] = []
    while pending:
        ready = sorted(name for name in pending if not (referring[name] & pending))
        if not ready:
            raise RuntimeError("the tables that refer to managed_import_intents refer to each other in a cycle")
        order.extend(ready)
        pending -= set(ready)
    return order


def recreate(kind: str, export: str) -> None:
    children = dependents()
    for child in children:
        op.execute(f"DROP TABLE IF EXISTS _kept_{child}")
        op.execute(f"CREATE TABLE _kept_{child} AS SELECT * FROM {child}")
    for child in reversed(children):
        op.execute(f"DELETE FROM {child}")
    with op.batch_alter_table(TABLE, schema=None, recreate="always") as batch_op:
        batch_op.drop_constraint(EXPORT, type_="check")
        batch_op.drop_constraint(KIND, type_="check")
        batch_op.create_check_constraint(KIND, kind)
        batch_op.create_check_constraint(EXPORT, export)
    for child in children:
        op.execute(f"INSERT INTO {child} SELECT * FROM _kept_{child}")
        op.execute(f"DROP TABLE _kept_{child}")


def rules(kind: str, export: str) -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.drop_constraint(EXPORT, TABLE, type_="check")
        op.drop_constraint(KIND, TABLE, type_="check")
        op.create_check_constraint(KIND, TABLE, kind)
        op.create_check_constraint(EXPORT, TABLE, export)
    else:
        recreate(kind, export)


def upgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    rules(KIND_AFTER, EXPORT_AFTER)
    op.create_table(
        "transfers",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("source_person_id", sa.Integer(), nullable=False),
        sa.Column("target_person_id", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(), server_default="active", nullable=False),
        sa.Column("refusal", sa.Text(), nullable=True),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.Column("updated_at", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["source_person_id"], ["people.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["target_person_id"], ["people.id"], ondelete="RESTRICT"),
        sa.CheckConstraint("state IN ('active', 'finished')", name="ck_transfers_state"),
        sa.CheckConstraint("source_person_id != target_person_id", name="ck_transfers_people"),
    )
    op.create_index("ix_transfers_state", "transfers", ["state"])
    op.create_table(
        "transfer_items",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("transfer_id", sa.Integer(), nullable=False),
        sa.Column("source_person_id", sa.Integer(), nullable=False),
        sa.Column("source_asset_id", sa.String(), nullable=False),
        sa.Column("source_sha1", sa.String(), nullable=False),
        sa.Column("video_asset_id", sa.String(), nullable=True),
        sa.Column("video_sha1", sa.String(), nullable=True),
        sa.Column("state", sa.String(), server_default="planned", nullable=False),
        sa.Column("still_receipt_id", sa.Integer(), nullable=True),
        sa.Column("video_receipt_id", sa.Integer(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("trash_requested_at", sa.Float(), nullable=True),
        sa.Column("trashed_at", sa.Float(), nullable=True),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.Column("updated_at", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["transfer_id"], ["transfers.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["source_person_id"], ["people.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["still_receipt_id"], ["managed_import_receipts.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["video_receipt_id"], ["managed_import_receipts.id"], ondelete="RESTRICT"),
        sa.UniqueConstraint("source_person_id", "source_asset_id", name="uq_transfer_items_source"),
        sa.CheckConstraint("state IN ('planned', 'verified', 'trash_requested', 'trashed', 'refused')", name="ck_transfer_items_state"),
        sa.CheckConstraint("length(source_sha1) = 40 AND (video_sha1 IS NULL OR length(video_sha1) = 40)", name="ck_transfer_items_sha1"),
        sa.CheckConstraint("(video_asset_id IS NULL) = (video_sha1 IS NULL)", name="ck_transfer_items_pair"),
        sa.CheckConstraint("state != 'refused' OR reason IS NOT NULL", name="ck_transfer_items_reason"),
        sa.CheckConstraint("state NOT IN ('trash_requested', 'trashed') OR trash_requested_at IS NOT NULL", name="ck_transfer_items_requested"),
        sa.CheckConstraint("state != 'trashed' OR trashed_at IS NOT NULL", name="ck_transfer_items_trashed"),
    )
    op.create_index("ix_transfer_items_transfer_state", "transfer_items", ["transfer_id", "state"])
    op.create_index("ix_transfer_items_ledger", "transfer_items", ["source_person_id", "source_sha1"])
    op.create_index("ix_transfer_items_ledger_video", "transfer_items", ["source_person_id", "video_sha1"])


def downgrade() -> None:
    connection = op.get_bind()
    begin_sqlite_ddl(connection)
    found = sa.inspect(connection)
    if "transfers" in found.get_table_names():
        if connection.execute(sa.text("SELECT id FROM transfers LIMIT 1")).first() is not None:
            raise RuntimeError("transfers and what they trashed are kept; roll the schema forward instead of downgrading past 0072")
        op.drop_table("transfer_items")
        op.drop_table("transfers")
    intents = sa.table(TABLE, sa.column("id"), sa.column("kind"))
    if connection.execute(sa.select(intents.c.id).where(intents.c.kind == "transfer").limit(1)).first() is not None:
        raise RuntimeError("transfer receipts are kept; roll the schema forward instead of downgrading past 0072")
    rules(KIND_BEFORE, EXPORT_BEFORE)

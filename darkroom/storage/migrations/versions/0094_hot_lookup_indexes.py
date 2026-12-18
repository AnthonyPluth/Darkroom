from alembic import op
import sqlalchemy as sa


revision = "0094"
down_revision = "0093"
branch_labels = None
depends_on = None

INDEXES = (
    ("ix_immich_assets_original_item", "immich_assets", ["original_item_id"]),
    ("ix_managed_backfill_items_covered_by_item", "managed_backfill_items", ["covered_by_item_id"]),
    ("ix_managed_asset_versions_sha1", "managed_asset_versions", ["sha1"]),
    ("ix_managed_asset_versions_linked_video", "managed_asset_versions", ["linked_video_asset_id"]),
    ("ix_managed_compound_members_source_sha1", "managed_compound_members", ["source_sha1"]),
    ("ix_import_runs_export", "import_runs", ["export_id", "id"]),
)


def begin_sqlite_ddl(connection: sa.Connection) -> None:
    if connection.dialect.name != "sqlite":
        return
    driver = connection.connection.driver_connection
    assert driver is not None
    if not driver.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def upgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    for name, table, columns in INDEXES:
        op.create_index(name, table, columns)


def downgrade() -> None:
    begin_sqlite_ddl(op.get_bind())
    for name, table, _ in reversed(INDEXES):
        op.drop_index(name, table_name=table)

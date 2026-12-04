from alembic import op
import sqlalchemy as sa


revision = "0077"
down_revision = "0076"
branch_labels = None
depends_on = None

INDEXES = (
    ("ix_events_subject_type", "events", ["subject", "type"]),
    ("ix_dedupe_decisions_takeout_item", "dedupe_decisions", ["takeout_item_id"]),
    ("ix_dedupe_decisions_matched_item", "dedupe_decisions", ["matched_item_id"]),
    ("ix_pixel_copies_item", "pixel_copies", ["item_id"]),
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

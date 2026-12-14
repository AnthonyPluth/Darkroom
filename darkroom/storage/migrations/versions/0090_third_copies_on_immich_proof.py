from alembic import op
import sqlalchemy as sa


revision = "0090"
down_revision = "0089"
branch_labels = None
depends_on = None

TABLE = "third_copy_removals"
TIER = "ck_third_copy_removals_tier"
TIER_BEFORE = "google_tier IN (1, 2)"
TIER_AFTER = "google_tier IS NULL OR google_tier IN (1, 2)"
RETIRED_SETTINGS = ("third_copy_removal", "third_copy_min_age_days", "third_copy_per_run")


def begin_sqlite_ddl(connection: sa.Connection) -> None:
    if connection.dialect.name != "sqlite":
        return
    driver = connection.connection.driver_connection
    assert driver is not None
    if not driver.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def upgrade() -> None:
    connection = op.get_bind()
    begin_sqlite_ddl(connection)
    with op.batch_alter_table(TABLE, schema=None, recreate="always" if connection.dialect.name == "sqlite" else "auto") as batch_op:
        batch_op.drop_constraint(TIER, type_="check")
        batch_op.alter_column("google_tier", existing_type=sa.Integer(), nullable=True)
        batch_op.create_check_constraint(TIER, TIER_AFTER)
    stored = sa.table("stored_settings", sa.column("name"))
    connection.execute(sa.delete(stored).where(stored.c.name.in_(RETIRED_SETTINGS)))


def downgrade() -> None:
    connection = op.get_bind()
    begin_sqlite_ddl(connection)
    removals = sa.table(TABLE, sa.column("id"), sa.column("google_tier"))
    if connection.execute(sa.select(removals.c.id).where(removals.c.google_tier.is_(None)).limit(1)).first() is not None:
        raise RuntimeError("third copies removed before Google Photos showed them are the record of files Darkroom deleted; roll the schema forward instead of downgrading past 0090")
    with op.batch_alter_table(TABLE, schema=None, recreate="always" if connection.dialect.name == "sqlite" else "auto") as batch_op:
        batch_op.drop_constraint(TIER, type_="check")
        batch_op.alter_column("google_tier", existing_type=sa.Integer(), nullable=False)
        batch_op.create_check_constraint(TIER, TIER_BEFORE)

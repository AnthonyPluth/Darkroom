from alembic import op
import sqlalchemy as sa


revision = "0092"
down_revision = "0091"
branch_labels = None
depends_on = None

TABLE = "people"
PEOPLE_COLUMNS = (("managed_enrichment", sa.String()), ("immich_key_form", sa.String()), ("immich_key_set_at", sa.Float()),
                  ("immich_key_verified_at", sa.Float()), ("immich_key_ended_at", sa.Float()), ("immich_key_ended_reason", sa.String()))
USER_COLUMNS = ("access_ended_at", "access_refused_at")
REASONS = ("removed", "opted_out", "sign_in_ended", "owner_changed", "refused", "key_unreadable")
RULES = (
    ("ck_people_managed_enrichment", "managed_enrichment IN ('on', 'paused')"),
    ("ck_people_immich_key_form", "immich_key_form IN ('all')"),
    ("ck_people_immich_key_ended_reason", f"immich_key_ended_reason IN ({', '.join(repr(reason) for reason in REASONS)})"),
    ("ck_people_enrichment_key", "(managed_enrichment IS NULL AND immich_key_form IS NULL) OR "
                                 "(managed_enrichment IS NOT NULL AND immich_key_form = 'all' AND immich_api_key_sealed IS NOT NULL AND immich_key_set_at IS NOT NULL)"),
    ("ck_people_immich_key_ended", "(immich_key_ended_at IS NULL AND immich_key_ended_reason IS NULL) OR "
                                   "(immich_key_ended_at IS NOT NULL AND immich_key_ended_reason IS NOT NULL AND immich_api_key_sealed IS NULL)"),
)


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
            raise RuntimeError("the tables that refer to people refer to each other in a cycle")
        order.extend(ready)
        pending -= set(ready)
    return order


def recreate(change) -> None:
    children = dependents()
    for child in children:
        op.execute(f"DROP TABLE IF EXISTS _kept_{child}")
        op.execute(f"CREATE TABLE _kept_{child} AS SELECT * FROM {child}")
    for child in reversed(children):
        op.execute(f"DELETE FROM {child}")
    with op.batch_alter_table(TABLE, schema=None, recreate="always") as batch_op:
        change(batch_op)
    for child in children:
        op.execute(f"INSERT INTO {child} SELECT * FROM _kept_{child}")
        op.execute(f"DROP TABLE _kept_{child}")


def constrain(batch_op) -> None:
    for name, rule in RULES:
        batch_op.create_check_constraint(name, rule)


def release(batch_op) -> None:
    for name, _ in reversed(RULES):
        batch_op.drop_constraint(name, type_="check")


def upgrade() -> None:
    connection = op.get_bind()
    begin_sqlite_ddl(connection)
    with op.batch_alter_table("users", schema=None) as batch_op:
        for column in USER_COLUMNS:
            batch_op.add_column(sa.Column(column, sa.Float(), nullable=True))
    with op.batch_alter_table(TABLE, schema=None) as batch_op:
        for column, kind in PEOPLE_COLUMNS:
            batch_op.add_column(sa.Column(column, kind, nullable=True))
    if connection.dialect.name == "postgresql":
        for name, rule in RULES:
            op.create_check_constraint(name, TABLE, rule)
    else:
        recreate(constrain)


def downgrade() -> None:
    connection = op.get_bind()
    begin_sqlite_ddl(connection)
    found = sa.inspect(connection)
    people = sa.table(TABLE, sa.column("id"), sa.column("managed_enrichment"))
    present = {column["name"] for column in found.get_columns(TABLE)}
    if "managed_enrichment" in present and connection.execute(sa.select(people.c.id).where(people.c.managed_enrichment.is_not(None)).limit(1)).first() is not None:
        raise RuntimeError("a person is opted in to enrichment; run `python run.py enrichment off` for them before downgrading past 0092")
    named = {constraint["name"] for constraint in found.get_check_constraints(TABLE)}
    if any(name in named for name, _ in RULES):
        if connection.dialect.name == "postgresql":
            for name, _ in reversed(RULES):
                if name in named:
                    op.drop_constraint(name, TABLE, type_="check")
        else:
            recreate(release)
    present = {column["name"] for column in sa.inspect(connection).get_columns(TABLE)}
    for column, _ in reversed(PEOPLE_COLUMNS):
        if column in present:
            op.execute(f"ALTER TABLE {TABLE} DROP COLUMN {column}")
    kept = {column["name"] for column in sa.inspect(connection).get_columns("users")}
    for column in reversed(USER_COLUMNS):
        if column in kept:
            op.execute(f"ALTER TABLE users DROP COLUMN {column}")

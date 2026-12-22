from alembic import op
import sqlalchemy as sa


revision = "0095"
down_revision = "0094"
branch_labels = None
depends_on = None

TABLE = "people"
KEY_COLUMNS = (("immich_key_form", sa.String()), ("immich_key_set_at", sa.Float()), ("immich_key_verified_at", sa.Float()),
               ("immich_key_ended_at", sa.Float()), ("immich_key_ended_reason", sa.String()))
REASONS = ("removed", "opted_out", "sign_in_ended", "owner_changed", "refused", "key_unreadable")
OPT_IN_RULES = (
    ("ck_people_managed_enrichment", "managed_enrichment IN ('on', 'paused')"),
    ("ck_people_immich_key_form", "immich_key_form IN ('all')"),
    ("ck_people_immich_key_ended_reason", f"immich_key_ended_reason IN ({', '.join(repr(reason) for reason in REASONS)})"),
    ("ck_people_enrichment_key", "(managed_enrichment IS NULL AND immich_key_form IS NULL) OR "
                                 "(managed_enrichment IS NOT NULL AND immich_key_form = 'all' AND immich_api_key_sealed IS NOT NULL AND immich_key_set_at IS NOT NULL)"),
    ("ck_people_immich_key_ended", "(immich_key_ended_at IS NULL AND immich_key_ended_reason IS NULL) OR "
                                   "(immich_key_ended_at IS NOT NULL AND immich_key_ended_reason IS NOT NULL AND immich_api_key_sealed IS NULL)"),
)
DEFAULT_ON_RULES = (("ck_people_managed_enrichment", "managed_enrichment IN ('paused', 'off')"),)
OPTED_IN = "enrichment_opted_in"
OPTED_OUT = "enrichment_opted_out"
HELD_BACK = ("a person's enrichment is paused or off, and undoing 0095 would lose that; with the service stopped, so that nothing is filled meanwhile, "
             "run `python run.py enrichment resume --person <slug>` for each person who is paused and "
             "`python run.py enrichment on --person <slug>` for each person who is off before downgrading past 0095")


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


def to_default_on(operations) -> None:
    for name, _ in reversed(OPT_IN_RULES):
        operations.drop_constraint(name, type_="check")
    for column, _ in reversed(KEY_COLUMNS):
        operations.drop_column(column)
    for name, rule in DEFAULT_ON_RULES:
        operations.create_check_constraint(name, rule)


def to_opt_in(operations) -> None:
    for name, _ in reversed(DEFAULT_ON_RULES):
        operations.drop_constraint(name, type_="check")
    for column, kind in KEY_COLUMNS:
        operations.add_column(sa.Column(column, kind, nullable=True))
    for name, rule in OPT_IN_RULES:
        operations.create_check_constraint(name, rule)


def reshape(change) -> None:
    if op.get_bind().dialect.name == "postgresql":
        with op.batch_alter_table(TABLE, schema=None) as batch_op:
            change(batch_op)
    else:
        recreate(change)


def opted_out(connection: sa.Connection) -> list[int]:
    people = sa.table(TABLE, sa.column("id"), sa.column("slug"), sa.column("managed_enrichment"), sa.column("immich_key_ended_reason"))
    events = sa.table("events", sa.column("id"), sa.column("time"), sa.column("type"), sa.column("subject"))
    latest_choice = (sa.select(events.c.type).where(events.c.subject == people.c.slug, events.c.type.in_((OPTED_IN, OPTED_OUT)))
                     .order_by(events.c.time.desc(), events.c.id.desc()).limit(1).scalar_subquery())
    said_no = sa.or_(people.c.immich_key_ended_reason == "opted_out", latest_choice == OPTED_OUT)
    return list(connection.execute(sa.select(people.c.id).where(people.c.managed_enrichment.is_(None), said_no)).scalars())


def upgrade() -> None:
    connection = op.get_bind()
    begin_sqlite_ddl(connection)
    people = sa.table(TABLE, sa.column("id"), sa.column("managed_enrichment"), sa.column("immich_key_form"))
    turned_off = opted_out(connection)
    connection.execute(people.update().where(people.c.managed_enrichment == "on").values(managed_enrichment=None, immich_key_form=None))
    reshape(to_default_on)
    connection.execute(people.update().where(people.c.id.in_(turned_off)).values(managed_enrichment="off"))


def downgrade() -> None:
    connection = op.get_bind()
    begin_sqlite_ddl(connection)
    people = sa.table(TABLE, sa.column("id"), sa.column("managed_enrichment"))
    if connection.execute(sa.select(people.c.id).where(people.c.managed_enrichment.is_not(None)).limit(1)).first() is not None:
        raise RuntimeError(HELD_BACK)
    reshape(to_opt_in)

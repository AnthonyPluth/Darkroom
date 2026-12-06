import shutil
import tempfile
import time
import unittest
from pathlib import Path

from sqlalchemy import event, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from darkroom.domain import exceptions
from darkroom.storage import db

SMALL_TABLES = frozenset({"people", "google_accounts", "exports", "export_parts", "pixels", "pixel_people"})
WATCHED_TABLES = frozenset(db.Base.metadata.tables) - SMALL_TABLES
MEDIA = 2000
INTENTS = 40
RECEIPTS = 2000
HOLDS = 60
BACKFILL = 200
REVIEWS = 30
ASSETS = 600
REFUSED_EVERY = 20
PART_ENTRIES = 30
REASONS = ("missing", "changed", "unusable", "pending", "live_ambiguous", "export_unfinished", "same_shot", "name_refused")
HOLD_KINDS = ("unknown_offset", "not_enriched", "unusable", "not_settled")
REFUSALS = ("transferred", "not_an_original", "other_bytes", "pixel_skipped")


def numbers(count):
    return f"WITH RECURSIVE n(g) AS (SELECT 1 UNION ALL SELECT g + 1 FROM n WHERE g < {count}) "


def cycle(values):
    return "CASE " + " ".join(f"WHEN g % {len(values)} = {place} THEN '{value}'" for place, value in enumerate(values)) + " END"


SEED = (
    "INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'A', 'a', 'o1', 'g1', 1), (2, 'B', 'b', 'o2', 'g2', 1), (3, 'C', 'c', 'o3', 'g3', 1)",
    "INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'generated@example.invalid', 1, 1)",
    "INSERT INTO exports (id, account_id, kind, status, owner_person_id) VALUES (1, 1, 'manual', 'imported', 1), (2, 1, 'manual', 'importing', 2), (3, 1, 'manual', 'failed', 3)",
    "INSERT INTO export_parts (export_id, number) VALUES (1, 1), (2, 1), (3, 1)",
    numbers(MEDIA) + "INSERT INTO media_items (id, person_id, source, path, sha1, bytes, indexed_at, export_id) SELECT g, 1 + g % 3, "
    "CASE WHEN g % 2 = 0 THEN 'takeout' ELSE 'phone' END, 'p/' || g || '.jpg', printf('%040d', g), 1000, 0, CASE WHEN g % 2 = 0 THEN 1 + g % 3 END FROM n",
    numbers(INTENTS) + "INSERT INTO managed_import_intents (id, person_id, export_id, kind, owner_id, resource_manifest, created_at) SELECT g, 1 + g % 3, "
    "CASE WHEN g % 3 = 0 THEN 1 END, CASE WHEN g % 3 = 0 THEN 'import' WHEN g % 7 = 0 THEN 'transfer' ELSE 'backfill' END, 'o' || g, '{}', 0 FROM n",
    numbers(RECEIPTS) + "INSERT INTO managed_import_receipts (id, intent_id, resource_key, compound_key, source_sha1, expected_bytes, expected_metadata, updated_at, "
    "state, asset_id, upload_outcome, verified_sha1, verified_bytes, bytes_verified_at, metadata_evidence, metadata_verified_at, committed_at) "
    f"SELECT g, 1 + g % {INTENTS}, CASE WHEN g % 2 = 0 THEN 'backfill:media-item:' ELSE 'takeout-entry:' END || g, 'c' || g, printf('%040d', g), 1000, '{{}}', 0, "
    "'committed', 'a' || g, 'created', printf('%040d', g), 1000, 0, '{}', 0, 0 FROM n",
    numbers(HOLDS) + "INSERT INTO managed_import_receipts (id, intent_id, resource_key, compound_key, source_sha1, expected_bytes, expected_metadata, updated_at, state, "
    f"metadata_hold, hold_facts) SELECT {RECEIPTS} + g, 1 + g % {INTENTS}, CASE WHEN g % 3 = 0 THEN 'backfill:media-item:' || (g * 4) WHEN g % 3 = 1 "
    f"THEN 'media-item:' || (g * 4) ELSE 'takeout-entry:' || ({RECEIPTS} + g) END, 'h' || g, printf('%040d', g), 1000, '{{}}', g, 'prepared', {cycle(HOLD_KINDS)}, '{{}}' FROM n",
    "INSERT INTO managed_hold_resolutions (receipt_id, hold, action, state, decided_at) "
    f"SELECT id, metadata_hold, 'recheck', 'recorded', 1 FROM managed_import_receipts WHERE id > {RECEIPTS} AND id % 5 = 0 AND metadata_hold != 'unknown_offset'",
    numbers(BACKFILL) + "INSERT INTO managed_backfill_items (id, person_id, item_id, outcome, reason, checked_at, since, receipt_id) "
    f"SELECT g, 1 + (g * 4) % 3, g * 4, 'exception', {cycle(REASONS)}, g, g, CASE WHEN g % 4 = 0 THEN {RECEIPTS} + g % {HOLDS} + 1 END FROM n",
    numbers(REVIEWS) + "INSERT INTO dedupe_decisions (id, export_id, account_id, source_path, person_id, tier, reason, decided_by, decided_at) "
    "SELECT g, 1, 1, 'Takeout/r' || g || '.jpg', 1 + g % 3, 4, 'x', 'auto', g FROM n",
    numbers(REVIEWS) + "INSERT INTO review_items (id, decision_id, status) SELECT g, g, 'pending' FROM n",
    "INSERT INTO pixels (id, name, google_account_id, created) VALUES (1, 'P1', 1, 0), (2, 'P2', 1, 0)",
    "INSERT INTO pixel_people (pixel_id, person_id) VALUES (1, 1), (1, 2), (1, 3), (2, 1), (2, 2), (2, 3)",
    numbers(ASSETS) + "INSERT INTO immich_assets (id, person_id, asset_id, kind, status, sha1, original_item_id, seen_at, pixel_refusal) "
    f"SELECT g, 1 + g % 3, 'a' || g, 'photo', 'cataloged', printf('%040d', g), g, g, CASE WHEN g % {REFUSED_EVERY} = 0 THEN {cycle(REFUSALS)} END FROM n",
    numbers(ASSETS) + "INSERT INTO pixel_copies (pixel_id, item_id, person_id, state, bytes, sha1, queued_at) SELECT 1 + g % 2, g, 1 + g % 3, 'placed', 1000, printf('%040d', g), g FROM n",
    numbers(MEDIA) + "INSERT INTO takeout_entries (id, export_id, part_number, name, kind, bytes, crc32, outcome, listed_at) "
    f"SELECT g, CASE WHEN g <= {PART_ENTRIES} THEN 2 ELSE 1 END, 1, 'e' || g, 'media', 1, 1, "
    f"CASE WHEN g <= {PART_ENTRIES} THEN CASE WHEN g % 2 = 0 THEN 'waiting_sidecar' ELSE 'waiting_export' END ELSE 'placed' END, g FROM n",
)


def seeded_database(folder):
    path = Path(folder) / "seeded.db"
    engine = db.make_engine(f"sqlite:///{path}")
    try:
        db.migrate(engine)
        with engine.begin() as connection:
            for statement in SEED:
                connection.exec_driver_sql(statement)
    finally:
        engine.dispose()
    return path


def full_scans_in_correlated_subqueries(connection, statement, parameters):
    plan = connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all()
    details = {number: (parent, detail) for number, parent, _, detail in plan}

    def correlated(number):
        while number in details:
            number, detail = details[number]
            if detail.startswith("CORRELATED"):
                return True
        return False

    return [detail for number, parent, _, detail in plan
            if detail.startswith("SCAN ") and detail.split()[1] in WATCHED_TABLES and correlated(parent)]


def statements_while(engine, work):
    seen = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith(("SELECT", "WITH")):
            seen.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", record)
    try:
        work(engine)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    return seen


def what_status_and_exceptions_load(engine):
    now = time.time()
    with Session(engine) as opened:
        for items in exceptions.ITEMS_OF.values():
            opened.execute(select(func.count()).select_from(items().subquery())).scalar_one()
        for state in exceptions.STATES:
            exceptions.listing(opened, exceptions.Wanted(state=state), True, 0, now)
            exceptions.listing(opened, exceptions.Wanted(state=state), False, 0, now)
        exceptions.listing(opened, exceptions.Wanted(state="needs_you", export=1), True, 0, now)
        exceptions.detail(opened, "backfill", 1, now)
        exceptions.detail(opened, "hold", RECEIPTS + 1, now)
        exceptions.on_it_in_order(opened)


class ExceptionsQueryPlanTests(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.seeded = seeded_database(cls.folder.name)

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def engine_for(self, analyzed):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "plans.db"
        shutil.copyfile(self.seeded, path)
        engine: Engine = db.make_engine(f"sqlite:///{path}")
        self.addCleanup(engine.dispose)
        if analyzed:
            with engine.begin() as connection:
                connection.exec_driver_sql("ANALYZE")
        return engine

    def test_no_correlated_subquery_scans_a_whole_table_with_or_without_statistics(self):
        for analyzed in (False, True):
            with self.subTest(analyzed=analyzed):
                engine = self.engine_for(analyzed)
                seen = statements_while(engine, what_status_and_exceptions_load)
                self.assertGreater(len(seen), 20)
                with engine.connect() as connection:
                    found = {statement[:120]: scans for statement, parameters in seen
                             if (scans := full_scans_in_correlated_subqueries(connection, statement, parameters))}
                self.assertEqual(found, {})

    def test_the_seeded_library_lists_every_kind(self):
        engine = self.engine_for(False)
        with Session(engine) as opened:
            counted = {kind: opened.execute(select(func.count()).select_from(items().subquery())).scalar_one() for kind, items in exceptions.ITEMS_OF.items()}
        self.assertTrue(all(counted.values()), counted)


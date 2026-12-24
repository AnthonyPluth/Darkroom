import ast
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import event, inspect, text
from sqlalchemy.exc import DataError, IntegrityError

from darkroom.storage import db
from darkroom.storage.schema import metadata
from tests.managed_pixel_fixtures import seed_pixel_source_parents
from tests.shared import Scaffold, database_template, on_postgres, own_database_from, own_database_url


def snapshot(connection, tables, order=""):
    found = {}
    for table in tables:
        columns = tables[table][0] if isinstance(tables, dict) else [column["name"] for column in inspect(connection).get_columns(table)]
        found[table] = (columns, connection.exec_driver_sql(f"SELECT {', '.join(columns)} FROM {table}{order}").all())
    return found


def unsynced_engine(path):
    engine = db.make_engine(f"sqlite:///{path}")
    event.listen(engine, "connect", lambda connection, record: connection.execute("PRAGMA synchronous=OFF"))
    return engine


BUILD_SCRIPTS = ScriptDirectory.from_config
SHARED_SCRIPTS: dict[str, ScriptDirectory] = {}


def shared_scripts(config):
    location = config.get_main_option("script_location")
    if location != str(db.MIGRATIONS):
        return BUILD_SCRIPTS(config)
    if location not in SHARED_SCRIPTS:
        SHARED_SCRIPTS[location] = BUILD_SCRIPTS(config)
    return SHARED_SCRIPTS[location]


def share_scripts(cls):
    cls.enterClassContext(mock.patch.object(ScriptDirectory, "from_config", shared_scripts))


def revisions_in_order(config):
    return [script.revision for script in reversed(list(ScriptDirectory.from_config(config).walk_revisions("base", "head")))]


def each_revision(engine):
    config = db.alembic_config(engine)
    scripts = ScriptDirectory.from_config(config)
    with mock.patch.object(ScriptDirectory, "from_config", lambda given: scripts):
        for revision in revisions_in_order(config):
            with engine.begin() as connection:
                config.attributes["connection"] = connection
                command.upgrade(config, revision)
            yield revision


class MigrationTests(unittest.TestCase):
    snapshots = None
    snapshot_folder = None

    @classmethod
    def setUpClass(cls):
        share_scripts(cls)
        cls.snapshot_folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.snapshot_folder.cleanup)
        path = Path(cls.snapshot_folder.name) / "chain.db"
        engine = unsynced_engine(path)
        cls.snapshots = {}
        for revision in each_revision(engine):
            snapshot = Path(cls.snapshot_folder.name) / f"{revision}.db"
            with engine.connect() as connection:
                raw = connection.connection.driver_connection
                copy = sqlite3.connect(snapshot)
                raw.backup(copy)
                copy.close()
            cls.snapshots[revision] = snapshot
            cls.head = revision
        engine.dispose()

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "m.db"
        self.engine = unsynced_engine(self.path)
        self.addCleanup(self.engine.dispose)

    def start_at(self, revision):
        source = sqlite3.connect(self.snapshots[revision])
        target = sqlite3.connect(self.path)
        source.backup(target)
        source.close()
        target.close()

    def test_0001_baseline_applies_to_an_empty_database_and_matches_the_models(self):
        db.migrate(self.engine)
        with self.engine.connect() as connection:
            drift = compare_metadata(MigrationContext.configure(connection), metadata)
        self.assertEqual(drift, [])
        self.assertEqual(set(inspect(self.engine).get_table_names()) - {"alembic_version"}, set(metadata.tables))

    def test_every_name_the_migrations_and_models_give_fits_postgresqls_63_characters(self):
        self.start_at(self.head)
        found = inspect(self.engine)
        names = set(found.get_table_names())
        for table in found.get_table_names():
            names.update(column["name"] for column in found.get_columns(table))
            for listed in (found.get_foreign_keys(table), found.get_indexes(table), found.get_unique_constraints(table), found.get_check_constraints(table)):
                names.update(str(item["name"]) for item in listed if item.get("name"))
        for table in metadata.tables.values():
            names.update(str(item.name) for item in (*table.constraints, *table.indexes) if isinstance(item.name, str))
        self.assertEqual(sorted(name for name in names if len(name) > 63), [])

    def test_0001_baseline_can_be_undone(self):
        self.start_at(self.head)
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "base")
        self.assertEqual(inspect(self.engine).get_table_names(), ["alembic_version"])

    def test_0002_user_email_verified_adds_an_unverified_flag_to_existing_users_and_can_be_undone(self):
        self.start_at("0001")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO users (sub, email) VALUES ('u1', 'jo@example.test')")
        db.migrate(self.engine)
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT email_verified FROM users").scalar(), 0)
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0001")
        self.assertNotIn("email_verified", {column["name"] for column in inspect(self.engine).get_columns("users")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT sub FROM users").scalar(), "u1")

    def test_0003_session_recheck_keeps_old_sessions_and_can_be_undone(self):
        self.start_at("0002")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO users (sub) VALUES ('u1')")
            connection.exec_driver_sql("INSERT INTO auth_sessions (token_hash, sub, created, expires) VALUES ('h', 'u1', 1.0, 2.0)")
        db.migrate(self.engine)
        with self.engine.connect() as connection:
            row = connection.exec_driver_sql("SELECT expires, refresh_token_sealed, last_checked, cookie_renewed FROM auth_sessions").one()
            self.assertEqual(tuple(row), (2.0, None, None, None))
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO auth_sessions (token_hash, sub, created) VALUES ('open', 'u1', 3.0)")
            config.attributes["connection"] = connection
            command.downgrade(config, "0002")
        columns = {column["name"] for column in inspect(self.engine).get_columns("auth_sessions")}
        self.assertEqual(columns, {"token_hash", "sub", "created", "expires"})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT token_hash FROM auth_sessions").scalars().all(), ["h"])

    def test_0004_dedupe_decision_source_keeps_old_decisions_and_can_be_undone(self):
        self.start_at("0003")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO dedupe_decisions (export_id, account_id, tier, reason, decided_by, decided_at) VALUES (1, 1, 5, 'no match', 'auto', 2.0)")
        db.migrate(self.engine)
        with self.engine.connect() as connection:
            row = connection.exec_driver_sql("SELECT tier, source_path, person_id FROM dedupe_decisions").one()
            self.assertEqual(tuple(row), (5, None, None))
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO dedupe_decisions (export_id, account_id, source_path, person_id, tier, reason, decided_by, decided_at) VALUES (1, 1, 'a.jpg', 1, 1, 'same SHA-1', 'auto', 3.0)")
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO dedupe_decisions (export_id, account_id, source_path, tier, reason, decided_by, decided_at) VALUES (1, 1, 'a.jpg', 5, 'no match', 'auto', 4.0)")
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0003")
        columns = {column["name"] for column in inspect(self.engine).get_columns("dedupe_decisions")}
        self.assertNotIn("source_path", columns)
        self.assertNotIn("person_id", columns)
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT tier FROM dedupe_decisions ORDER BY id").scalars().all(), [5, 1])

    def test_0005_import_run_failed_and_libraries_keeps_old_runs_and_can_be_undone(self):
        self.start_at("0004")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO import_runs (export_id, started, added) VALUES (1, 2.0, 3)")
        db.migrate(self.engine)
        with self.engine.connect() as connection:
            row = connection.exec_driver_sql("SELECT added, failed, changed_people FROM import_runs").one()
            self.assertEqual(tuple(row), (3, 0, None))
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0004")
        columns = {column["name"] for column in inspect(self.engine).get_columns("import_runs")}
        self.assertNotIn("failed", columns)
        self.assertNotIn("changed_people", columns)
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT added FROM import_runs").scalar(), 3)

    def test_0026_managed_import_receipts_preserves_existing_records_and_downgrades_an_empty_journal(self):
        self.start_at("0025")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', -0.125)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'jo@example.test', 1, 1.25)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO media_items (person_id, source, path, sha1, bytes, indexed_at) VALUES (1, 'phone', 'jo/originals/generated.jpg', 'ab', 7, -0.125)")
            before = snapshot(connection, ("people", "google_accounts", "exports", "media_items"))
        db.migrate(self.engine)
        with self.engine.connect() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before), before)
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0025")
        self.assertNotIn("managed_import_intents", inspect(self.engine).get_table_names())
        self.assertNotIn("managed_import_receipts", inspect(self.engine).get_table_names())
        with self.engine.connect() as connection:
            self.assertEqual(snapshot(connection, before), before)
        db.migrate(self.engine)

    def test_0027_managed_asset_catalog_preserves_a_populated_journal_and_downgrades_empty_catalogue(self):
        self.start_at("0026")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', -0.125)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'jo@example.test', 1, 1.25)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO managed_import_intents (id, person_id, owner_id, export_id, resource_manifest, created_at) VALUES (1, 1, 'generated-owner', 1, ' { } ', -0.125)")
            connection.execute(text("INSERT INTO managed_import_receipts (intent_id, resource_key, compound_key, source_sha1, expected_bytes, expected_metadata, updated_at) "
                                    "VALUES (1, 'generated-resource', 'generated-group', :sha1, :bytes, ' { } ', 1.125)"), {"sha1": "a" * 40, "bytes": 5 * 1024 ** 4 + 17})
            tables = ("people", "google_accounts", "exports", "managed_import_intents", "managed_import_receipts")
            before = snapshot(connection, tables)
            before_indexes = {table: inspect(connection).get_indexes(table) for table in ("managed_import_intents", "managed_import_receipts")}
        db.migrate(self.engine)
        with self.engine.connect() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before), before)
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0026")
        self.assertNotIn("managed_asset_versions", inspect(self.engine).get_table_names())
        self.assertNotIn("managed_asset_origins", inspect(self.engine).get_table_names())
        for table in ("managed_import_intents", "managed_import_receipts"):
            self.assertFalse(any(index["name"].endswith("catalog_binding") for index in inspect(self.engine).get_indexes(table)))
            self.assertEqual(inspect(self.engine).get_indexes(table), before_indexes[table])
        with self.engine.connect() as connection:
            self.assertEqual(snapshot(connection, before), before)
        db.migrate(self.engine)

    def test_0028_managed_pixel_sources_preserves_queue_and_catalogue_and_downgrades_empty_references(self):
        self.start_at("0027")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            seed_pixel_source_parents(connection)
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO managed_import_intents (id, person_id, owner_id, export_id, resource_manifest, created_at) VALUES (1, 1, 'owner-a', 1, ' { } ', -0.125)")
            connection.execute(text("INSERT INTO managed_import_receipts (intent_id, resource_key, compound_key, source_sha1, expected_bytes, expected_metadata, updated_at) "
                                    "VALUES (1, 'generated-resource', 'generated-group', :sha1, :bytes, ' { } ', 1.125)"), {"sha1": "a" * 40, "bytes": 5 * 1024 ** 4 + 17})
            connection.execute(text("INSERT INTO managed_asset_origins (version_id, person_id, owner_id, asset_id, sha1, kind, source_key, evidence_snapshot, recorded_at) "
                                    "VALUES (1, 1, 'owner-a', 'asset-a', :sha1, 'phone', 'generated-mobile', ' { } ', -0.125)"), {"sha1": "a" * 40})
            tables = ("people", "google_accounts", "pixels", "media_items", "pixel_copies", "exports", "managed_import_intents",
                      "managed_import_receipts", "managed_asset_versions", "managed_asset_origins")
            before = snapshot(connection, tables, " ORDER BY id")
            indexed = ("media_items", "pixel_copies", "managed_asset_versions")
            before_indexes = {table: inspect(connection).get_indexes(table) for table in indexed}
        db.migrate(self.engine)
        with self.engine.connect() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0027")
        self.assertNotIn("managed_pixel_sources", inspect(self.engine).get_table_names())
        with self.engine.connect() as connection:
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            for table in indexed:
                self.assertEqual(inspect(connection).get_indexes(table), before_indexes[table])
        db.migrate(self.engine)

    def test_0029_index_skips_adds_an_empty_table_keeps_media_items_and_can_be_undone(self):
        self.start_at("0028")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO media_items (person_id, source, path, sha1, bytes, indexed_at) VALUES (1, 'phone', 'jo/originals/generated.jpg', 'ab', 7, 1.0)")
            before = {table: connection.exec_driver_sql(f"SELECT * FROM {table} ORDER BY id").all() for table in ("people", "media_items")}
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT count(*) FROM index_skips").scalar(), 0)
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            connection.execute(text("INSERT INTO index_skips (person_id, path, bytes, mtime, reason, skipped_at) VALUES (1, 'jo/originals/x.jpg', :bytes, 2.5, 'r', 3.0)"),
                               {"bytes": 5 * 1024 ** 4})
            self.assertEqual(connection.exec_driver_sql("SELECT bytes FROM index_skips").scalar(), 5 * 1024 ** 4)
            with self.assertRaises(IntegrityError), connection.begin_nested():
                connection.exec_driver_sql("INSERT INTO index_skips (person_id, path, bytes, mtime, reason, skipped_at) VALUES (1, 'jo/originals/x.jpg', 1, 2.5, 'r', 3.0)")
            for table, rows in before.items():
                self.assertEqual([tuple(row)[:len(rows[0])] for row in connection.exec_driver_sql(f"SELECT * FROM {table} ORDER BY id").all()], [tuple(row) for row in rows])
            config.attributes["connection"] = connection
            command.downgrade(config, "0028")
        self.assertNotIn("index_skips", inspect(self.engine).get_table_names())
        with self.engine.connect() as connection:
            for table, rows in before.items():
                self.assertEqual(connection.exec_driver_sql(f"SELECT * FROM {table} ORDER BY id").all(), rows)
        db.migrate(self.engine)

    def test_0030_stored_settings_adds_an_empty_table_keeps_the_old_settings_and_can_be_undone(self):
        self.start_at("0029")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO settings (key, value) VALUES ('keep_edited_copies', '1')")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT count(*) FROM stored_settings").scalar(), 0)
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            connection.exec_driver_sql("INSERT INTO stored_settings (name, value, updated) VALUES ('IMMICH_URL', 'http://immich.local', 1.0)")
            connection.exec_driver_sql("INSERT INTO stored_settings (name, value_sealed, updated) VALUES ('OIDC_CLIENT_SECRET', 'enc:v1:x', 1.0)")
            for both_or_neither in ("'x', 'enc:v1:x'", "NULL, NULL"):
                with self.subTest(values=both_or_neither), self.assertRaises(IntegrityError), connection.begin_nested():
                    connection.exec_driver_sql(f"INSERT INTO stored_settings (name, value, value_sealed, updated) VALUES ('IMMICH_URL_2', {both_or_neither}, 1.0)")
            with self.assertRaises(IntegrityError), connection.begin_nested():
                connection.exec_driver_sql("INSERT INTO stored_settings (name, value, updated) VALUES ('IMMICH_URL', 'http://other.local', 1.0)")
            config.attributes["connection"] = connection
            command.downgrade(config, "0029")
        self.assertNotIn("stored_settings", inspect(self.engine).get_table_names())
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT key, value FROM settings").all(), [("keep_edited_copies", "1")])
        db.migrate(self.engine)
        self.assertIn("stored_settings", inspect(self.engine).get_table_names())

    def test_0031_pixel_transport_adds_an_empty_table_keeps_the_pixels_and_their_copies_and_can_be_undone(self):
        self.start_at("0030")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            seed_pixel_source_parents(connection)
            connection.exec_driver_sql("UPDATE pixels SET syncthing_device_id = 'MADE-UP-DEVICE', last_sync = 4.5")
            before = snapshot(connection, ("pixels", "pixel_copies"), " ORDER BY id")
            pixel_id = connection.exec_driver_sql("SELECT min(id) FROM pixels").scalar()
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT count(*) FROM pixel_transport").scalar(), 0)
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            connection.execute(text("INSERT INTO pixel_transport (pixel_id, last_seen, completion, error, updated) VALUES (:pixel, 1.5, 99.5, 'held', 2.0)"),
                               {"pixel": pixel_id})
            self.assertEqual(connection.exec_driver_sql("SELECT paired, last_seen, completion, error FROM pixel_transport").one(), (False, 1.5, 99.5, "held"))
            with self.assertRaises(IntegrityError), connection.begin_nested():
                connection.execute(text("INSERT INTO pixel_transport (pixel_id, updated) VALUES (:pixel, 3.0)"), {"pixel": pixel_id})
            with self.assertRaises(IntegrityError), connection.begin_nested():
                connection.exec_driver_sql("INSERT INTO pixel_transport (pixel_id, updated) VALUES (987654, 3.0)")
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            config.attributes["connection"] = connection
            command.downgrade(config, "0030")
        self.assertNotIn("pixel_transport", inspect(self.engine).get_table_names())
        with self.engine.connect() as connection:
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        db.migrate(self.engine)
        self.assertIn("pixel_transport", inspect(self.engine).get_table_names())

    def test_0032_pixel_transport_connected_starts_not_connected_keeps_the_rows_and_can_be_undone(self):
        self.start_at("0031")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            seed_pixel_source_parents(connection)
            pixel_id = connection.exec_driver_sql("SELECT min(id) FROM pixels").scalar()
            connection.execute(text("INSERT INTO pixel_transport (pixel_id, paired, last_seen, completion, error, updated) VALUES (:pixel, :paired, 1.5, 82.5, 'held', 2.0)"),
                               {"pixel": pixel_id, "paired": True})
            before = connection.exec_driver_sql("SELECT pixel_id, paired, last_seen, completion, error, updated FROM pixel_transport").all()
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT pixel_id, paired, last_seen, completion, error, updated FROM pixel_transport").all(), before)
            self.assertEqual(connection.exec_driver_sql("SELECT connected FROM pixel_transport").scalar(), False)
            connection.execute(text("UPDATE pixel_transport SET connected = :connected"), {"connected": True})
            self.assertEqual(connection.exec_driver_sql("SELECT connected FROM pixel_transport").scalar(), True)
            config.attributes["connection"] = connection
            command.downgrade(config, "0031")
        self.assertNotIn("connected", {column["name"] for column in inspect(self.engine).get_columns("pixel_transport")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT pixel_id, paired, last_seen, completion, error, updated FROM pixel_transport").all(), before)
        db.migrate(self.engine)

    def test_0033_pixel_transport_synced_starts_not_synced_keeps_the_rows_and_can_be_undone(self):
        self.start_at("0032")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            seed_pixel_source_parents(connection)
            pixel_id = connection.exec_driver_sql("SELECT min(id) FROM pixels").scalar()
            connection.execute(text("INSERT INTO pixel_transport (pixel_id, paired, connected, last_seen, completion, error, updated) VALUES (:pixel, :paired, :paired, 1.5, 100.0, 'held', 2.0)"),
                               {"pixel": pixel_id, "paired": True})
            before = connection.exec_driver_sql("SELECT pixel_id, paired, connected, last_seen, completion, error, updated FROM pixel_transport").all()
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT pixel_id, paired, connected, last_seen, completion, error, updated FROM pixel_transport").all(), before)
            self.assertEqual(connection.exec_driver_sql("SELECT synced FROM pixel_transport").scalar(), False)
            connection.execute(text("UPDATE pixel_transport SET synced = :synced"), {"synced": True})
            self.assertEqual(connection.exec_driver_sql("SELECT synced FROM pixel_transport").scalar(), True)
            config.attributes["connection"] = connection
            command.downgrade(config, "0032")
        self.assertNotIn("synced", {column["name"] for column in inspect(self.engine).get_columns("pixel_transport")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT pixel_id, paired, connected, last_seen, completion, error, updated FROM pixel_transport").all(), before)
        db.migrate(self.engine)

    def test_0035_quicktime_utc_time_source_allows_the_new_source_keeps_every_row_that_refers_to_media_and_can_be_undone(self):
        self.start_at("0034")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            seed_pixel_source_parents(connection)
            connection.exec_driver_sql("UPDATE media_items SET captured_utc = 1562283000.0, offset_minutes = -240, captured_local = '2019-07-04T19:30:00', time_source = 'gps_lookup', "
                                       "width = 64, height = 48, lat = 40.7, lon = -74.0, gps_source = 'exif' WHERE id = 1")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO dedupe_decisions (id, export_id, account_id, source_path, person_id, matched_item_id, takeout_item_id, tier, reason, decided_by, decided_at) "
                                       "VALUES (1, 1, 1, 'generated.mp4', 1, 1, 2, 2, 'same capture second', 'auto', 2.0)")
            connection.exec_driver_sql("INSERT INTO review_items (id, decision_id, status) VALUES (1, 1, 'pending')")
            connection.exec_driver_sql("INSERT INTO export_parts (id, export_id, number, bytes, status) VALUES (1, 1, 1, 10, 'done')")
            connection.exec_driver_sql("INSERT INTO takeout_entries (id, export_id, part_number, name, kind, bytes, crc32, outcome, decision_id, item_id, listed_at) "
                                       "VALUES (1, 1, 1, 'generated.mp4', 'media', 10, 7, 'placed', 1, 2, 1.0)")
            connection.exec_driver_sql("INSERT INTO takeout_entries (id, export_id, part_number, name, kind, bytes, crc32, outcome, copy_of_id, item_id, listed_at) "
                                       "VALUES (2, 1, 1, 'generated(1).mp4', 'media', 10, 7, 'copy', 1, 2, 1.0)")
            connection.exec_driver_sql("INSERT INTO duplicate_removals (id, person_id, decision_id, kept_item_id, removed_item_id, kept_path, kept_sha1, removed_path, removed_sha1, removed_source, "
                                       "rule, tier, state, created_at) VALUES (1, 1, 1, 1, 2, 'k', 'a', 'r', 'b', 'takeout', 'identical', 2, 'pending', 3.0)")
            connection.exec_driver_sql("INSERT INTO legacy_files (id, person_id, path, bytes, mtime, sha1, status, tier, seen_at, original_item_id, matched_item_id) "
                                       "VALUES (1, 1, 'generated.mov', 3, 1.0, 'x', 'matched', 2, 2.0, 1, 2)")
            connection.exec_driver_sql("INSERT INTO immich_assets (id, person_id, asset_id, kind, status, sha1, original_item_id, seen_at) VALUES (1, 1, 'generated-asset', 'photo', 'stored', 'a', 1, 2.0)")
            connection.execute(text("INSERT INTO managed_pixel_sources (copy_id, pixel_id, item_id, person_id, version_id, owner_id, asset_id, sha1, bytes, generation, google_account_id, "
                                    "destination_email, copy_snapshot, recorded_at) VALUES (1, 1, 1, 1, 1, 'owner-a', 'asset-a', :sha1, :bytes, 3, 1, 'jo@example.test', ' { } ', -0.125)"),
                               {"sha1": "a" * 40, "bytes": 5 * 1024 ** 4 + 17})
            tables = ("media_items", "dedupe_decisions", "review_items", "duplicate_removals", "legacy_files", "immich_assets", "pixel_copies", "managed_pixel_sources", "takeout_entries")
            before = {table: connection.exec_driver_sql(f"SELECT * FROM {table} ORDER BY id").all() for table in tables}
            before_indexes = inspect(connection).get_indexes("media_items")
            with self.assertRaises(IntegrityError), connection.begin_nested():
                connection.exec_driver_sql("UPDATE media_items SET time_source = 'quicktime_utc' WHERE id = 2")
        self.assertTrue(all(before.values()))
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            for table, rows in before.items():
                self.assertEqual([tuple(row)[:len(rows[0])] for row in connection.exec_driver_sql(f"SELECT * FROM {table} ORDER BY id").all()], [tuple(row) for row in rows])
            self.assertEqual(inspect(connection).get_indexes("media_items"), before_indexes)
            self.assertEqual({check["name"] for check in inspect(connection).get_check_constraints("media_items")},
                             {"ck_media_items_source", "ck_media_items_time_source", "ck_media_items_gps_source"})
            connection.exec_driver_sql("UPDATE media_items SET time_source = 'quicktime_utc' WHERE id = 2")
            for wrong in ("time_source = 'invented'", "source = 'elsewhere'", "gps_source = 'guessed'"):
                with self.assertRaises(IntegrityError), connection.begin_nested():
                    connection.exec_driver_sql(f"UPDATE media_items SET {wrong} WHERE id = 1")
            config.attributes["connection"] = connection
            command.downgrade(config, "0034")
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT time_source FROM media_items ORDER BY id").scalars().all(), ["gps_lookup", "unknown"])
            for table, rows in before.items():
                self.assertEqual(connection.exec_driver_sql(f"SELECT * FROM {table} ORDER BY id").all(), rows)
            with self.assertRaises(IntegrityError), connection.begin_nested():
                connection.exec_driver_sql("UPDATE media_items SET time_source = 'quicktime_utc' WHERE id = 2")
        db.migrate(self.engine)

    def test_0034_per_part_ingest_keeps_an_export_in_flight_untouched_adds_an_empty_ledger_and_can_be_undone(self):
        self.start_at("0033")
        config = db.alembic_config(self.engine)
        big = 5 * 1024**3
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind, google_id, created_at, ready_at, expires_at, part_count, status, inbox_dir, download_tries, owner_person_id) "
                                       "VALUES (1, 1, 'initial', 'made-up-export', 1.0, 2.0, 3.0, 25, 'downloading', '_inbox/jo/export-1', 1, 1)")
            for number in range(1, 26):
                done = number <= 2
                connection.execute(text("INSERT INTO export_parts (export_id, number, filename, bytes, downloads_used, attempts, status, bytes_done) "
                                        "VALUES (1, :number, :filename, :bytes, :used, :used, :status, :bytes_done)"),
                                   {"number": number, "filename": f"takeout-made-up-{number:03}.zip" if done or number == 3 else None, "bytes": big + number,
                                    "used": 1 if number <= 3 else 0, "status": "done" if done else "downloading" if number == 3 else "pending",
                                    "bytes_done": big + number if done else 1024 if number == 3 else None})
            exports_before = connection.exec_driver_sql("SELECT * FROM exports ORDER BY id").all()
            exports_columns = snapshot(connection, ("exports",), " ORDER BY id")
            parts_before = connection.exec_driver_sql("SELECT * FROM export_parts ORDER BY id").all()
        kept = "SELECT id, export_id, number, filename, bytes, downloads_used, attempts, status, bytes_done FROM export_parts ORDER BY id"
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, exports_columns, " ORDER BY id"), exports_columns)
            self.assertEqual(connection.exec_driver_sql(kept).all(), parts_before)
            self.assertEqual(set(connection.exec_driver_sql("SELECT ingest_state, ingest_queued_at, ingested_at, entries, entries_done, held, failed_items FROM export_parts").all()),
                             {("not_queued", None, None, None, 0, 0, 0)})
            self.assertEqual(connection.exec_driver_sql("SELECT count(*) FROM takeout_entries").scalar(), 0)
            self.assertEqual(connection.exec_driver_sql("SELECT count(*) FROM takeout_sidecars").scalar(), 0)
            connection.exec_driver_sql("UPDATE export_parts SET ingest_state = 'ingesting', ingest_queued_at = 4.0, entries = 2, entries_done = 1, held = 1 WHERE number = 1")
            connection.execute(text("INSERT INTO takeout_entries (export_id, part_number, name, kind, bytes, crc32, listed_at) VALUES (1, 1, :name, 'media', :bytes, :crc, 4.5)"),
                               {"name": "Takeout/Google Photos/Photos from 2019/made-up.jpg", "bytes": big, "crc": 4294967295})
            connection.execute(text("INSERT INTO takeout_entries (export_id, part_number, name, kind, bytes, crc32, outcome, listed_at) VALUES (1, 2, :name, 'sidecar', 12, 0, 'recorded', 4.5)"),
                               {"name": "Takeout/Google Photos/Photos from 2019/made-up.jpg.json"})
            media, sidecar = connection.exec_driver_sql("SELECT id FROM takeout_entries ORDER BY id").scalars().all()
            connection.execute(text("INSERT INTO takeout_sidecars (export_id, part_number, entry_id, folder, name, text) VALUES (1, 2, :entry, :folder, 'made-up.jpg.json', ' { } ')"),
                               {"entry": sidecar, "folder": "Takeout/Google Photos/Photos from 2019"})
            connection.execute(text("UPDATE takeout_entries SET outcome = 'waiting_export', sha1 = :sha1, is_edited = :yes, sidecar_entry_id = :sidecar WHERE id = :id"),
                               {"sha1": "a" * 40, "yes": True, "sidecar": sidecar, "id": media})
            self.assertEqual(connection.execute(text("SELECT bytes, crc32, outcome, metadata_pending, is_video, is_edited FROM takeout_entries WHERE id = :id"), {"id": media}).one(),
                             (big, 4294967295, "waiting_export", False, False, True))
            refused = ("UPDATE export_parts SET ingest_state = 'downloaded' WHERE number = 1",
                       "UPDATE export_parts SET held = -1 WHERE number = 1",
                       "UPDATE export_parts SET entries_done = -1 WHERE number = 1",
                       "UPDATE takeout_entries SET kind = 'album' WHERE kind = 'media'",
                       "UPDATE takeout_entries SET outcome = 'freed' WHERE kind = 'media'",
                       "UPDATE takeout_entries SET crc32 = -1 WHERE kind = 'media'",
                       "UPDATE takeout_entries SET crc32 = 4294967296 WHERE kind = 'media'",
                       "INSERT INTO takeout_entries (export_id, part_number, name, kind, bytes, crc32, listed_at) "
                       "SELECT export_id, part_number, name, 'other', 1, 1, 5.0 FROM takeout_entries WHERE kind = 'media'",
                       "INSERT INTO takeout_entries (export_id, part_number, name, kind, bytes, crc32, listed_at) VALUES (1, 26, 'x', 'other', 1, 1, 5.0)",
                       "INSERT INTO takeout_sidecars (export_id, part_number, entry_id, folder, name, text) SELECT 1, 2, entry_id, folder, 'other.json', '{}' FROM takeout_sidecars")
            for statement in refused:
                with self.subTest(statement=statement), self.assertRaises(IntegrityError), connection.begin_nested():
                    connection.exec_driver_sql(statement)
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind, status) VALUES (2, 1, 'manual', 'downloading')")
            connection.exec_driver_sql("INSERT INTO export_parts (export_id, number) VALUES (2, 1)")
            connection.exec_driver_sql("INSERT INTO takeout_entries (export_id, part_number, name, kind, bytes, crc32, listed_at) VALUES (2, 1, 'a.json', 'sidecar', 2, 7, 5.0)")
            connection.exec_driver_sql("INSERT INTO takeout_sidecars (export_id, part_number, entry_id, folder, name, text) SELECT 2, 1, id, '', 'a.json', '{}' FROM takeout_entries WHERE export_id = 2")
            connection.exec_driver_sql("DELETE FROM exports WHERE id = 2")
            self.assertEqual(connection.exec_driver_sql("SELECT count(*) FROM takeout_entries WHERE export_id = 2").scalar(), 0)
            self.assertEqual(connection.exec_driver_sql("SELECT count(*) FROM takeout_sidecars WHERE export_id = 2").scalar(), 0)
            config.attributes["connection"] = connection
            command.downgrade(config, "0033")
        found = inspect(self.engine)
        self.assertFalse({"takeout_entries", "takeout_sidecars"} & set(found.get_table_names()))
        self.assertEqual([column["name"] for column in found.get_columns("export_parts")],
                         ["id", "export_id", "number", "filename", "bytes", "downloads_used", "attempts", "status", "bytes_done"])
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT * FROM exports ORDER BY id").all(), exports_before)
            self.assertEqual(connection.exec_driver_sql("SELECT * FROM export_parts ORDER BY id").all(), parts_before)
        db.migrate(self.engine)
        with self.engine.connect() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])

    def test_0037_sidecar_offset_time_source_is_allowed_keeps_media_items_and_can_be_undone(self):
        self.start_at("0036")
        config = db.alembic_config(self.engine)
        insert = ("INSERT INTO media_items (person_id, source, path, sha1, bytes, captured_utc, offset_minutes, time_source, indexed_at) "
                  "VALUES (1, 'takeout', :path, 'ab', 7, 1.5, -240, :source, 1.0)")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.execute(text(insert), {"path": "jo/google-only/a.jpg", "source": "sidecar"})
            connection.execute(text(insert), {"path": "jo/google-only/v.mp4", "source": "quicktime_utc"})
            with self.assertRaises(IntegrityError), connection.begin_nested():
                connection.execute(text(insert), {"path": "jo/google-only/b.jpg", "source": "sidecar_offset"})
            before = connection.exec_driver_sql("SELECT * FROM media_items ORDER BY id").all()
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual([tuple(row)[:len(before[0])] for row in connection.exec_driver_sql("SELECT * FROM media_items ORDER BY id").all()], [tuple(row) for row in before])
            connection.execute(text(insert), {"path": "jo/google-only/b.jpg", "source": "sidecar_offset"})
            with self.assertRaises(IntegrityError), connection.begin_nested():
                connection.execute(text(insert), {"path": "jo/google-only/c.jpg", "source": "guessed"})
            config.attributes["connection"] = connection
            command.downgrade(config, "0036")
        with self.engine.connect() as connection:
            rows = connection.exec_driver_sql("SELECT path, captured_utc, offset_minutes, time_source FROM media_items ORDER BY id").all()
        self.assertEqual([tuple(row) for row in rows], [("jo/google-only/a.jpg", 1.5, -240, "sidecar"), ("jo/google-only/v.mp4", 1.5, -240, "quicktime_utc"),
                                                     ("jo/google-only/b.jpg", 1.5, -240, "sidecar")])
        db.migrate(self.engine)

    def test_0038_import_run_sidecar_counts_are_not_counted_for_old_runs_and_can_be_undone(self):
        self.start_at("0037")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO import_runs (export_id, started, added, failed, repeated) VALUES (1, 2.0, 3, 1, 2)")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT added, failed, repeated, sidecars_unreadable, sidecars_repaired FROM import_runs").all(),
                             [(3, 1, 2, None, None)])
            connection.exec_driver_sql("UPDATE import_runs SET sidecars_unreadable = 4, sidecars_repaired = 5")
            config.attributes["connection"] = connection
            command.downgrade(config, "0037")
        columns = {column["name"] for column in inspect(self.engine).get_columns("import_runs")}
        self.assertFalse({"sidecars_unreadable", "sidecars_repaired"} & columns)
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT added, failed, repeated FROM import_runs").all(), [(3, 1, 2)])
        db.migrate(self.engine)

    def test_0039_download_interruptions_start_at_zero_prompts_are_backfilled_and_it_can_be_undone(self):
        config = db.alembic_config(self.engine)
        columns = "id, account_id, kind, status, download_tries"
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0038")
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind, status, download_tries) VALUES (1, 1, 'initial', 'failed', 3)")
            connection.exec_driver_sql("INSERT INTO export_parts (id, export_id, number, downloads_used, attempts, status) VALUES (1, 1, 1, 5, 2, 'failed'), (2, 1, 2, 1, 1, 'done')")
            before = connection.exec_driver_sql(f"SELECT {columns} FROM exports").all()
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql(f"SELECT {columns} FROM exports").all(), before)
            self.assertEqual(connection.exec_driver_sql("SELECT download_interruptions FROM exports").scalar(), 0)
            self.assertEqual(connection.exec_driver_sql("SELECT id, sign_in_prompts FROM export_parts ORDER BY id").all(), [(1, 3), (2, 0)])
            config.attributes["connection"] = connection
            command.downgrade(config, "0038")
        self.assertNotIn("download_interruptions", {column["name"] for column in inspect(self.engine).get_columns("exports")})
        self.assertNotIn("sign_in_prompts", {column["name"] for column in inspect(self.engine).get_columns("export_parts")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql(f"SELECT {columns} FROM exports").all(), before)
        db.migrate(self.engine)

    def test_0041_media_items_start_without_a_borrowed_sidecar_and_it_can_be_undone(self):
        self.start_at("0040")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO media_items (id, person_id, source, path, sha1, bytes, indexed_at) VALUES (1, 1, 'takeout', 'jo/google-only/a.jpg', 'ab', 7, 1.0)")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT id, path, sidecar_from_still FROM media_items").all(), [(1, "jo/google-only/a.jpg", False)])
            config.attributes["connection"] = connection
            command.downgrade(config, "0040")
        self.assertNotIn("sidecar_from_still", {column["name"] for column in inspect(self.engine).get_columns("media_items")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT id, path FROM media_items").all(), [(1, "jo/google-only/a.jpg")])
        db.migrate(self.engine)

    def test_0042_import_run_canonical_counts_are_not_counted_for_old_runs_and_can_be_undone(self):
        self.start_at("0041")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO import_runs (export_id, started, added, failed, repeated) VALUES (1, 2.0, 3, 1, 2)")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT added, failed, repeated, paths_renamed, sidecars_differ FROM import_runs").all(),
                             [(3, 1, 2, None, None)])
            connection.exec_driver_sql("UPDATE import_runs SET paths_renamed = 4, sidecars_differ = 5")
            config.attributes["connection"] = connection
            command.downgrade(config, "0041")
        columns = {column["name"] for column in inspect(self.engine).get_columns("import_runs")}
        self.assertFalse({"paths_renamed", "sidecars_differ"} & columns)
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT added, failed, repeated FROM import_runs").all(), [(3, 1, 2)])
        db.migrate(self.engine)

    def test_0043_exports_start_without_a_recorded_ingest_route_and_it_can_be_undone(self):
        self.start_at("0042")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind, status, stage) VALUES (1, 1, 'manual', 'downloaded', 'queued')")
            connection.exec_driver_sql("INSERT INTO export_parts (id, export_id, number, status, ingest_state) VALUES (1, 1, 1, 'done', 'not_queued')")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT id, status, stage, ingest_route FROM exports").all(), [(1, "downloaded", "queued", None)])
            self.assertEqual(connection.exec_driver_sql("SELECT ingest_state FROM export_parts").all(), [("not_queued",)])
            connection.exec_driver_sql("UPDATE exports SET ingest_route = 'per_part'")
            config.attributes["connection"] = connection
            command.downgrade(config, "0042")
        self.assertNotIn("ingest_route", {column["name"] for column in inspect(self.engine).get_columns("exports")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT id, status, stage FROM exports").all(), [(1, "downloaded", "queued")])
        db.migrate(self.engine)

    def test_0060_managed_switch_adds_the_since_and_waiting_columns_and_the_state_rule_keeps_every_row_and_can_be_undone(self):
        self.start_at("0059")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, immich_user_id, managed_imports, created) "
                                       "VALUES (1, 'Jo', 'jo', 'o', 'g', 'owner', 'on', 1.0), (2, 'Sam', 'sam', 'o2', 'g2', NULL, NULL, 2.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO pixels (id, name, google_account_id, created) VALUES (1, 'One', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO pixel_people (pixel_id, person_id) VALUES (1, 1), (1, 2)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind, status, owner_person_id) VALUES (1, 1, 'initial', 'downloading', 1)")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT id, slug, immich_user_id, managed_imports, managed_imports_since, managed_switch_waiting FROM people ORDER BY id").all(),
                             [(1, "jo", "owner", "on", None, None), (2, "sam", None, None, None, None)])
            self.assertEqual(connection.exec_driver_sql("SELECT default_person_id FROM google_accounts").all(), [(1,)])
            self.assertEqual(connection.exec_driver_sql("SELECT pixel_id, person_id FROM pixel_people ORDER BY person_id").all(), [(1, 1), (1, 2)])
            self.assertEqual(connection.exec_driver_sql("SELECT owner_person_id FROM exports").all(), [(1,)])
            for state in ("pausing", "on", "stopped", None):
                connection.exec_driver_sql("UPDATE people SET managed_imports = %s WHERE id = 2" % ("NULL" if state is None else f"'{state}'"))
            connection.exec_driver_sql("UPDATE people SET managed_imports_since = 5.0, managed_switch_waiting = 'recovery' WHERE id = 1")
            with self.assertRaises(IntegrityError), connection.begin_nested():
                connection.exec_driver_sql("UPDATE people SET managed_imports = 'sideways' WHERE id = 2")
            with self.assertRaises(IntegrityError), connection.begin_nested():
                connection.exec_driver_sql("UPDATE people SET managed_imports = '' WHERE id = 2")
            self.assertEqual(connection.exec_driver_sql("SELECT managed_imports_since, managed_switch_waiting FROM people WHERE id = 1").one(), (5.0, "recovery"))
            config.attributes["connection"] = connection
            command.downgrade(config, "0059")
        self.assertFalse({"managed_imports_since", "managed_switch_waiting"} & {column["name"] for column in inspect(self.engine).get_columns("people")})
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT id, slug, managed_imports FROM people ORDER BY id").all(), [(1, "jo", "on"), (2, "sam", None)])
            self.assertEqual(connection.exec_driver_sql("SELECT person_id FROM pixel_people ORDER BY person_id").all(), [(1,), (2,)])
            self.assertEqual(connection.exec_driver_sql("SELECT owner_person_id FROM exports").all(), [(1,)])
            connection.exec_driver_sql("UPDATE people SET managed_imports = 'sideways' WHERE id = 2")
        with self.assertRaises(RuntimeError):
            db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT managed_imports FROM people ORDER BY id").all(), [("on",), ("sideways",)])
            connection.exec_driver_sql("UPDATE people SET managed_imports = NULL WHERE id = 2")
        db.migrate(self.engine)

    def test_0061_managed_hold_facts_starts_empty_keeps_every_receipt_and_can_be_undone(self):
        self.start_at("0060")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO managed_import_intents (id, person_id, export_id, owner_id, resource_manifest, created_at) VALUES (1, 1, 1, 'owner', '{}', 1.0)")
            connection.exec_driver_sql("INSERT INTO managed_import_receipts (id, intent_id, resource_key, compound_key, source_sha1, expected_bytes, expected_metadata, state, updated_at, metadata_hold) "
                                       f"VALUES (1, 1, 'part/still', 'part/still', '{'a' * 40}', 5000000000, '{{}}', 'prepared', 1.0, 'no_instant')")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT state, expected_bytes, metadata_hold, hold_facts FROM managed_import_receipts").all(),
                             [("prepared", 5000000000, "no_instant", None)])
            connection.exec_driver_sql("UPDATE managed_import_receipts SET hold_facts = '{\"kind\": \"trashed\"}'")
            config.attributes["connection"] = connection
            command.downgrade(config, "0060")
        self.assertNotIn("hold_facts", {column["name"] for column in inspect(self.engine).get_columns("managed_import_receipts")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT state, expected_bytes, metadata_hold FROM managed_import_receipts").all(), [("prepared", 5000000000, "no_instant")])
        db.migrate(self.engine)

    def test_0062_managed_hold_resolutions_start_empty_keep_every_receipt_hold_their_rules_and_are_kept_on_undo(self):
        self.start_at("0061")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO managed_import_intents (id, person_id, export_id, owner_id, resource_manifest, created_at) VALUES (1, 1, 1, 'owner', '{}', 1.0)")
            for number in (1, 2):
                connection.exec_driver_sql("INSERT INTO managed_import_receipts (id, intent_id, resource_key, compound_key, source_sha1, expected_bytes, expected_metadata, state, updated_at, "
                                           f"metadata_hold) VALUES ({number}, 1, 'part/{number}', 'part/{number}', '{'a' * 40}', 5, '{{}}', 'prepared', 1.0, 'no_instant')")
            before = snapshot(connection, ("people", "managed_import_receipts"), " ORDER BY id")
        db.migrate(self.engine)
        insert = ("INSERT INTO managed_hold_resolutions (receipt_id, hold, action, offset_minutes, taken_local, state, result, decided_by_person_id, decided_at, applied_at, undone_at) "
                  "VALUES ({receipt}, '{hold}', '{action}', {offset}, {taken}, '{state}', {result}, NULL, 1.0, {applied}, {undone})")

        def row(receipt=1, hold="unknown_offset", action="offset", offset="60", taken="NULL", state="recorded", result="NULL", applied="NULL", undone="NULL"):
            return insert.format(receipt=receipt, hold=hold, action=action, offset=offset, taken=taken, state=state, result=result, applied=applied, undone=undone)

        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            self.assertEqual(connection.exec_driver_sql("SELECT count(*) FROM managed_hold_resolutions").scalar_one(), 0)
            connection.exec_driver_sql(row(offset="-720"))
            connection.exec_driver_sql(row(receipt=2, hold="no_instant", action="capture_time", offset="840", taken="'1900-01-01T00:00:00'"))
            connection.exec_driver_sql(row(hold="unknown_offset", action="offset", offset="345", state="undone", undone="2.0"))
            connection.exec_driver_sql(row(hold="unknown_offset", action="skip", offset="NULL", state="superseded", result="'rehold:unwritable'", applied="2.0"))
            connection.exec_driver_sql(row(hold="unknown_offset", action="offset", offset="-30", state="undone", result="'cleared'", applied="2.0", undone="3.0"))
        refused = (row(receipt=2, state="recorded"), row(receipt=1, state="applied", applied="2.0", result="'cleared'"), row(receipt=99, state="undone", undone="2.0"),
                   row(hold="other"), row(action="capture_time", taken="'2020-01-01T00:00:00'", state="undone", undone="2.0"), row(action="accept", offset="NULL", state="undone", undone="2.0"),
                   row(offset="7", state="undone", undone="2.0"), row(offset="845", state="undone", undone="2.0"), row(offset="-735", state="undone", undone="2.0"),
                   row(offset="NULL", state="undone", undone="2.0"), row(action="skip", offset="0", state="undone", undone="2.0"),
                   row(hold="no_instant", action="capture_time", offset="60", taken="'2020-01-01'", state="undone", undone="2.0"),
                   row(state="other", undone="2.0"), row(state="applied", applied="2.0", undone="NULL", result="NULL"), row(state="undone"), row(state="recorded", result="'cleared'"),
                   row(state="undone", undone="2.0", result="'made-up'"), row(state="undone", undone="2.0", result="'rehold:'"))
        for statement in refused:
            with self.subTest(statement=statement), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(statement)
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT receipt_id, action, offset_minutes, state FROM managed_hold_resolutions ORDER BY id").all(),
                             [(1, "offset", -720, "recorded"), (2, "capture_time", 840, "recorded"), (1, "offset", 345, "undone"), (1, "skip", None, "superseded"),
                              (1, "offset", -30, "undone")])
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM managed_import_receipts WHERE id = 1")
        with self.assertRaises(RuntimeError), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0061")
        self.assertIn("managed_hold_resolutions", inspect(self.engine).get_table_names())
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM managed_hold_resolutions")
            config.attributes["connection"] = connection
            command.downgrade(config, "0061")
        self.assertNotIn("managed_hold_resolutions", inspect(self.engine).get_table_names())
        with self.engine.connect() as connection:
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        db.migrate(self.engine)

    def test_0063_managed_release_journals_keep_existing_parts_and_entries_and_reference_the_point(self):
        self.start_at("0062")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO export_parts (id, export_id, number, free_state) VALUES (1, 1, 1, 'freeing')")
            connection.exec_driver_sql("INSERT INTO takeout_entries (id, export_id, part_number, name, kind, bytes, crc32, listed_at, held_state) "
                                       "VALUES (1, 1, 1, 'fixture.jpg', 'media', 2, 0, 1.0, 'freed')")
            connection.exec_driver_sql("INSERT INTO recovery_points (id, opened_at, state, manifest_count, manifest_sha256) "
                                       f"VALUES (1, 1.0, 'open', 0, '{'a' * 64}')")
        columns = (("export_parts", "free_state", "release_point_id", "freeing"), ("takeout_entries", "held_state", "held_release_point_id", "freed"))
        with self.assertRaisesRegex(RuntimeError, "abort upgrade"), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0063")
            raise RuntimeError("abort upgrade")
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), "0062")
            for table, _, point, _ in columns:
                self.assertNotIn(point, {column["name"] for column in inspect(connection).get_columns(table)})
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            for table, state, point, before in columns:
                self.assertEqual(connection.exec_driver_sql(f"SELECT {state}, {point} FROM {table}").one(), (before, None))
                with self.assertRaises(IntegrityError), connection.begin_nested():
                    connection.exec_driver_sql(f"UPDATE {table} SET {point} = 99")
                connection.exec_driver_sql(f"UPDATE {table} SET {point} = 1")
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM recovery_points WHERE id = 1")
        with self.assertRaisesRegex(RuntimeError, "managed release journals are kept"), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0062")
        with self.engine.begin() as connection:
            for table, _, point, _ in columns:
                connection.exec_driver_sql(f"UPDATE {table} SET {point} = NULL")
        with self.assertRaisesRegex(RuntimeError, "abort downgrade"), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0062")
            raise RuntimeError("abort downgrade")
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), "0099")
            for table, _, point, _ in columns:
                self.assertIsNone(connection.exec_driver_sql(f"SELECT {point} FROM {table}").scalar_one())
            config.attributes["connection"] = connection
            command.downgrade(config, "0062")
            for table, state, _, before in columns:
                self.assertEqual(connection.exec_driver_sql(f"SELECT {state} FROM {table}").scalar_one(), before)

    def test_0064_review_hold_journal_keeps_existing_reviews_and_references_the_point(self):
        self.start_at("0063")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO dedupe_decisions (id, export_id, account_id, person_id, source_path, tier, reason, decided_by, decided_at) "
                                       "VALUES (1, 1, 1, 1, 'a.jpg', 4, 'near', 'auto', 1.0)")
            connection.exec_driver_sql("INSERT INTO review_items (id, decision_id, status, hold_path) VALUES (1, 1, 'pending', '_inbox/jo/review/export-1/a.jpg')")
            connection.exec_driver_sql("INSERT INTO recovery_points (id, opened_at, state, manifest_count, manifest_sha256) "
                                       f"VALUES (1, 1.0, 'open', 0, '{'a' * 64}')")
        with self.assertRaisesRegex(RuntimeError, "abort upgrade"), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0064")
            raise RuntimeError("abort upgrade")
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), "0063")
            self.assertEqual({"hold_free_state", "hold_release_point_id"} & {column["name"] for column in inspect(connection).get_columns("review_items")}, set())
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT status, hold_path, hold_free_state, hold_release_point_id FROM review_items").one(),
                             ("pending", "_inbox/jo/review/export-1/a.jpg", None, None))
            with self.assertRaises(IntegrityError), connection.begin_nested():
                connection.exec_driver_sql("UPDATE review_items SET hold_release_point_id = 99")
            connection.exec_driver_sql("UPDATE review_items SET hold_free_state = 'freeing', hold_release_point_id = 1")
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM recovery_points WHERE id = 1")
        with self.assertRaisesRegex(RuntimeError, "managed review hold journals are kept"), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0063")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE review_items SET hold_free_state = NULL, hold_release_point_id = NULL")
        with self.assertRaisesRegex(RuntimeError, "abort downgrade"), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0063")
            raise RuntimeError("abort downgrade")
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), "0099")
            config.attributes["connection"] = connection
            command.downgrade(config, "0063")
            self.assertEqual(connection.exec_driver_sql("SELECT status, hold_path FROM review_items").one(), ("pending", "_inbox/jo/review/export-1/a.jpg"))
        db.migrate(self.engine)

    def test_0070_people_whose_managed_imports_were_stopped_become_on_and_their_stopped_alerts_close_and_nothing_else_changes(self):
        self.start_at("0069")
        with self.engine.begin() as connection:
            for number, (slug, state, since, waiting) in enumerate((("a", "stopped", 5.0, "reconcile"), ("b", "on", 6.0, None), ("c", "pausing", 7.0, "legacy"), ("d", None, None, "no_key"),
                                                                    ("e", "stopped", 8.0, None)), 1):
                connection.execute(text("INSERT INTO people (id, name, slug, originals_path, google_only_path, created, managed_imports, managed_imports_since, managed_switch_waiting, "
                                        "managed_backfill) VALUES (:id, :slug, :slug, 'o', 'g', 1.0, :state, :since, :waiting, 'on')"),
                                   {"id": number, "slug": slug, "state": state, "since": since, "waiting": waiting})
            for number, (key, kind, closed, sent) in enumerate((("managed:stopped:1", "managed_stopped", None, 1), ("managed:stopped:2", "managed_stopped", 3.0, 1),
                                                                ("managed:pausing:3", "managed_pausing", None, 1), ("managed:stopped:4", "managed_stopped", None, 0)), 1):
                connection.execute(text("INSERT INTO alerts (id, key, kind, subject, message, opened, sent_count, closed) VALUES (:id, :key, :kind, 'a', 'm', 2.0, :sent, :closed)"),
                                   {"id": number, "key": key, "kind": kind, "closed": closed, "sent": sent})
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT slug, managed_imports, managed_imports_since, managed_switch_waiting, managed_backfill FROM people ORDER BY id").all(),
                             [("a", "on", 5.0, None, "on"), ("b", "on", 6.0, None, "on"), ("c", "pausing", 7.0, "legacy", "on"), ("d", None, None, "no_key", "on"), ("e", "on", 8.0, None, "on")])
            alerts = connection.exec_driver_sql("SELECT key, closed, push_due FROM alerts ORDER BY id").all()
            self.assertIsNotNone(alerts[0][1])
            self.assertEqual(alerts[0][2], alerts[0][1])
            self.assertEqual(alerts[1:3], [("managed:stopped:2", 3.0, None), ("managed:pausing:3", None, None)])
            self.assertEqual((alerts[3][0], alerts[3][1] is not None, alerts[3][2]), ("managed:stopped:4", True, None))
            config = db.alembic_config(self.engine)
            config.attributes["connection"] = connection
            command.downgrade(config, "0069")
            self.assertEqual(connection.exec_driver_sql("SELECT managed_imports FROM people ORDER BY id").scalars().all(), ["on", "on", "pausing", None, "on"])
        db.migrate(self.engine)

    def test_0069_entries_and_import_runs_gain_the_finish_resume_markers_keep_every_row_and_can_be_undone(self):
        self.start_at("0068")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            seed_pixel_source_parents(connection)
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO export_parts (export_id, number, filename, bytes, status) VALUES (1, 1, 'part.zip', 1, 'done')")
            connection.exec_driver_sql("INSERT INTO takeout_entries (id, export_id, part_number, name, kind, bytes, crc32, listed_at) "
                                       "VALUES (1, 1, 1, 'a.jpg', 'media', 5, 7, 1.0)")
            connection.exec_driver_sql("INSERT INTO import_runs (id, export_id, started, status) VALUES (1, 1, 1.0, 'running')")
            before = snapshot(connection, ("takeout_entries", "import_runs"), " ORDER BY id")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT measured_run_id FROM takeout_entries").scalar_one(), None)
            self.assertEqual(connection.exec_driver_sql("SELECT sidecars_checked FROM import_runs").scalar_one(), None)
            connection.exec_driver_sql("UPDATE takeout_entries SET measured_run_id = 1")
            connection.exec_driver_sql("UPDATE import_runs SET sidecars_checked = 200")
            self.assertEqual(connection.exec_driver_sql("SELECT measured_run_id FROM takeout_entries").scalar_one(), 1)
            self.assertEqual(connection.exec_driver_sql("SELECT sidecars_checked FROM import_runs").scalar_one(), 200)
            connection.exec_driver_sql("UPDATE takeout_entries SET measured_run_id = NULL")
            connection.exec_driver_sql("UPDATE import_runs SET sidecars_checked = NULL")
            config.attributes["connection"] = connection
            command.downgrade(config, "0068")
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            self.assertNotIn("measured_run_id", [column["name"] for column in inspect(connection).get_columns("takeout_entries")])
            self.assertNotIn("sidecars_checked", [column["name"] for column in inspect(connection).get_columns("import_runs")])
        db.migrate(self.engine)

    def test_0068_people_gain_the_backfill_skip_missing_gps_option_keep_every_row_and_can_be_undone(self):
        self.start_at("0067")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created, managed_backfill) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0, 'on')")
            before = snapshot(connection, ("people",), " ORDER BY id")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT managed_backfill, managed_backfill_skip_gps FROM people").one(), ("on", None))
            connection.execute(text("UPDATE people SET managed_backfill_skip_gps = :skip"), {"skip": True})
            self.assertTrue(connection.exec_driver_sql("SELECT managed_backfill_skip_gps FROM people").scalar_one())
            connection.exec_driver_sql("UPDATE people SET managed_backfill_skip_gps = NULL")
            config.attributes["connection"] = connection
            command.downgrade(config, "0067")
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            self.assertNotIn("managed_backfill_skip_gps", [column["name"] for column in inspect(connection).get_columns("people")])
        db.migrate(self.engine)

    def test_0067_import_runs_gain_progress_columns_keep_every_row_and_can_be_undone(self):
        self.start_at("0066")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            seed_pixel_source_parents(connection)
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO import_runs (id, export_id, started, status) VALUES (1, 1, 1.0, 'running')")
            before = snapshot(connection, ("import_runs",), " ORDER BY id")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT phase, phase_done, phase_total FROM import_runs").one(), (None, None, None))
            connection.exec_driver_sql("UPDATE import_runs SET phase = 'decide', phase_done = 3, phase_total = 9")
            self.assertEqual(connection.exec_driver_sql("SELECT phase, phase_done, phase_total FROM import_runs").one(), ("decide", 3, 9))
            connection.exec_driver_sql("UPDATE import_runs SET phase = NULL, phase_done = NULL, phase_total = NULL")
            config.attributes["connection"] = connection
            command.downgrade(config, "0066")
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            self.assertNotIn("phase", [column["name"] for column in inspect(connection).get_columns("import_runs")])
        db.migrate(self.engine)

    def test_0066_immich_assets_may_be_cataloged_keep_every_row_and_refuse_an_undo_while_one_is_cataloged(self):
        self.start_at("0065")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            for number, status in enumerate(("stored", "waiting", "ignored", "failed"), 1):
                connection.exec_driver_sql("INSERT INTO immich_assets (id, person_id, asset_id, kind, status, sha1, seen_at) "
                                           f"VALUES ({number}, 1, 'asset-{number}', 'photo', '{status}', '{'a' * 40}', 2.0)")
            with self.assertRaises(IntegrityError), connection.begin_nested():
                connection.exec_driver_sql("UPDATE immich_assets SET status = 'cataloged' WHERE id = 1")
            before = snapshot(connection, ("immich_assets",), " ORDER BY id")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            connection.exec_driver_sql("UPDATE immich_assets SET status = 'cataloged' WHERE id = 1")
            with self.assertRaises(IntegrityError), connection.begin_nested():
                connection.exec_driver_sql("UPDATE immich_assets SET status = 'invented' WHERE id = 2")
            with self.assertRaises(IntegrityError), connection.begin_nested():
                connection.exec_driver_sql("INSERT INTO immich_assets (person_id, asset_id, kind, status, sha1, seen_at) VALUES (1, 'x', 'other', 'stored', 'a', 1.0)")
        with self.assertRaisesRegex(RuntimeError, "catalogued without a copy"), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0065")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE immich_assets SET status = 'stored' WHERE id = 1")
            config.attributes["connection"] = connection
            command.downgrade(config, "0065")
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            with self.assertRaises(IntegrityError), connection.begin_nested():
                connection.exec_driver_sql("UPDATE immich_assets SET status = 'cataloged' WHERE id = 1")
        db.migrate(self.engine)

    def test_0071_a_hold_resolution_may_use_googles_time_only_for_an_unknown_offset_and_is_kept_on_undo(self):
        self.start_at("0070")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO managed_import_intents (id, person_id, export_id, owner_id, resource_manifest, created_at) VALUES (1, 1, 1, 'owner', '{}', 1.0)")
            connection.exec_driver_sql("INSERT INTO managed_import_receipts (id, intent_id, resource_key, compound_key, source_sha1, expected_bytes, expected_metadata, state, updated_at, "
                                       f"metadata_hold) VALUES (1, 1, 'part/1', 'part/1', '{'a' * 40}', 5, '{{}}', 'prepared', 1.0, 'unknown_offset')")
            connection.exec_driver_sql("INSERT INTO managed_hold_resolutions (receipt_id, hold, action, state, decided_at, undone_at) VALUES (1, 'unknown_offset', 'skip', 'undone', 1.0, 2.0)")
            before = snapshot(connection, ("managed_hold_resolutions",), " ORDER BY id")
        insert = "INSERT INTO managed_hold_resolutions (receipt_id, hold, action, state, decided_at) VALUES (1, '{hold}', '{action}', 'recorded', 1.0)"
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql(insert.format(hold="unknown_offset", action="use_google"))
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            connection.exec_driver_sql(insert.format(hold="unknown_offset", action="use_google"))
        for hold, action in (("no_instant", "use_google"), ("unusable", "use_google"), ("unknown_offset", "invented")):
            with self.subTest(hold=hold, action=action), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(insert.format(hold=hold, action=action))
        with self.assertRaisesRegex(RuntimeError, "use-Google's-time decisions are kept"), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0070")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM managed_hold_resolutions WHERE action = 'use_google'")
            config.attributes["connection"] = connection
            command.downgrade(config, "0070")
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql(insert.format(hold="unknown_offset", action="use_google"))
        db.migrate(self.engine)

    def test_0072_transfers_add_an_intent_kind_and_a_ledger_that_is_kept_on_undo(self):
        self.start_at("0071")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            seed_pixel_source_parents(connection)
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO managed_import_intents (id, person_id, export_id, owner_id, resource_manifest, created_at) VALUES (1, 1, 1, 'owner-a', ' { } ', -0.125)")
            connection.execute(text("INSERT INTO managed_import_receipts (id, intent_id, resource_key, compound_key, source_sha1, expected_bytes, expected_metadata, state, "
                                    "asset_id, upload_outcome, verified_sha1, verified_bytes, bytes_verified_at, metadata_evidence, metadata_verified_at, committed_at, updated_at) "
                                    "VALUES (1, 1, 'generated-resource', 'generated-group', :sha1, :bytes, ' { } ', 'committed', 'asset-a', 'created', :sha1, :bytes, 1.0, "
                                    "' { } ', 1.0, 1.0, 1.125)"), {"sha1": "a" * 40, "bytes": 5 * 1024 ** 4 + 17})
            connection.execute(text("INSERT INTO managed_asset_origins (version_id, person_id, owner_id, asset_id, sha1, kind, source_key, intent_id, receipt_id, receipt_state, "
                                    "evidence_snapshot, recorded_at) VALUES (1, 1, 'owner-a', 'asset-a', :sha1, 'takeout', 'generated-takeout', 1, 1, 'committed', ' { } ', -0.125)"),
                               {"sha1": "a" * 40})
            before = snapshot(connection, ("people", "managed_import_intents", "managed_import_receipts", "managed_asset_versions", "managed_asset_origins", "pixel_copies"), " ORDER BY id")
        insert = "INSERT INTO managed_import_intents (person_id, export_id, kind, owner_id, resource_manifest, created_at) VALUES (2, {export}, '{kind}', 'sam', '{{}}', 2.0)"
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql(insert.format(export="NULL", kind="transfer"))
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            connection.exec_driver_sql(insert.format(export="NULL", kind="transfer"))
        for kind, export in (("import", "NULL"), ("other", "NULL")):
            with self.subTest(kind=kind), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(insert.format(export=export, kind=kind))
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO transfers (id, source_person_id, target_person_id, created_at, updated_at) VALUES (1, 1, 2, 1.0, 1.0)")
            item = ("INSERT INTO transfer_items (transfer_id, source_person_id, source_asset_id, source_sha1, state, {extra}created_at, updated_at) "
                    "VALUES (1, 1, '{asset}', '{sha1}', '{state}', {values}1.0, 1.0)")
            connection.exec_driver_sql(item.format(extra="", asset="a", sha1="a" * 40, state="planned", values=""))
        for asset, sha1, state, extra, values in (("a", "b" * 40, "planned", "", ""), ("b", "short", "planned", "", ""), ("c", "c" * 40, "refused", "", ""),
                                                  ("d", "d" * 40, "trashed", "", ""), ("e", "e" * 40, "trash_requested", "", ""), ("f", "f" * 40, "invented", "", ""),
                                                  ("g", "a" * 40, "planned", "video_asset_id, ", "'v', ")):
            with self.subTest(asset=asset), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(item.format(extra=extra, asset=asset, sha1=sha1, state=state, values=values))
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO transfers (id, source_person_id, target_person_id, created_at, updated_at) VALUES (2, 1, 1, 1.0, 1.0)")
        with self.assertRaisesRegex(RuntimeError, "transfers and what they trashed are kept"), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0071")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM transfer_items")
            connection.exec_driver_sql("DELETE FROM transfers")
            config.attributes["connection"] = connection
            with self.assertRaisesRegex(RuntimeError, "transfer receipts are kept"):
                command.downgrade(config, "0071")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM managed_import_intents WHERE kind = 'transfer'")
            config.attributes["connection"] = connection
            command.downgrade(config, "0071")
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        self.assertNotIn("transfers", inspect(self.engine).get_table_names())
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql(insert.format(export="NULL", kind="transfer"))
        db.migrate(self.engine)

    def test_0073_hidden_cameras_are_unique_for_a_person_and_camera_moves_are_kept_on_undo(self):
        self.start_at("0072")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (2, 'Sam', 'sam', 'o2', 'g2', 1.0)")
            before = snapshot(connection, ("people",), " ORDER BY id")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            connection.exec_driver_sql("INSERT INTO transfer_hidden_cameras (person_id, camera_id, created_at) VALUES (1, 'abc', 1.0)")
            connection.exec_driver_sql("INSERT INTO transfer_hidden_cameras (person_id, camera_id, created_at) VALUES (2, 'abc', 1.0)")
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO transfer_hidden_cameras (person_id, camera_id, created_at) VALUES (1, 'abc', 2.0)")
        move = "INSERT INTO transfer_camera_moves (source_person_id, target_person_id, camera_id, state, {extra}created_at, updated_at) VALUES ({people} 'abc', '{state}', {values}1.0, 1.0)"
        for people, state, extra, values in ((" 1, 1,", "resolving", "", ""), (" 1, 2,", "invented", "", ""), (" 1, 2,", "failed", "", "")):
            with self.subTest(people=people, state=state), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(move.format(people=people, state=state, extra=extra, values=values))
        with self.engine.begin() as connection:
            connection.exec_driver_sql(move.format(people=" 1, 2,", state="resolving", extra="", values=""))
            connection.exec_driver_sql(move.format(people=" 1, 2,", state="failed", extra="reason, ", values="'Immich was unreachable', "))
        with self.assertRaisesRegex(RuntimeError, "camera moves are kept"), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0072")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM transfer_camera_moves")
            config.attributes["connection"] = connection
            command.downgrade(config, "0072")
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        self.assertNotIn("transfer_hidden_cameras", inspect(self.engine).get_table_names())
        db.migrate(self.engine)

    def test_0074_a_motion_video_may_be_covered_by_its_still_and_settled_motion_photos_are_kept_on_undo(self):
        self.start_at("0073")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            seed_pixel_source_parents(connection)
            connection.exec_driver_sql("INSERT INTO media_items (id, person_id, source, path, sha1, bytes, indexed_at) VALUES (3, 1, 'takeout', 'jo/google-only/a.MP', 'ab', 7, 1.0)")
            connection.exec_driver_sql("INSERT INTO managed_backfill_items (person_id, item_id, outcome, reason, version_id, checked_at, since) "
                                       "VALUES (1, 1, 'mapped', NULL, 1, 1.0, 1.0)")
            connection.exec_driver_sql("INSERT INTO managed_backfill_items (person_id, item_id, outcome, reason, checked_at, since) VALUES (1, 3, 'exception', 'embedded_motion', 1.0, 1.0)")
            before = snapshot(connection, ("managed_backfill_items",), " ORDER BY id")
        covered = "UPDATE managed_backfill_items SET outcome = 'covered', reason = {reason}, version_id = 1{extra} WHERE item_id = 3"
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql(covered.format(extra="", reason="NULL"))
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            self.assertEqual(connection.exec_driver_sql("SELECT covered_by_item_id, motion FROM managed_backfill_items").all(), [(None, None), (None, None)])
        both = ", covered_by_item_id = 1, motion = 'covered'"
        for extra, reason in (("", "NULL"), (", covered_by_item_id = 1", "NULL"), (", motion = 'covered'", "NULL"), (", covered_by_item_id = 1, motion = 'differs'", "NULL"),
                              (both, "'pending'")):
            with self.subTest(extra=extra, reason=reason), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(covered.format(extra=extra, reason=reason))
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE managed_backfill_items SET motion = 'invented' WHERE item_id = 1")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE managed_backfill_items SET motion = 'covered' WHERE item_id = 1")
            connection.exec_driver_sql(covered.format(extra=both, reason="NULL"))
        with self.assertRaisesRegex(RuntimeError, "motion photos the backfill settled are kept"), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0073")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM media_items WHERE id = 3")
            self.assertEqual(connection.exec_driver_sql("SELECT item_id FROM managed_backfill_items").scalars().all(), [1])
            connection.exec_driver_sql("UPDATE managed_backfill_items SET motion = NULL")
            config.attributes["connection"] = connection
            command.downgrade(config, "0073")
            self.assertEqual(connection.exec_driver_sql("SELECT person_id, item_id, outcome, reason, version_id FROM managed_backfill_items").all(), [(1, 1, "mapped", None, 1)])
        self.assertNotIn("motion", {column["name"] for column in inspect(self.engine).get_columns("managed_backfill_items")})
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE managed_backfill_items SET outcome = 'covered'")

    def test_0078_lookup_indexes_are_added_and_dropped_and_rows_are_kept_both_ways(self):
        self.start_at("0077")
        config = db.alembic_config(self.engine)
        added = {"events": {"ix_events_subject_type"}, "dedupe_decisions": {"ix_dedupe_decisions_takeout_item", "ix_dedupe_decisions_matched_item"},
                 "pixel_copies": {"ix_pixel_copies_item"}}

        def indexes(table):
            return {index["name"] for index in inspect(self.engine).get_indexes(table)}
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO events (id, time, type, subject, detail) VALUES (1, 1.0, 'export_verified', 'export 1', 'kept')")
            before = snapshot(connection, ("events",), " ORDER BY id")
        db.migrate(self.engine)
        for table, names in added.items():
            self.assertLessEqual(names, indexes(table), table)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            config.attributes["connection"] = connection
            command.downgrade(config, "0077")
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        for table, names in added.items():
            self.assertEqual(names & indexes(table), set(), table)
        db.migrate(self.engine)

    def test_0076_immich_assets_gain_the_pixel_backlog_columns_and_keep_their_rows_both_ways(self):
        self.start_at("0075")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO immich_assets (id, person_id, asset_id, kind, status, sha1, seen_at, queued_at) "
                                       f"VALUES (1, 1, 'a1', 'photo', 'stored', '{'a' * 40}', 1.0, 2.0)")
            before = snapshot(connection, ("people", "immich_assets"), " ORDER BY id")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT asset_id, queued_at, pixel_refusal, pixel_checked_at, pixel_proved_at FROM immich_assets").one(),
                             ("a1", 2.0, None, None, None))
            connection.exec_driver_sql("UPDATE immich_assets SET pixel_refusal = 'not_custody', pixel_checked_at = 3.0, pixel_proved_at = 4.0")
            config.attributes["connection"] = connection
            command.downgrade(config, "0075")
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        self.assertNotIn("pixel_refusal", {column["name"] for column in inspect(self.engine).get_columns("immich_assets")})
        db.migrate(self.engine)

    def test_0079_events_gain_an_index_by_subject_and_time_and_keep_their_rows_both_ways(self):
        self.start_at("0078")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            for number, (subject, kind) in enumerate((("receipt 1", "managed_hold_resolved"), ("receipt 12", "managed_hold_applied"), ("review 1", "review_resolved")), 1):
                connection.execute(text("INSERT INTO events (id, time, type, subject, detail) VALUES (:id, :time, :kind, :subject, NULL)"),
                                   {"id": number, "time": float(number), "kind": kind, "subject": subject})
            before = snapshot(connection, ("events",), " ORDER BY id")
        self.assertNotIn("ix_events_subject", {index["name"] for index in inspect(self.engine).get_indexes("events")})
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            explain = "EXPLAIN QUERY PLAN"
            if self.engine.dialect.name == "postgresql":
                for off in ("seqscan", "bitmapscan", "sort"):
                    connection.exec_driver_sql(f"SET LOCAL enable_{off} = off")
                explain = "EXPLAIN"
            plan = " ".join(str(row[-1]) for row in connection.exec_driver_sql(f"{explain} SELECT id FROM events WHERE subject = 'receipt 1' ORDER BY time, id"))
            self.assertRegex(plan, r"\bix_events_subject\b(?!_)")
        indexes = {index["name"]: index["column_names"] for index in inspect(self.engine).get_indexes("events")}
        self.assertEqual(indexes["ix_events_subject"], ["subject", "time"])
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0078")
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        self.assertEqual({index["name"] for index in inspect(self.engine).get_indexes("events")}, {"ix_events_time", "ix_events_subject_type"})
        db.migrate(self.engine)

    def test_0075_a_receipt_in_immichs_trash_is_declined_old_unusable_backfill_rows_are_checked_again_and_gaps_and_declines_are_kept_on_undo(self):
        self.start_at("0074")
        config = db.alembic_config(self.engine)
        receipt = ("INSERT INTO managed_import_receipts (id, intent_id, resource_key, compound_key, source_sha1, expected_bytes, expected_metadata, state, updated_at, "
                   "metadata_hold, hold_facts, asset_id, upload_outcome, verified_sha1, verified_bytes, bytes_verified_at) "
                   "VALUES ({id}, 1, 'part/{id}', 'part/{id}', '{sha1}', 5, '{{}}', '{state}', 1.0, '{hold}', '{facts}', 'asset-{id}', 'duplicate', {verified})")
        trashed, offline = '{"kind": "trashed"}', '{"kind": "offline"}'
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO managed_import_intents (id, person_id, export_id, owner_id, resource_manifest, created_at) VALUES (1, 1, 1, 'owner', '{}', 1.0)")
            for number, state, hold, facts in ((1, "returned", "unusable", trashed), (2, "returned", "unusable", offline), (3, "bytes_verified", "unusable", trashed),
                                               (4, "returned", "unusable", trashed), (5, "bytes_verified", "not_enriched", '{"differs": ["place"]}')):
                verified = f"'{str(number) * 40}', 5, 1.0" if state == "bytes_verified" else "NULL, NULL, NULL"
                connection.exec_driver_sql(receipt.format(id=number, sha1=str(number) * 40, state=state, hold=hold, facts=facts, verified=verified))
            connection.exec_driver_sql("INSERT INTO managed_hold_resolutions (id, receipt_id, hold, action, state, decided_at) VALUES (1, 4, 'unusable', 'recheck', 'recorded', 1.0)")
            for number in (1, 2, 3):
                connection.exec_driver_sql("INSERT INTO media_items (id, person_id, source, path, sha1, bytes, indexed_at) "
                                           f"VALUES ({number}, 1, 'takeout', 'jo/google-only/{number}.jpg', 'ab', 7, 1.0)")
            connection.exec_driver_sql("INSERT INTO managed_backfill_items (person_id, item_id, outcome, reason, checked_at, since) VALUES (1, 1, 'exception', 'unusable', 1.0, 1.0)")
            connection.exec_driver_sql("INSERT INTO managed_backfill_items (person_id, item_id, outcome, reason, checked_at, since) VALUES (1, 2, 'exception', 'no_gps', 1.0, 1.0)")
            before = snapshot(connection, ("managed_import_receipts", "managed_hold_resolutions", "managed_backfill_items"), " ORDER BY id")
        rules = {"ck_managed_backfill_items_outcome", "ck_managed_backfill_items_mapped", "ck_managed_backfill_items_reason", "ck_managed_backfill_items_covered",
                 "ck_managed_backfill_items_motion"}

        def kept_rules(extra):
            self.assertEqual({rule["name"] for rule in inspect(self.engine).get_check_constraints("managed_backfill_items")}, rules | extra)
            with self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql("UPDATE managed_backfill_items SET motion = 'invented' WHERE item_id = 2")

        kept_rules(set())
        declined = "INSERT INTO managed_backfill_items (person_id, item_id, outcome, reason, checked_at, since) VALUES (1, 3, 'declined', {reason}, 1.0, 1.0)"
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql(declined.format(reason="NULL"))
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT id, metadata_hold FROM managed_import_receipts ORDER BY id").all(),
                             [(1, "declined"), (2, "unusable"), (3, "declined"), (4, "unusable"), (5, "not_enriched")])
            self.assertEqual(connection.exec_driver_sql("SELECT item_id, outcome, reason FROM managed_backfill_items ORDER BY id").all(),
                             [(1, "exception", "unusable_recheck"), (2, "exception", "no_gps")])
        kept_rules({"ck_managed_backfill_items_declined", "ck_managed_backfill_items_owner_declined"})
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql(declined.format(reason="'unusable'"))
        gap = ("INSERT INTO managed_enrichment_gaps (receipt_id, resolution_id, person_id, asset_id, differs, facts, recorded_at) "
               "VALUES (5, 1, 1, '{asset}', '{differs}', '{facts}', 2.0)")
        facts = '{"differs": ["place"]}'
        for asset, differs in (("", '["place"]'), ("a", "[]")):
            with self.subTest(asset=asset, differs=differs), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(gap.format(asset=asset, differs=differs, facts=facts))
        with self.engine.begin() as connection:
            connection.exec_driver_sql(declined.format(reason="NULL"))
            connection.exec_driver_sql(gap.format(asset="a", differs='["place"]', facts=facts))
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql(gap.format(asset="a", differs='["place"]', facts=facts))
        with self.assertRaisesRegex(RuntimeError, "declined in Immich are kept"), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0074")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM managed_backfill_items WHERE outcome = 'declined'")
            config.attributes["connection"] = connection
            with self.assertRaisesRegex(RuntimeError, "enrichment gaps are kept"):
                command.downgrade(config, "0074")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM managed_enrichment_gaps")
            config.attributes["connection"] = connection
            command.downgrade(config, "0074")
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        self.assertNotIn("managed_enrichment_gaps", inspect(self.engine).get_table_names())
        kept_rules(set())
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql(declined.format(reason="NULL"))
        db.migrate(self.engine)

    def test_0077_a_managed_imports_motion_video_may_be_covered_by_its_stills_receipt_once_and_covered_videos_are_kept_on_undo(self):
        self.start_at("0076")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO managed_import_intents (id, person_id, export_id, owner_id, resource_manifest, created_at) VALUES (1, 1, 1, 'owner', '{}', 1.0)")
            connection.exec_driver_sql("INSERT INTO managed_import_receipts (id, intent_id, resource_key, compound_key, source_sha1, expected_bytes, expected_metadata, updated_at) "
                                       f"VALUES (1, 1, 'takeout-entry:1', 'takeout-entry:1', '{'1' * 40}', 5, '{{}}', 1.0)")
            before = snapshot(connection, ("managed_import_intents", "managed_import_receipts"), " ORDER BY id")
        db.migrate(self.engine)
        cover = ("INSERT INTO managed_covered_entries (intent_id, resource_key, source_sha1, expected_bytes, still_receipt_id, motion, covered_at) "
                 "VALUES (1, '{key}', '{sha1}', {size}, {receipt}, '{motion}', 2.0)")
        good = {"key": "takeout-entry:2", "sha1": "2" * 40, "size": 7, "receipt": 1, "motion": "covered"}
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        for field, value in (("key", ""), ("sha1", "ab"), ("size", 0), ("receipt", 9), ("motion", "differs")):
            with self.subTest(field=field), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(cover.format(**(good | {field: value})))
        with self.engine.begin() as connection:
            connection.exec_driver_sql(cover.format(**good))
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql(cover.format(**good))
        with self.assertRaisesRegex(RuntimeError, "motion videos a managed import covered are kept"), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0076")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM managed_covered_entries")
            config.attributes["connection"] = connection
            command.downgrade(config, "0076")
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        self.assertNotIn("managed_covered_entries", inspect(self.engine).get_table_names())
        db.migrate(self.engine)

    def test_0080_third_copy_removals_record_each_deleted_file_in_its_shape_and_are_kept_on_undo(self):
        self.start_at("0079")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO media_items (id, person_id, source, path, sha1, bytes, indexed_at) VALUES (1, 1, 'phone', 'jo/originals/immich/a.jpg', 'ab', 7, 1.0)")
            before = snapshot(connection, ("people", "media_items"), " ORDER BY id")
        db.migrate(self.engine)
        row = ("INSERT INTO third_copy_removals (person_id, item_id, group_key, path, sha1, bytes, owner_id, asset_id, immich_evidence, google_tier, google_evidence, "
               "state, reason, created_at, removed_at) VALUES (1, 1, '1', 'jo/originals/immich/a.jpg', '{sha1}', {size}, 'owner', 'asset', '{{}}', {tier}, '{{}}', "
               "'{state}', {reason}, 1.0, {removed})")
        good = {"sha1": "a" * 40, "size": 7, "tier": 1, "state": "removed", "reason": "NULL", "removed": "2.0"}
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            connection.exec_driver_sql(row.format(**good))
            connection.exec_driver_sql("INSERT INTO third_copy_checks (item_id, person_id, checked_at, reason) VALUES (1, 1, 1.0, 'google_unproven')")
            connection.exec_driver_sql(row.format(**good | {"state": "pending", "removed": "NULL"}))
            connection.exec_driver_sql(row.format(**good | {"state": "refused", "removed": "NULL", "reason": "'file_changed'"}))
        for label, change in (("short sha1", {"sha1": "ab"}), ("no bytes", {"size": 0}), ("weak tier", {"tier": 3}), ("invented state", {"state": "invented"}),
                              ("removed without a time", {"removed": "NULL"}), ("pending with a time", {"state": "pending"}),
                              ("refused without a reason", {"state": "refused", "removed": "NULL"})):
            with self.subTest(label), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(row.format(**good | change))
        with self.assertRaisesRegex(RuntimeError, "record of files Darkroom deleted"), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0079")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM third_copy_removals")
            config.attributes["connection"] = connection
            command.downgrade(config, "0079")
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        self.assertNotIn("third_copy_removals", inspect(self.engine).get_table_names())
        self.assertNotIn("third_copy_checks", inspect(self.engine).get_table_names())
        db.migrate(self.engine)

    def test_0081_tick_attempts_keep_each_items_step_memory_in_its_shape_and_go_on_undo(self):
        self.start_at("0080")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            before = snapshot(connection, ("people",), " ORDER BY id")
        self.assertNotIn("tick_attempts", inspect(self.engine).get_table_names())
        db.migrate(self.engine)
        row = ("INSERT INTO tick_attempts (kind, number, step, outcome, signature, tries, last_try_at, waited_from, next_try_at, tick_started_at, step_started_at) "
               "VALUES ('{kind}', {number}, 'offset releases', {outcome}, {signature}, {tries}, 10.0, {waited}, {following}, 9.0, 40.0)")
        good = {"kind": "release", "number": 1, "outcome": "'unchanged'", "signature": f"'{'a' * 64}'", "tries": 1, "waited": "10.0", "following": "130.0"}
        forgotten = {"signature": "NULL", "tries": 0, "waited": "NULL", "following": "NULL"}
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            connection.exec_driver_sql(row.format(**good))
            connection.exec_driver_sql(row.format(**good | forgotten | {"number": 2, "outcome": "'not_reached'"}))
            connection.exec_driver_sql(row.format(**good | {"kind": "resolution", "outcome": "'failed'"}))
            connection.exec_driver_sql(row.format(**good | forgotten | {"kind": "exports", "outcome": "'done'"}))
        for label, change in (("the same item twice", {}), ("an invented outcome", {"number": 3, "outcome": "'invented'"}),
                              ("negative tries", {"number": 3, "tries": -1}), ("a wait without a signature", {"number": 3, "signature": "NULL"}),
                              ("a signature without a wait", {"number": 3, "following": "NULL"}), ("a short signature", {"number": 3, "signature": "'ab'"}),
                              ("a signature without the wait's start", {"number": 3, "waited": "NULL"}),
                              ("a wait's start without a signature", {"number": 3} | forgotten | {"waited": "10.0"})):
            with self.subTest(label), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(row.format(**good | change))
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0080")
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        self.assertNotIn("tick_attempts", inspect(self.engine).get_table_names())
        db.migrate(self.engine)

    def test_0082_run_requests_keep_one_open_request_per_item_in_their_shape_and_go_on_undo(self):
        self.start_at("0081")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            before = snapshot(connection, ("people",), " ORDER BY id")
        self.assertNotIn("run_requests", inspect(self.engine).get_table_names())
        db.migrate(self.engine)
        row = ("INSERT INTO run_requests (kind, item_id, asked_by_person_id, asked_at, state, step, outcome, result, started_at, finished_at) "
               "VALUES ('{kind}', {item}, {person}, 1.0, '{state}', {step}, {outcome}, {result}, {started}, {finished})")
        good = {"kind": "hold", "item": 1, "person": 1, "state": "queued", "step": "NULL", "outcome": "NULL", "result": "NULL", "started": "NULL", "finished": "NULL"}
        done = {"state": "done", "step": "'hold resolutions'", "outcome": "'done'", "result": "'Hold resolution: sent to Immich and checked.'", "started": "2.0",
                "finished": "3.0"}
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            connection.exec_driver_sql(row.format(**good | done))
            connection.exec_driver_sql(row.format(**good | done | {"state": "failed", "outcome": "'failed'"}))
            connection.exec_driver_sql(row.format(**good))
            connection.exec_driver_sql(row.format(**good | {"kind": "backfill"}))
            connection.exec_driver_sql(row.format(**good | {"item": 2, "state": "running", "started": "2.0", "person": "NULL"}))
        for label, change in (("a second open request for one item", {}), ("a second open one while one runs", {"item": 2}),
                              ("an invented kind", {"kind": "review", "item": 3}), ("an invented state", {"item": 3, "state": "paused"}),
                              ("an invented outcome", {"item": 3, **done, "outcome": "'invented'"}), ("a queued one that started", {"item": 3, "started": "2.0"}),
                              ("a finished one without its end", {"item": 3, **done, "finished": "NULL"}), ("an outcome while queued", {"item": 3, "outcome": "'done'"}),
                              ("a result too long", {"item": 3, "result": "'" + "x" * 301 + "'"}), ("an unknown person", {"item": 3, "person": 9})):
            with self.subTest(label), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(row.format(**good | change))
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM people WHERE id = 1")
            self.assertEqual(connection.exec_driver_sql("SELECT count(*) FROM run_requests WHERE asked_by_person_id IS NULL").scalar_one(), 5)
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0081")
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        self.assertNotIn("run_requests", inspect(self.engine).get_table_names())
        db.migrate(self.engine)

    def test_0083_a_backfill_item_left_out_by_its_owner_keeps_its_decision_in_shape_and_both_are_kept_on_undo(self):
        self.start_at("0082")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            for number in (1, 2, 3):
                connection.exec_driver_sql("INSERT INTO media_items (id, person_id, source, path, sha1, bytes, indexed_at) "
                                           f"VALUES ({number}, 1, 'takeout', 'jo/google-only/{number}.jpg', 'ab', 7, 1.0)")
            connection.exec_driver_sql("INSERT INTO managed_backfill_items (id, person_id, item_id, outcome, reason, checked_at, since) VALUES (1, 1, 1, 'exception', 'missing', 1.0, 1.0)")
            connection.exec_driver_sql("INSERT INTO managed_backfill_items (id, person_id, item_id, outcome, reason, checked_at, since) VALUES (2, 1, 2, 'declined', NULL, 1.0, 1.0)")
            before = snapshot(connection, ("people", "media_items", "managed_backfill_items"), " ORDER BY id")
        left_out = "UPDATE managed_backfill_items SET outcome = 'owner_declined', reason = {reason} WHERE id = 1"
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql(left_out.format(reason="NULL"))
        self.assertNotIn("managed_backfill_decisions", inspect(self.engine).get_table_names())
        db.migrate(self.engine)
        decision = ("INSERT INTO managed_backfill_decisions (backfill_item_id, action, prior_reason, prior_since, decided_by_person_id, decided_at, undone_at, "
                    "undone_by_person_id) VALUES ({item}, '{action}', 'missing', 1.0, {person}, 2.0, {undone_at}, {undone_by})")
        good = {"item": 1, "action": "leave_out", "person": 1, "undone_at": "NULL", "undone_by": "NULL"}
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            connection.exec_driver_sql(decision.format(**good | {"undone_at": "3.0", "undone_by": "1"}))
            connection.exec_driver_sql(decision.format(**good))
            connection.exec_driver_sql(left_out.format(reason="NULL"))
        for label, statement in (("a second open decision for one item", decision.format(**good)),
                                 ("an invented action", decision.format(**good | {"item": 2, "action": "forget"})),
                                 ("an undoer without an undo", decision.format(**good | {"item": 2, "undone_by": "1"})),
                                 ("an unknown item", decision.format(**good | {"item": 9})),
                                 ("a left-out item with a reason", "UPDATE managed_backfill_items SET reason = 'missing' WHERE id = 1"),
                                 ("an invented outcome", "UPDATE managed_backfill_items SET outcome = 'forgotten' WHERE id = 2")):
            with self.subTest(label), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(statement)
        with self.assertRaisesRegex(RuntimeError, "left out of Immich by their owner are kept"), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0082")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE managed_backfill_items SET outcome = 'exception', reason = 'missing' WHERE id = 1")
            connection.exec_driver_sql("UPDATE managed_backfill_decisions SET undone_at = 4.0 WHERE undone_at IS NULL")
        with self.assertRaisesRegex(RuntimeError, "backfill decisions are kept"), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0082")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM managed_backfill_decisions")
            config.attributes["connection"] = connection
            command.downgrade(config, "0082")
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        self.assertNotIn("managed_backfill_decisions", inspect(self.engine).get_table_names())
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql(left_out.format(reason="NULL"))
        db.migrate(self.engine)

    def test_0084_the_owners_backfill_sends_keep_their_values_in_shape_and_are_kept_on_undo(self):
        self.start_at("0083")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            for number in (1, 2, 3):
                connection.exec_driver_sql("INSERT INTO media_items (id, person_id, source, path, sha1, bytes, indexed_at) "
                                           f"VALUES ({number}, 1, 'takeout', 'jo/google-only/{number}.jpg', 'ab', 7, 1.0)")
                connection.exec_driver_sql("INSERT INTO managed_backfill_items (id, person_id, item_id, outcome, reason, checked_at, since) "
                                           f"VALUES ({number}, 1, {number}, 'exception', 'changed', 1.0, 1.0)")
            connection.exec_driver_sql("INSERT INTO managed_backfill_decisions (backfill_item_id, action, prior_reason, prior_since, decided_by_person_id, decided_at, "
                                       "undone_at, undone_by_person_id) VALUES (1, 'leave_out', 'changed', 1.0, 1, 2.0, 3.0, 1)")
            before = snapshot(connection, ("people", "media_items", "managed_backfill_items", "managed_backfill_decisions"), " ORDER BY id")
        db.migrate(self.engine)
        decision = ("INSERT INTO managed_backfill_decisions (backfill_item_id, action, prior_reason, prior_since, decided_at, undone_at, prior_sha1, prior_bytes, "
                    "sha1, bytes, offset_minutes, taken_local, upload_name) VALUES ({item}, '{action}', 'changed', 1.0, 2.0, {undone}, {prior_sha1}, {prior_bytes}, "
                    "{sha1}, {bytes}, {offset}, {taken}, {name})")
        empty = {"item": 1, "undone": "NULL", "prior_sha1": "NULL", "prior_bytes": "NULL", "sha1": "NULL", "bytes": "NULL", "offset": "NULL", "taken": "NULL",
                 "name": "NULL"}
        sent = empty | {"action": "send_as_is", "prior_sha1": "'ab'", "prior_bytes": "7", "sha1": "'" + "c" * 40 + "'", "bytes": "9"}
        timed = empty | {"action": "capture_time", "offset": "-480", "taken": "'2019-09-04T08:30:15'"}
        named = empty | {"action": "safe_name", "name": "'IMG_1.JPG'"}
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            for good in (sent, timed, named, sent | {"item": 2}, timed, empty | {"action": "leave_out"}):
                connection.exec_driver_sql(decision.format(**good))
        for label, statement in (("a second open leave out", decision.format(**empty | {"action": "leave_out"})),
                                 ("an invented action", decision.format(**empty | {"action": "forget", "item": 3})),
                                 ("a send without its new checksum", decision.format(**sent | {"sha1": "NULL", "item": 3})),
                                 ("a send with a short checksum", decision.format(**sent | {"sha1": "'ab'", "item": 3})),
                                 ("an empty send", decision.format(**sent | {"bytes": "0", "item": 3})),
                                 ("a send without what it replaced", decision.format(**sent | {"prior_sha1": "NULL", "item": 3})),
                                 ("a time without its offset", decision.format(**timed | {"offset": "NULL", "item": 3})),
                                 ("an offset off the quarter hour", decision.format(**timed | {"offset": "7", "item": 3})),
                                 ("an offset past the date line", decision.format(**timed | {"offset": "900", "item": 3})),
                                 ("a time of the wrong shape", decision.format(**timed | {"taken": "'2019-09-04'", "item": 3})),
                                 ("a name without a name", decision.format(**named | {"name": "''", "item": 3})),
                                 ("a leave out carrying a name", decision.format(**empty | {"action": "leave_out", "name": "'x.jpg'", "item": 3})),
                                 ("a send carrying a time", decision.format(**sent | {"offset": "60", "taken": "'2019-09-04T08:30:15'", "item": 3})),
                                 ("an undone send", decision.format(**sent | {"undone": "5.0", "item": 3}))):
            with self.subTest(label), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(statement)
        with self.assertRaisesRegex(RuntimeError, "decisions to send backfill photos are kept"), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0083")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM managed_backfill_decisions WHERE action != 'leave_out'")
            connection.exec_driver_sql("DELETE FROM managed_backfill_decisions WHERE undone_at IS NULL")
            config.attributes["connection"] = connection
            command.downgrade(config, "0083")
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO managed_backfill_decisions (backfill_item_id, action, prior_reason, prior_since, decided_at) "
                                       "VALUES (1, 'send_as_is', 'changed', 1.0, 2.0)")
        db.migrate(self.engine)

    def test_0085_the_owners_live_photo_choices_keep_their_companion_in_shape_and_are_kept_on_undo(self):
        self.start_at("0084")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            for number in (1, 2, 3):
                connection.exec_driver_sql("INSERT INTO media_items (id, person_id, source, path, sha1, bytes, indexed_at) "
                                           f"VALUES ({number}, 1, 'takeout', 'jo/google-only/{number}.jpg', 'ab', 7, 1.0)")
                connection.exec_driver_sql("INSERT INTO managed_backfill_items (id, person_id, item_id, outcome, reason, checked_at, since) "
                                           f"VALUES ({number}, 1, {number}, 'exception', 'live_ambiguous', 1.0, 1.0)")
            connection.exec_driver_sql("INSERT INTO managed_backfill_decisions (backfill_item_id, action, prior_reason, prior_since, decided_at, upload_name) "
                                       "VALUES (1, 'safe_name', 'name_refused', 1.0, 2.0, 'a.jpg')")
            before = snapshot(connection, ("people", "media_items", "managed_backfill_items", "managed_backfill_decisions"), " ORDER BY id")
        db.migrate(self.engine)
        decision = ("INSERT INTO managed_backfill_decisions (backfill_item_id, action, prior_reason, prior_since, decided_at, undone_at, companion_id) "
                    "VALUES ({item}, '{action}', 'live_ambiguous', 1.0, 2.0, {undone}, {companion})")
        plain = {"item": 1, "undone": "NULL", "companion": "NULL"}
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            self.assertIsNone(connection.exec_driver_sql("SELECT companion_id FROM managed_backfill_decisions").scalar_one())
            for good in (plain | {"action": "companion", "companion": "2"}, plain | {"item": 2, "action": "companion", "companion": "1"},
                         *(plain | {"action": action} for action in ("split", "half_alone", "accept_parts", "new_live", "new_live"))):
                connection.exec_driver_sql(decision.format(**good))
        for label, statement in (("a companion without its companion", decision.format(**plain | {"action": "companion"})),
                                 ("a photo as its own companion", decision.format(**plain | {"action": "companion", "companion": "1"})),
                                 ("a companion that is no backfill item", decision.format(**plain | {"action": "companion", "companion": "99"})),
                                 ("a split carrying a companion", decision.format(**plain | {"action": "split", "companion": "2"})),
                                 ("an undone choice", decision.format(**plain | {"action": "accept_parts", "undone": "3.0"})),
                                 ("an invented choice", decision.format(**plain | {"action": "relink"}))):
            with self.subTest(label), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(statement)
        with self.assertRaisesRegex(RuntimeError, "Live Photo choices for backfill photos are kept"), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0084")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM managed_backfill_decisions WHERE action IN ('companion', 'split', 'half_alone', 'accept_parts', 'new_live')")
            config.attributes["connection"] = connection
            command.downgrade(config, "0084")
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO managed_backfill_decisions (backfill_item_id, action, prior_reason, prior_since, decided_at) "
                                       "VALUES (1, 'split', 'live_ambiguous', 1.0, 2.0)")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql(decision.format(**plain | {"item": 3, "action": "companion", "companion": "2"}))
            connection.exec_driver_sql("DELETE FROM managed_backfill_items WHERE id = 2")
            self.assertEqual(connection.exec_driver_sql("SELECT count(*) FROM managed_backfill_decisions WHERE action = 'companion'").scalar_one(), 0)

    def test_0086_the_owners_last_backfill_choices_keep_their_account_in_shape_and_are_kept_on_undo(self):
        self.start_at("0085")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'generated@example.invalid', 1, 1.0)")
            for number in (1, 2):
                connection.exec_driver_sql("INSERT INTO media_items (id, person_id, source, path, sha1, bytes, indexed_at) "
                                           f"VALUES ({number}, 1, 'takeout', 'jo/google-only/{number}.jpg', 'ab', 7, 1.0)")
                connection.exec_driver_sql("INSERT INTO managed_backfill_items (id, person_id, item_id, outcome, reason, checked_at, since) "
                                           f"VALUES ({number}, 1, {number}, 'exception', 'unusable', 1.0, 1.0)")
            connection.exec_driver_sql("INSERT INTO managed_backfill_decisions (backfill_item_id, action, prior_reason, prior_since, decided_at) "
                                       "VALUES (1, 'split', 'live_ambiguous', 1.0, 2.0)")
            before = snapshot(connection, ("people", "google_accounts", "media_items", "managed_backfill_items", "managed_backfill_decisions"), " ORDER BY id")
        db.migrate(self.engine)
        decision = ("INSERT INTO managed_backfill_decisions (backfill_item_id, action, prior_reason, prior_since, decided_at, undone_at, account_id, sha1, bytes) "
                    "VALUES ({item}, '{action}', 'unusable', 1.0, 2.0, {undone}, {account}, {sha1}, {size})")
        plain = {"item": 1, "undone": "NULL", "account": "NULL", "sha1": "'ab'", "size": "7"}
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            self.assertIsNone(connection.exec_driver_sql("SELECT account_id FROM managed_backfill_decisions").scalar_one())
            for good in (plain | {"action": "source_account", "account": "1"}, plain | {"item": 2, "action": "source_account", "account": "1"},
                         *(plain | {"action": action} for action in ("send_new", "send_to_immich", "off_pixels", "retry_pixels", "retry_pixels", "send_alone"))):
                connection.exec_driver_sql(decision.format(**good))
        for label, statement in (("an account choice without its account", decision.format(**plain | {"action": "source_account"})),
                                 ("an account that is no Google account", decision.format(**plain | {"action": "source_account", "account": "99"})),
                                 ("a new copy carrying an account", decision.format(**plain | {"action": "send_new", "account": "1"})),
                                 ("an undone choice", decision.format(**plain | {"action": "retry_pixels", "undone": "3.0"})),
                                 ("a choice without the checksum it was made for", decision.format(**plain | {"action": "send_new", "sha1": "NULL"})),
                                 ("a choice without the size it was made for", decision.format(**plain | {"action": "off_pixels", "size": "NULL"})),
                                 ("a Live Photo choice carrying a checksum", decision.format(**plain | {"action": "split"})),
                                 ("an invented choice", decision.format(**plain | {"action": "resend"}))):
            with self.subTest(label), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(statement)
        with self.assertRaisesRegex(RuntimeError, "last backfill choices are kept"), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0085")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM managed_backfill_decisions WHERE action IN "
                                       "('send_new', 'send_to_immich', 'source_account', 'off_pixels', 'retry_pixels', 'send_alone')")
            config.attributes["connection"] = connection
            command.downgrade(config, "0085")
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO managed_backfill_decisions (backfill_item_id, action, prior_reason, prior_since, decided_at) "
                                       "VALUES (1, 'send_new', 'unusable', 1.0, 2.0)")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql(decision.format(**plain | {"item": 2, "action": "source_account", "account": "1"}))
            connection.exec_driver_sql("DELETE FROM google_accounts WHERE id = 1")
            self.assertEqual(connection.exec_driver_sql("SELECT count(*) FROM managed_backfill_decisions WHERE action = 'source_account'").scalar_one(), 0)

    def test_0087_receipts_are_found_by_their_resource_key_alone_and_keep_every_row_either_way(self):
        self.start_at("0086")
        config = db.alembic_config(self.engine)
        receipt = ("INSERT INTO managed_import_receipts (id, intent_id, resource_key, compound_key, source_sha1, expected_bytes, expected_metadata, updated_at, "
                   "metadata_hold) VALUES ({number}, 1, '{key}', '{key}', '{sha1}', 5, '{{}}', 1.0, 'unknown_offset')")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO managed_import_intents (id, person_id, kind, owner_id, resource_manifest, created_at) VALUES (1, 1, 'backfill', 'o', '{}', 1.0)")
            for number, key in ((1, "backfill:media-item:7"), (2, "media-item:7"), (3, "takeout-entry:7")):
                connection.exec_driver_sql(receipt.format(number=number, key=key, sha1="b" * 40))
            before = snapshot(connection, ("people", "managed_import_intents", "managed_import_receipts"), " ORDER BY id")
        named = "ix_managed_import_receipts_resource_key"
        self.assertNotIn(named, {index["name"] for index in inspect(self.engine).get_indexes("managed_import_receipts")})
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            self.assertIn({"name": named, "column_names": ["resource_key"], "unique": False},
                          [{field: index[field] for field in ("name", "column_names", "unique")} for index in inspect(connection).get_indexes("managed_import_receipts")])
            connection.exec_driver_sql(receipt.format(number=4, key="backfill:media-item:7", sha1="c" * 40))
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0086")
            self.assertNotIn(named, {index["name"] for index in inspect(connection).get_indexes("managed_import_receipts")})
            self.assertEqual(connection.exec_driver_sql("SELECT count(*) FROM managed_import_receipts WHERE resource_key = 'backfill:media-item:7'").scalar_one(), 2)
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])

    def test_0088_pixel_copies_and_transport_gain_the_check_columns_and_keep_their_rows_both_ways(self):
        self.start_at("0087")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO pixels (id, name, google_account_id, created) VALUES (1, 'Pixel', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO media_items (id, person_id, source, path, sha1, bytes, indexed_at) "
                                       f"VALUES (1, 1, 'phone', 'jo/originals/a.jpg', '{'a' * 40}', 5, 1.0)")
            connection.exec_driver_sql("INSERT INTO pixel_copies (id, pixel_id, item_id, person_id, state, name, bytes, sha1, queued_at, placed_at) "
                                       f"VALUES (1, 1, 1, 1, 'placed', 'a.jpg', 5, '{'a' * 40}', 2.0, 3.0)")
            connection.exec_driver_sql("INSERT INTO pixel_transport (pixel_id, paired, connected, synced, error, updated) VALUES (1, true, false, false, 'checking', 4.0)")
            before = snapshot(connection, ("pixel_copies", "pixel_transport"), " ORDER BY 1")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT state, placed_at, checked_at, checked_identity FROM pixel_copies").one(), ("placed", 3.0, None, None))
            self.assertEqual(connection.exec_driver_sql("SELECT error, checking_since, checked_copies, copies_to_check FROM pixel_transport").one(),
                             ("checking", None, None, None))
            connection.exec_driver_sql("UPDATE pixel_copies SET checked_at = 5.0, checked_identity = '1:2:5:6:7:sha'")
            connection.exec_driver_sql("UPDATE pixel_transport SET checking_since = 5.0, checked_copies = 1, copies_to_check = 2")
            config.attributes["connection"] = connection
            command.downgrade(config, "0087")
            self.assertEqual(snapshot(connection, before, " ORDER BY 1"), before)
        self.assertEqual({"checked_at", "checked_identity"} & {column["name"] for column in inspect(self.engine).get_columns("pixel_copies")}, set())
        self.assertEqual({"checking_since", "checked_copies", "copies_to_check"} & {column["name"] for column in inspect(self.engine).get_columns("pixel_transport")},
                         set())
        db.migrate(self.engine)

    def test_0089_assistant_connections_get_their_own_tables_and_leave_everything_else_alone(self):
        self.start_at("0088")
        config = db.alembic_config(self.engine)
        tables = ("oauth_clients", "oauth_grants", "oauth_codes", "oauth_tokens", "oauth_consents")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            before = snapshot(connection, ("people",), " ORDER BY id")
        self.assertFalse(set(tables) & set(inspect(self.engine).get_table_names()))
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            connection.exec_driver_sql("INSERT INTO oauth_clients (id, name, redirect_uris, auth_method, created) VALUES ('drk_a', 'Claude', '[]', 'none', 1.0)")
            connection.exec_driver_sql("INSERT INTO oauth_grants (client_id, sub, scope, resource, created) VALUES ('drk_a', 'local', 'read', 'https://d.example/mcp', 1.0)")
            grant = connection.exec_driver_sql("SELECT id FROM oauth_grants").scalar_one()
            connection.exec_driver_sql(f"INSERT INTO oauth_tokens (token_hash, kind, grant_id, created, expires) VALUES ('h', 'access', {grant}, 1.0, 2.0)")
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql(f"INSERT INTO oauth_tokens (token_hash, kind, grant_id, created, expires) VALUES ('h2', 'session', {grant}, 1.0, 2.0)")
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO oauth_clients (id, redirect_uris, auth_method, created) VALUES ('drk_b', '[]', 'private_key_jwt', 1.0)")
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0088")
            self.assertFalse(set(tables) & set(inspect(connection).get_table_names()))
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])

    def test_0090_a_third_copy_removal_may_have_no_google_tier_and_the_retired_settings_are_cleared(self):
        self.start_at("0089")
        config = db.alembic_config(self.engine)
        row = ("INSERT INTO third_copy_removals (person_id, item_id, group_key, path, sha1, bytes, owner_id, asset_id, immich_evidence, google_tier, google_evidence, "
               "state, created_at, removed_at) VALUES (1, 1, '1', 'jo/originals/immich/a.jpg', '" + "a" * 40 + "', 7, 'owner', 'asset', '{{}}', {tier}, '{{}}', "
               "'removed', 1.0, 2.0)")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO media_items (id, person_id, source, path, sha1, bytes, indexed_at) VALUES (1, 1, 'phone', 'jo/originals/immich/a.jpg', 'ab', 7, 1.0)")
            connection.exec_driver_sql(row.format(tier=1))
            for name, value in (("third_copy_removal", "0"), ("third_copy_min_age_days", "45"), ("third_copy_per_run", "5"), ("import_stall_minutes", "10")):
                connection.exec_driver_sql(f"INSERT INTO stored_settings (name, value, updated) VALUES ('{name}', '{value}', 1.0)")
            before = snapshot(connection, ("people", "media_items", "third_copy_removals"), " ORDER BY id")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            self.assertEqual(connection.exec_driver_sql("SELECT name, value FROM stored_settings ORDER BY name").all(), [("import_stall_minutes", "10")])
            connection.exec_driver_sql(row.format(tier="NULL"))
        for label, tier in (("weak tier", 3), ("tier zero", 0)):
            with self.subTest(label), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(row.format(tier=tier))
        with self.assertRaisesRegex(RuntimeError, "record of files Darkroom deleted"), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0089")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM third_copy_removals WHERE google_tier IS NULL")
            config.attributes["connection"] = connection
            command.downgrade(config, "0089")
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql(row.format(tier="NULL"))
        with self.engine.begin() as connection:
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])

    def test_0091_media_items_gain_an_empty_immich_time_and_keep_their_rows_both_ways(self):
        self.start_at("0090")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO media_items (id, person_id, source, path, sha1, bytes, mtime, captured_utc, indexed_at) "
                                       f"VALUES (1, 1, 'phone', 'jo/originals/a.jpg', '{'a' * 40}', 5, 2.0, 3.0, 1.0)")
            before = snapshot(connection, ("people", "media_items"), " ORDER BY id")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT mtime, captured_utc, immich_taken_utc FROM media_items").one(), (2.0, 3.0, None))
            connection.exec_driver_sql("UPDATE media_items SET immich_taken_utc = 4.0")
            config.attributes["connection"] = connection
            command.downgrade(config, "0090")
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        self.assertNotIn("immich_taken_utc", {column["name"] for column in inspect(self.engine).get_columns("media_items")})
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])

    def test_0092_people_gain_the_enrichment_opt_in_and_key_lifecycle_and_users_the_sign_in_end_marks_both_ways(self):
        self.start_at("0091")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created, immich_api_key_sealed) "
                                       "VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0, 'sealed')")
            connection.exec_driver_sql("INSERT INTO media_items (id, person_id, source, path, sha1, bytes, mtime, captured_utc, indexed_at) "
                                       f"VALUES (1, 1, 'phone', 'jo/originals/a.jpg', '{'a' * 40}', 5, 2.0, 3.0, 1.0)")
            connection.exec_driver_sql("INSERT INTO users (sub, email, email_verified, last_seen) VALUES ('s', 'jo@example.test', TRUE, 2.0)")
            before = snapshot(connection, ("people", "media_items", "users"), " ORDER BY 1")
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0092")
        with self.engine.begin() as connection:
            self.assertEqual(snapshot(connection, before, " ORDER BY 1"), before)
            self.assertEqual(connection.exec_driver_sql("SELECT managed_enrichment, immich_key_form, immich_key_set_at, immich_key_ended_at, immich_key_ended_reason "
                                                        "FROM people").one(), (None, None, None, None, None))
            self.assertEqual(connection.exec_driver_sql("SELECT access_ended_at, access_refused_at FROM users").one(), (None, None))
        refused = ("UPDATE people SET managed_enrichment = 'maybe', immich_key_form = 'all', immich_key_set_at = 1.0",
                   "UPDATE people SET managed_enrichment = 'on'",
                   "UPDATE people SET immich_key_form = 'all'",
                   "UPDATE people SET managed_enrichment = 'on', immich_key_form = 'all', immich_key_set_at = 1.0, immich_api_key_sealed = NULL",
                   "UPDATE people SET managed_enrichment = 'on', immich_key_form = 'all'",
                   "UPDATE people SET immich_key_ended_at = 2.0, immich_key_ended_reason = 'opted_out'",
                   "UPDATE people SET immich_key_ended_at = 2.0, immich_api_key_sealed = NULL",
                   "UPDATE people SET immich_key_ended_at = 2.0, immich_key_ended_reason = 'forgot', immich_api_key_sealed = NULL")
        for statement in refused:
            with self.subTest(statement=statement), self.assertRaises((IntegrityError, DataError)), self.engine.begin() as connection:
                connection.exec_driver_sql(statement)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE people SET managed_enrichment = 'paused', immich_key_form = 'all', immich_key_set_at = 1.0")
            connection.exec_driver_sql("UPDATE people SET managed_enrichment = NULL, immich_key_form = NULL, immich_api_key_sealed = NULL, "
                                       "immich_key_ended_at = 2.0, immich_key_ended_reason = 'sign_in_ended'")
        with self.assertRaisesRegex(RuntimeError, "abort downgrade"), self.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE people SET managed_enrichment = 'on', immich_key_form = 'all', immich_key_set_at = 3.0, immich_api_key_sealed = 'sealed', "
                                       "immich_key_ended_at = NULL, immich_key_ended_reason = NULL")
            config.attributes["connection"] = connection
            with self.assertRaisesRegex(RuntimeError, "enrichment off"):
                command.downgrade(config, "0091")
            raise RuntimeError("abort downgrade")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE people SET immich_api_key_sealed = 'sealed', immich_key_ended_at = NULL, immich_key_ended_reason = NULL")
            config.attributes["connection"] = connection
            command.downgrade(config, "0091")
            self.assertEqual(snapshot(connection, before, " ORDER BY 1"), before)
        self.assertNotIn("managed_enrichment", {column["name"] for column in inspect(self.engine).get_columns("people")})
        self.assertNotIn("access_refused_at", {column["name"] for column in inspect(self.engine).get_columns("users")})
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])

    def test_0093_enrichment_plans_hold_one_open_row_per_asset_version_and_one_kept_row_per_plan_and_are_kept_on_undo(self):
        self.start_at("0092")
        config = db.alembic_config(self.engine)
        sha1 = "'" + "a" * 40 + "'"
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO managed_import_intents (id, person_id, kind, owner_id, resource_manifest, created_at) "
                                       "VALUES (1, 1, 'backfill', 'owner', '{}', 1.0)")
            connection.exec_driver_sql("INSERT INTO managed_import_receipts (id, intent_id, resource_key, compound_key, source_sha1, expected_bytes, expected_metadata, "
                                       f"updated_at) VALUES (1, 1, 'k', 'k', {sha1}, 1, '{{}}', 1.0)")
            before = snapshot(connection, ("people", "managed_import_receipts"), " ORDER BY id")
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0093")
        row = ("INSERT INTO managed_enrichments (person_id, owner_id, asset_id, sha1, source_kind, receipt_id, source_key, hold, plan, plan_key, state, "
               "planned_at, updated_at{extra}) VALUES (1, 'owner', 'asset', {sha1}, 'receipt', 1, 'k', 'not_settled', '{{\"place\": 1}}', '{key}', '{state}', 1.0, 1.0{value})")
        with self.engine.begin() as connection:
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            for state, key in (("cancelled", "a"), ("cancelled", "a"), ("planned", "a"), ("nothing_to_fill", "b")):
                connection.exec_driver_sql(row.format(extra="", sha1=sha1, key=key * 64, state=state, value=""))
            connection.exec_driver_sql("INSERT INTO managed_enrichment_receipts (enrichment_id, receipt_id, linked_at) VALUES (3, 1, 1.0)")
        refused = (row.format(extra="", sha1=sha1, key="c" * 64, state="planned", value=""), row.format(extra="", sha1=sha1, key="a" * 64, state="refused", value=""),
                   row.format(extra="", sha1=sha1, key="d" * 64, state="maybe", value=""), row.format(extra="", sha1=sha1, key="d" * 64, state="written", value=""),
                   row.format(extra="", sha1="'short'", key="d" * 64, state="refused", value=""), row.format(extra="", sha1=sha1, key="d", state="refused", value=""),
                   row.format(extra=", send_attempts", sha1=sha1, key="d" * 64, state="refused", value=", 4"),
                   "INSERT INTO managed_enrichment_receipts (enrichment_id, receipt_id, linked_at) VALUES (3, 1, 2.0)",
                   "INSERT INTO managed_enrichment_receipts (enrichment_id, receipt_id, linked_at) VALUES (99, 1, 2.0)",
                   "DELETE FROM managed_import_receipts")
        for statement in refused:
            with self.subTest(statement=statement), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(statement)
        with self.assertRaisesRegex(RuntimeError, "enrichment plans are kept"), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0092")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM managed_enrichment_receipts")
            connection.exec_driver_sql("DELETE FROM managed_enrichments")
            config.attributes["connection"] = connection
            command.downgrade(config, "0092")
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        self.assertNotIn("managed_enrichments", inspect(self.engine).get_table_names())
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])

    def test_0094_hot_lookup_indexes_are_added_and_dropped_and_rows_are_kept_both_ways(self):
        self.start_at("0093")
        config = db.alembic_config(self.engine)
        added = {"immich_assets": {"ix_immich_assets_original_item"}, "managed_backfill_items": {"ix_managed_backfill_items_covered_by_item"},
                 "managed_asset_versions": {"ix_managed_asset_versions_sha1", "ix_managed_asset_versions_linked_video"},
                 "managed_compound_members": {"ix_managed_compound_members_source_sha1"}, "import_runs": {"ix_import_runs_export"}}

        def indexes(table):
            return {index["name"] for index in inspect(self.engine).get_indexes(table)}
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO media_items (id, person_id, source, path, sha1, bytes, mtime, captured_utc, indexed_at) "
                                       f"VALUES (1, 1, 'phone', 'jo/originals/a.jpg', '{'a' * 40}', 5, 2.0, 3.0, 1.0)")
            connection.exec_driver_sql("INSERT INTO immich_assets (id, person_id, asset_id, kind, status, sha1, original_item_id, seen_at) "
                                       f"VALUES (1, 1, 'a1', 'photo', 'stored', '{'a' * 40}', 1, 1.0)")
            before = snapshot(connection, ("people", "media_items", "immich_assets"), " ORDER BY id")
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0094")
        for table, names in added.items():
            self.assertLessEqual(names, indexes(table), table)
        with self.engine.begin() as connection:
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            config.attributes["connection"] = connection
            command.downgrade(config, "0093")
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        for table, names in added.items():
            self.assertEqual(names & indexes(table), set(), table)
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])

    def test_0095_enrichment_is_on_unless_paused_or_off_and_every_saved_key_and_other_row_is_kept_both_ways(self):
        self.start_at("0094")
        config = db.alembic_config(self.engine)
        sha1 = "'" + "a" * 40 + "'"
        with self.engine.begin() as connection:
            for number, slug, state, form, sealed, ended in ((1, "on", "'on'", "'all'", "'sealed-1'", "NULL"), (2, "paused", "'paused'", "'all'", "'sealed-2'", "NULL"),
                                                             (3, "never", "NULL", "NULL", "'sealed-3'", "NULL"), (4, "bare", "NULL", "NULL", "NULL", "NULL"),
                                                             (5, "out", "NULL", "NULL", "NULL", "'opted_out'"), (6, "gone", "NULL", "NULL", "NULL", "'sign_in_ended'"),
                                                             (7, "out-key-again", "NULL", "NULL", "'sealed-7'", "NULL"), (8, "out-in-out", "NULL", "NULL", "'sealed-8'", "NULL"),
                                                             (9, "out-then-in", "'on'", "'all'", "'sealed-9'", "NULL"), (10, "in-then-gone", "NULL", "NULL", "NULL", "'sign_in_ended'"),
                                                             (11, "same-time", "NULL", "NULL", "'sealed-11'", "NULL"), (12, "paused-after-out", "'paused'", "'all'", "'sealed-12'", "NULL")):
                connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created, managed_enrichment, immich_key_form, "
                                           "immich_api_key_sealed, immich_key_set_at, immich_key_ended_at, immich_key_ended_reason) "
                                           f"VALUES ({number}, '{slug}', '{slug}', 'o{number}', 'g{number}', 1.0, {state}, {form}, {sealed}, "
                                           f"{'NULL' if form == 'NULL' else '3.0'}, {'NULL' if ended == 'NULL' else '4.0'}, {ended})")
            for number, (moment, kind, slug) in enumerate(((9.0, "opted_out", "out-key-again"), (5.0, "opted_in", "out-key-again"), (3.0, "opted_out", "out-in-out"),
                                                           (4.0, "opted_in", "out-in-out"), (5.0, "opted_out", "out-in-out"), (6.0, "key_ended", "out-in-out"),
                                                           (4.0, "opted_out", "out-then-in"), (6.0, "opted_in", "out-then-in"), (4.0, "opted_out", "in-then-gone"),
                                                           (5.0, "opted_in", "in-then-gone"), (6.0, "key_ended", "in-then-gone"), (7.0, "opted_in", "same-time"),
                                                           (7.0, "opted_out", "same-time"), (8.0, "opted_out", "paused-after-out"), (8.0, "opted_out", "nobody")), 1):
                connection.exec_driver_sql(f"INSERT INTO events (id, time, type, subject) VALUES ({number}, {moment}, 'enrichment_{kind}', '{slug}')")
            connection.exec_driver_sql("INSERT INTO media_items (id, person_id, source, path, sha1, bytes, mtime, captured_utc, indexed_at) "
                                       f"VALUES (1, 1, 'phone', 'on/originals/a.jpg', {sha1}, 5, 2.0, 3.0, 1.0)")
            connection.exec_driver_sql("INSERT INTO managed_import_intents (id, person_id, kind, owner_id, resource_manifest, created_at) VALUES (1, 1, 'backfill', 'owner', '{}', 1.0)")
            connection.exec_driver_sql("INSERT INTO managed_import_receipts (id, intent_id, resource_key, compound_key, source_sha1, expected_bytes, expected_metadata, updated_at) "
                                       f"VALUES (1, 1, 'k', 'k', {sha1}, 1, '{{}}', 1.0)")
            connection.exec_driver_sql("INSERT INTO managed_enrichments (id, person_id, owner_id, asset_id, sha1, source_kind, receipt_id, source_key, hold, plan, plan_key, state, "
                                       f"planned_at, updated_at) VALUES (1, 1, 'owner', 'asset', {sha1}, 'receipt', 1, 'k', 'not_settled', '{{\"place\": 1}}', '{'b' * 64}', 'planned', 1.0, 1.0)")
            connection.exec_driver_sql("INSERT INTO users (sub, email, email_verified, last_seen, access_ended_at, access_refused_at) VALUES ('s', 'jo@example.test', TRUE, 2.0, 5.0, 6.0)")
            kept = snapshot(connection, ("media_items", "managed_import_intents", "managed_import_receipts", "managed_enrichments", "users", "events"), " ORDER BY 1")
        sealed = [(1, "sealed-1"), (2, "sealed-2"), (3, "sealed-3"), (4, None), (5, None), (6, None), (7, "sealed-7"), (8, "sealed-8"), (9, "sealed-9"), (10, None),
                  (11, "sealed-11"), (12, "sealed-12")]
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, kept, " ORDER BY 1"), kept)
            self.assertEqual([tuple(row) for row in connection.exec_driver_sql("SELECT id, immich_api_key_sealed FROM people ORDER BY id")], sealed)
            self.assertEqual([tuple(row) for row in connection.exec_driver_sql("SELECT slug, managed_enrichment FROM people ORDER BY id")],
                             [("on", None), ("paused", "paused"), ("never", None), ("bare", None), ("out", "off"), ("gone", None), ("out-key-again", "off"), ("out-in-out", "off"),
                              ("out-then-in", None), ("in-then-gone", None), ("same-time", "off"), ("paused-after-out", "paused")])
        gone = {"immich_key_form", "immich_key_set_at", "immich_key_verified_at", "immich_key_ended_at", "immich_key_ended_reason"}
        self.assertEqual({column["name"] for column in inspect(self.engine).get_columns("people")} & gone, set())
        for value in ("on", "maybe"):
            with self.subTest(value=value), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(f"UPDATE people SET managed_enrichment = '{value}'")
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM people WHERE id = 1")
        for state in ("paused", "off"):
            with self.subTest(state=state):
                with self.engine.begin() as connection:
                    connection.exec_driver_sql("UPDATE people SET managed_enrichment = NULL")
                    connection.exec_driver_sql(f"UPDATE people SET managed_enrichment = '{state}' WHERE id = 2")
                    before = snapshot(connection, ("people", *kept), " ORDER BY 1")
                with self.assertRaisesRegex(RuntimeError, "enrichment resume --person <slug>.*enrichment on --person <slug>"), self.engine.begin() as connection:
                    config.attributes["connection"] = connection
                    command.downgrade(config, "0094")
                with self.engine.begin() as connection:
                    self.assertEqual(snapshot(connection, before, " ORDER BY 1"), before)
                    self.assertEqual(connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one(), "0099")
                    self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
        with self.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE people SET managed_enrichment = NULL")
            people = snapshot(connection, ("people",), " ORDER BY 1")
            config.attributes["connection"] = connection
            command.downgrade(config, "0094")
            self.assertEqual(snapshot(connection, kept, " ORDER BY 1"), kept)
            self.assertEqual([tuple(row) for row in connection.exec_driver_sql("SELECT id, immich_api_key_sealed FROM people ORDER BY id")], sealed)
            self.assertEqual(connection.exec_driver_sql("SELECT count(*) FROM people WHERE managed_enrichment IS NOT NULL OR immich_key_form IS NOT NULL").scalar_one(), 0)
        self.assertLessEqual(gone, {column["name"] for column in inspect(self.engine).get_columns("people")})
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE people SET managed_enrichment = 'on' WHERE id = 1")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, kept, " ORDER BY 1"), kept)
            self.assertEqual(connection.exec_driver_sql("SELECT slug FROM people WHERE managed_enrichment = 'off' ORDER BY id").scalars().all(),
                             ["out-key-again", "out-in-out", "same-time", "paused-after-out"])
            connection.exec_driver_sql("UPDATE people SET managed_enrichment = NULL")
            self.assertEqual(snapshot(connection, people, " ORDER BY 1"), people)

    def test_0096_browser_jobs_gain_an_empty_time_their_browser_opened_and_keep_their_rows_both_ways(self):
        self.start_at("0095")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'jo@example.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO browser_jobs (id, account_id, kind, status, created, started, heartbeat) VALUES (1, 1, 'connect', 'running', 1.0, 2.0, 3.0)")
            before = snapshot(connection, ("people", "google_accounts", "browser_jobs"), " ORDER BY id")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            self.assertIsNone(connection.exec_driver_sql("SELECT browser_opened FROM browser_jobs").scalar_one())
            connection.exec_driver_sql("UPDATE browser_jobs SET browser_opened = 2.5")
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0095")
            self.assertNotIn("browser_opened", {column["name"] for column in inspect(connection).get_columns("browser_jobs")})
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        db.migrate(self.engine)

    def test_0097_saved_google_passwords_get_their_own_table_and_leave_everything_else_alone(self):
        self.start_at("0096")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'jo@example.test', 1, 1.0), (2, 'sam@example.test', 1, 1.0)")
            before = snapshot(connection, ("people", "google_accounts"), " ORDER BY id")
        self.assertNotIn("google_passwords", inspect(self.engine).get_table_names())
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0097")
        with self.engine.begin() as connection:
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            connection.exec_driver_sql("INSERT INTO google_passwords (account_id, password_sealed, saved_at) VALUES (1, 'sealed', 1.0), (2, 'sealed', 1.0)")
            self.assertEqual(connection.exec_driver_sql("SELECT account_id, refused_at, unconfirmed FROM google_passwords ORDER BY account_id").all(), [(1, None, 0), (2, None, 0)])
            connection.exec_driver_sql("DELETE FROM google_accounts WHERE id = 1")
            self.assertEqual(connection.exec_driver_sql("SELECT account_id FROM google_passwords").all(), [(2,)])
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'jo@example.test', 1, 1.0)")
        for label, values in (("an empty password", "1, '', 1.0, 0"), ("a count below nothing", "1, 'sealed', 1.0, -1"), ("a second row", "2, 'sealed', 1.0, 0"), ("no such account", "9, 'sealed', 1.0, 0")):
            with self.subTest(label), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(f"INSERT INTO google_passwords (account_id, password_sealed, saved_at, unconfirmed) VALUES ({values})")
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0096")
            self.assertNotIn("google_passwords", inspect(connection).get_table_names())
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])

    def test_0098_a_saved_google_password_names_its_saver_and_those_saved_before_are_forgotten(self):
        self.start_at("0097")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'jo@example.test', 1, 1.0), (2, 'sam@example.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO users (sub, email, email_verified, last_seen) VALUES ('sub-1', 'jo@example.test', TRUE, 2.0)")
            connection.exec_driver_sql("INSERT INTO google_passwords (account_id, password_sealed, saved_at, refused_at, unconfirmed) VALUES (1, 'old', 1.0, NULL, 0), (2, 'old', 1.0, 2.0, 1)")
            before = snapshot(connection, ("people", "google_accounts", "users"), " ORDER BY 1")
            shape = [column["name"] for column in inspect(connection).get_columns("google_passwords")]
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY 1"), before)
            self.assertEqual(connection.exec_driver_sql("SELECT account_id FROM google_passwords").all(), [])
            connection.exec_driver_sql("INSERT INTO google_passwords (account_id, password_sealed, saved_at, saved_by) VALUES (1, 'sealed', 1.0, 'sub-1'), (2, 'sealed', 1.0, 'local')")
            self.assertEqual(connection.exec_driver_sql("SELECT account_id, saved_by, refused_at, unconfirmed FROM google_passwords ORDER BY account_id").all(),
                             [(1, "sub-1", None, 0), (2, "local", None, 0)])
            connection.exec_driver_sql("DELETE FROM google_accounts WHERE id = 1")
            self.assertEqual(connection.exec_driver_sql("SELECT account_id FROM google_passwords").all(), [(2,)])
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'jo@example.test', 1, 1.0)")
        for label, values in (("nobody saved it", "1, 'sealed', 1.0, NULL, 0"), ("saved by an empty name", "1, 'sealed', 1.0, '', 0"), ("an empty password", "1, '', 1.0, 'sub-1', 0"),
                              ("a count below nothing", "1, 'sealed', 1.0, 'sub-1', -1"), ("a second row", "2, 'sealed', 1.0, 'sub-1', 0"), ("no such account", "9, 'sealed', 1.0, 'sub-1', 0")):
            with self.subTest(label), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(f"INSERT INTO google_passwords (account_id, password_sealed, saved_at, saved_by, unconfirmed) VALUES ({values})")
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0097")
            self.assertEqual([column["name"] for column in inspect(connection).get_columns("google_passwords")], shape)
            self.assertEqual(connection.exec_driver_sql("SELECT account_id, password_sealed, saved_at FROM google_passwords").all(), [(2, "sealed", 1.0)])
            self.assertEqual(snapshot(connection, before, " ORDER BY 1"), before)
        for label, values in (("an empty password", "1, '', 1.0, 0"), ("a count below nothing", "1, 'sealed', 1.0, -1"), ("no such account", "9, 'sealed', 1.0, 0")):
            with self.subTest(label, after="undo"), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(f"INSERT INTO google_passwords (account_id, password_sealed, saved_at, unconfirmed) VALUES ({values})")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT account_id FROM google_passwords").all(), [])

    def test_0054_retention_attestations_hold_one_active_record_of_each_kind_in_its_shape_and_keep_them_on_undo(self):
        self.start_at("0051")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            before = snapshot(connection, ("people",), " ORDER BY id")
        db.migrate(self.engine)
        digest = "'" + "ab12" * 16 + "'"
        rehearsal = ("INSERT INTO retention_attestations (kind, recorded_at, evidence_url, rehearsed_on, immich_version, darkroom_version, database_kind, withdrawn_at{extra}) "
                     "VALUES ('restore_rehearsal', 1.0, 'e', '2026-11-20', 'v3.4.1', 'v5.9.0', {database}, {withdrawn}{value})")
        boundary = "INSERT INTO retention_attestations (kind, recorded_at, evidence_url, boundary_text_sha256{extra}) VALUES ('remote_deletion_boundary', 1.0, {evidence}, {digest}{value})"
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            connection.exec_driver_sql(rehearsal.format(database="'sqlite'", withdrawn="2.0", extra="", value=""))
            connection.exec_driver_sql(rehearsal.format(database="'postgresql'", withdrawn="NULL", extra="", value=""))
            connection.exec_driver_sql(boundary.format(extra="", evidence="'e'", digest=digest, value=""))
        refused = (rehearsal.format(database="'sqlite'", withdrawn="NULL", extra="", value=""), boundary.format(extra="", evidence="'e'", digest=digest, value=""),
                   rehearsal.format(database="NULL", withdrawn="5.0", extra="", value=""), rehearsal.format(database="'mysql'", withdrawn="5.0", extra="", value=""),
                   boundary.format(extra=", withdrawn_at, immich_version", evidence="'e'", digest=digest, value=", 5.0, 'v3.4.1'"),
                   boundary.format(extra=", withdrawn_at", evidence="''", digest=digest, value=", 5.0"),
                   boundary.format(extra=", withdrawn_at", evidence="'e'", digest="NULL", value=", 5.0"),
                   rehearsal.format(database="'sqlite'", withdrawn="5.0", extra=", boundary_text_sha256", value=f", {digest}"),
                   *(boundary.format(extra=", withdrawn_at", evidence="'e'", digest=f"'{bad}'", value=", 5.0")
                     for bad in ("", "ab12", "ab12" * 16 + "0", "AB12" * 16, "ab1g" * 16, "ab12" * 15 + "ab1 ", "ab12" * 15 + "ab1\n")),
                   "INSERT INTO retention_attestations (kind, recorded_at, evidence_url, withdrawn_at) VALUES ('other', 1.0, 'e', 5.0)")
        for statement in refused:
            with self.subTest(statement=statement), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(statement)
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT kind, database_kind, boundary_text_sha256, withdrawn_at FROM retention_attestations ORDER BY id").all(),
                             [("restore_rehearsal", "sqlite", None, 2.0), ("restore_rehearsal", "postgresql", None, None), ("remote_deletion_boundary", None, "ab12" * 16, None)])
        with self.assertRaises(RuntimeError), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0051")
        self.assertIn("retention_attestations", inspect(self.engine).get_table_names())
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM retention_attestations")
            config.attributes["connection"] = connection
            command.downgrade(config, "0051")
        self.assertNotIn("retention_attestations", inspect(self.engine).get_table_names())
        with self.engine.connect() as connection:
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        db.migrate(self.engine)

    def test_0065_same_shot_origins_allow_an_owner_decided_takeout_origin_without_a_receipt_and_can_be_undone(self):
        self.start_at("0064")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            seed_pixel_source_parents(connection)
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO managed_import_intents (id, person_id, owner_id, export_id, resource_manifest, created_at) VALUES (1, 1, 'owner-a', 1, ' { } ', 1.0)")
            connection.execute(text("INSERT INTO managed_import_receipts (id, intent_id, resource_key, compound_key, source_sha1, expected_bytes, expected_metadata, state, "
                                    "asset_id, upload_outcome, verified_sha1, verified_bytes, bytes_verified_at, metadata_evidence, metadata_verified_at, committed_at, updated_at) "
                                    "VALUES (1, 1, 'takeout-entry:1', 'takeout-entry:1', :sha1, 5, ' { } ', 'committed', 'asset-a', 'created', :sha1, 5, 1.0, "
                                    "' { } ', 1.0, 1.0, 1.0)"), {"sha1": "a" * 40})
            connection.execute(text("INSERT INTO managed_asset_origins (version_id, person_id, owner_id, asset_id, sha1, kind, source_key, intent_id, receipt_id, receipt_state, "
                                    "evidence_snapshot, recorded_at) VALUES (1, 1, 'owner-a', 'asset-a', :sha1, 'takeout', 'generated-takeout', 1, 1, 'committed', ' { } ', 1.0)"),
                               {"sha1": "a" * 40})
            before = snapshot(connection, ("managed_asset_versions", "managed_import_receipts", "managed_asset_origins"), " ORDER BY id")
        db.migrate(self.engine)
        insert = ("INSERT INTO managed_asset_origins (version_id, person_id, owner_id, asset_id, sha1, kind, source_key, intent_id, receipt_id, receipt_state, evidence_snapshot, recorded_at) "
                  "VALUES (3, 1, 'owner-a', 'asset-a', '{sha1}', '{kind}', '{key}', {intent}, NULL, NULL, ' {{ }} ', 2.0)")
        sha = "c" * 40
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            connection.exec_driver_sql(insert.format(sha1=sha, kind="takeout", key="same-shot:7", intent=1))
        refused = (insert.format(sha1=sha, kind="takeout", key="same-shot:8", intent="NULL"),
                   insert.format(sha1=sha, kind="takeout", key="other:8", intent=1),
                   insert.format(sha1=sha, kind="takeout", key="same-shot:8", intent=99),
                   insert.format(sha1=sha, kind="phone", key="same-shot:8", intent=1),
                   insert.format(sha1=sha, kind="other", key="same-shot:8", intent=1),
                   insert.format(sha1=sha, kind="legacy", key="same-shot:8", intent=1),
                   insert.format(sha1=sha, kind="takeout", key="same-shot:7", intent=1),
                   insert.format(sha1=sha, kind="other", key="x", intent=1))
        for statement in refused:
            with self.subTest(statement=statement), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(statement)
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO managed_asset_origins (version_id, person_id, owner_id, asset_id, sha1, kind, source_key, intent_id, receipt_id, receipt_state, "
                                       "evidence_snapshot, recorded_at) VALUES (3, 1, 'owner-a', 'asset-a', '" + sha + "', 'takeout', 'x', 1, 1, 'prepared', ' { } ', 2.0)")
        with self.assertRaises(RuntimeError), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0064")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM managed_asset_origins WHERE source_key = 'same-shot:7'")
            config.attributes["connection"] = connection
            command.downgrade(config, "0064")
        with self.engine.connect() as connection:
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        with self.assertRaises(IntegrityError), self.engine.begin() as connection:
            connection.exec_driver_sql(insert.format(sha1=sha, kind="takeout", key="same-shot:7", intent=1))
        db.migrate(self.engine)

    def test_0058_same_shot_holds_keep_one_hold_per_receipt_in_their_shape_and_are_kept_on_undo(self):
        self.start_at("0055")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            seed_pixel_source_parents(connection)
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO managed_import_intents (id, person_id, owner_id, export_id, resource_manifest, created_at) VALUES (1, 1, 'owner-a', 1, ' { } ', 1.0)")
            for number in (1, 2, 3, 4):
                connection.execute(text("INSERT INTO managed_import_receipts (id, intent_id, resource_key, compound_key, source_sha1, expected_bytes, expected_metadata, updated_at) "
                                        "VALUES (:id, 1, :key, :key, :sha1, 5, ' { } ', 1.0)"), {"id": number, "key": f"takeout-entry:{number}", "sha1": "a" * 40})
            before = snapshot(connection, ("people", "exports", "managed_import_intents", "managed_import_receipts"), " ORDER BY id")
        db.migrate(self.engine)
        insert = ("INSERT INTO managed_same_shot_holds (person_id, owner_id, receipt_id, found_at, candidates, status, resolved_at, resolved_by, asset_id) "
                  "VALUES (1, {owner}, {receipt}, 1.0, '{{}}', {status}, {resolved}, NULL, {asset})")
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            connection.exec_driver_sql(insert.format(owner="'owner-a'", receipt=1, status="'pending'", resolved="NULL", asset="NULL"))
            connection.exec_driver_sql(insert.format(owner="'owner-a'", receipt=2, status="'represented'", resolved="2.0", asset="'asset-a'"))
            connection.exec_driver_sql(insert.format(owner="'owner-a'", receipt=3, status="'upload'", resolved="2.0", asset="NULL"))
        refused = (insert.format(owner="'owner-a'", receipt=1, status="'pending'", resolved="NULL", asset="NULL"),
                   insert.format(owner="'owner-a'", receipt=99, status="'pending'", resolved="NULL", asset="NULL"),
                   insert.format(owner="'owner-a'", receipt=4, status="'other'", resolved="2.0", asset="NULL"),
                   insert.format(owner="''", receipt=4, status="'upload'", resolved="2.0", asset="NULL"),
                   insert.format(owner="'owner-a'", receipt=4, status="'pending'", resolved="2.0", asset="NULL"),
                   insert.format(owner="'owner-a'", receipt=4, status="'pending'", resolved="NULL", asset="'asset-a'"),
                   insert.format(owner="'owner-a'", receipt=4, status="'upload'", resolved="NULL", asset="NULL"),
                   insert.format(owner="'owner-a'", receipt=4, status="'upload'", resolved="2.0", asset="'asset-a'"),
                   insert.format(owner="'owner-a'", receipt=4, status="'represented'", resolved="2.0", asset="''"))
        for statement in refused:
            with self.subTest(statement=statement), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql(statement)
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT receipt_id, status, resolved_at, asset_id FROM managed_same_shot_holds ORDER BY id").all(),
                             [(1, "pending", None, None), (2, "represented", 2.0, "asset-a"), (3, "upload", 2.0, None)])
        with self.assertRaises(RuntimeError), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0055")
        self.assertIn("managed_same_shot_holds", inspect(self.engine).get_table_names())
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM managed_same_shot_holds")
            config.attributes["connection"] = connection
            command.downgrade(config, "0055")
        self.assertNotIn("managed_same_shot_holds", inspect(self.engine).get_table_names())
        with self.engine.connect() as connection:
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        db.migrate(self.engine)

    def test_0055_managed_compounds_rewrites_schema_one_manifests_leaves_unknown_ones_and_can_be_undone(self):
        self.start_at("0054")
        config = db.alembic_config(self.engine)
        old_takeout = '{"compound": "single", "resource": "takeout_entry", "schema": 1}'
        old_items = '{"schema": 1, "resource": "media_item", "compound": "single"}'
        manifests = {1: old_takeout, 2: old_items, 3: ' { } ', 4: '{"compound": "single", "resource": "other", "schema": 1}', 5: 'not json'}
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            for intent_id, raw in manifests.items():
                connection.execute(text("INSERT INTO managed_import_intents (id, person_id, owner_id, export_id, kind, resource_manifest, created_at) "
                                        "VALUES (:id, 1, :owner, :export, :kind, :raw, 1.0)"),
                                   {"id": intent_id, "owner": f"owner-{intent_id}", "export": None if intent_id == 2 else 1, "kind": "backfill" if intent_id == 2 else "import", "raw": raw})
        db.migrate(self.engine)
        new_takeout = '{"compound": "members", "resource": "takeout_entry", "schema": 2}'
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(dict(connection.exec_driver_sql("SELECT id, resource_manifest FROM managed_import_intents ORDER BY id").all()),
                             manifests | {1: new_takeout, 2: '{"compound": "members", "resource": "media_item", "schema": 2}'})
            connection.exec_driver_sql("INSERT INTO managed_compounds (id, intent_id, compound_key, kind, frozen_at) VALUES (1, 1, 'takeout-live:7', 'live_photo', 1.0)")
            connection.execute(text("INSERT INTO managed_compound_members (compound_id, intent_id, resource_key, role, source_sha1, expected_bytes) "
                                    "VALUES (1, 1, 'takeout-entry:7', 'live_still', :sha1, :bytes)"), {"sha1": "a" * 40, "bytes": 5 * 1024 ** 4})
            refused = ["INSERT INTO managed_compounds (intent_id, compound_key, kind, frozen_at) VALUES (1, 'takeout-live:7', 'live_photo', 1.0)",
                       "INSERT INTO managed_compounds (intent_id, compound_key, kind, frozen_at) VALUES (1, 'takeout-live:8', 'burst', 1.0)",
                       "INSERT INTO managed_compounds (intent_id, compound_key, kind, hold, frozen_at) VALUES (1, 'takeout-live:8', 'live_photo', 'other', 1.0)",
                       "INSERT INTO managed_compounds (intent_id, compound_key, kind, hold, frozen_at, committed_at) VALUES (1, 'takeout-live:8', 'live_photo', 'unusable', 1.0, 2.0)",
                       "INSERT INTO managed_compounds (intent_id, compound_key, kind, frozen_at) VALUES (1, '', 'live_photo', 1.0)",
                       f"INSERT INTO managed_compound_members (compound_id, intent_id, resource_key, role, source_sha1, expected_bytes) VALUES (1, 1, 'takeout-entry:7', 'live_video', '{'b' * 40}', 1)",
                       f"INSERT INTO managed_compound_members (compound_id, intent_id, resource_key, role, source_sha1, expected_bytes) VALUES (1, 1, 'takeout-entry:8', 'live_still', '{'b' * 40}', 1)",
                       f"INSERT INTO managed_compound_members (compound_id, intent_id, resource_key, role, source_sha1, expected_bytes) VALUES (1, 3, 'takeout-entry:8', 'live_video', '{'b' * 40}', 1)",
                       f"INSERT INTO managed_compound_members (compound_id, intent_id, resource_key, role, source_sha1, expected_bytes) VALUES (1, 1, 'takeout-entry:8', 'single', '{'b' * 40}', 1)",
                       "INSERT INTO managed_compound_members (compound_id, intent_id, resource_key, role, source_sha1, expected_bytes) VALUES (1, 1, 'takeout-entry:8', 'live_video', 'short', 1)",
                       f"INSERT INTO managed_compound_members (compound_id, intent_id, resource_key, role, source_sha1, expected_bytes) VALUES (1, 1, 'takeout-entry:8', 'live_video', '{'b' * 40}', -1)"]
            refused.append("DELETE FROM managed_compounds WHERE id = 1")
            for statement in refused:
                with self.subTest(statement=statement), self.assertRaises(IntegrityError), connection.begin_nested():
                    connection.exec_driver_sql(statement)
            self.assertEqual(connection.exec_driver_sql("SELECT expected_bytes FROM managed_compound_members").scalar_one(), 5 * 1024 ** 4)
        with self.assertRaises(RuntimeError), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0054")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM managed_compound_members")
            connection.exec_driver_sql("DELETE FROM managed_compounds")
            config.attributes["connection"] = connection
            command.downgrade(config, "0054")
        self.assertFalse({"managed_compounds", "managed_compound_members"} & set(inspect(self.engine).get_table_names()))
        with self.engine.connect() as connection:
            self.assertEqual(dict(connection.exec_driver_sql("SELECT id, resource_manifest FROM managed_import_intents ORDER BY id").all()),
                             manifests | {1: old_takeout, 2: '{"compound": "single", "resource": "media_item", "schema": 1}'})
        db.migrate(self.engine)

    def test_0059_recovery_points_hold_each_state_in_its_shape_with_a_manifest_that_goes_with_its_point_and_keep_the_audit_on_undo(self):
        self.start_at("0055")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            before = snapshot(connection, ("people",), " ORDER BY id")
        db.migrate(self.engine)
        digest = "'" + "ab12" * 16 + "'"
        columns = "(state, opened_at, manifest_count, manifest_sha256{extra})"
        point = "INSERT INTO recovery_points " + columns + " VALUES ({state}, 10.0, {count}, {digest}{value})"
        succeeded = (", finished_at, taken_at, kept_until, scopes, tool, snapshot_ref", ", 30.0, 20.0, 99.0, 'darkroom-db,darkroom-secret,immich-db,immich-media', 'tool-1', 'snap:1'")
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            connection.exec_driver_sql(point.format(extra="", state="'open'", count=0, digest=digest, value=""))
            connection.exec_driver_sql(point.format(extra=succeeded[0], state="'succeeded'", count=2, digest=digest, value=succeeded[1]))
            connection.exec_driver_sql(point.format(extra=", finished_at, failure", state="'failed'", count=0, digest=digest, value=", 10.0, 'immich_unreachable'"))
            connection.exec_driver_sql(point.format(extra=", failure", state="'abandoned'", count=1, digest=digest, value=", 'not_finished'"))
            connection.exec_driver_sql(point.format(extra=", finished_at, taken_at, failure", state="'failed'", count=0, digest=digest, value=", 30.0, 10.0, 'reported_failed'"))
            for asset, source in (("a1", "receipt"), ("a2", "version")):
                connection.exec_driver_sql(f"INSERT INTO recovery_point_assets (recovery_point_id, owner_id, asset_id, sha1, source) VALUES (2, 'o1', '{asset}', '{'a' * 40}', '{source}')")
        refused = (point.format(extra="", state="'other'", count=0, digest=digest, value=""),
                   point.format(extra="", state="'open'", count=-1, digest=digest, value=""),
                   *(point.format(extra="", state="'open'", count=0, digest=f"'{bad}'", value="")
                     for bad in ("", "ab12", "ab12" * 16 + "0", "AB12" * 16, "ab1g" * 16, "ab12" * 15 + "ab1\n")),
                   point.format(extra=", failure", state="'open'", count=0, digest=digest, value=", 'not_finished'"),
                   point.format(extra=", finished_at", state="'open'", count=0, digest=digest, value=", 30.0"),
                   point.format(extra=", scopes", state="'open'", count=0, digest=digest, value=", 'immich-db'"),
                   point.format(extra=succeeded[0].replace(", tool, snapshot_ref", "").replace(", scopes", ""), state="'succeeded'", count=0, digest=digest,
                                value=", 30.0, 20.0, 99.0"),
                   point.format(extra=succeeded[0], state="'succeeded'", count=0, digest=digest, value=succeeded[1].replace("20.0", "5.0")),
                   point.format(extra=succeeded[0], state="'succeeded'", count=0, digest=digest, value=succeeded[1].replace("20.0", "31.0")),
                   point.format(extra=succeeded[0] + ", failure", state="'succeeded'", count=0, digest=digest, value=succeeded[1] + ", 'reported_failed'"),
                   point.format(extra="", state="'failed'", count=0, digest=digest, value=""),
                   point.format(extra="", state="'abandoned'", count=0, digest=digest, value=""),
                   point.format(extra=", failure", state="'failed'", count=0, digest=digest, value=", 'made_up'"),
                   point.format(extra=", taken_at", state="'open'", count=0, digest=digest, value=", 10.0"),
                   "INSERT INTO recovery_point_assets (recovery_point_id, owner_id, asset_id, sha1, source) VALUES (2, 'o1', 'a1', '" + "b" * 40 + "', 'version')",
                   "INSERT INTO recovery_point_assets (recovery_point_id, owner_id, asset_id, sha1, source) VALUES (2, 'o2', 'a1', '" + "b" * 40 + "', 'other')",
                   "INSERT INTO recovery_point_assets (recovery_point_id, owner_id, asset_id, sha1, source) VALUES (99, 'o2', 'a1', '" + "b" * 40 + "', 'receipt')",
                   "INSERT INTO recovery_point_assets (recovery_point_id, owner_id, asset_id, sha1, source) VALUES (2, '', 'a1', '" + "b" * 40 + "', 'receipt')",
                   "INSERT INTO recovery_point_assets (recovery_point_id, owner_id, asset_id, sha1, source) VALUES (2, 'o2', '', '" + "b" * 40 + "', 'receipt')",
                   *(f"INSERT INTO recovery_point_assets (recovery_point_id, owner_id, asset_id, sha1, source) VALUES (2, 'o2', 'a9', '{bad}', 'receipt')"
                     for bad in ("", "b" * 39, "b" * 41, "B" * 40, "g" * 40)))
        for statement in refused:
            with self.subTest(statement=statement), self.assertRaises((IntegrityError, DataError)), self.engine.begin() as connection:
                connection.exec_driver_sql(statement)
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT state, failure, taken_at FROM recovery_points ORDER BY id").all(),
                             [("open", None, None), ("succeeded", None, 20.0), ("failed", "immich_unreachable", None), ("abandoned", "not_finished", None),
                              ("failed", "reported_failed", 10.0)])
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM recovery_points WHERE id = 5")
            self.assertEqual(connection.exec_driver_sql("SELECT count(*) FROM recovery_point_assets").scalar_one(), 2)
            connection.exec_driver_sql("DELETE FROM recovery_points WHERE id = 2")
            self.assertEqual(connection.exec_driver_sql("SELECT count(*) FROM recovery_point_assets").scalar_one(), 0)
        with self.assertRaises(RuntimeError), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0055")
        self.assertIn("recovery_points", inspect(self.engine).get_table_names())
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM recovery_points")
            config.attributes["connection"] = connection
            command.downgrade(config, "0055")
        self.assertNotIn("recovery_points", inspect(self.engine).get_table_names())
        self.assertNotIn("recovery_point_assets", inspect(self.engine).get_table_names())
        with self.engine.connect() as connection:
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        db.migrate(self.engine)

    def test_0051_managed_backfill_keeps_every_intent_receipt_and_origin_as_an_import_and_can_be_undone(self):
        self.start_at("0050")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            seed_pixel_source_parents(connection)
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO managed_import_intents (id, person_id, owner_id, export_id, resource_manifest, created_at) VALUES (1, 1, 'owner-a', 1, ' { } ', -0.125)")
            connection.execute(text("INSERT INTO managed_import_receipts (id, intent_id, resource_key, compound_key, source_sha1, expected_bytes, expected_metadata, state, "
                                    "asset_id, upload_outcome, verified_sha1, verified_bytes, bytes_verified_at, metadata_evidence, metadata_verified_at, committed_at, updated_at) "
                                    "VALUES (1, 1, 'generated-resource', 'generated-group', :sha1, :bytes, ' { } ', 'committed', 'asset-a', 'created', :sha1, :bytes, 1.0, "
                                    "' { } ', 1.0, 1.0, 1.125)"), {"sha1": "a" * 40, "bytes": 5 * 1024 ** 4 + 17})
            connection.execute(text("INSERT INTO managed_asset_origins (version_id, person_id, owner_id, asset_id, sha1, kind, source_key, intent_id, receipt_id, receipt_state, "
                                    "evidence_snapshot, recorded_at) VALUES (1, 1, 'owner-a', 'asset-a', :sha1, 'takeout', 'generated-takeout', 1, 1, 'committed', ' { } ', -0.125)"),
                               {"sha1": "a" * 40})
            tables = ("people", "exports", "managed_import_intents", "managed_import_receipts", "managed_asset_versions", "managed_asset_origins", "pixel_copies")
            before = snapshot(connection, tables, " ORDER BY id")
        db.migrate(self.engine)
        with self.engine.connect() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
            self.assertEqual(connection.exec_driver_sql("SELECT kind, export_id FROM managed_import_intents").all(), [("import", 1)])
            self.assertEqual(connection.exec_driver_sql("SELECT managed_backfill FROM people ORDER BY id").scalars().all(), [None, None])
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO managed_import_intents (id, person_id, owner_id, export_id, kind, resource_manifest, created_at) "
                                       "VALUES (2, 1, 'owner-a', NULL, 'backfill', ' { } ', 2.0)")
        for kind in ("import", "other"):
            with self.subTest(kind=kind), self.assertRaises(IntegrityError), self.engine.begin() as connection:
                connection.exec_driver_sql("INSERT INTO managed_import_intents (id, person_id, owner_id, export_id, kind, resource_manifest, created_at) "
                                           f"VALUES (3, 1, 'owner-a', NULL, '{kind}', ' {{ }} ', 2.0)")
        with self.assertRaises(RuntimeError), self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0050")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM managed_import_intents WHERE kind = 'backfill'")
            config.attributes["connection"] = connection
            command.downgrade(config, "0050")
        self.assertNotIn("managed_backfill_items", inspect(self.engine).get_table_names())
        self.assertNotIn("kind", {column["name"] for column in inspect(self.engine).get_columns("managed_import_intents")})
        self.assertNotIn("managed_backfill", {column["name"] for column in inspect(self.engine).get_columns("people")})
        with self.engine.connect() as connection:
            self.assertEqual(snapshot(connection, before, " ORDER BY id"), before)
        db.migrate(self.engine)

    def test_0050_parts_start_without_a_failure_reason_only_fixed_codes_and_short_names_are_stored_and_it_can_be_undone(self):
        self.start_at("0049")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind, status) VALUES (1, 1, 'initial', 'downloading')")
            connection.exec_driver_sql("INSERT INTO export_parts (id, export_id, number, status, ingest_state, bytes, ingest_refusal) VALUES (1, 1, 1, 'done', 'failed', 5000000000, NULL)")
            connection.exec_driver_sql("INSERT INTO export_parts (id, export_id, number, status, ingest_state, ingest_refusal) VALUES (2, 1, 2, 'done', 'refused', 'not_a_zip')")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT id, ingest_state, bytes, ingest_refusal, ingest_failure, ingest_failure_type FROM export_parts ORDER BY id").all(),
                             [(1, "failed", 5000000000, None, None, None), (2, "refused", None, "not_a_zip", None, None)])
            for code in ("files", "database", "metadata", "placing", "memory", "unexpected"):
                connection.exec_driver_sql(f"UPDATE export_parts SET ingest_failure = '{code}', ingest_failure_type = '{'E' * 64}' WHERE id = 1")
            with self.assertRaises(IntegrityError), connection.begin_nested():
                connection.exec_driver_sql("UPDATE export_parts SET ingest_failure = 'Photos from 2019/IMG_1.JPG' WHERE id = 1")
            with self.assertRaises(IntegrityError), connection.begin_nested():
                connection.exec_driver_sql(f"UPDATE export_parts SET ingest_failure_type = '{'E' * 65}' WHERE id = 1")
            with self.assertRaises(IntegrityError), connection.begin_nested():
                connection.exec_driver_sql("UPDATE export_parts SET ingest_failure_type = '' WHERE id = 1")
            self.assertEqual(connection.exec_driver_sql("SELECT ingest_failure, ingest_failure_type FROM export_parts WHERE id = 1").one(), ("unexpected", "E" * 64))
            config.attributes["connection"] = connection
            command.downgrade(config, "0049")
        self.assertFalse({"ingest_failure", "ingest_failure_type"} & {column["name"] for column in inspect(self.engine).get_columns("export_parts")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT id, ingest_state, bytes, ingest_refusal FROM export_parts ORDER BY id").all(),
                             [(1, "failed", 5000000000, None), (2, "refused", None, "not_a_zip")])
        db.migrate(self.engine)

    def test_0049_person_managed_imports_starts_off_keeps_every_person_and_can_be_undone(self):
        self.start_at("0048")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, immich_user_id, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 'owner', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT slug, immich_user_id, managed_imports FROM people").all(), [("jo", "owner", None)])
            connection.exec_driver_sql("UPDATE people SET managed_imports = 'on'")
            config.attributes["connection"] = connection
            command.downgrade(config, "0048")
        self.assertNotIn("managed_imports", {column["name"] for column in inspect(self.engine).get_columns("people")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT slug, immich_user_id FROM people").all(), [("jo", "owner")])
            self.assertEqual(connection.exec_driver_sql("SELECT default_person_id FROM google_accounts").all(), [(1,)])
        db.migrate(self.engine)

    def test_0048_managed_metadata_hold_starts_empty_keeps_every_receipt_and_can_be_undone(self):
        self.start_at("0047")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO managed_import_intents (id, person_id, export_id, owner_id, resource_manifest, created_at) VALUES (1, 1, 1, 'owner', '{}', 1.0)")
            connection.exec_driver_sql("INSERT INTO managed_import_receipts (id, intent_id, resource_key, compound_key, source_sha1, expected_bytes, expected_metadata, state, updated_at, send_attempts) "
                                       f"VALUES (1, 1, 'part/still', 'part/live', '{'a' * 40}', 5000000000, '{{}}', 'prepared', 1.0, 2)")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT state, expected_bytes, send_attempts, metadata_hold FROM managed_import_receipts").all(),
                             [("prepared", 5000000000, 2, None)])
            connection.exec_driver_sql("UPDATE managed_import_receipts SET metadata_hold = 'unknown_offset'")
            config.attributes["connection"] = connection
            command.downgrade(config, "0047")
        self.assertNotIn("metadata_hold", {column["name"] for column in inspect(self.engine).get_columns("managed_import_receipts")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT state, expected_bytes, send_attempts FROM managed_import_receipts").all(), [("prepared", 5000000000, 2)])
        db.migrate(self.engine)

    def test_0047_managed_upload_lease_starts_unclaimed_keeps_every_receipt_and_can_be_undone(self):
        self.start_at("0046")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO managed_import_intents (id, person_id, export_id, owner_id, resource_manifest, created_at) VALUES (1, 1, 1, 'owner', '{}', 1.0)")
            connection.exec_driver_sql("INSERT INTO managed_import_receipts (id, intent_id, resource_key, compound_key, source_sha1, expected_bytes, expected_metadata, state, updated_at) "
                                       f"VALUES (1, 1, 'part/still', 'part/still', '{'a' * 40}', 5000000000, '{{}}', 'prepared', 1.0)")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT state, expected_bytes, send_attempts, send_lease_until FROM managed_import_receipts").all(),
                             [("prepared", 5000000000, 0, None)])
            connection.exec_driver_sql("UPDATE managed_import_receipts SET state = 'outcome_unknown', send_attempts = 2, send_lease_until = 3.0")
            config.attributes["connection"] = connection
            command.downgrade(config, "0046")
        self.assertFalse({"send_attempts", "send_lease_until"} & {column["name"] for column in inspect(self.engine).get_columns("managed_import_receipts")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT state, expected_bytes FROM managed_import_receipts").all(), [("outcome_unknown", 5000000000)])
        db.migrate(self.engine)

    def test_0046_parts_start_with_nothing_remembered_about_a_kept_proof_and_it_can_be_undone(self):
        self.start_at("0045")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind, status) VALUES (1, 1, 'initial', 'downloading')")
            connection.exec_driver_sql("INSERT INTO export_parts (id, export_id, number, status, ingest_state, bytes) VALUES (1, 1, 1, 'done', 'ingested', 5000000000)")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT ingest_state, bytes, free_state, free_kept_at, free_kept_key FROM export_parts").all(),
                             [("ingested", 5000000000, None, None, None)])
            connection.exec_driver_sql(f"UPDATE export_parts SET free_kept_at = 3.0, free_kept_key = '{'a' * 64}'")
            config.attributes["connection"] = connection
            command.downgrade(config, "0045")
        self.assertFalse({"free_kept_at", "free_kept_key"} & {column["name"] for column in inspect(self.engine).get_columns("export_parts")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT ingest_state, bytes, free_state FROM export_parts").all(), [("ingested", 5000000000, None)])
        db.migrate(self.engine)

    def test_0045_parts_start_without_a_refusal_only_the_readers_reasons_are_stored_and_it_can_be_undone(self):
        self.start_at("0044")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind, status) VALUES (1, 1, 'initial', 'downloading')")
            connection.exec_driver_sql("INSERT INTO export_parts (id, export_id, number, status, ingest_state, bytes) VALUES (1, 1, 1, 'done', 'refused', 5000000000)")
            connection.exec_driver_sql("INSERT INTO export_parts (id, export_id, number, status, ingest_state) VALUES (2, 1, 2, 'done', 'ingested')")
            connection.exec_driver_sql("INSERT INTO takeout_entries (id, export_id, part_number, name, kind, bytes, crc32, outcome, listed_at) "
                                       "VALUES (1, 1, 2, 'a.jpg', 'media', 3, 7, 'placed', 2.0)")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT id, ingest_state, bytes, ingest_refusal FROM export_parts ORDER BY id").all(),
                             [(1, "refused", 5000000000, None), (2, "ingested", None, None)])
            self.assertEqual(connection.exec_driver_sql("SELECT name, outcome FROM takeout_entries").all(), [("a.jpg", "placed")])
            for reason in ("missing", "zip_bomb", "listing_differs", "bytes_differ"):
                connection.exec_driver_sql(f"UPDATE export_parts SET ingest_refusal = '{reason}' WHERE id = 1")
            with self.assertRaises(IntegrityError), connection.begin_nested():
                connection.exec_driver_sql("UPDATE export_parts SET ingest_refusal = 'Photos from 2019/IMG_1.JPG' WHERE id = 1")
            self.assertEqual(connection.exec_driver_sql("SELECT ingest_refusal FROM export_parts WHERE id = 1").scalar_one(), "bytes_differ")
            config.attributes["connection"] = connection
            command.downgrade(config, "0044")
        self.assertNotIn("ingest_refusal", {column["name"] for column in inspect(self.engine).get_columns("export_parts")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT id, ingest_state, bytes FROM export_parts ORDER BY id").all(), [(1, "refused", 5000000000), (2, "ingested", None)])
            self.assertEqual(connection.exec_driver_sql("SELECT name, outcome FROM takeout_entries").all(), [("a.jpg", "placed")])
        db.migrate(self.engine)

    def test_0044_parts_and_held_copies_start_unfreed_and_the_journal_can_be_undone(self):
        self.start_at("0043")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind, status) VALUES (1, 1, 'initial', 'downloading')")
            connection.exec_driver_sql("INSERT INTO export_parts (id, export_id, number, status, ingest_state, bytes) VALUES (1, 1, 1, 'done', 'ingested', 5000000000)")
            connection.exec_driver_sql("INSERT INTO takeout_entries (id, export_id, part_number, name, kind, bytes, crc32, outcome, held_path, listed_at) "
                                       "VALUES (1, 1, 1, 'a.jpg', 'media', 3, 4294967295, 'waiting_export', '_inbox/jo/held/export-1/1.jpg', 2.0)")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT ingest_state, bytes, free_state, free_started_at, freed_at, bytes_freed FROM export_parts").all(),
                             [("ingested", 5000000000, None, None, None, None)])
            self.assertEqual(connection.exec_driver_sql("SELECT outcome, held_path, held_state, held_freed_at FROM takeout_entries").all(),
                             [("waiting_export", "_inbox/jo/held/export-1/1.jpg", None, None)])
            connection.exec_driver_sql("UPDATE export_parts SET free_state = 'freed', freed_at = 3.0, bytes_freed = 5000000000")
            self.assertEqual(connection.exec_driver_sql("SELECT bytes_freed FROM export_parts").scalar_one(), 5000000000)
            connection.exec_driver_sql("UPDATE takeout_entries SET held_state = 'freeing'")
            config.attributes["connection"] = connection
            command.downgrade(config, "0043")
        self.assertFalse({"free_state", "free_started_at", "freed_at", "bytes_freed"} & {column["name"] for column in inspect(self.engine).get_columns("export_parts")})
        self.assertFalse({"held_state", "held_freed_at"} & {column["name"] for column in inspect(self.engine).get_columns("takeout_entries")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT ingest_state, bytes FROM export_parts").all(), [("ingested", 5000000000)])
            self.assertEqual(connection.exec_driver_sql("SELECT outcome, held_path FROM takeout_entries").all(), [("waiting_export", "_inbox/jo/held/export-1/1.jpg")])
        db.migrate(self.engine)

    def test_0040_held_reviews_start_without_a_borrowed_sidecar_and_it_can_be_undone(self):
        self.start_at("0039")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO dedupe_decisions (id, export_id, account_id, person_id, tier, reason, decided_by, decided_at) VALUES (1, 1, 1, 1, 3, 'close', 'auto', 2.0)")
            connection.exec_driver_sql("INSERT INTO review_items (id, decision_id, status, hold_path) VALUES (1, 1, 'pending', 'h')")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT id, status, hold_path, sidecar_from_still FROM review_items").all(), [(1, "pending", "h", False)])
            config.attributes["connection"] = connection
            command.downgrade(config, "0039")
        self.assertNotIn("sidecar_from_still", {column["name"] for column in inspect(self.engine).get_columns("review_items")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT id, status, hold_path FROM review_items").all(), [(1, "pending", "h")])
        db.migrate(self.engine)

    def test_migrating_twice_changes_nothing(self):
        self.start_at(self.head)
        db.migrate(self.engine)
        self.assertIn("people", inspect(self.engine).get_table_names())


    def test_0006_pixel_last_sync_keeps_old_pixels_with_no_sync_and_can_be_undone(self):
        self.start_at("0005")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO pixels (id, name, google_account_id, created) VALUES (1, 'Pixel', 1, 1.0)")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertIsNone(connection.exec_driver_sql("SELECT last_sync FROM pixels").scalar_one())
            connection.exec_driver_sql("UPDATE pixels SET last_sync = 123.5")
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0005")
        self.assertNotIn("last_sync", {column["name"] for column in inspect(self.engine).get_columns("pixels")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT name FROM pixels").scalars().all(), ["Pixel"])

    def test_0007_device_sub_leaves_old_devices_unbound_and_can_be_undone(self):
        self.start_at("0006")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO devices (id, person_id, name, token_hash, created) VALUES (1, 1, 'iPhone', 'h', 1.0)")
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0023")
        with self.engine.begin() as connection:
            self.assertIsNone(connection.exec_driver_sql("SELECT sub FROM devices").scalar_one())
            connection.exec_driver_sql("UPDATE devices SET sub = 'user-1'")
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0006")
        self.assertNotIn("sub", {column["name"] for column in inspect(self.engine).get_columns("devices")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT name FROM devices").scalars().all(), ["iPhone"])

    def test_0008_review_sidecar_keeps_old_reviews_without_one_and_can_be_undone(self):
        self.start_at("0007")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO dedupe_decisions (id, export_id, account_id, source_path, person_id, tier, reason, decided_by, decided_at) "
                                       "VALUES (1, 1, 1, 'Takeout/a.jpg', 1, 4, 'close', 'auto', 1.0)")
            connection.exec_driver_sql("INSERT INTO review_items (id, decision_id, status) VALUES (1, 1, 'pending')")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT sidecar_json, hold_sha1 FROM review_items").one(), (None, None))
            connection.exec_driver_sql("""UPDATE review_items SET sidecar_json = '{"title": "a.jpg"}', hold_sha1 = 'abc'""")
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0007")
        self.assertFalse({"sidecar_json", "hold_sha1"} & {column["name"] for column in inspect(self.engine).get_columns("review_items")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT status FROM review_items").scalars().all(), ["pending"])

    def test_0009_device_eligibility_checked_leaves_old_devices_unchecked_and_can_be_undone(self):
        self.start_at("0008")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO devices (id, person_id, name, token_hash, created, cleanup_enabled) VALUES (1, 1, 'iPhone', 'h', 1.0, FALSE)")
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0023")
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT eligibility_checked_at, cleanup_enabled FROM devices").one(), (None, 0))
            connection.exec_driver_sql("UPDATE devices SET eligibility_checked_at = 12.5")
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0008")
        self.assertNotIn("eligibility_checked_at", {column["name"] for column in inspect(self.engine).get_columns("devices")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT name FROM devices").scalars().all(), ["iPhone"])

    def test_0010_media_dhash_leaves_old_items_without_one_and_can_be_undone(self):
        self.start_at("0009")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO media_items (id, person_id, source, path, sha1, bytes, phash, indexed_at) VALUES (1, 1, 'phone', 'jo/a.jpg', 'abc', 5, 'f0f0f0f0f0f0f0f0', 1.0)")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT phash, dhash FROM media_items").one(), ("f0f0f0f0f0f0f0f0", None))
            connection.exec_driver_sql("UPDATE media_items SET dhash = '0f0f0f0f0f0f0f0f'")
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0009")
        self.assertNotIn("dhash", {column["name"] for column in inspect(self.engine).get_columns("media_items")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT phash FROM media_items").scalars().all(), ["f0f0f0f0f0f0f0f0"])

    def test_0011_export_downloads_starts_old_exports_at_no_tries_and_can_be_undone_without_losing_parts(self):
        self.start_at("0010")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind, status) VALUES (1, 1, 'initial', 'announced')")
            connection.exec_driver_sql("INSERT INTO export_parts (export_id, number, bytes, downloads_used) VALUES (1, 1, 100, 2)")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT download_tries FROM exports").one(), (0,))
            self.assertEqual(connection.exec_driver_sql("SELECT bytes_done, downloads_used FROM export_parts").one(), (None, 2))
            connection.exec_driver_sql("UPDATE export_parts SET bytes_done = 40")
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0010")
        self.assertNotIn("download_tries", {column["name"] for column in inspect(self.engine).get_columns("exports")})
        self.assertNotIn("bytes_done", {column["name"] for column in inspect(self.engine).get_columns("export_parts")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT number, bytes, downloads_used FROM export_parts").one(), (1, 100, 2))

    def test_0013_export_owner_leaves_old_exports_without_one_and_can_be_undone_without_losing_exports(self):
        self.start_at("0012")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind, status) VALUES (1, 1, 'initial', 'downloaded')")
            connection.exec_driver_sql("INSERT INTO export_parts (export_id, number, bytes) VALUES (1, 1, 100)")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT owner_person_id, status FROM exports").one(), (None, "downloaded"))
            connection.exec_driver_sql("UPDATE exports SET owner_person_id = 1")
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0012")
        self.assertNotIn("owner_person_id", {column["name"] for column in inspect(self.engine).get_columns("exports")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT status FROM exports").scalars().all(), ["downloaded"])
            self.assertEqual(connection.exec_driver_sql("SELECT number FROM export_parts").scalars().all(), [1])


    def pixels_sequence(self):
        with self.engine.connect() as connection:
            return connection.exec_driver_sql("SELECT seq FROM sqlite_sequence WHERE name = 'pixels'").scalars().all()

    def test_0022_pixel_ids_never_reused_on_a_database_with_no_pixels_keeps_one_sequence_row(self):
        self.start_at("0021")
        db.migrate(self.engine)
        self.assertEqual(self.pixels_sequence(), [0])

    def pixels_schema(self):
        with self.engine.connect() as connection:
            return connection.exec_driver_sql("SELECT sql FROM sqlite_master WHERE name = 'pixels'").scalar_one()

    def test_0022_pixel_ids_never_reused_keeps_every_pixels_people_and_copies_and_can_be_undone(self):
        self.start_at("0021")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO pixels (id, name, google_account_id, created) VALUES (1, 'One', 1, 1.0), (2, 'Two', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO pixel_people (pixel_id, person_id) VALUES (1, 1), (2, 1)")
            connection.exec_driver_sql("INSERT INTO media_items (id, person_id, source, path, sha1, bytes, indexed_at) VALUES (1, 1, 'phone', 'jo/originals/a.jpg', 'ab', 3, 1.0)")
            connection.exec_driver_sql("INSERT INTO pixel_copies (id, pixel_id, item_id, person_id, state, name, bytes, sha1, queued_at, placed_at, always_send, seen_again_at) "
                                       "VALUES (7, 2, 1, 1, 'placed', 'a.jpg', 3, 'ab', 2.0, 3.0, 1, 4.0), (9, 1, 1, 1, 'queued', NULL, 3, 'ab', 2.0, NULL, 0, NULL)")
            connection.exec_driver_sql("INSERT INTO events (time, type, subject) VALUES (1.0, 'pixel_created', '3'), (2.0, 'pixel_deleted', '3'), (3.0, 'import', '40')")
        self.assertNotIn("AUTOINCREMENT", self.pixels_schema())
        kept = ("SELECT id, pixel_id, item_id, person_id, state, name, bytes, sha1, queued_at, placed_at, pruned_at, requeued, always_send, seen_again_at "
                "FROM pixel_copies ORDER BY id")
        with self.engine.connect() as connection:
            copies = connection.exec_driver_sql(kept).all()
        db.migrate(self.engine)
        self.assertIn("AUTOINCREMENT", self.pixels_schema())
        self.assertEqual(self.pixels_sequence(), [3])
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT id, name, google_account_id FROM pixels ORDER BY id").all(), [(1, "One", 1), (2, "Two", 1)])
            self.assertEqual(connection.exec_driver_sql("SELECT pixel_id, person_id FROM pixel_people ORDER BY pixel_id").all(), [(1, 1), (2, 1)])
            self.assertEqual(connection.exec_driver_sql(kept).all(), copies)
            self.assertEqual(connection.exec_driver_sql("SELECT name FROM sqlite_master WHERE name LIKE '_kept_%'").all(), [])
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            connection.exec_driver_sql("DELETE FROM pixels WHERE id = 2")
            self.assertEqual(connection.exec_driver_sql("SELECT COUNT(*) FROM pixel_copies WHERE pixel_id = 2").scalar_one(), 0)
            connection.exec_driver_sql("INSERT INTO pixels (name, google_account_id, created) VALUES ('New', 1, 5.0)")
            self.assertEqual(connection.exec_driver_sql("SELECT id FROM pixels WHERE name = 'New'").scalar_one(), 4)
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0021")
        self.assertNotIn("AUTOINCREMENT", self.pixels_schema())
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT id, name FROM pixels ORDER BY id").all(), [(1, "One"), (4, "New")])
            self.assertEqual(connection.exec_driver_sql(kept).all(), copies[1:])
            self.assertEqual(connection.exec_driver_sql("SELECT pixel_id, person_id FROM pixel_people").all(), [(1, 1)])

    def test_0022_pixel_ids_never_reused_starts_after_the_highest_pixel_when_none_was_deleted(self):
        self.start_at("0021")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO pixels (id, name, google_account_id, created) VALUES (5, 'Five', 1, 1.0)")
        db.migrate(self.engine)
        self.assertEqual(self.pixels_sequence(), [5])
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DELETE FROM pixels")
            connection.exec_driver_sql("INSERT INTO pixels (name, google_account_id, created) VALUES ('New', 1, 5.0)")
            self.assertEqual(connection.exec_driver_sql("SELECT id FROM pixels").scalar_one(), 6)

    def test_0025_drop_iphone_tables_removes_the_device_tables_and_columns_keeps_the_rest_and_can_be_undone(self):
        self.start_at("0024")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO devices (id, person_id, name, token_hash, created, push_token_sealed, push_token_digest) VALUES (1, 1, 'iPhone', 'h', 1.0, 'enc:v1:x', 'd')")
            connection.exec_driver_sql("INSERT INTO phone_assets (id, device_id, photokit_id, created, eligible_at) VALUES (1, 1, 'p', 1.0, 2.0)")
            connection.exec_driver_sql("INSERT INTO phone_resources (asset_id, kind, sha1, bytes, filename) VALUES (1, 'photo', 'a', 1, 'a.jpg')")
            connection.exec_driver_sql("INSERT INTO alerts (key, kind, subject, message, opened, sent_count, push_due, pushed_devices) VALUES ('k', 'failure', 's', 'm', 1.0, 1, 2.0, '[1]')")
            connection.exec_driver_sql("INSERT INTO auth_pending (state, nonce, verifier, kind, created) VALUES ('web', 'n', 'v', 'web', 1.0)")
            connection.exec_driver_sql("INSERT INTO auth_pending (state, nonce, verifier, kind, device_name, client_state, created) VALUES ('dev', 'n', 'v', 'device', 'iPhone', 'c', 1.0)")
        db.migrate(self.engine)
        tables = set(inspect(self.engine).get_table_names())
        self.assertFalse({"devices", "phone_assets", "phone_resources"} & tables)
        self.assertEqual({"push_due"}, {"push_due", "pushed_devices"} & {column["name"] for column in inspect(self.engine).get_columns("alerts")})
        self.assertFalse({"device_name", "client_state"} & {column["name"] for column in inspect(self.engine).get_columns("auth_pending")})
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT key, sent_count, push_due FROM alerts").all(), [("k", 1, 2.0)])
            self.assertEqual(connection.exec_driver_sql("SELECT state, kind FROM auth_pending").all(), [("web", "web")])
            self.assertEqual(connection.exec_driver_sql("SELECT slug FROM people").all(), [("jo",)])
            with self.assertRaises(IntegrityError):
                connection.exec_driver_sql("INSERT INTO auth_pending (state, nonce, verifier, kind, created) VALUES ('d2', 'n', 'v', 'device', 1.0)")
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            config.attributes["connection"] = connection
            command.downgrade(config, "0024")
        tables = set(inspect(self.engine).get_table_names())
        self.assertTrue({"devices", "phone_assets", "phone_resources"} <= tables)
        self.assertTrue({"push_due", "pushed_devices"} <= {column["name"] for column in inspect(self.engine).get_columns("alerts")})
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT count(*) FROM devices").scalar(), 0)
            connection.exec_driver_sql("INSERT INTO auth_pending (state, nonce, verifier, kind, device_name, created) VALUES ('d3', 'n', 'v', 'device', 'iPhone', 1.0)")

    def test_0025_drop_iphone_tables_upgrades_an_empty_database(self):
        self.start_at("0024")
        db.migrate(self.engine)
        self.assertFalse({"devices", "phone_assets", "phone_resources"} & set(inspect(self.engine).get_table_names()))

    def test_0023_immich_assets_adds_an_empty_table_and_the_window_column_and_can_be_undone(self):
        self.start_at("0022")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT immich_reconciled_until FROM people").all(), [(None,)])
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            config.attributes["connection"] = connection
            command.downgrade(config, "0022")
        self.assertNotIn("immich_assets", inspect(self.engine).get_table_names())
        self.assertNotIn("immich_reconciled_until", {column["name"] for column in inspect(self.engine).get_columns("people")})

    def test_0024_duplicate_removals_adds_an_empty_table_and_can_be_undone(self):
        self.start_at("0023")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT count(*) FROM duplicate_removals").scalar(), 0)
            with self.assertRaises(IntegrityError), connection.begin_nested():
                connection.exec_driver_sql("INSERT INTO duplicate_removals (person_id, kept_path, kept_sha1, removed_path, removed_sha1, removed_source, rule, tier, state, created_at) "
                                           "VALUES (1, 'k', 'a', 'r', 'b', 'takeout', 'identical', 1, 'gone', 1.0)")
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            config.attributes["connection"] = connection
            command.downgrade(config, "0023")
        self.assertNotIn("duplicate_removals", inspect(self.engine).get_table_names())

    def test_0021_pixel_copy_seen_again_leaves_existing_copies_unseen_and_can_be_undone(self):
        self.start_at("0020")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO pixels (id, name, google_account_id, created) VALUES (1, 'Pixel', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO media_items (id, person_id, source, path, sha1, bytes, indexed_at) VALUES (1, 1, 'phone', 'jo/originals/a.jpg', 'ab', 3, 1.0)")
            connection.exec_driver_sql("INSERT INTO pixel_copies (pixel_id, item_id, person_id, state, bytes, sha1, queued_at, placed_at, always_send) VALUES (1, 1, 1, 'placed', 3, 'ab', 2.0, 3.0, TRUE)")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT state, placed_at, seen_again_at FROM pixel_copies").all(), [("placed", 3.0, None)])
            connection.exec_driver_sql("UPDATE pixel_copies SET seen_again_at = 4.0")
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0020")
        self.assertNotIn("seen_again_at", {column["name"] for column in inspect(self.engine).get_columns("pixel_copies")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT state, placed_at FROM pixel_copies").all(), [("placed", 3.0)])

    def test_0020_pixel_copies_adds_an_empty_queue_and_can_be_undone(self):
        self.start_at("0019")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO pixels (id, name, google_account_id, created) VALUES (1, 'Pixel', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO media_items (id, person_id, source, path, sha1, bytes, indexed_at) VALUES (1, 1, 'phone', 'jo/originals/a.jpg', 'ab', 3, 1.0)")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT COUNT(*) FROM pixel_copies").scalar_one(), 0)
            connection.exec_driver_sql("INSERT INTO pixel_copies (pixel_id, item_id, person_id, bytes, sha1, queued_at) VALUES (1, 1, 1, 3, 'ab', 2.0)")
            self.assertEqual(connection.exec_driver_sql("SELECT state, requeued, always_send FROM pixel_copies").all(), [("queued", 0, 0)])
            with self.assertRaises(IntegrityError), connection.begin_nested():
                connection.exec_driver_sql("INSERT INTO pixel_copies (pixel_id, item_id, person_id, bytes, sha1, queued_at) VALUES (1, 1, 1, 3, 'ab', 2.0)")
            with self.assertRaises(IntegrityError), connection.begin_nested():
                connection.exec_driver_sql("UPDATE pixel_copies SET state = 'gone'")
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0019")
        self.assertNotIn("pixel_copies", inspect(self.engine).get_table_names())
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT path FROM media_items").all(), [("jo/originals/a.jpg",)])

    def test_0019_legacy_import_adds_a_folder_per_person_and_a_table_of_files_and_can_be_undone(self):
        self.start_at("0018")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT slug, legacy_path FROM people").all(), [("jo", None)])
            connection.exec_driver_sql("INSERT INTO legacy_files (person_id, path, bytes, mtime, sha1, status, tier, seen_at) VALUES (1, 'a.jpg', 3, 1.0, 'x', 'unmatched', 5, 2.0)")
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0018")
        self.assertNotIn("legacy_files", inspect(self.engine).get_table_names())
        self.assertNotIn("legacy_path", {column["name"] for column in inspect(self.engine).get_columns("people")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT slug FROM people").all(), [("jo",)])

    def test_0036_import_run_left_out_counts_nothing_left_out_for_old_runs_and_can_be_undone(self):
        self.start_at("0035")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO import_runs (export_id, started, added, failed, repeated) VALUES (1, 2.0, 3, 1, 2)")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT added, failed, repeated, not_imported, orphan_sidecars, unpaired_media FROM import_runs").all(),
                             [(3, 1, 2, None, None, None)])
            connection.exec_driver_sql("UPDATE import_runs SET not_imported = '{\".txt\": 1}', orphan_sidecars = 4, unpaired_media = 5")
            self.assertEqual(connection.exec_driver_sql("SELECT not_imported, orphan_sidecars, unpaired_media FROM import_runs").all(), [('{".txt": 1}', 4, 5)])
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0035")
        self.assertTrue({"not_imported", "orphan_sidecars", "unpaired_media"}.isdisjoint(column["name"] for column in inspect(self.engine).get_columns("import_runs")))
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT added, failed, repeated FROM import_runs").all(), [(3, 1, 2)])
        db.migrate(self.engine)

    def test_0018_import_run_repeated_counts_no_repeat_for_old_runs_and_can_be_undone(self):
        self.start_at("0017")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
            connection.exec_driver_sql("INSERT INTO import_runs (export_id, started, added, failed) VALUES (1, 2.0, 3, 1)")
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT added, failed, repeated FROM import_runs").all(), [(3, 1, 0)])
            connection.exec_driver_sql("UPDATE import_runs SET repeated = 4")
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0017")
        self.assertNotIn("repeated", {column["name"] for column in inspect(self.engine).get_columns("import_runs")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT added, failed FROM import_runs").all(), [(3, 1)])

    def test_0017_auth_pending_client_state_leaves_old_sign_ins_without_one_and_can_be_undone(self):
        self.start_at("0016")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO auth_pending (state, nonce, verifier, kind, device_name, created) VALUES ('s', 'n', 'v', 'device', 'iPhone', 1.0)")
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0023")
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT state, client_state FROM auth_pending").all(), [("s", None)])
            connection.exec_driver_sql("UPDATE auth_pending SET client_state = 'abc'")
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0016")
        self.assertNotIn("client_state", {column["name"] for column in inspect(self.engine).get_columns("auth_pending")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT state, device_name FROM auth_pending").all(), [("s", "iPhone")])

    def test_0016_device_wake_pushed_leaves_old_devices_unwoken_and_can_be_undone(self):
        self.start_at("0015")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO devices (id, person_id, name, token_hash, created, last_checkin) VALUES (1, 1, 'iPhone', 'h', 1.0, 5.0)")
            connection.exec_driver_sql("INSERT INTO phone_assets (device_id, photokit_id, created) VALUES (1, 'A', 1.0)")
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0023")
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT last_checkin, wake_pushed_at FROM devices").all(), [(5.0, None)])
            connection.exec_driver_sql("UPDATE devices SET wake_pushed_at = 6.5")
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0015")
        self.assertNotIn("wake_pushed_at", {column["name"] for column in inspect(self.engine).get_columns("devices")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT last_checkin FROM devices").all(), [(5.0,)])
            self.assertEqual(connection.exec_driver_sql("SELECT photokit_id FROM phone_assets").scalars().all(), ["A"])

    def test_0015_alert_pushed_devices_leaves_old_alerts_without_a_record_and_can_be_undone(self):
        self.start_at("0014")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO alerts (key, kind, subject, message, opened, sent_count, push_due) VALUES ('k', 'failure', 's', 'm', 1.0, 1, 2.0)")
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0023")
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT key, push_due, pushed_devices FROM alerts").all(), [("k", 2.0, None)])
            connection.exec_driver_sql("UPDATE alerts SET pushed_devices = '{}'")
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0014")
        self.assertNotIn("pushed_devices", {column["name"] for column in inspect(self.engine).get_columns("alerts")})
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT key, push_due FROM alerts").all(), [("k", 2.0)])

    def test_0014_alert_recipients_finds_whom_old_alerts_concern_and_can_be_undone_without_losing_alerts(self):
        self.start_at("0013")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (2, 'a@x.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind, status) VALUES (3, 2, 'initial', 'downloaded')")
            connection.exec_driver_sql("INSERT INTO browser_jobs (id, account_id, kind, status, created) VALUES (4, 2, 'export_status', 'failed', 1.0)")
            for key, kind, subject in [("sign-in:2", "sign_in_needed", "a@x.test"), ("unmatched:1", "originals_unmatched", "jo"),
                                       ("immich:failed:3:1", "failure", "jo"), ("expiring:3", "export_expiring", "export 3"),
                                       ("browser:failed:4", "failure", "4"), ("other", "failure", "nobody")]:
                connection.execute(text("INSERT INTO alerts (key, kind, subject, message, opened, sent_count) VALUES (:key, :kind, :subject, 'm', 1.0, 1)"),
                                   {"key": key, "kind": kind, "subject": subject})
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0023")
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT key, person_id, account_id, push_due FROM alerts ORDER BY id").all(),
                             [("sign-in:2", None, 2, None), ("unmatched:1", 1, None, None), ("immich:failed:3:1", 1, None, None),
                              ("expiring:3", None, 2, None), ("browser:failed:4", None, 2, None), ("other", None, None, None)])
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0013")
        self.assertFalse({"person_id", "account_id", "push_due"} & {column["name"] for column in inspect(self.engine).get_columns("alerts")})
        with self.engine.connect() as connection:
            self.assertEqual(len(connection.exec_driver_sql("SELECT key FROM alerts").all()), 6)

    def test_0012_device_push_tokens_leaves_old_devices_without_a_token_and_can_be_undone(self):
        self.start_at("0011")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO devices (id, person_id, name, token_hash, created, cleanup_enabled) VALUES (1, 1, 'iPhone', 'h', 1.0, TRUE)")
            connection.exec_driver_sql("INSERT INTO devices (id, person_id, name, token_hash, created, cleanup_enabled) VALUES (2, 1, 'Old', 'h2', 1.0, FALSE)")
            connection.exec_driver_sql("INSERT INTO phone_assets (device_id, photokit_id, created) VALUES (1, 'A', 1.0)")
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "0023")
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT push_token_sealed, push_token_digest, push_token_at, cleanup_enabled FROM devices WHERE id = 1").one(),
                             (None, None, None, 1))
            connection.exec_driver_sql("UPDATE devices SET push_token_sealed = 'enc:v1:x', push_token_digest = 'd', push_token_at = 2.5 WHERE id = 1")
            with self.assertRaises(IntegrityError):
                connection.exec_driver_sql("UPDATE devices SET push_token_digest = 'd' WHERE id = 2")
        with self.engine.begin() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar(), "0023")
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0011")
        columns = {column["name"] for column in inspect(self.engine).get_columns("devices")}
        self.assertFalse({"push_token_sealed", "push_token_digest", "push_token_at"} & columns)
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT name, cleanup_enabled FROM devices ORDER BY id").all(), [("iPhone", 1), ("Old", 0)])
            self.assertEqual(connection.exec_driver_sql("SELECT photokit_id FROM phone_assets").scalars().all(), ["A"])

    def test_0099_pixel_transport_rows_gain_empty_remote_state_columns_and_keep_everything_else(self):
        self.start_at("0098")
        config = db.alembic_config(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
            connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'jo@example.test', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO pixels (id, name, google_account_id, created) VALUES (1, 'Pixel', 1, 1.0)")
            connection.exec_driver_sql("INSERT INTO pixel_transport (pixel_id, completion, error, updated) VALUES (1, 99.5, 'held', 2.0)")
            shape = [column["name"] for column in inspect(connection).get_columns("pixel_transport")]
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
            self.assertEqual(connection.exec_driver_sql("SELECT completion, error, remote_state, need_items, need_bytes FROM pixel_transport").all(), [(99.5, "held", None, None, None)])
            connection.exec_driver_sql("UPDATE pixel_transport SET remote_state = 'valid', need_items = 3, need_bytes = 5000000000")
            self.assertEqual(connection.exec_driver_sql("SELECT remote_state, need_items, need_bytes FROM pixel_transport").all(), [("valid", 3, 5000000000)])
        with self.engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0098")
            self.assertEqual([column["name"] for column in inspect(connection).get_columns("pixel_transport")], shape)
            self.assertEqual(connection.exec_driver_sql("SELECT completion, error FROM pixel_transport").all(), [(99.5, "held")])
        db.migrate(self.engine)
        with self.engine.begin() as connection:
            self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])


def functions_outside_any_class(node):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
            yield child.name
        elif not isinstance(child, ast.ClassDef):
            yield from functions_outside_any_class(child)


class TestsThatRunTests(unittest.TestCase):
    def test_every_test_function_is_in_a_class_so_unittest_finds_it(self):
        for path in sorted(Path(__file__).parent.rglob("*.py")):
            with self.subTest(path.name):
                self.assertEqual([name for name in functions_outside_any_class(ast.parse(path.read_text())) if name.startswith("test_")], [])


if on_postgres():

    class PostgresMigrationTests(MigrationTests):
        @classmethod
        def setUpClass(cls):
            share_scripts(cls)
            chain = Scaffold()
            cls.addClassCleanup(chain.doCleanups)
            engine = db.make_engine(own_database_url(chain))
            cls.templates = {}
            for revision in each_revision(engine):
                cls.templates[revision] = database_template(cls.addClassCleanup, engine)
                cls.head = revision
            engine.dispose()

        def start_at(self, revision):
            self.engine = own_database_from(self, self.templates[revision])

        def setUp(self):
            self.engine = db.make_engine(own_database_url(self))
            self.addCleanup(self.engine.dispose)

        def pixels_sequence(self):
            with self.engine.connect() as connection:
                return connection.exec_driver_sql("SELECT COALESCE(pg_sequence_last_value('pixels_id_seq'), 0)").scalars().all()

        def test_0022_pixel_ids_never_reused_keeps_every_pixels_people_and_copies_and_can_be_undone(self):
            self.start_at("0021")
            config = db.alembic_config(self.engine)
            with self.engine.begin() as connection:
                connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
                connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
                connection.exec_driver_sql("INSERT INTO pixels (id, name, google_account_id, created) VALUES (1, 'One', 1, 1.0), (2, 'Two', 1, 1.0)")
                connection.exec_driver_sql("INSERT INTO pixel_people (pixel_id, person_id) VALUES (1, 1), (2, 1)")
                connection.exec_driver_sql("INSERT INTO media_items (id, person_id, source, path, sha1, bytes, indexed_at) VALUES (1, 1, 'phone', 'jo/originals/a.jpg', 'ab', 3, 1.0)")
                connection.exec_driver_sql("INSERT INTO pixel_copies (id, pixel_id, item_id, person_id, state, name, bytes, sha1, queued_at, placed_at, always_send, seen_again_at) "
                                           "VALUES (7, 2, 1, 1, 'placed', 'a.jpg', 3, 'ab', 2.0, 3.0, true, 4.0), (9, 1, 1, 1, 'queued', NULL, 3, 'ab', 2.0, NULL, false, NULL)")
                connection.exec_driver_sql("INSERT INTO events (time, type, subject) VALUES (1.0, 'pixel_created', '3'), (2.0, 'pixel_deleted', '3'), (3.0, 'import', '40')")
            kept = ("SELECT id, pixel_id, item_id, person_id, state, name, bytes, sha1, queued_at, placed_at, pruned_at, requeued, always_send, seen_again_at "
                    "FROM pixel_copies ORDER BY id")
            with self.engine.connect() as connection:
                copies = connection.exec_driver_sql(kept).all()
            db.migrate(self.engine)
            self.assertEqual(self.pixels_sequence(), [3])
            with self.engine.begin() as connection:
                self.assertEqual(connection.exec_driver_sql("SELECT id, name, google_account_id FROM pixels ORDER BY id").all(), [(1, "One", 1), (2, "Two", 1)])
                self.assertEqual(connection.exec_driver_sql("SELECT pixel_id, person_id FROM pixel_people ORDER BY pixel_id").all(), [(1, 1), (2, 1)])
                self.assertEqual(connection.exec_driver_sql(kept).all(), copies)
                self.assertEqual(compare_metadata(MigrationContext.configure(connection), metadata), [])
                connection.exec_driver_sql("DELETE FROM pixels WHERE id = 2")
                self.assertEqual(connection.exec_driver_sql("SELECT COUNT(*) FROM pixel_copies WHERE pixel_id = 2").scalar_one(), 0)
                connection.exec_driver_sql("INSERT INTO pixels (name, google_account_id, created) VALUES ('New', 1, 5.0)")
                self.assertEqual(connection.exec_driver_sql("SELECT id FROM pixels WHERE name = 'New'").scalar_one(), 4)
            with self.engine.begin() as connection:
                config.attributes["connection"] = connection
                command.downgrade(config, "0021")
            with self.engine.connect() as connection:
                self.assertEqual(connection.exec_driver_sql("SELECT id, name FROM pixels ORDER BY id").all(), [(1, "One"), (4, "New")])
                self.assertEqual(connection.exec_driver_sql(kept).all(), copies[1:])
                self.assertEqual(connection.exec_driver_sql("SELECT pixel_id, person_id FROM pixel_people").all(), [(1, 1)])

        def test_the_deleted_pixel_of_a_database_with_no_pixel_left_is_not_reused_after_migrating(self):
            self.start_at("0021")
            with self.engine.begin() as connection:
                connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
                connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
                connection.exec_driver_sql("INSERT INTO events (time, type, subject) VALUES (1.0, 'pixel_created', '7'), (2.0, 'pixel_deleted', '7')")
            db.migrate(self.engine)
            with self.engine.begin() as connection:
                connection.exec_driver_sql("INSERT INTO pixels (name, google_account_id, created) VALUES ('New', 1, 5.0)")
                self.assertEqual(connection.exec_driver_sql("SELECT id FROM pixels").scalar_one(), 8)

        def test_byte_counts_above_two_gibibytes_fit_after_migrating(self):
            self.start_at(self.head)
            big = 5 * 1024**3
            with self.engine.begin() as connection:
                connection.exec_driver_sql("INSERT INTO people (id, name, slug, originals_path, google_only_path, created) VALUES (1, 'Jo', 'jo', 'o', 'g', 1.0)")
                connection.exec_driver_sql("INSERT INTO google_accounts (id, email, default_person_id, created) VALUES (1, 'a@x.test', 1, 1.0)")
                connection.exec_driver_sql("INSERT INTO exports (id, account_id, kind) VALUES (1, 1, 'manual')")
                connection.exec_driver_sql(f"INSERT INTO export_parts (export_id, number, bytes, bytes_done) VALUES (1, 1, {big}, {big})")
                connection.exec_driver_sql(f"INSERT INTO media_items (id, person_id, source, path, sha1, bytes, indexed_at) VALUES (1, 1, 'phone', 'jo/originals/a.jpg', 'ab', {big}, 1.0)")
                connection.exec_driver_sql(f"INSERT INTO legacy_files (person_id, path, bytes, mtime, sha1, status, seen_at) VALUES (1, 'p', {big}, 1.0, 'ab', 'unmatched', 1.0)")
                connection.exec_driver_sql("INSERT INTO pixels (id, name, google_account_id, created) VALUES (1, 'One', 1, 1.0)")
                connection.exec_driver_sql(f"INSERT INTO pixel_copies (pixel_id, item_id, person_id, bytes, sha1, queued_at) VALUES (1, 1, 1, {big}, 'ab', 1.0)")

        def test_migrating_a_second_database_in_the_same_server_leaves_the_first_alone(self):
            other = db.make_engine(own_database_url(self))
            self.addCleanup(other.dispose)
            db.migrate(self.engine)
            self.assertEqual(inspect(other).get_table_names(), [])


if __name__ == "__main__":
    unittest.main()

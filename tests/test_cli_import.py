import contextlib
import functools
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import run
from darkroom.domain import managed_switch
from darkroom.domain.ingest import run as ingest_run
from darkroom.storage import db, secretbox
from darkroom.storage.models import Export, ExportPart, GoogleAccount, ImportRun, Person
from darkroom.storage.paths import Photos
from tests.exiftool_memo import MEMO
from tests.shared import add_person
from tests.takeout_fixtures import standard_export


OWNER = "11111111-1111-4111-8111-111111111111"


class CliCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.photos = self.root / "photos"
        values = {"DARKROOM_PHOTOS_ROOT": str(self.photos), "DARKROOM_DATA_DIR": str(self.root / "data"), "DARKROOM_SECRET_KEY": "k",
                  "DARKROOM_PUBLIC_URL": "https://d.example"}
        patcher = mock.patch.dict(os.environ, values, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        memoised = mock.patch.object(ingest_run, "Tools", functools.partial(ingest_run.Tools, read=MEMO.read, write=MEMO.write))
        memoised.start()
        self.addCleanup(memoised.stop)
        with contextlib.redirect_stderr(io.StringIO()):
            run.migrate()
        from darkroom import config

        self.engine = db.make_engine(db.database_url(config.load()))
        self.addCleanup(self.engine.dispose)
        with db.session(self.engine) as opened:
            person_id = add_person(opened, "jo")
            opened.add(GoogleAccount(email="jo@example.com", default_person_id=person_id, created=1.0))

    def call(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = run.main(["import-takeout", *args])
        return code, out.getvalue(), err.getvalue()


class ImportTakeoutTests(CliCase):

    def test_a_whole_import_is_refused_before_any_zip_is_registered(self):
        standard_export(Photos(self.photos).manual_inbox("jo"))
        for state in ("pausing", "on", "stopped"):
            with self.subTest(state=state):
                with db.session(self.engine, writing=True) as opened:
                    opened.query(Person).one().managed_imports = state
                code, out, error = self.call("--person", "jo", "--unpack-only")
                wanted = managed_switch.PAUSING_REFUSED if state == "pausing" else managed_switch.REFUSED
                self.assertEqual((code, out, error.strip()), (1, "", wanted))
                with db.session(self.engine) as opened:
                    self.assertEqual([opened.query(model).count() for model in (Export, ExportPart, ImportRun)], [0, 0, 0])

    def test_unpacks_the_manual_inbox(self):
        standard_export(Photos(self.photos).manual_inbox("jo"))
        code, _, _ = self.call("--person", "jo", "--unpack-only")
        self.assertEqual(code, 0)
        with db.session(self.engine) as opened:
            export = opened.query(Export).one()
            self.assertEqual((export.status, export.stage), ("unpacking", "unpacked"))
            staging = Photos(self.photos).staging("jo", f"export-{export.id}")
            self.assertTrue((staging / "Takeout").is_dir())

    def test_dir_option_reads_another_folder(self):
        elsewhere = self.root / "elsewhere"
        standard_export(elsewhere)
        code, out, _ = self.call("--person", "jo", "--dir", str(elsewhere))
        self.assertEqual(code, 0)
        self.assertIn("added", out)
        self.assertTrue((elsewhere / "takeout-20260101T000000Z-001.zip").is_file())

    def test_imports_the_manual_inbox_through_every_stage_and_once(self):
        standard_export(Photos(self.photos).manual_inbox("jo"))
        code, out, _ = self.call("--person", "jo")
        self.assertEqual(code, 0)
        self.assertRegex(out, r"Export \d+: 16 added, 0 skipped as duplicates, 0 in review, 3 missing GPS")
        with db.session(self.engine) as opened:
            export = opened.query(Export).one()
            self.assertEqual((export.status, export.stage), ("imported", "done"))
            run_row = opened.query(ImportRun).one()
            self.assertEqual((run_row.status, run_row.added), ("done", 16))
        self.assertTrue(any((self.photos / "jo/google-only").rglob("*.JPG")))
        code, out, _ = self.call("--person", "jo")
        self.assertEqual(code, 0)
        self.assertIn("already imported", out)
        with db.session(self.engine) as opened:
            self.assertEqual(opened.query(ImportRun).count(), 1)

    def test_an_import_already_running_for_the_account_is_refused(self):
        from darkroom import config
        from darkroom.storage import locks

        standard_export(Photos(self.photos).manual_inbox("jo"))
        with db.session(self.engine) as opened:
            account = opened.query(GoogleAccount).one().id
        with locks.exclusive(ingest_run.lock_file(config.load(), account)):
            code, _, err = self.call("--person", "jo")
        self.assertEqual(code, 1)
        self.assertIn("already running", err)
        with db.session(self.engine) as opened:
            self.assertEqual(opened.query(ImportRun).count(), 0)
            self.assertEqual(opened.query(Export).one().status, "downloaded")

    def test_a_run_left_to_resume_is_reported_as_resuming_and_finishes_when_run_again(self):
        from sqlalchemy.exc import OperationalError


        standard_export(Photos(self.photos).manual_inbox("jo"))
        real = ingest_run.mark
        refused = {"once": True}

        def failing(opened, export, run_row, stage):
            if stage == "reported" and refused["once"]:
                refused["once"] = False
                raise OperationalError("COMMIT", {}, Exception("disk I/O error"))
            return real(opened, export, run_row, stage)

        with mock.patch.object(ingest_run, "mark", failing):
            code, out, err = self.call("--person", "jo")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("did not fail", err)
        self.assertIn("will resume", err)
        self.assertNotIn("the import failed", err)
        with db.session(self.engine) as opened:
            export = opened.query(Export).one()
            self.assertEqual(export.status, "importing")
            self.assertEqual(opened.query(ImportRun).one().status, "running")
        code, out, err = self.call("--person", "jo")
        self.assertEqual(code, 0)
        self.assertNotIn("will resume", err)
        self.assertRegex(out, r"Export \d+: 16 added")
        with db.session(self.engine) as opened:
            self.assertEqual(opened.query(Export).one().status, "imported")
            self.assertEqual(opened.query(ImportRun).count(), 1)

    def test_running_the_command_again_retries_the_items_that_failed(self):
        from darkroom.domain.ingest import place

        standard_export(Photos(self.photos).manual_inbox("jo"))
        real = place.copy_into
        refused = {"left": 1}

        def failing(folder, source, sha1, **options):
            if refused["left"]:
                refused["left"] -= 1
                raise place.PlaceFailed("taken")
            return real(folder, source, sha1, **options)

        with mock.patch.object(place, "copy_into", failing):
            code, out, _ = self.call("--person", "jo")
        self.assertEqual(code, 0)
        self.assertIn("15 added", out)
        self.assertIn("1 could not be imported", out)
        code, out, _ = self.call("--person", "jo")
        self.assertEqual(code, 0)
        self.assertIn("16 added", out)
        self.assertNotIn("could not be imported", out)
        self.assertNotIn("already imported", out)
        code, out, _ = self.call("--person", "jo")
        self.assertEqual(code, 0)
        self.assertIn("already imported", out)
        with db.session(self.engine) as opened:
            self.assertEqual([(r.status, r.failed) for r in opened.query(ImportRun).order_by(ImportRun.id)], [("done", 1), ("done", 0)])

    def test_a_failed_run_still_reports_the_failure(self):

        standard_export(Photos(self.photos).manual_inbox("jo"))
        with mock.patch.object(ingest_run, "stage_report", side_effect=RuntimeError("boom")):
            code, _, err = self.call("--person", "jo")
        self.assertEqual(code, 1)
        self.assertIn("RuntimeError during the import", err)
        self.assertNotIn("will resume", err)

    def test_person_is_required_and_must_exist(self):
        self.assertEqual(self.call()[0], 1)
        code, _, err = self.call("--person", "nobody")
        self.assertEqual(code, 1)
        self.assertIn("no person called nobody", err)

    def test_a_bad_part_makes_the_command_fail(self):
        inbox = Photos(self.photos).manual_inbox("jo")
        inbox.mkdir(parents=True)
        (inbox / "takeout-20260101T000000Z-001.zip").write_bytes(b"junk")
        code, _, err = self.call("--person", "jo")
        self.assertEqual(code, 1)
        self.assertIn("not a valid zip", err)

    def test_person_without_account_fails(self):
        with db.session(self.engine) as opened:
            add_person(opened, "al")
        code, _, err = self.call("--person", "al")
        self.assertEqual(code, 1)
        self.assertIn("no Google account", err)

    def test_an_empty_folder_is_an_error(self):
        empty = self.root / "empty"
        empty.mkdir()
        code, out, err = self.call("--person", "jo", "--dir", str(empty))
        self.assertEqual(code, 1)
        self.assertIn("no Takeout zip files", err)
        self.assertNotIn("Unpacked", out)

    def test_a_folder_of_linked_zips_says_they_were_skipped(self):
        real = self.root / "real"
        first, second = standard_export(real).parts
        linked = self.root / "linked"
        linked.mkdir()
        (linked / first.name).symlink_to(first)
        os.link(second, linked / second.name)
        code, _, err = self.call("--person", "jo", "--dir", str(linked))
        self.assertEqual(code, 1)
        self.assertIn("2 zip files were skipped because they are links or hard links; copy them in as plain files", err)
        self.assertNotIn("no Takeout zip files", err)
        with db.session(self.engine) as opened:
            self.assertEqual(opened.query(Export).count(), 0)

    def test_account_option_picks_between_several(self):
        with db.session(self.engine) as opened:
            person_id = opened.query(GoogleAccount).one().default_person_id
            opened.add(GoogleAccount(email="jo2@example.com", default_person_id=person_id, created=2.0))
        elsewhere = self.root / "elsewhere"
        standard_export(elsewhere)
        code, _, err = self.call("--person", "jo", "--dir", str(elsewhere))
        self.assertEqual(code, 1)
        self.assertIn("--account", err)
        code, _, _ = self.call("--person", "jo", "--dir", str(elsewhere), "--account", "jo2@example.com", "--unpack-only")
        self.assertEqual(code, 0)


class ImportLegacyCommandTests(CliCase):
    def legacy(self, *args, command="import-legacy"):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = run.main([command, *args])
        return code, out.getvalue(), err.getvalue()

    def test_needs_a_person_and_a_known_one(self):
        self.assertEqual(self.legacy()[0], 1)
        code, _, err = self.legacy("--person", "nobody")
        self.assertEqual((code, "no person called nobody" in err), (1, True))

    def test_needs_a_folder_and_waits_for_the_takeout_import(self):
        code, _, err = self.legacy("--person", "jo")
        self.assertEqual((code, "no legacy folder" in err), (1, True))
        folder = self.root / "old"
        folder.mkdir()
        code, _, err = self.legacy("--person", "jo", "--dir", str(folder))
        self.assertEqual((code, "after this person's Takeout is imported" in err), (1, True))
        code, out, _ = self.legacy(command="legacy-report")
        self.assertEqual((code, out.strip()), (0, "jo: 0 legacy files, 0 matched in Google, 0 not backed up (0 could not be imported yet, 0 sent to the Pixel folder, 0 waiting for it)"))

    def test_imports_and_reports_after_the_takeout(self):
        standard_export(Photos(self.photos).manual_inbox("jo"))
        self.assertEqual(self.call("--person", "jo")[0], 0)
        folder = self.root / "old"
        folder.mkdir()
        from tests.fixtures import media as fixtures

        fixtures.make_jpeg(folder / "a.jpg", taken="2015:01:01 10:00:00", offset="+00:00", colour=(1, 2, 3))
        code, out, _ = self.legacy("--person", "jo", "--dir", str(folder))
        self.assertEqual(code, 0)
        self.assertIn("1 new files, 0 matched in Google, 1 not in Google (1 copied to originals, 0 already there)", out)
        code, out, _ = self.legacy("--person", "jo")
        self.assertIn("0 new files", out)
        _, out, _ = self.legacy(command="legacy-report")
        self.assertIn("jo: 1 legacy files, 0 matched in Google, 1 not backed up (0 could not be imported yet, 0 sent to the Pixel folder, 1 waiting for it)", out)


class ReconcileImmichCommandTests(CliCase):
    def reconcile(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = run.main(["reconcile-immich", *args])
        return code, out.getvalue(), err.getvalue()

    def test_names_a_known_person_and_says_what_is_missing(self):
        code, _, err = self.reconcile("--person", "nobody")
        self.assertEqual((code, "no person called nobody" in err), (1, True))
        code, _, err = self.reconcile()
        self.assertEqual((code, "no Immich user and key" in err), (1, True))

    def test_stores_a_phone_upload_after_the_takeout_and_reports_it(self):
        from tests.fakes.immich import FakeAsset, FakeImmich, FakePerson
        from tests.fixtures import media as fixtures

        standard_export(Photos(self.photos).manual_inbox("jo"))
        self.assertEqual(self.call("--person", "jo")[0], 0)
        data = fixtures.make_jpeg(self.root / "scratch.jpg", taken="2015:01:01 10:00:00", offset="+00:00", colour=(4, 5, 6)).read_bytes()
        with FakeImmich([FakePerson("jo", "u-jo", "lib-jo", "key-jo")], "admin") as fake:
            fake.add_asset(FakeAsset(id="a1", owner_id="u-jo", data=data))
            with db.session(self.engine) as opened:
                person = opened.query(Person).filter(Person.slug == "jo").one()
                person.immich_user_id = "u-jo"
                person.immich_api_key_sealed = secretbox.seal("key-jo", "k")
            with mock.patch.dict(os.environ, {"IMMICH_URL": fake.url}):
                code, out, _ = self.reconcile("--person", "jo")
        self.assertEqual(code, 0)
        self.assertIn("jo: 1 listed, 1 stored (1 copied to originals, 0 already there), 0 queued for the Pixel folder, 0 not phone uploads, 0 waiting, 0 failed", out)

    def test_catalogues_a_phone_upload_of_a_person_switched_to_immich_and_says_nothing_was_copied(self):
        from tests.fakes.immich import FakeAsset, FakeImmich, FakePerson
        from tests.fixtures import media as fixtures

        standard_export(Photos(self.photos).manual_inbox("jo"))
        self.assertEqual(self.call("--person", "jo")[0], 0)
        data = fixtures.make_jpeg(self.root / "scratch.jpg", taken="2015:01:01 10:00:00", offset="+00:00", colour=(4, 5, 6)).read_bytes()
        with FakeImmich([FakePerson("jo", OWNER, "lib-jo", "key-jo")], "admin") as fake:
            fake.state.version, fake.state.permissions = "v3.4.1", ("asset.download", "asset.read", "asset.upload", "server.about", "user.read")
            fake.add_asset(FakeAsset(id="22222222-2222-4222-8222-222222222222", owner_id=OWNER, data=data))
            with db.session(self.engine) as opened:
                person = opened.query(Person).filter(Person.slug == "jo").one()
                person.immich_user_id = OWNER
                person.managed_imports = "on"
                person.immich_api_key_sealed = secretbox.seal("key-jo", "k")
            with mock.patch.dict(os.environ, {"IMMICH_URL": fake.url}):
                code, out, _ = self.reconcile("--person", "jo")
        self.assertEqual(code, 0)
        self.assertIn("jo: 1 listed, 0 stored (0 copied to originals, 0 already there), 0 queued for the Pixel folder, 0 not phone uploads, 0 waiting, 0 failed, 1 catalogued without a copy", out)
        self.assertFalse(os.path.exists(os.path.join(self.photos, "jo", "originals", "immich")))

import contextlib
import dataclasses
import hashlib
import io
import json
import os
import shutil
import stat
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from sqlalchemy import MetaData, select

import run
from darkroom import tls
from darkroom.dates import utc_now
from darkroom.domain import accounts, alerts, browser_jobs, demo, downloads, events, exceptions, exports, pixel_pairing, renewal, retention_gate, review, transport, transport_status
from darkroom.providers import exiftool, syncthing
from darkroom.server import auth
from darkroom.storage import db, kept_log
from darkroom.storage.models import Alert, AuthSession, DedupeDecision, Export, ExportPart, GoogleAccount, ImportRun, MediaItem, Person, Pixel, PixelPerson, ReviewItem
from darkroom.storage.paths import Photos
from tests.shared import fetch, settings_from, start_server
from tools import demo_syncthing

TODAY = date(2026, 6, 15)
NOON = demo.noon(TODAY)
DAY = 86_400.0


def no_network(*args, **kwargs):
    raise AssertionError("the demo seed reached for the network")


def seed_into(folder: Path, today: date = TODAY):
    engine = db.make_engine(f"sqlite:///{folder / 'demo.db'}")
    db.Base.metadata.create_all(engine)
    (folder / "photos").mkdir()
    (folder / "data").mkdir()
    with db.session(engine) as opened, mock.patch.object(tls, "urlopen", side_effect=no_network):
        summary = demo.seed(opened, Photos(folder / "photos"), settings_from(DARKROOM_DEMO="1", DARKROOM_DATA_DIR=str(folder / "data")), today)
    return engine, summary


def table_rows(engine):
    meta = MetaData()
    found = {}
    with engine.connect() as connection:
        meta.reflect(connection)
        for table in meta.sorted_tables:
            if table.name == "alembic_version":
                continue
            columns = [column for column in table.columns if column.name != "id"]
            found[table.name] = sorted((tuple(row) for row in connection.execute(select(*columns)).all()), key=lambda row: tuple((value is None, value) for value in row))
    return found


def file_digests(root: Path):
    return {str(path.relative_to(root)): hashlib.sha1(path.read_bytes()).hexdigest() for path in sorted(root.rglob("*")) if path.is_file()}


class SeededDemo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.root = Path(folder.name).resolve()
        alerts.RECORDED.clear()
        cls.engine, cls.summary = seed_into(cls.root)
        cls.addClassCleanup(cls.engine.dispose)

    def rows(self, model):
        with db.session(self.engine) as opened:
            return opened.query(model).order_by(model.id).all()

    def test_three_people_three_accounts_and_a_shared_pixel(self):
        people = self.rows(Person)
        self.assertEqual([p.slug for p in people], ["avery", "blair", "casey"])
        self.assertEqual((self.summary.people, self.summary.accounts, self.summary.pixels), (3, 3, 9))
        by_slug = {p.slug: p.id for p in people}
        shared, single, ended = self.rows(GoogleAccount)
        self.assertEqual((ended.default_person_id, ended.session_state), (by_slug["blair"], "ok"))
        with db.session(self.engine) as opened:
            self.assertEqual(accounts.served_people(opened, shared.id), {by_slug["avery"], by_slug["blair"]})
            self.assertEqual(accounts.served_people(opened, single.id), {by_slug["casey"]})
            self.assertEqual(accounts.accounts_serving(opened, by_slug["blair"]), {shared.id, ended.id})
        self.assertEqual((shared.default_person_id, single.default_person_id), (by_slug["avery"], by_slug["casey"]))
        self.assertEqual((shared.session_state, single.session_state), ("needs_sign_in", "ok"))
        self.assertEqual(shared.id, 1, "frontend/verify/routes.mjs opens the Remote browser page for this account")
        pixels = self.rows(Pixel)
        self.assertEqual([p.google_account_id for p in pixels], [shared.id, single.id, ended.id, shared.id, single.id, single.id, ended.id, shared.id, single.id])
        self.assertEqual([p.syncthing_device_id is None for p in pixels], [False] * 8 + [True])
        with db.session(self.engine) as opened:
            self.assertEqual(opened.query(PixelPerson).count(), 10)

    def test_every_original_is_indexed_with_and_without_gps_including_a_live_photo_pair(self):
        self.assertEqual(self.summary.failed, 0)
        items = [item for item in self.rows(MediaItem) if item.source == "phone"]
        self.assertEqual(len(items), self.summary.originals)
        self.assertEqual(len(items), self.summary.indexed)
        for person in self.rows(Person):
            mine = [item for item in items if item.person_id == person.id]
            self.assertGreater(len(mine), 0, person.slug)
            self.assertEqual({item.gps_source for item in mine}, {"exif", "none"}, person.slug)
            self.assertTrue(all(item.source == "phone" and item.sha1 and item.bytes for item in mine))
        paths = {item.path for item in items}
        self.assertIn("avery/originals/IMG_0003.HEIC", paths)
        self.assertIn("avery/originals/IMG_0003.MOV", paths)
        self.assertEqual({item.time_source for item in items}, {"exif_offset", "gps_lookup", "unknown"})
        self.assertTrue(any(item.duration_ms and item.path.endswith(".MOV") for item in items))
        self.assertEqual({(item.width, item.height) for item in items}, {demo.SIZE})
        self.assertTrue(all(path.is_file() for path in [self.root / "photos" / item.path for item in items]))

    def test_the_open_alerts_went_to_the_recorder_never_the_network(self):
        held = [each for each in self.rows(Alert) if each.kind == "pixel_held"]
        alert, unsure, failed = sorted((each for each in self.rows(Alert) if each.kind != "pixel_held"), key=lambda each: each.kind != "sign_in_needed")
        (shared, _, ended) = self.rows(GoogleAccount)
        self.assertEqual((unsure.kind, unsure.key, unsure.closed), ("schedule_renewal_unconfirmed", renewal.failed_key(shared.id), None))
        self.assertEqual((failed.kind, failed.key, failed.closed), ("schedule_renewal_failed", renewal.failed_key(ended.id), None))
        self.assertEqual(self.summary.alerts, 4)
        self.assertEqual([(each.subject, each.closed) for each in held], [(f"pixel {self.rows(Pixel)[2].id}", None)])
        self.assertEqual((alert.kind, alert.subject, alert.key, alert.closed), ("sign_in_needed", shared.email, browser_jobs.sign_in_key(shared.id), None))
        self.assertEqual(alert.opened, NOON - 2 * 3600)
        self.assertIn(("Google sign-in needed", alerts.sign_in_needed(shared.email).message, None), alerts.RECORDED)
        with db.session(self.engine) as opened:
            types = [e.type for e in events.recent(opened)]
        self.assertEqual(types.count("alert_sent"), 4)
        self.assertEqual(types.count("device_checkin"), 0)
        self.assertEqual(types.count("originals_indexed"), 3)

    def test_nothing_reads_as_a_real_person_place_or_device(self):
        for person in self.rows(Person):
            self.assertTrue(person.email.endswith("@example.com"), person.email)
            self.assertTrue(person.name.endswith(" Example"), person.name)
        for account in self.rows(GoogleAccount):
            self.assertTrue(account.email.endswith("@example.com"), account.email)
        for pixel in self.rows(Pixel):
            self.assertTrue(pixel.syncthing_device_id is None or pixel.syncthing_device_id.startswith("DEMO-"), pixel.syncthing_device_id)
        for item in self.rows(MediaItem):
            if item.lat is not None:
                self.assertIn((item.lat, item.lon), demo.OCEANS, item.path)
            self.assertIn(item.make, (None, demo.MAKE))
        self.assertEqual(demo.MEMBER.email, "avery@example.com")
        self.assertTrue(demo.MEMBER.sub.startswith("demo:"))

    def test_the_logs_page_has_made_up_lines_of_the_pixel_and_syncthing_jobs_before_noon(self):
        lines = kept_log.recent(self.root / "data").lines
        self.assertEqual(len(lines), len(demo.LOG_LINES))
        self.assertEqual(lines[0].event, "syncthing reconciled")
        self.assertTrue(all(line.time < demo.noon(TODAY) for line in lines))
        self.assertEqual({line.process for line in lines}, {"app", "jobs"})
        self.assertEqual(len(kept_log.recent(self.root / "data", matching="pixel").lines), 4)

    def test_captures_are_relative_to_today(self):
        days = sorted(date.fromisoformat(item.captured_local[:10]) for item in self.rows(MediaItem) if item.source == "phone")
        self.assertEqual((days[0], days[-1]), (TODAY - timedelta(days=400), TODAY - timedelta(days=1)))
        self.assertTrue(all(item.indexed_at == NOON for item in self.rows(MediaItem)))

    def test_two_seeds_on_the_same_day_are_byte_identical_apart_from_ids(self):
        with tempfile.TemporaryDirectory() as folder:
            again = Path(folder).resolve()
            engine, summary = seed_into(again)
            self.addCleanup(engine.dispose)
            self.assertEqual(summary, self.summary)
            self.assertEqual(table_rows(engine), table_rows(self.engine))
            self.assertEqual(file_digests(again / "photos"), file_digests(self.root / "photos"))
            self.assertEqual(len(file_digests(again / "photos")), self.summary.originals + 3 + len(demo.LIVE_UNCLEAR))

    def test_the_demo_member_has_files_waiting_to_be_freed_and_the_others_have_none(self):
        with db.session(self.engine) as opened:
            found = {person.slug: retention_gate.waiting_report(opened, person.id) for person in opened.query(Person).all()}
        self.assertEqual({slug: [item.counts for item in report] for slug, report in found.items()},
                         {"avery": [(("receipt_not_committed", 3), ("keeper_not_managed", 1))], "blair": [], "casey": []})

    def test_one_imported_export_shows_a_run_and_one_pending_review_pair_with_its_held_copy(self):
        exports = self.rows(Export)
        self.assertEqual([(e.status, e.kind) for e in exports], [("imported", "incremental"), ("downloading", "incremental"), ("failed", "incremental"), ("failed", "incremental"),
                                                                ("downloading", "incremental"), ("importing", "incremental"), ("announced", "incremental"), ("imported", "incremental"),
                                                                              ("imported", "incremental"), ("imported", "incremental")])
        runs = self.rows(ImportRun)
        self.assertEqual([(r.status, r.added, r.review, r.missing_gps) for r in runs], [("done", 2, 1, 3), ("running", 0, 0, 0), ("done", 1797, 0, 0), ("done", 3, 0, 0)])
        reviews = self.rows(ReviewItem)
        self.assertEqual([r.status for r in reviews], ["pending", "kept_both"])
        hold = Photos(self.root / "photos").root / reviews[0].hold_path
        self.assertTrue(hold.is_file())
        decision = self.rows(DedupeDecision)[0]
        self.assertEqual((decision.tier, decision.decided_by), (4, "auto"))
        matched = next(item for item in self.rows(MediaItem) if item.id == decision.matched_item_id)
        self.assertTrue(matched.path.endswith("IMG_0101.JPG"))
        self.assertNotEqual(hold.read_bytes(), (self.root / "photos" / matched.path).read_bytes())

    def test_keep_both_and_undo_work_on_the_seeded_pair_and_a_fresh_seed_has_it_again(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            engine, _ = seed_into(root)
            self.addCleanup(engine.dispose)
            settings = settings_from(DARKROOM_DEMO="1", DARKROOM_PUBLIC_URL="http://127.0.0.1")
            with db.session(engine) as opened:
                token = demo.sign_in(opened, settings, utc_now().timestamp())
            settings = dataclasses.replace(settings, photos_root=root / "photos", data_dir=root / "data")
            base, _ = start_server(self, settings, engine)
            headers = {"Cookie": f"{auth.SESSION_COOKIE}={token}", "Content-Type": "application/json", "Origin": base}
            status, _, body = fetch(base, "GET", "/api/review?status=pending", headers)
            self.assertEqual(status, 200)
            pending = json.loads(body)["reviews"]
            self.assertEqual(len(pending), 1)
            review_id = pending[0]["id"]
            before = file_digests(root / "photos")
            status, _, body = fetch(base, "POST", f"/api/review/{review_id}/resolve", headers, json.dumps({"action": "keep_both"}).encode())
            self.assertEqual((status, json.loads(body)["review"]["status"]), (200, "kept_both"), body)
            self.assertNotEqual(file_digests(root / "photos"), before)
            status, _, body = fetch(base, "POST", f"/api/review/{review_id}/undo", headers, b"{}")
            self.assertEqual((status, json.loads(body)["review"]["status"]), (200, "pending"), body)
            self.assertEqual(file_digests(root / "photos"), before)
            with tempfile.TemporaryDirectory() as again:
                engine2, _ = seed_into(Path(again).resolve())
                self.addCleanup(engine2.dispose)
                with db.session(engine2) as opened:
                    self.assertEqual([r.status for r in opened.query(ReviewItem).all()], ["pending", "kept_both"])

    def test_one_kept_pair_of_an_immich_managed_export_cannot_be_undone(self):
        with db.session(self.engine) as opened:
            kept = opened.query(ReviewItem).filter(ReviewItem.status == "kept_both").one()
            summary = review.summary(opened, kept, opened.get(DedupeDecision, kept.decision_id))
            pending = opened.query(ReviewItem).filter(ReviewItem.status == "pending").one()
            waiting = review.summary(opened, pending, opened.get(DedupeDecision, pending.decision_id))
        self.assertEqual((summary["kept_in_immich"], summary["undo_until"]), (True, None))
        self.assertEqual((waiting["kept_in_immich"], waiting["undo_until"]), (False, None))

    def test_darkroom_is_on_it_with_a_saved_decision_that_ran_now_a_minute_ago(self):
        with db.session(self.engine) as opened:
            listed = exceptions.listing(opened, exceptions.Wanted(state="on_it", type="decision"), True, 0, NOON)
        (row,) = listed["rows"]
        self.assertEqual((row["kind"], row["id"], row["name"]), ("hold", 9, "IMG_2210.JPG"))
        run = row["last_run"]
        self.assertEqual((run["state"], run["outcome"], run["finished_at"]), ("done", "unchanged", NOON - 60))
        self.assertEqual(run["result"], "Saved decision: not finished in Immich yet; Darkroom tries again.")

    def test_the_imported_export_has_its_part_downloaded(self):
        part = self.rows(ExportPart)[0]
        self.assertEqual((part.status, part.downloads_used), ("done", 1))
        self.assertGreater(part.bytes, 0)

    def test_a_second_export_is_part_way_through_its_download(self):
        parts = self.rows(ExportPart)[1:4]
        self.assertEqual([(part.number, part.status) for part in parts], [(1, "done"), (2, "downloading"), (3, "pending")])
        with db.session(self.engine) as opened:
            export = opened.get(Export, parts[0].export_id)
            self.assertEqual([each["progress"] for each in exports.as_dict(opened, export, NOON)["parts"]], [100, 40, 0])

    def test_an_older_failed_download_sits_behind_the_export_still_downloading_on_the_same_account(self):
        with db.session(self.engine) as opened:
            older = opened.query(Export).filter(Export.google_id == "demo-export-4").one()
            newer = opened.query(Export).filter(Export.google_id == "demo-export-2").one()
            self.assertEqual(older.account_id, newer.account_id)
            self.assertLess(older.created_at, newer.created_at)
            self.assertTrue(exports.as_dict(opened, older, NOON)["retry_allowed"])

    def test_a_third_export_failed_its_download_and_can_be_retried_without_touching_its_downloaded_part(self):
        with db.session(self.engine, writing=True) as opened:
            export = opened.query(Export).filter(Export.google_id == "demo-export-3").one()
            shown = exports.as_dict(opened, export, NOON)
            self.assertEqual((shown["retry_allowed"], [(part["status"], part["downloads_used"]) for part in shown["parts"]]), (True, [("done", 1), ("failed", 3)]))
            retried, changed = downloads.retry_failed(opened, export.id, NOON)
            self.assertEqual((retried.status, changed), ("downloading", True))
            self.assertEqual([(part.status, part.downloads_used, part.attempts) for part in exports.parts_of(opened, export.id)], [("done", 1, 1), ("pending", 3, 0)])
            opened.rollback()

    def test_a_fifth_export_is_imported_part_by_part_with_a_part_in_each_import_state(self):
        with db.session(self.engine) as opened:
            export = opened.query(Export).filter(Export.google_id == "demo-export-5").one()
            account = opened.get(GoogleAccount, export.account_id)
            self.assertEqual((account.email, export.status), ("avery.photos@example.com", "downloading"))
            shown = exports.as_dict(opened, export, NOON)
        parts = [(part["status"], part["ingest_state"], part["entries"], part["entries_done"], part["held_waiting_sidecar"], part["held_waiting_export"], part["kept_reason"])
                 for part in shown["parts"]]
        self.assertEqual(parts, [("done", "ingested", 1517, 1517, 0, 0, None), ("done", "ingested", 1402, 1402, 21, 2, None), ("done", "ingesting", 1488, 812, 0, 0, None),
                                 ("done", "ingested", 1402, 1402, 0, 0, "failed_item"), ("done", "refused", 0, 0, 0, 0, None), ("done", "failed", 900, 300, 0, 0, None),
                                 ("done", "queued", 0, 0, 0, 0, None), ("downloading", "not_queued", 0, 0, 0, 0, None)])
        self.assertEqual((shown["part_count"], shown["parts_ingested"], shown["held_waiting_sidecar"], shown["held_waiting_export"], shown["bytes_freed"]), (8, 3, 21, 2, 2_000_000))
        self.assertEqual([part["freed"] for part in shown["parts"]], [True] + [False] * 7)
        self.assertEqual([part["progress"] for part in shown["parts"]][-1], 62)

    def test_one_imported_per_part_export_has_failed_items_that_can_be_retried(self):
        with db.session(self.engine) as opened:
            export = opened.query(Export).filter(Export.google_id == "demo-export-6").one()
            shown = exports.as_dict(opened, export, NOON)
        self.assertEqual((shown["status"], shown["failed_items"], shown["item_retry_allowed"], shown["import_retry_allowed"]), ("imported", 3, True, False))

    def test_every_seeded_export_is_pinned_to_its_owner_whatever_the_accounts_default_person_becomes(self):
        with db.session(self.engine) as opened:
            seeded = list(opened.query(Export).order_by(Export.id))
            self.assertEqual(len(seeded), 10)
            for export in seeded:
                account = opened.get(GoogleAccount, export.account_id)
                self.assertIsNotNone(export.owner_person_id)
                self.assertEqual(export.owner_person_id, account.default_person_id)
            other = opened.query(Person).filter(Person.id != seeded[1].owner_person_id).first()
            opened.get(GoogleAccount, seeded[1].account_id).default_person_id = other.id
            opened.flush()
            self.assertEqual(exports.owner_of(opened, seeded[1]).id, seeded[1].owner_person_id)
            self.assertNotEqual(exports.owner_of(opened, seeded[1]).id, other.id)
            opened.rollback()

    def test_a_seed_for_another_day_moves_with_it(self):
        with tempfile.TemporaryDirectory() as folder:
            engine, _ = seed_into(Path(folder).resolve(), date(2026, 12, 30))
            self.addCleanup(engine.dispose)
            with db.session(engine) as opened:
                newest = max(item.captured_local for item in opened.query(MediaItem).filter(MediaItem.source == "phone"))
                self.assertEqual(newest[:10], "2026-12-29")


def tree_digests(root):
    return {str(path.relative_to(root)): (hashlib.sha1(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns) for path in sorted(Path(root).rglob("*")) if path.is_file()}


class RunDemoTests(unittest.TestCase):
    def run_demo(self, folder, **env):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err, \
                mock.patch.dict(os.environ, env, clear=True), mock.patch.object(tls, "urlopen", side_effect=no_network):
            code = run.main(["demo", "--data", folder] if folder else ["demo"])
        return code, out.getvalue(), err.getvalue()

    def populated(self, folder):
        root = Path(folder)
        originals = root / "photos" / "avery" / "originals"
        originals.mkdir(parents=True)
        (originals / "IMG_0001.JPG").write_bytes(b"a real original, not to be touched")
        (root / "data").mkdir()
        (root / "data" / "darkroom.db").write_bytes(b"a real database")
        return tree_digests(root)

    def test_run_demo_without_data_refuses_and_touches_neither_the_configured_photos_nor_the_database(self):
        with tempfile.TemporaryDirectory() as folder:
            before = self.populated(folder)
            code, _, err = self.run_demo(None, DARKROOM_PHOTOS_ROOT=f"{folder}/photos", DARKROOM_DATA_DIR=f"{folder}/data", DATABASE_URL=f"sqlite:///{folder}/data/darkroom.db")
            self.assertEqual(code, 1)
            self.assertIn("needs --data", err)
            self.assertEqual(tree_digests(folder), before)

    def test_run_demo_refuses_a_folder_whose_photos_or_data_already_hold_anything(self):
        with tempfile.TemporaryDirectory() as folder:
            before = self.populated(folder)
            code, _, err = self.run_demo(folder)
            self.assertEqual((code, "already holds something" in err), (1, True))
            self.assertEqual(tree_digests(folder), before)
            shutil.rmtree(Path(folder) / "data")
            before = tree_digests(folder)
            code, _, err = self.run_demo(folder)
            self.assertEqual((code, "already holds something" in err), (1, True))
            self.assertEqual(tree_digests(folder), before)
            self.assertFalse((Path(folder) / "data").exists())
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "data").mkdir()
            (Path(folder) / "data" / "notes.txt").write_text("mine")
            self.assertEqual(self.run_demo(folder)[0], 1)
            self.assertEqual(os.listdir(folder), ["data"])
            self.assertEqual(os.listdir(Path(folder) / "data"), ["notes.txt"])

    def test_the_writer_itself_never_replaces_a_file_even_without_the_guards(self):
        from darkroom.storage.paths import AlreadyExists

        with tempfile.TemporaryDirectory() as folder:
            originals = Path(folder)
            real = originals / "IMG_0003.HEIC"
            real.write_bytes(b"a real original")
            os.utime(real, (1_000_000_000, 1_000_000_000))
            before = tree_digests(folder)
            live = next(shot for shot in demo.SHOTS["avery"] if shot.stem == "IMG_0003")
            with self.assertRaises(AlreadyExists):
                demo.write_shot(originals, live, TODAY)
            self.assertEqual(tree_digests(folder), before)
            plain = next(shot for shot in demo.SHOTS["avery"] if shot.stem == "IMG_0001")
            (written,) = demo.write_shot(originals, plain, TODAY)
            self.assertEqual(written.name, "IMG_0001.JPG")
            with self.assertRaises(AlreadyExists):
                demo.write_shot(originals, plain, TODAY)

    def test_a_session_file_that_cannot_be_written_leaves_an_empty_folder_for_a_retry(self):
        with tempfile.TemporaryDirectory() as folder:
            with mock.patch.object(run, "write_demo_session", side_effect=OSError(28, "No space left on device")):
                code, _, err = self.run_demo(folder)
            self.assertEqual(code, 1)
            self.assertIn("No space left", err)
            self.assertIn("can be used again", err)
            self.assertEqual(tree_digests(folder), {})
            self.assertEqual(self.run_demo(folder)[0], 0)
            self.assertTrue((Path(folder) / "data" / "demo-session.json").is_file())

    def test_run_demo_seeds_an_empty_folder_and_the_status_route_shows_three_people_with_counts(self):
        with tempfile.TemporaryDirectory() as folder:
            code, out, _ = self.run_demo(folder)
            self.assertEqual(code, 0, out)
            self.assertIn("Seeded 3 made-up people", out)
            self.assertIn("DARKROOM_DEMO=1", out)
            session_file = Path(folder) / "data" / "demo-session.json"
            self.assertEqual(stat.S_IMODE(session_file.stat().st_mode), 0o600)
            saved = json.loads(session_file.read_text())
            self.assertEqual((saved["cookie"], saved["sub"], saved["name"]), (auth.SESSION_COOKIE, demo.MEMBER.sub, demo.MEMBER.name))
            self.assertNotIn(saved["token"], out)
            settings = settings_from(DARKROOM_DEMO="1", DARKROOM_DATA_DIR=f"{folder}/data", DARKROOM_PHOTOS_ROOT=f"{folder}/photos")
            engine = db.make_engine(db.database_url(settings))
            self.addCleanup(engine.dispose)
            with db.session(engine) as opened:
                (row,) = opened.query(AuthSession).all()
                self.assertEqual(row.sub, demo.MEMBER.sub)
                self.assertNotEqual(row.token_hash, saved["token"])
            base, _ = start_server(self, settings, engine)
            cookie = {"Cookie": f"{auth.SESSION_COOKIE}={saved['token']}"}
            status, _, body = fetch(base, "GET", "/api/status", cookie)
            self.assertEqual(status, 200)
            people = json.loads(body)["people"]
            self.assertEqual([p["slug"] for p in people], ["avery", "blair", "casey"])
            self.assertEqual([p["name"] for p in people], ["Avery Example", "Blair Example", "Casey Example"])
            self.assertTrue(all(p["indexed"] > 0 for p in people), people)
            status, _, body = fetch(base, "GET", "/api/me", cookie)
            self.assertEqual((status, json.loads(body)["sub"]), (200, demo.MEMBER.sub))
            self.assertEqual(fetch(base, "GET", "/api/status")[0], 401)
            code, _, err = self.run_demo(folder)
            self.assertEqual(code, 1)
            self.assertIn("already holds something", err)

    def test_run_demo_refuses_a_production_configuration(self):
        with tempfile.TemporaryDirectory() as folder:
            code, _, err = self.run_demo(folder, OIDC_ISSUER="https://id.example", OIDC_CLIENT_ID="darkroom")
            self.assertEqual(code, 1)
            self.assertIn("DARKROOM_DEMO=1 cannot be combined with OIDC sign-in", err)
            code, _, err = self.run_demo(folder, DARKROOM_HOST="0.0.0.0")
            self.assertEqual(code, 1)
            self.assertIn("loopback", err)
            self.assertEqual(os.listdir(folder), [])

    def test_run_demo_without_exiftool_says_so_fails_and_leaves_the_folder_empty(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(exiftool, "executable", side_effect=exiftool.Missing("exiftool is not installed")):
            code, _, err = self.run_demo(folder)
            self.assertEqual(tree_digests(folder), {})
        self.assertEqual(code, 1)
        self.assertIn("exiftool is not installed", err)


class DemoSyncthingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.engine, _ = seed_into(Path(folder.name).resolve())
        self.addCleanup(self.engine.dispose)
        self.settings = settings_from(DARKROOM_DEMO="1")

    def overview(self):
        with db.session(self.engine) as opened:
            seen = transport_status.overview(opened, NOON)
            names = {pixel.id: pixel.name for pixel in opened.query(Pixel).all()}
            kinds = sorted(alert.kind for alert in opened.query(Alert).filter(Alert.closed.is_(None)).all())
        return seen.card.state, {names[pixel_id]: view.state for pixel_id, view in seen.pixels.items()}, kinds

    def switch(self, state):
        with db.session(self.engine) as opened:
            demo.syncthing_state(opened, self.settings, state, NOON)

    def test_the_seed_holds_one_pixel_connected_one_not_seen_for_four_days_and_one_held(self):
        state, pixels, kinds = self.overview()
        self.assertEqual(state, "running")
        self.assertEqual(pixels, {"Family Pixel": "connected", "Casey's Pixel": "not_seen", "Blair's Pixel": "held", "Avery's old Pixel": "device_id_invalid",
                                  "Casey's work Pixel": "device_id_shared", "Casey's spare Pixel": "device_id_shared", "Blair's second Pixel": "folder_removed",
                                  "Avery's travel Pixel": "folder_path_refused", "Casey's new Pixel": "not_paired"})
        self.assertEqual(kinds.count("pixel_held"), 1)
        with db.session(self.engine) as opened:
            self.assertEqual(transport_status.overview(opened, NOON).pixels[2].days, 4)

    def test_a_released_folder_shows_checking_and_running_puts_the_removal_back(self):
        with db.session(self.engine, writing=True) as opened:
            pixel_id = opened.query(Pixel).filter(Pixel.name == "Blair's second Pixel").one().id
            transport.release_folder(opened, pixel_id, NOON)
            opened.commit()
        self.assertEqual(self.overview()[1]["Blair's second Pixel"], "checking")
        self.switch("running")
        self.assertEqual(self.overview()[1]["Blair's second Pixel"], "folder_removed")
        with db.session(self.engine) as opened:
            self.assertTrue(transport.removed_before(opened, pixel_id))

    def test_the_flow_can_take_syncthing_down_fail_the_share_check_and_put_it_back(self):
        before = self.overview()
        self.switch("down")
        state, pixels, kinds = self.overview()
        self.assertEqual((state, set(pixels.values())), ("down", {"not_syncing"}))
        self.assertIn("syncthing_down", kinds)
        self.switch("share_check_failed")
        state, _, kinds = self.overview()
        self.assertEqual(state, "share_check_failed")
        self.assertIn("share_check_failed", kinds)
        self.switch("running")
        self.assertEqual(self.overview(), before)

    def test_the_flow_can_show_what_an_approved_pixel_is_doing_and_put_it_back(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        socket = Path(folder.name) / "st.sock"
        patched = mock.patch.object(tls, "SOCKET_FOLDER", socket.parent)
        patched.start()
        self.addCleanup(patched.stop)
        fake = demo_syncthing.DemoSyncthing(str(socket), self.engine)
        self.addCleanup(fake.server.server_close)
        self.addCleanup(fake.server.shutdown)
        client = syncthing.Client.on_socket(str(socket), demo_syncthing.KEY)

        def looked_at():
            waiting = [device.device_id for device in client.pending_devices()]
            with db.session(self.engine) as opened:
                found = pixel_pairing.approved(opened, opened.query(Pixel).filter(Pixel.name == demo.APPROVED_PIXEL).one().id)
            return waiting, pixel_pairing.paired(client, found)

        before = self.overview()
        away = pixel_pairing.Paired(False, "unknown", NOON - 98 * 3600)
        self.assertEqual([looked_at() for _ in range(2)], [([], away), ([demo_syncthing.PHONE_ID], away)])
        for state, expected in (("pixel_not_connected", away), ("pixel_not_accepted", pixel_pairing.Paired(True, "not_accepted", NOON)),
                                ("pixel_accepted", pixel_pairing.Paired(True, "accepted", NOON))):
            with self.subTest(state=state):
                self.switch(state)
                self.assertEqual([looked_at() for _ in range(3)], [([], expected)] * 3)
        self.assertEqual(self.overview()[1][demo.APPROVED_PIXEL], "connected")
        self.switch("running")
        self.assertEqual(self.overview(), before)
        self.assertEqual([looked_at() for _ in range(2)], [([], away), ([demo_syncthing.PHONE_ID], away)])


if __name__ == "__main__":
    unittest.main()

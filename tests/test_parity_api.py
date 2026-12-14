import dataclasses
import hashlib
import json
import tempfile
import threading
import unittest
from datetime import date
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import event, or_, select, update

from darkroom import tls
from darkroom.dates import utc_now
from darkroom.domain import backfill, demo, hold_resolutions, holds, managed_metadata, managed_parity, managed_parity_command, managed_parity_view
from darkroom.providers import immich
from darkroom.server import auth, routes
from darkroom.server.api import parity
from darkroom.server.common import Principal
from darkroom.storage import db
from darkroom.storage.paths import Photos
from darkroom.storage.models import HOLD_ACTIONS, HOLD_RESOLUTION_OFFSET_ACTIONS, DedupeDecision, Export, ManagedAssetVersion, ManagedBackfillItem, ManagedCompound, ManagedCompoundMember, ManagedHoldResolution, ManagedImportIntent, ManagedImportReceipt, ManagedSameShotHold, Person, ReviewItem, TakeoutEntry, User
from tests.privacy import no_leaks
from tests.shared import fetch, own_database, settings_from, start_server
from tests.standing_rules import asking
from tests.test_managed_ingest import OWNER
from tests.test_managed_parity import ImportWorld, ParityWorld, clean_world, dump, three, with_live_photo

JO = "jo@example.com"
SAM = "sam@example.com"
SAM_USER = "55555555-5555-4555-8555-555555555555"
SAM_SHA = "5" * 40


class ParityApiCase(unittest.TestCase):
    def setUp(self):
        parity.CACHE.clear()
        self.addCleanup(parity.CACHE.clear)
        self.world = clean_world(self)
        self.when = [1_000.0]
        patch = mock.patch.object(parity, "now", lambda: self.when[0])
        patch.start()
        self.addCleanup(patch.stop)
        settings = dataclasses.replace(self.world.settings, allow_no_auth=True, public_url="http://127.0.0.1")
        self.base, self.settings = start_server(self, settings, self.world.engine)
        self.signed_in(JO)
        self.replies = []

    def signed_in(self, email, verified=True):
        with db.session(self.world.engine, writing=True) as opened:
            opened.merge(User(sub=email, email=email, email_verified=verified))
            for slug, address in (("jo", JO), ("sam", SAM)):
                found = opened.scalar(select(Person).where(Person.slug == slug))
                if found is not None:
                    found.email = address
        patch = mock.patch.object(auth, "LOCAL_OWNER", Principal("session", email, email, "Someone", ()))
        patch.start()
        self.addCleanup(patch.stop)
        return patch

    def get(self, path="/api/parity"):
        status, _, reply = fetch(self.base, "GET", path, {}, None)
        self.replies.append(reply)
        return status, json.loads(reply)

    def immich_requests(self):
        return len(self.world.fake.requests())


class ReportTests(ParityApiCase):
    def test_a_person_with_everything_mapped_sees_the_counts_and_no_exceptions(self):
        status, found = self.get()
        self.assertEqual(status, 200)
        self.assertTrue(found["ready"])
        self.assertEqual((found["checked"], found["at_parity"], found["mismatch_total"], found["exception_total"]), (4, 4, 0, 0))
        self.assertEqual((found["capped"], found["stopped"], found["limit"]), (False, False, managed_parity_view.WEB_LIMIT))
        self.assertEqual((found["mismatches"], found["sections"]), ([], []))
        self.assertEqual(found["checked_at"], 1_000.0)

    def test_the_page_never_downloads_an_original_and_only_reads(self):
        before = len(self.world.fake.requests())
        served = self.world.fake.bytes_served()
        self.get()
        made = self.world.fake.requests()[before:]
        self.assertTrue(made)
        self.assertEqual(({method for method, _ in made}, [path for _, path in made if path.endswith("/original")], self.world.fake.bytes_served()), ({"GET"}, [], served))

    def test_a_request_changes_no_row_and_writes_nothing(self):
        before = dump(self.world.engine)
        self.get()
        self.assertEqual(dump(self.world.engine), before)

    def test_the_reply_carries_no_file_name_path_or_checksum(self):
        sha1s = {hashlib.sha1(asset.data, usedforsecurity=False).hexdigest() for asset in self.world.fake.state.assets}
        names = {asset.name for asset in self.world.fake.state.assets}
        with no_leaks(self, "IMG_5001.JPG", "IMG_5002.JPG", "A made-up quay", database=None, replies=self.replies):
            self.get()
        text = b"".join(self.replies).decode()
        for secret in sha1s | names:
            self.assertNotIn(secret, text)

    def test_a_photo_with_two_reasons_counts_once(self):
        report = managed_parity.Report()
        report.mismatch("gone", "r1")
        report.mismatch("no_origin", "r1")
        report.mismatch("gone", "r2")
        self.assertEqual((sum(report.mismatches.values()), len(report.bad)), (3, 2))
        found = managed_parity_view.build(managed_parity_command.Facts(False, "on", report, (), None, 0, 0, 0), 1.0)
        self.assertEqual((found.mismatch_total, sum(line.count for line in found.mismatches)), (2, 3))

    def test_a_mismatch_is_counted_in_plain_words_without_a_record_token(self):
        victim = self.world.asset_of("IMG_5001.JPG")
        self.world.fake.state.assets.remove(victim)
        status, found = self.get()
        self.assertEqual(status, 200)
        self.assertGreaterEqual(found["mismatch_total"], 1)
        line = next(line for line in found["mismatches"] if line["code"] == "gone")
        self.assertEqual(line["text"], managed_parity_view.MISMATCH_TEXT["gone"])
        self.assertNotRegex(json.dumps(found), r'"[rvc][0-9]+"')

    def test_exceptions_are_grouped_with_plain_reasons_and_links_to_where_they_are_settled(self):
        with db.session(self.world.engine, writing=True) as opened:
            person = opened.scalar(select(Person).where(Person.slug == "jo"))
            rows = list(opened.scalars(select(ManagedBackfillItem).where(ManagedBackfillItem.person_id == person.id).order_by(ManagedBackfillItem.id)))[:3]
            self.assertEqual(len(rows), 3)
            for row, reason in zip(rows, ("same_shot", "live_partial", "export_unfinished"), strict=True):
                row.outcome, row.reason = "exception", reason
        self.when[0] += 1000
        status, found = self.get()
        self.assertEqual(status, 200)
        section = next(section for section in found["sections"] if section["group"] == "backfill")
        by_code = {line["code"]: line for line in section["lines"]}
        self.assertEqual({code: line["link"] for code, line in by_code.items()}, {
            "export_unfinished": {"path": "/exceptions?state=on_it&type=backfill_export_unfinished&person=1&source=backfill", "label": "Exceptions"},
            "live_partial": {"path": "/exceptions?type=backfill_live_partial&person=1&source=backfill", "label": "Exceptions"},
            "same_shot": {"path": "/exceptions?type=backfill_same_shot&person=1&source=backfill", "label": "Exceptions"}})
        for line in section["lines"]:
            with self.subTest(code=line["code"]):
                listed = self.get("/api" + line["link"]["path"] + ("&" if "?" in line["link"]["path"] else "?") + "grouped=0")[1]
                self.assertEqual(listed["total"], line["count"])
        self.assertEqual(by_code["live_partial"]["text"], managed_parity_view.CODE_TEXT["live_partial"])
        self.assertEqual(by_code["export_unfinished"]["text"], managed_parity_view.GROUP_CODE_TEXT[("backfill", "export_unfinished")])
        self.assertEqual((section["count"], found["exception_total"] >= 3), (3, True))

    def test_each_line_with_photos_in_exceptions_links_there_filtered_by_its_reason_its_tab_and_the_person(self):
        tabs = managed_parity_view.Tabs({
            ("backfill", "pending"): (("on_it", "backfill_pending", "backfill"),), ("backfill", "missing"): (("needs_you", "backfill_missing", "backfill"),),
            ("held", "unknown_offset"): (("needs_you", "unknown_offset", "import"),), ("held", "not_settled"): (("on_it", "skipped", "import"),),
            ("held", "mismatch"): (), ("pending enrichment", "pending_enrichment"): (("on_it", "not_enriched", "import"),),
            ("review", "review_pending"): (("needs_you", "possible_duplicate", "import"),),
            ("holds", "resolution_recorded"): (("on_it", "decision", "import"), ("on_it", "read_back", "backfill"))})
        links = {(group, code): managed_parity_view.link_of(group, code, 7, tabs) for group, code in (
            ("backfill", "pending"), ("backfill", "missing"), ("backfill", "changed"), ("held", "unknown_offset"), ("held", "not_settled"), ("held", "mismatch"),
            ("pending enrichment", "pending_enrichment"), ("review", "review_pending"), ("holds", "resolution_recorded"), ("exports", "export_unfinished"),
            ("exports", "entry_unsettled"), ("exports", "no_receipt"), ("in progress", "in_progress"), ("compounds", "compound_open"), ("compounds", "compound_held:live_partial"),
            ("unmapped", "unmapped_phone"))}
        self.assertEqual({key: None if link is None else link.path for key, link in links.items()}, {
            ("backfill", "pending"): "/exceptions?state=on_it&type=backfill_pending&person=7&source=backfill",
            ("backfill", "missing"): "/exceptions?type=backfill_missing&person=7&source=backfill",
            ("backfill", "changed"): None,
            ("held", "unknown_offset"): "/exceptions?type=unknown_offset&person=7&source=import",
            ("held", "not_settled"): "/exceptions?state=on_it&type=skipped&person=7&source=import",
            ("held", "mismatch"): None,
            ("pending enrichment", "pending_enrichment"): "/exceptions?state=on_it&type=not_enriched&person=7&source=import",
            ("review", "review_pending"): "/exceptions?type=possible_duplicate&person=7&source=import",
            ("holds", "resolution_recorded"): "/exceptions?state=on_it&person=7",
            ("exports", "export_unfinished"): "/exports",
            ("exports", "entry_unsettled"): "/exports",
            ("exports", "no_receipt"): None,
            ("in progress", "in_progress"): None,
            ("compounds", "compound_open"): None,
            ("compounds", "compound_held:live_partial"): None,
            ("unmapped", "unmapped_phone"): None})
        self.assertEqual({link.label for link in links.values() if link is not None and link.path != "/exports"}, {"Exceptions"})
        self.assertEqual(managed_parity_view.link_of("backfill", "missing").path, "/exceptions?type=backfill_missing")
        self.assertEqual(managed_parity_view.link_of("backfill", "something_new"), None)

    def test_a_line_opens_the_narrowest_filter_that_holds_all_its_photos_on_the_tab_it_opens(self):
        cases = {
            "on both tabs, Needs you first": ((("on_it", "skipped", "import"), ("needs_you", "unknown_offset", "import")), "/exceptions?type=unknown_offset&person=7&source=import"),
            "two types on one tab, no type": ((("needs_you", "backfill_live_partial", "backfill"), ("needs_you", "unknown_offset", "backfill")), "/exceptions?person=7&source=backfill"),
            "two sources on one tab, no source": ((("on_it", "skipped", "import"), ("on_it", "skipped", "backfill")), "/exceptions?state=on_it&type=skipped&person=7"),
            "the other tab's types and sources do not widen it": ((("needs_you", "unknown_offset", "import"), ("on_it", "skipped", "backfill"), ("on_it", "decision", "kept")),
                                                                  "/exceptions?type=unknown_offset&person=7&source=import"),
            "no photo in Exceptions, no link": ((), None),
        }
        for label, (spots, expected) in cases.items():
            with self.subTest(label):
                link = managed_parity_view.link_of("backfill", "live_partial", 7, managed_parity_view.Tabs({("backfill", "live_partial"): spots}))
                self.assertEqual(None if link is None else link.path, expected)


class CapTests(ParityApiCase):
    def test_a_library_bigger_than_the_limit_is_checked_in_part_and_says_so(self):
        with mock.patch.object(managed_parity_view, "WEB_LIMIT", 1), mock.patch.object(managed_parity, "BATCH", 1):
            status, found = self.get()
        self.assertEqual(status, 200)
        self.assertTrue(found["capped"])
        self.assertEqual((found["checked"], found["limit"]), (1, 1))

    def test_a_limit_met_exactly_at_the_end_is_not_a_partial_check(self):
        with mock.patch.object(managed_parity_view, "WEB_LIMIT", 4), mock.patch.object(managed_parity, "BATCH", 1):
            _, found = self.get()
        self.assertEqual((found["capped"], found["checked"]), (False, 4))

    def test_the_cap_bounds_the_reads_made_of_immich(self):
        self.get()
        whole = self.immich_requests()
        parity.CACHE.clear()
        before = self.immich_requests()
        with mock.patch.object(managed_parity_view, "WEB_LIMIT", 1), mock.patch.object(managed_parity, "BATCH", 1):
            self.get()
        self.assertLess(self.immich_requests() - before, whole)


class BudgetTests(ParityApiCase):
    def test_a_batch_never_takes_more_than_the_budget_left(self):
        for limit in (1, 2, 3):
            parity.CACHE.clear()
            with mock.patch.object(managed_parity_view, "WEB_LIMIT", limit):
                _, found = self.get()
            with self.subTest(limit=limit):
                self.assertEqual((found["checked"], found["capped"]), (limit, True))

    def test_a_budget_met_exactly_at_the_end_of_the_records_is_not_capped(self):
        with mock.patch.object(managed_parity_view, "WEB_LIMIT", 4):
            _, found = self.get()
        self.assertEqual((found["checked"], found["capped"]), (4, False))


class CacheTests(ParityApiCase):
    def test_a_stopped_report_is_not_remembered_so_check_again_retries(self):
        with mock.patch.object(immich.ManagedReader, "custody_all", side_effect=immich.ImmichFailed("boom")):
            _, first = self.get()
        self.assertTrue(first["stopped"])
        _, second = self.get()
        self.assertEqual((second["stopped"], second["at_parity"]), (False, 4))

    def test_a_removed_key_is_noticed_before_a_cached_answer_is_served(self):
        self.get()
        with db.session(self.world.engine, writing=True) as opened:
            opened.scalar(select(Person).where(Person.slug == "jo")).immich_api_key_sealed = None
        _, found = self.get()
        self.assertEqual((found["ready"], found["code"], found["checked"]), (False, "no_key", 0))

    def test_a_changed_immich_user_is_not_served_the_old_answer(self):
        self.get()
        with db.session(self.world.engine, writing=True) as opened:
            opened.scalar(select(Person).where(Person.slug == "jo")).immich_user_id = SAM_USER
        _, found = self.get()
        self.assertFalse(found["ready"])


    def test_a_second_request_within_a_minute_is_answered_without_asking_immich(self):
        _, first = self.get()
        asked = self.immich_requests()
        self.when[0] += managed_parity_view.TTL_SECONDS - 1
        _, second = self.get()
        self.assertEqual((self.immich_requests(), second), (asked, first))

    def test_after_a_minute_immich_is_asked_again_and_the_time_moves(self):
        self.get()
        asked = self.immich_requests()
        self.when[0] += managed_parity_view.TTL_SECONDS + 1
        _, again = self.get()
        self.assertGreater(self.immich_requests(), asked)
        self.assertEqual(again["checked_at"], self.when[0])

    def test_a_refusal_is_not_remembered(self):
        with mock.patch.object(managed_parity_command, "open_reader", return_value=managed_parity_command.Refusal("refused", "Immich said no")):
            status, found = self.get()
        self.assertEqual((status, found["ready"], found["code"]), (200, False, "refused"))
        status, found = self.get()
        self.assertEqual((status, found["ready"]), (200, True))

    def test_many_requests_at_once_make_one_comparison(self):
        calls = []
        real = managed_parity_view.web_facts
        gate = threading.Event()

        def counted(opened, person, reader):
            calls.append(person.id)
            gate.wait(0.3)
            return real(opened, person, reader)

        results = []
        with mock.patch.object(managed_parity_view, "web_facts", counted):
            threads = [threading.Thread(target=lambda: results.append(self.get()[0])) for _ in range(5)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        self.assertEqual((results, len(calls)), ([200] * 5, 1))


class NotReadyTests(ParityApiCase):
    def test_a_sign_in_with_no_person_gets_a_plain_answer_and_no_data(self):
        self.signed_in("nobody@example.com")
        before = self.immich_requests()
        status, found = self.get()
        self.assertEqual(self.immich_requests(), before)
        self.assertEqual((status, found["ready"], found["code"]), (200, False, "no_person"))
        self.assertEqual((found["checked"], found["sections"], found["checked_at"]), (0, [], None))

    def test_an_unverified_email_is_not_a_person(self):
        self.signed_in(JO, verified=False)
        _, found = self.get()
        self.assertEqual((found["ready"], found["code"]), (False, "no_person"))

    def test_a_person_with_no_immich_key_is_told_so(self):
        with db.session(self.world.engine, writing=True) as opened:
            opened.scalar(select(Person).where(Person.slug == "jo")).immich_api_key_sealed = None
        _, found = self.get()
        self.assertEqual((found["ready"], found["code"], found["reason"]), (False, "no_key", parity.NO_KEY))

    def test_immich_refusing_the_key_is_a_plain_answer_with_its_reason(self):
        self.world.fake.state.permissions = ()
        _, found = self.get()
        self.assertEqual((found["ready"], found["code"]), (False, "refused"))
        self.assertIn("Immich did not accept this person's user and key", found["reason"])

    def test_immich_being_down_is_an_error_the_page_can_retry(self):
        self.world.fake.stop()
        status, found = self.get()
        self.assertEqual(status, 503)
        self.assertIn("Immich could not be reached", found["error"])
        self.assertNotIn("key", found["error"])
        self.assertTrue(found["error"].endswith("nothing was compared"))

    def test_immich_stopping_midway_is_reported_not_hidden(self):
        with mock.patch.object(immich.ManagedReader, "custody_all", side_effect=immich.ImmichFailed("boom")):
            status, found = self.get()
        self.assertEqual(status, 200)
        self.assertTrue(found["stopped"])
        self.assertEqual(found["at_parity"], 0)


class ScopeTests(ParityApiCase):
    def setUp(self):
        super().setUp()
        with db.session(self.world.engine, writing=True) as opened:
            sam = opened.scalar(select(Person).where(Person.slug == "sam"))
            sam.immich_user_id = SAM_USER
            opened.add(ManagedAssetVersion(person_id=sam.id, owner_id=SAM_USER, asset_id="55555555-5555-4555-8555-555555555555", sha1=SAM_SHA, bytes=10, kind="IMAGE",
                                           metadata_snapshot="{}", seen_at=1.0, state="bytes_verified", bytes_verified_at=1.0))

    def test_a_person_sees_only_their_own_counts(self):
        _, mine = self.get()
        self.signed_in(SAM)
        _, theirs = self.get()
        self.assertEqual(mine["versions"], 4)
        self.assertEqual((theirs["ready"], theirs["code"]), (False, "no_key"))
        self.assertEqual((theirs["versions"], theirs["receipts"], theirs["checked"]), (0, 0, 0))
        self.assertNotIn(SAM_SHA, b"".join(self.replies).decode())

    def test_the_comparison_reads_only_the_signed_in_persons_records(self):
        seen = []
        real = managed_parity.run

        def watched(opened, person, *rest):
            seen.append(person.slug)
            return real(opened, person, *rest)

        with mock.patch.object(managed_parity, "run", watched):
            self.get()
        self.assertEqual(seen, ["jo"])

    def test_a_query_naming_another_person_changes_nothing(self):
        _, plain = self.get()
        parity.CACHE.clear()
        _, asked = self.get("/api/parity?person=2&slug=sam")
        self.assertEqual(plain, asked)


class ShapeTests(unittest.TestCase):
    def test_the_route_is_a_session_route_that_only_reads(self):
        found = {f"{route.method} {route.path}": route.auth for route in routes.ROUTES}
        self.assertEqual(found["GET /api/parity"], "session")
        self.assertEqual([key for key in found if "/api/parity" in key], ["GET /api/parity"])

    def test_every_mismatch_and_exception_code_has_a_plain_sentence(self):
        for code in managed_parity.MISMATCHES:
            with self.subTest(code=code):
                self.assertIn(code, managed_parity_view.MISMATCH_TEXT)
        codes = set(managed_parity.EXCEPTIONS) | set(backfill.REASONS) | set(managed_metadata.REASONS)
        for code in codes - {"compound_held"}:
            with self.subTest(code=code):
                self.assertNotEqual(managed_parity_view.describe("held", code), managed_parity_view.UNKNOWN)

    def test_a_held_live_photo_names_its_reason_and_an_unknown_one_is_still_said(self):
        self.assertIn("one half of a live photo is missing", managed_parity_view.describe("compounds", "compound_held:live_partial").lower())
        self.assertEqual(managed_parity_view.describe("held", "something_new"), managed_parity_view.UNKNOWN)

    def test_no_plain_sentence_names_a_command_or_a_file(self):
        texts = [*managed_parity_view.MISMATCH_TEXT.values(), *managed_parity_view.CODE_TEXT.values(), *managed_parity_view.GROUP_CODE_TEXT.values(),
                 *managed_parity_view.EXCEPTION_TITLE.values()]
        for text in texts:
            with self.subTest(text=text):
                self.assertNotIn("python run.py", text)
                self.assertNotRegex(text, r"\.(JPG|HEIC|xmp)\b")



class RunLimitTests(unittest.TestCase):
    def reader(self, world):
        return managed_parity_command.reader_for(world.settings, world.jo())

    def test_a_limit_stops_at_a_batch_and_names_where_it_stopped(self):
        world = clean_world(self)
        with mock.patch.object(managed_parity, "BATCH", 1):
            report = managed_parity.run(world.opened, world.jo(), self.reader(world), None, False, 2)
        self.assertEqual((sum(report.checked.values()), report.capped is not None, report.stopped), (2, True, None))
        self.assertEqual((report.capped.group, report.capped.last), ("v", 0))

    def test_no_limit_never_caps_and_the_command_is_unchanged(self):
        world = clean_world(self)
        with mock.patch.object(managed_parity, "BATCH", 1):
            report = managed_parity.run(world.opened, world.jo(), self.reader(world))
        self.assertEqual((sum(report.checked.values()), report.capped), (4, None))

    def test_a_capped_report_is_never_parity_even_with_nothing_wrong(self):
        world = clean_world(self)
        with mock.patch.object(managed_parity, "BATCH", 1):
            found = managed_parity_command.facts(world.opened, world.jo(), self.reader(world), None, 1, True)
        self.assertEqual((found.complete(), managed_parity_command.code_of(found)), (False, managed_parity_command.PARTIAL))

    def test_a_report_that_skips_the_read_back_is_never_parity(self):
        world = clean_world(self)
        found = managed_parity_command.facts(world.opened, world.jo(), self.reader(world), None, None, False)
        self.assertEqual((found.mismatched(), found.left(), found.complete()), (0, 0, False))


class DemoTests(unittest.TestCase):
    def setUp(self):
        demo.parity_state("disagreements")
        self.addCleanup(demo.parity_state, "disagreements")
        parity.CACHE.clear()

    def served(self, demo_on=True):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        engine = db.make_engine(f"sqlite:///{root / 'demo.db'}")
        self.addCleanup(engine.dispose)
        db.Base.metadata.create_all(engine)
        (root / "photos").mkdir()
        settings = settings_from(DARKROOM_DEMO="1", DARKROOM_PHOTOS_ROOT=str(root / "photos"), DARKROOM_DATA_DIR=str(root / "data"))
        with db.session(engine) as opened, mock.patch.object(tls, "urlopen", side_effect=AssertionError):
            demo.seed(opened, Photos(root / "photos"), settings, date(2026, 6, 15))
            token = demo.sign_in(opened, settings, utc_now().timestamp())
        base, _ = start_server(self, settings, engine)
        self.engine = engine
        return base, {"Cookie": f"{auth.SESSION_COOKIE}={token}", "Content-Type": "application/json"}

    def test_a_demo_server_shows_a_made_up_comparison_without_asking_immich(self):
        base, headers = self.served()
        with mock.patch.object(tls, "urlopen", side_effect=AssertionError):
            status, _, body = fetch(base, "GET", "/api/parity", headers)
        found = json.loads(body)
        self.assertEqual((status, found["ready"], found["mismatch_total"] > 0, found["exception_total"] > 0), (200, True, True, True))
        self.assertTrue(all(len(line["text"]) > 10 for section in found["sections"] for line in section["lines"]))

    def resolve_every_hold(self, engine, chosen):
        with db.session(engine, writing=True) as opened:
            decided = select(ManagedHoldResolution.receipt_id).where(ManagedHoldResolution.state.in_(hold_resolutions.OPEN))
            for receipt in opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.metadata_hold.in_(tuple(HOLD_ACTIONS)), ManagedImportReceipt.id.not_in(decided))):
                action = next((action for action in HOLD_ACTIONS[receipt.metadata_hold] if chosen(action)), None)
                if action is not None:
                    opened.add(ManagedHoldResolution(receipt_id=receipt.id, hold=receipt.metadata_hold, action=action, state="recorded", decided_at=1.0,
                                                     offset_minutes=60 if action in HOLD_RESOLUTION_OFFSET_ACTIONS else None,
                                                     taken_local="2026-09-12T14:03:22" if action == "capture_time" else None))

    def hold_backfill_photos_and_skip_them(self, engine):
        with db.session(engine, writing=True) as opened:
            rows = list(opened.scalars(select(ManagedBackfillItem).where(ManagedBackfillItem.reason == "live_partial").order_by(ManagedBackfillItem.id)))
            receipts = list(opened.scalars(select(ManagedImportReceipt).where(ManagedImportReceipt.metadata_hold == "unknown_offset").order_by(ManagedImportReceipt.id)))[:len(rows)]
            self.assertEqual((len(rows), len(receipts)), (2, 2))
            for row, receipt in zip(rows, receipts, strict=True):
                row.receipt_id = receipt.id
                opened.add(ManagedHoldResolution(receipt_id=receipt.id, hold="unknown_offset", action="skip", state="recorded", decided_at=1.0))

    def hold_one_backfill_photo_undecided(self, engine):
        with db.session(engine, writing=True) as opened:
            row = opened.scalars(select(ManagedBackfillItem).where(ManagedBackfillItem.reason == "live_partial").order_by(ManagedBackfillItem.id)).first()
            decided = select(ManagedHoldResolution.receipt_id).where(ManagedHoldResolution.state.in_(hold_resolutions.OPEN))
            row.receipt_id = opened.scalars(select(ManagedImportReceipt.id).where(ManagedImportReceipt.metadata_hold == "unknown_offset", ManagedImportReceipt.id.not_in(decided))
                                            .order_by(ManagedImportReceipt.id)).first()

    def photos_of(self, engine, person_id, group, code):
        receipt, intent = ManagedImportReceipt, ManagedImportIntent
        with db.session(engine) as opened:
            if group in ("held", "pending enrichment"):
                hold = "not_enriched" if group == "pending enrichment" else code
                return {("hold", number) for number in opened.scalars(select(receipt.id).join(intent, intent.id == receipt.intent_id)
                                                                     .where(intent.person_id == person_id, intent.kind == "import", receipt.state != "committed",
                                                                            receipt.metadata_hold == hold))}
            if group == "holds":
                return {("hold", number) for number in opened.scalars(select(ManagedHoldResolution.receipt_id).join(receipt, receipt.id == ManagedHoldResolution.receipt_id)
                                                                     .join(intent, intent.id == receipt.intent_id)
                                                                     .where(intent.person_id == person_id, ManagedHoldResolution.state == "recorded"))}
            if group == "review":
                return {("review", number) for number in opened.scalars(select(ReviewItem.id).join(DedupeDecision, DedupeDecision.id == ReviewItem.decision_id)
                                                                       .where(DedupeDecision.person_id == person_id, ReviewItem.status == "pending"))}
            rows = list(opened.scalars(select(ManagedBackfillItem).where(ManagedBackfillItem.person_id == person_id, ManagedBackfillItem.reason == code)))
            keys = [prefix + str(row.item_id) for row in rows for prefix in (holds.BACKFILL_SINGLE, holds.BACKFILL_HALF)]
            held = opened.scalars(select(receipt.id).where(or_(receipt.id.in_([row.receipt_id for row in rows if row.receipt_id is not None]), receipt.resource_key.in_(keys))))
            return {("backfill", row.id) for row in rows} | {("hold", number) for number in held}

    def listed(self, base, headers, path):
        found = json.loads(fetch(base, "GET", "/api" + path + ("&" if "?" in path else "?") + "grouped=0", headers)[2])
        self.assertLessEqual(found["total"], found["page_size"])
        return {(row["kind"], row["id"]) for row in found["rows"]}

    def test_every_link_opens_the_narrowest_list_that_holds_all_the_lines_photos_on_its_tab_whatever_was_decided(self):
        choices = {"nothing decided": lambda engine: self.resolve_every_hold(engine, lambda action: False),
                   "skipped": lambda engine: self.resolve_every_hold(engine, lambda action: action == "skip"),
                   "a decision waiting": lambda engine: self.resolve_every_hold(engine, lambda action: action not in ("skip", *hold_resolutions.POST_UPLOAD)),
                   "being read back": lambda engine: self.resolve_every_hold(engine, lambda action: action in hold_resolutions.POST_UPLOAD),
                   "backfill photos held and skipped": self.hold_backfill_photos_and_skip_them,
                   "one backfill photo held, undecided, beside its reason's row": self.hold_one_backfill_photo_undecided}
        for label, decide in choices.items():
            with self.subTest(decided=label):
                parity.CACHE.clear()
                base, headers = self.served()
                decide(self.engine)
                with db.session(self.engine) as opened:
                    person = opened.scalar(select(Person.id).where(Person.slug == "avery"))
                tabs = {state: self.listed(base, headers, f"/exceptions?state={state}&person={person}") for state in ("needs_you", "on_it")}
                found = json.loads(fetch(base, "GET", "/api/parity", headers)[2])
                lines = [(section["group"], line) for section in found["sections"] for line in section["lines"] if section["group"] in ("backfill", "held", "pending enrichment", "review", "holds")]
                self.assertTrue(any(line["link"] for _, line in lines))
                for group, line in lines:
                    photos = self.photos_of(self.engine, person, group, line["code"])
                    shown = {state: photos & tabs[state] for state in tabs}
                    with self.subTest(code=line["code"], link=line["link"]):
                        if not shown["needs_you"] and not shown["on_it"]:
                            self.assertIsNone(line["link"])
                            continue
                        path = line["link"]["path"]
                        query = parse_qs(urlsplit(path).query)
                        state = query.get("state", ["needs_you"])[0]
                        self.assertEqual((state, query["person"]), ("needs_you" if shown["needs_you"] else "on_it", [str(person)]))
                        self.assertLessEqual(shown[state], self.listed(base, headers, path))

    def test_each_demo_state_shows_its_own_page(self):
        base, headers = self.served()
        seen = {}
        for state in demo.PARITY_STATES:
            self.assertEqual(fetch(base, "POST", "/api/demo/parity", headers, json.dumps({"state": state}).encode())[0], 200)
            status, _, body = fetch(base, "GET", "/api/parity", headers)
            found = json.loads(body)
            seen[state] = (status, found.get("ready"), found.get("code"), found.get("stopped"))
        self.assertEqual(seen, {"disagreements": (200, True, None, False), "stopped": (200, True, None, True),
                                "no_key": (200, False, "no_key", False)})

    def test_the_demo_state_route_refuses_what_it_does_not_know_and_a_server_that_is_not_a_demo(self):
        base, headers = self.served()
        for body in (b"{}", b'{"state": "sideways"}'):
            self.assertEqual(fetch(base, "POST", "/api/demo/parity", headers, body)[0], 400)
        engine = own_database(self)
        base, _ = start_server(self, settings_from(DARKROOM_ALLOW_NO_AUTH="1"), engine)
        status, _, _ = fetch(base, "POST", "/api/demo/parity", {"Content-Type": "application/json", "Origin": base}, b'{"state": "stopped"}')
        self.assertEqual(status, 404)


class WholeBatchBudgetTests(unittest.TestCase):
    class Gone:
        def custody_all(self, asset_ids, deadline=None):
            return immich.CustodyReads({}, tuple(asset_ids), True)

        def custody(self, asset_id):
            raise immich.NotVisible("not readable")

        def verify_original(self, asset_id, sha1, size):
            raise AssertionError("no read-back is asked for")

    def run_with(self, extra_versions, limit):
        world = clean_world(self)
        with db.session(world.engine, writing=True) as opened:
            person = opened.scalar(select(Person).where(Person.slug == "jo"))
            for number in range(extra_versions):
                opened.add(ManagedAssetVersion(person_id=person.id, owner_id=str(person.immich_user_id), asset_id=f"00000000-0000-4000-8000-{number:012d}",
                                               sha1=f"{number:040x}", bytes=10, kind="IMAGE", metadata_snapshot="{}", seen_at=1.0, state="bytes_verified",
                                               bytes_verified_at=1.0))
        world.opened.expire_all()
        return managed_parity.run(world.opened, world.jo(), self.Gone(), None, False, limit)

    def test_a_group_that_ends_off_a_batch_boundary_does_not_let_the_next_batch_overshoot(self):
        report = self.run_with(246, 200)
        self.assertEqual((sum(report.checked.values()), report.capped is not None, managed_parity.BATCH), (200, True, 100))

    def test_a_limit_that_is_a_whole_number_of_batches_stops_exactly(self):
        report = self.run_with(296, 200)
        self.assertEqual((sum(report.checked.values()), report.capped is not None), (200, True))

    def test_a_budget_that_ends_exactly_at_the_last_record_is_not_capped(self):
        report = self.run_with(196, 200)
        self.assertEqual((sum(report.checked.values()), report.capped), (200, None))

    def test_a_library_one_record_over_the_budget_is_capped(self):
        report = self.run_with(197, 200)
        self.assertEqual((sum(report.checked.values()), report.capped is not None), (200, True))


class DistinctPhotoTests(unittest.TestCase):
    def counts(self, world):
        rows = managed_parity.listed(world.opened, world.jo())
        return rows, managed_parity.waiting_photos(world.opened, world.jo(), rows)

    def test_a_backfill_same_shot_photo_is_uploaded_and_listed_nowhere(self):
        world = ParityWorld.prepared(self, "seeded")[0]
        with asking():
            world.backfill()
        rows, waiting = self.counts(world)
        groups = {(row.group, row.code): row.count for row in rows}
        self.assertNotIn(("backfill", "same_shot"), groups)
        self.assertNotIn(("held", "same_shot"), groups)
        self.assertEqual((sum(groups.values()), waiting), (2, 2))

    def test_each_groups_own_count_is_unchanged_by_the_distinct_total(self):
        world = ParityWorld.prepared(self, "seeded")[0]
        with asking():
            world.backfill()
        before = [(row.group, row.code, row.count) for row in managed_parity.listed(world.opened, world.jo())]
        self.counts(world)
        self.assertEqual([(row.group, row.code, row.count) for row in managed_parity.listed(world.opened, world.jo())], before)

    def test_an_unsettled_photo_inside_an_unfinished_export_counts_once(self):
        world = ImportWorld.ran(self, three, 1)[0]
        world.opened.execute(update(Export).values(status="importing"))
        entry = world.opened.execute(select(TakeoutEntry).where(TakeoutEntry.kind == "media")).scalars().first()
        world.opened.execute(update(TakeoutEntry).where(TakeoutEntry.id == entry.id).values(outcome="failed"))
        world.opened.commit()
        rows, waiting = self.counts(world)
        groups = {(row.group, row.code): row.count for row in rows}
        self.assertEqual((groups[("exports", "export_unfinished")], groups[("exports", "entry_unsettled")], waiting), (1, 1, 1))

    def test_an_unfinished_export_with_no_unsettled_photo_still_counts_as_one(self):
        world = ImportWorld.ran(self, three, 1)[0]
        world.opened.execute(update(Export).values(status="importing"))
        world.opened.commit()
        rows, waiting = self.counts(world)
        self.assertEqual(({(row.group, row.code): row.count for row in rows}, waiting), ({("exports", "export_unfinished"): 1}, 1))

    def test_the_page_total_is_the_distinct_count_and_each_section_keeps_its_own(self):
        world = ParityWorld.prepared(self, "seeded")[0]
        with asking():
            world.backfill()
        rows, waiting = self.counts(world)
        found = managed_parity_command.Facts(False, "on", managed_parity.Report(), rows, None, 0, 0, 0, waiting)
        view = managed_parity_view.build(found, 1.0)
        self.assertEqual((view.exception_total, sum(section.count for section in view.sections)), (2, 2))


class UnfinishedExportTests(unittest.TestCase):
    def unfinished(self):
        world = ImportWorld.ran(self, three, 1)[0]
        world.opened.execute(update(Export).values(status="importing"))
        world.opened.commit()
        return world

    def waiting(self, world):
        rows = managed_parity.listed(world.opened, world.jo())
        return {(row.group, row.code): row.count for row in rows}, managed_parity.waiting_photos(world.opened, world.jo(), rows)

    def test_one_pending_receipt_in_an_unfinished_import_totals_one(self):
        world = self.unfinished()
        world.reopen_receipt(world.receipt_rows()[0], None)
        groups, total = self.waiting(world)
        self.assertEqual((groups, total), ({("in progress", "in_progress"): 1, ("exports", "export_unfinished"): 1}, 1))

    def test_one_pending_same_shot_hold_in_an_unfinished_import_totals_one(self):
        world = self.unfinished()
        row = world.receipt_rows()[0]
        world.reopen_receipt(row, "same_shot")
        world.opened.add(ManagedSameShotHold(person_id=world.ids["jo"], owner_id=OWNER, receipt_id=row.id, found_at=1.0, candidates="{}"))
        world.opened.commit()
        groups, total = self.waiting(world)
        self.assertEqual((groups, total), ({("held", "same_shot"): 1, ("exports", "export_unfinished"): 1}, 1))

    def test_one_review_item_in_an_unfinished_import_totals_one(self):
        world = ImportWorld(self)
        world.run_managed(world.review_only, parts=1)
        world.opened.execute(update(Export).values(status="importing"))
        world.opened.commit()
        groups, total = self.waiting(world)
        self.assertEqual((groups, total), ({("review", "review_pending"): 1, ("exports", "export_unfinished"): 1}, 1))

    def test_an_unfinished_export_with_no_counted_photo_still_counts_as_one(self):
        world = self.unfinished()
        groups, total = self.waiting(world)
        self.assertEqual((groups, total), ({("exports", "export_unfinished"): 1}, 1))


class LivePhotoIdentityTests(unittest.TestCase):
    CASES = (
        ("an open Live Photo with its members and compound", dict(), 1),
        ("an open Live Photo and one other pending photo", dict(plain=1), 2),
        ("an open Live Photo and two other pending photos", dict(plain=2), 3),
        ("an open Live Photo whose still has a pending same-shot hold", dict(hold=True), 1),
        ("an open Live Photo with a hold and a pending photo", dict(hold=True, plain=1), 2),
        ("an open Live Photo in an unfinished export", dict(unfinished=True), 1),
        ("an open Live Photo and two pending photos in an unfinished export", dict(plain=2, unfinished=True), 3),
        ("an unfinished export with only committed photos", dict(live=False, unfinished=True), 1),
        ("a finished export with only committed photos", dict(live=False), 0),
    )

    def build(self, live=True, plain=0, hold=False, unfinished=False):
        world = ImportWorld.ran(self, with_live_photo, 1)[0]
        receipts = world.receipt_rows()
        members = [row for row in receipts if row.compound_key != row.resource_key]
        singles = [row for row in receipts if row.compound_key == row.resource_key]
        self.assertEqual((len(members), len(singles)), (2, 2))
        if live:
            world.opened.execute(update(ManagedCompound).values(committed_at=None, hold=None))
            world.opened.commit()
            world.reopen_receipt(members[0], "same_shot" if hold else None)
            world.reopen_receipt(members[1], None)
            if hold:
                world.opened.add(ManagedSameShotHold(person_id=world.ids["jo"], owner_id=OWNER, receipt_id=members[0].id, found_at=1.0, candidates="{}"))
                world.opened.commit()
        for row in singles[:plain]:
            world.reopen_receipt(row, None)
        if unfinished:
            world.opened.execute(update(Export).values(status="importing"))
            world.opened.commit()
        return world

    def test_every_combination_counts_each_photo_once(self):
        for name, options, expected in self.CASES:
            with self.subTest(name):
                world = self.build(**options)
                rows = managed_parity.listed(world.opened, world.jo())
                self.assertEqual(managed_parity.waiting_photos(world.opened, world.jo(), rows), expected, [(row.group, row.code, row.count) for row in rows])

    def test_the_groups_keep_their_own_counts(self):
        world = self.build()
        groups = {(row.group, row.code): row.count for row in managed_parity.listed(world.opened, world.jo())}
        self.assertEqual(groups, {("in progress", "in_progress"): 2, ("compounds", "compound_open"): 1})


class ResourceKeyTests(unittest.TestCase):
    def test_every_key_a_writer_builds_names_its_photo_and_anything_else_is_its_own_identity(self):
        table = (
            ("takeout-entry:12", ("e", 12)), ("backfill:media-item:7", ("m", 7)), ("media-item:7", ("m", 7)), ("review:3", ("k", 3)),
            ("takeout-entry:", ("u", "takeout-entry:")), ("media-item:x", ("u", "media-item:x")), ("media-item:" + "9" * 20, ("u", "media-item:" + "9" * 20)),
            ("somebody-new:5", ("u", "somebody-new:5")), ("12", ("u", "12")),
        )
        for key, expected in table:
            with self.subTest(key=key):
                self.assertEqual(managed_parity.resource_token(key), expected)

    def test_two_receipts_with_keys_nobody_knows_count_as_two_photos(self):
        found = managed_parity.Identities()
        found.count(found.receipt(1, "somebody-new:1", 1, "somebody-new:1", None))
        found.count(found.receipt(2, "somebody-new:2", 1, "somebody-new:2", None))
        self.assertEqual(found.total(), 2)

    def test_the_prefixes_equal_the_ones_the_writers_use(self):
        from darkroom.domain import backfill_live, managed_compound, managed_ingest, same_shot

        self.assertEqual(managed_parity.KEPT_KEY, managed_ingest.KEPT)
        self.assertEqual(managed_parity.RESOURCE_PREFIXES, ((managed_compound.TAKEOUT_ENTRY, "e"), (same_shot.BACKFILL_KEY, "m"), (backfill_live.MEDIA_KEY, "m"),
                                                            (managed_ingest.KEPT, "k")))
        self.assertEqual({prefix for prefix, _ in managed_parity.RESOURCE_PREFIXES}, {"takeout-entry:", "backfill:media-item:", "media-item:", "review:"})


class BackfillLivePhotoTests(unittest.TestCase):
    def build(self, compound=None, receipts=False, items=True, other=0):
        world = clean_world(self)
        person = world.jo()
        intent = world.opened.execute(select(ManagedImportIntent).where(ManagedImportIntent.person_id == person.id, ManagedImportIntent.kind == "backfill")).scalars().first()
        rows = list(world.opened.scalars(select(ManagedBackfillItem).where(ManagedBackfillItem.person_id == person.id).order_by(ManagedBackfillItem.id)))
        pair, extra = rows[:2], rows[2:2 + other]
        for row in pair if items else []:
            row.outcome, row.reason, row.receipt_id, row.version_id = "exception", "live_partial", None, None
        for row in extra:
            row.outcome, row.reason, row.receipt_id, row.version_id = "exception", "missing", None, None
        key = "backfill-live:made-up"
        keys = [f"media-item:{row.item_id}" for row in pair]
        if compound is not None:
            frozen = ManagedCompound(intent_id=intent.id, compound_key=key, kind="live_photo", hold=None if compound == "pending" else "compound_conflict", frozen_at=1.0)
            world.opened.add(frozen)
            world.opened.flush()
            for role, member in zip(("live_still", "live_video"), keys, strict=True):
                world.opened.add(ManagedCompoundMember(compound_id=frozen.id, intent_id=intent.id, resource_key=member, role=role, source_sha1="1" * 40, expected_bytes=1))
        if receipts:
            for member in keys:
                world.opened.add(ManagedImportReceipt(intent_id=intent.id, resource_key=member, compound_key=key, source_sha1="1" * 40, expected_bytes=1, expected_metadata="{}",
                                                      updated_at=1.0))
        world.opened.commit()
        rows = managed_parity.listed(world.opened, world.jo())
        return managed_parity.waiting_photos(world.opened, world.jo(), rows)

    def test_a_backfill_live_photo_counts_once_however_it_is_recorded(self):
        cases = (
            ("held compound with both items", dict(compound="held"), 1),
            ("pending compound with both items", dict(compound="pending"), 1),
            ("held compound with members and receipts, and both items", dict(compound="held", receipts=True), 1),
            ("pending compound with members and receipts, no item rows", dict(compound="pending", receipts=True, items=False), 1),
            ("both items only", dict(), 1 + 1),
            ("a held live photo and one other held photo", dict(compound="held", other=1), 2),
            ("a pending live photo with receipts and two other held photos", dict(compound="pending", receipts=True, other=2), 3),
        )
        for name, options, expected in cases:
            with self.subTest(name):
                self.assertEqual(self.build(**options), expected)


class StatementCountTests(ParityApiCase):
    def open_compounds(self, how_many, first=0):
        with db.session(self.world.engine, writing=True) as opened:
            person = opened.scalar(select(Person).where(Person.slug == "jo"))
            intent = opened.scalars(select(ManagedImportIntent).where(ManagedImportIntent.person_id == person.id)).first()
            for number in range(first, first + how_many):
                frozen = ManagedCompound(intent_id=intent.id, compound_key=f"live-{number}", kind="live_photo", hold=None, frozen_at=1.0)
                opened.add(frozen)
                opened.flush()
                for role in ("live_still", "live_video"):
                    opened.add(ManagedCompoundMember(compound_id=frozen.id, intent_id=intent.id, resource_key=f"media-item:{1000 + number * 2 + (role == 'live_video')}",
                                                     role=role, source_sha1="1" * 40, expected_bytes=1))

    def statements(self):
        parity.CACHE.clear()
        seen = []

        def listener(*arguments):
            seen.append(1)

        event.listen(self.world.engine, "before_cursor_execute", listener)
        try:
            status, found = self.get()
        finally:
            event.remove(self.world.engine, "before_cursor_execute", listener)
        self.assertEqual(status, 200)
        return len(seen), found

    def test_the_number_of_queries_does_not_grow_with_the_open_compounds(self):
        self.open_compounds(3)
        few, _ = self.statements()
        self.open_compounds(60, 3)
        many, found = self.statements()
        self.assertEqual(many, few)
        self.assertEqual(found["exception_total"] >= 60, True)

    def test_the_number_of_queries_does_not_grow_with_the_linked_lines(self):
        def reasons(chosen):
            with db.session(self.world.engine, writing=True) as opened:
                rows = opened.scalars(select(ManagedBackfillItem).order_by(ManagedBackfillItem.id))
                for row, reason in zip(rows, chosen, strict=False):
                    row.outcome, row.reason = "exception", reason
        def linked(found):
            return sum(1 for section in found["sections"] for line in section["lines"] if line["link"])
        reasons(("missing",))
        few, one = self.statements()
        reasons(("missing", "changed", "live_partial", "same_shot"))
        many, four = self.statements()
        self.assertEqual((many, linked(one), linked(four)), (few, 1, 4))

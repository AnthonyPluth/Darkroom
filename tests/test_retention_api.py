from collections import Counter
from unittest import mock

from sqlalchemy import MetaData, func, select
from sqlalchemy.orm import Session

from darkroom.domain import retention_gate, transfer_library
from darkroom.server import auth
from darkroom.server.common import Principal
from darkroom.storage import db
from darkroom.storage.models import DedupeDecision, Export, ExportPart, ImportRun, ManagedImportIntent, Person, TakeoutEntry, User
from tests.api_world import ApiCase
from tests.privacy import no_leaks

NOW = 2_000_000.0
JO_EMAIL = "jo.signed.in@example.test"
JO_OWNER = "11111111-1111-4111-8111-111111111111"
SAM_OWNER = "22222222-2222-4222-8222-222222222222"
JO_NAME = "retention-api-name-canary-jo.jpg"
SAM_NAME = "retention-api-name-canary-sam.jpg"
HELD_PATH = "retention-api-held-path-canary"
SHA_JO, SHA_SAM = "a" * 40, "b" * 40
REASONS = ["import_not_finished", "receipt_not_committed", "keeper_not_managed", "held_for_review", "metadata_not_in_immich", "release_pending", "held_copy_needed"]


class RetentionApiCase(ApiCase):
    def setUp(self):
        super().setUp()
        self.jo = self.person("Jo Example", email=JO_EMAIL)
        self.sam = self.person("Sam Example", email="sam.other@example.test")
        self.jo_account = self.account(self.jo["id"], "jo.photos@example.test")
        self.sam_account = self.account(self.sam["id"], "sam.photos@example.test")
        with db.session(self.engine, writing=True) as opened:
            opened.merge(User(sub=JO_EMAIL, email=JO_EMAIL, email_verified=True))
        patch = mock.patch.object(auth, "LOCAL_OWNER", Principal("session", JO_EMAIL, JO_EMAIL, "Jo", ()))
        patch.start()
        self.addCleanup(patch.stop)

    def waiting_export(self, export_id, person, account, owner, name, sha1, *, held=False, owner_person_id=None, created_at=1_700_000_000.0):
        with Session(self.engine) as opened:
            opened.add(Export(id=export_id, account_id=account["id"], kind="manual", status="imported", owner_person_id=owner_person_id, created_at=created_at))
            opened.flush()
            opened.get_one(Person, person["id"]).immich_user_id = owner
            opened.add_all([
                ImportRun(export_id=export_id, started=0, finished=NOW - 60.0, status="done"),
                ManagedImportIntent(person_id=person["id"], owner_id=owner, export_id=export_id, resource_manifest="{}", kind="import", created_at=1.0),
                ExportPart(export_id=export_id, number=1, filename=f"part-{export_id}.zip", status="done", ingest_state="ingested", entries=1),
                DedupeDecision(id=export_id, export_id=export_id, account_id=account["id"], person_id=person["id"], tier=5, reason="fixture", decided_by="auto", decided_at=1.0),
            ])
            opened.flush()
            opened.add(TakeoutEntry(export_id=export_id, part_number=1, name=name, kind="media", bytes=2, crc32=0, outcome="placed", decision_id=export_id, sha1=sha1,
                                    listed_at=1.0, held_path=HELD_PATH if held else None))
            opened.commit()

    def row_counts(self):
        meta = MetaData()
        with self.engine.connect() as connection:
            meta.reflect(connection)
            return {table.name: connection.execute(select(func.count()).select_from(table)).scalar_one() for table in meta.sorted_tables}


class ScopeTests(RetentionApiCase):
    def setUp(self):
        super().setUp()
        self.waiting_export(1, self.jo, self.jo_account, JO_OWNER, JO_NAME, SHA_JO, held=True)
        self.waiting_export(2, self.sam, self.sam_account, SAM_OWNER, SAM_NAME, SHA_SAM)

    def test_the_signed_in_person_sees_only_their_own_exports(self):
        with no_leaks(self, JO_NAME, SAM_NAME, HELD_PATH, JO_OWNER, SAM_OWNER, SHA_JO, SHA_SAM, replies=self.replies):
            status, reply = self.call("GET", "/api/retention")
        self.assertEqual(status, 200)
        self.assertEqual([export["id"] for export in reply["exports"]], [1])
        self.assertEqual(reply["exports"][0]["created_at"], 1_700_000_000.0)
        self.assertEqual(reply["exports"][0]["reasons"], reply["totals"])

    def test_the_other_persons_counts_are_not_in_the_totals(self):
        _, reply = self.call("GET", "/api/retention")
        with db.session(self.engine) as opened:
            mine = retention_gate.report_totals(retention_gate.waiting_report(opened, self.jo["id"]))
            everyone = retention_gate.report_totals(retention_gate.waiting_report(opened))
        self.assertEqual([(row["reason"], row["count"]) for row in reply["totals"]], list(mine))
        self.assertNotEqual(mine, everyone)
        self.assertEqual(sum(count for _, count in everyone), sum(count for _, count in mine) + 2)

    def test_the_second_person_signed_in_sees_only_theirs(self):
        sam_email = "sam.other@example.test"
        with db.session(self.engine, writing=True) as opened:
            opened.merge(User(sub=sam_email, email=sam_email, email_verified=True))
        with mock.patch.object(auth, "LOCAL_OWNER", Principal("session", sam_email, sam_email, "Sam", ())):
            status, reply = self.call("GET", "/api/retention")
        self.assertEqual(status, 200)
        self.assertEqual([export["id"] for export in reply["exports"]], [2])

    def test_an_export_follows_its_owner_not_its_accounts_default_person(self):
        with db.session(self.engine, writing=True) as opened:
            opened.get_one(Export, 2).owner_person_id = self.jo["id"]
        _, reply = self.call("GET", "/api/retention")
        self.assertEqual([export["id"] for export in reply["exports"]], [1, 2])
        with db.session(self.engine, writing=True) as opened:
            opened.get_one(Export, 1).owner_person_id = self.sam["id"]
        _, reply = self.call("GET", "/api/retention")
        self.assertEqual([export["id"] for export in reply["exports"]], [2])

    def test_a_sign_in_that_matches_no_person_is_refused_and_shows_nothing(self):
        stranger = "stranger.nobody@example.test"
        with db.session(self.engine, writing=True) as opened:
            opened.merge(User(sub=stranger, email=stranger, email_verified=True))
        with mock.patch.object(auth, "LOCAL_OWNER", Principal("session", stranger, stranger, "Stranger", ())):
            status, reply = self.call("GET", "/api/retention")
        self.assertEqual((status, reply), (409, {"error": transfer_library.NO_PERSON}))

    def test_an_unverified_email_is_refused(self):
        with db.session(self.engine, writing=True) as opened:
            opened.get_one(User, JO_EMAIL).email_verified = False
        status, reply = self.call("GET", "/api/retention")
        self.assertEqual((status, reply), (409, {"error": transfer_library.NO_PERSON}))

    def test_reasons_are_the_known_ones_in_the_fixed_order_with_whole_counts(self):
        _, reply = self.call("GET", "/api/retention")
        names = [row["reason"] for row in reply["totals"]]
        self.assertTrue(set(names) <= set(REASONS))
        self.assertEqual(names, sorted(names, key=REASONS.index))
        self.assertTrue(all(isinstance(row["count"], int) and row["count"] > 0 for row in reply["totals"]))

    def test_reading_it_writes_nothing(self):
        before = self.row_counts()
        self.call("GET", "/api/retention")
        self.assertEqual(self.row_counts(), before)

    def test_nothing_but_a_get_is_served(self):
        for method in ("POST", "PATCH", "PUT", "DELETE"):
            with self.subTest(method=method):
                status, _ = self.call(method, "/api/retention")
                self.assertIn(status, (404, 405))


class NothingWaitingTests(RetentionApiCase):
    def test_nothing_waiting_is_empty_lists_not_an_error(self):
        status, reply = self.call("GET", "/api/retention")
        self.assertEqual((status, reply), (200, {"totals": [], "exports": []}))

    def test_an_export_with_no_files_left_is_not_listed(self):
        self.waiting_export(1, self.jo, self.jo_account, JO_OWNER, JO_NAME, SHA_JO)
        with db.session(self.engine, writing=True) as opened:
            part = opened.get_one(ExportPart, 1)
            part.filename, part.free_state, part.freed_at = None, "freed", 5.0
        _, reply = self.call("GET", "/api/retention")
        self.assertEqual(reply, {"totals": [], "exports": []})


class SharedWithTheCommandLineTests(RetentionApiCase):
    def test_the_command_line_lines_are_the_same_numbers_the_route_returns(self):
        self.waiting_export(1, self.jo, self.jo_account, JO_OWNER, JO_NAME, SHA_JO, held=True)
        _, reply = self.call("GET", "/api/retention")
        with db.session(self.engine) as opened:
            lines = retention_gate.release_status(opened)
            scoped = retention_gate.release_status(opened, self.jo["id"])
        self.assertEqual(lines, scoped)
        self.assertEqual(lines[1:], [f"  {row['reason']}: {row['count']}" for row in reply["totals"]])

    def test_the_command_line_stays_install_wide(self):
        self.waiting_export(1, self.jo, self.jo_account, JO_OWNER, JO_NAME, SHA_JO)
        self.waiting_export(2, self.sam, self.sam_account, SAM_OWNER, SAM_NAME, SHA_SAM)
        with db.session(self.engine) as opened:
            everyone = Counter(dict(retention_gate.report_totals(retention_gate.waiting_report(opened))))
            mine = Counter(dict(retention_gate.report_totals(retention_gate.waiting_report(opened, self.jo["id"]))))
            theirs = Counter(dict(retention_gate.report_totals(retention_gate.waiting_report(opened, self.sam["id"]))))
            nobody = retention_gate.release_status(opened, 9999)
        self.assertEqual(everyone, mine + theirs)
        self.assertEqual(nobody, ["Managed files waiting:", "  none"])

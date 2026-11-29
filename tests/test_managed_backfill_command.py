import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import run
from darkroom import config
from darkroom.domain import backfill, managed_backfill_command, managed_switch, managed_switch_command
from darkroom.storage import db, secretbox
from darkroom.storage.models import (Event, Export, GoogleAccount, ManagedAssetVersion, ManagedBackfillItem, ManagedImportIntent, ManagedImportReceipt,
                                     ManagedSameShotHold, MediaItem, Person)
from tests.fakes.immich import FakeImmich, FakePerson
from tests.privacy import no_leaks
from tests.shared import add_person

OWNER = "11111111-1111-4111-8111-111111111111"
KEY = "backfill-person-key-canary"
SECRET = "k"
GRANTS = ("asset.download", "asset.read", "asset.upload", "server.about", "user.read")
SHA = "a" * 40
FILE = "IMG_4242-canary.JPG"


class CommandCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.fake = FakeImmich([FakePerson("jo-managed", OWNER, "lib-managed", KEY)]).start()
        self.addCleanup(self.fake.stop)
        self.fake.state.version, self.fake.state.permissions = "v3.4.1", GRANTS
        values = {"DARKROOM_PHOTOS_ROOT": str(self.root / "photos"), "DARKROOM_DATA_DIR": str(self.root / "data"), "DARKROOM_SECRET_KEY": SECRET,
                  "DARKROOM_PUBLIC_URL": "https://d.example", "IMMICH_URL": self.fake.url, "IMMICH_ADMIN_KEY": "admin-key"}
        patcher = mock.patch.dict(os.environ, values, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        with contextlib.redirect_stderr(io.StringIO()):
            run.migrate()
        self.engine = db.make_engine(db.database_url(config.load()))
        self.addCleanup(self.engine.dispose)
        with db.session(self.engine) as opened:
            add_person(opened, "jo")

    def keyed(self, user=OWNER, key=KEY):
        with db.session(self.engine, writing=True) as opened:
            person = opened.query(Person).one()
            person.immich_user_id = user
            person.immich_api_key_sealed = None if key is None else secretbox.seal(key, SECRET)

    def flag(self, value):
        with db.session(self.engine, writing=True) as opened:
            opened.query(Person).one().managed_backfill = value

    def stored(self):
        with db.session(self.engine) as opened:
            return opened.query(Person).one().managed_backfill

    def call(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = run.main(["managed-backfill", *args])
        return code, out.getvalue(), err.getvalue()

    def events(self):
        with db.session(self.engine) as opened:
            return [(row.type, row.subject, row.detail) for row in opened.query(Event).filter(Event.type == managed_backfill_command.EVENT).order_by(Event.id)]


class OnTests(CommandCase):
    def test_on_with_a_valid_key_sets_the_flag_records_an_event_and_runs_nothing(self):
        self.keyed()
        code, out, err = self.call("on", "--person", "jo")
        self.assertEqual((code, err, self.stored(), self.events()), (0, "", backfill.ON, [(managed_backfill_command.EVENT, "jo", "on")]))
        self.assertIn("Immich backfill on", out)
        self.assertIn(managed_backfill_command.ON_NOTE, out)
        self.assertNotIn("permissions are not checked", out)
        self.assertEqual([request for request in self.fake.requests() if request[0] == "POST"], [])

    def test_on_is_accepted_for_an_administrators_key_and_says_its_grants_are_not_checked(self):
        self.keyed()
        self.fake.state.admins = ("jo-managed",)
        self.fake.state.permissions = ("all",)
        code, out, _ = self.call("on", "--person", "jo")
        self.assertEqual((code, self.stored()), (0, backfill.ON))
        self.assertIn("its permissions are not checked", out)

    def test_on_is_refused_without_a_user_and_key_and_changes_nothing(self):
        for user, key in ((None, None), (OWNER, None), ("not-a-uuid", KEY)):
            with self.subTest(user=user, key=key):
                self.keyed(user=user, key=key)
                code, out, err = self.call("on", "--person", "jo")
                self.assertEqual((code, out, self.stored(), self.events()), (1, "", None, []))
                self.assertIn(managed_backfill_command.NO_KEY, err)

    def test_on_is_refused_for_a_key_that_belongs_to_someone_else(self):
        self.keyed(user="22222222-2222-4222-8222-222222222222")
        code, _, err = self.call("on", "--person", "jo")
        self.assertEqual((code, self.stored(), self.events()), (1, None, []))
        self.assertIn("does not belong to the expected person", err)
        self.assertIn("nothing was changed", err)

    def test_on_is_refused_for_a_key_with_the_wrong_grants(self):
        self.keyed()
        self.fake.state.permissions = (*GRANTS, "asset.delete")
        code, _, err = self.call("on", "--person", "jo")
        self.assertEqual((code, self.stored(), self.events()), (1, None, []))
        self.assertIn("approved import permissions", err)

    def test_on_is_refused_when_immich_is_down(self):
        self.keyed()
        self.fake.stop()
        code, _, err = self.call("on", "--person", "jo")
        self.assertEqual((code, self.stored(), self.events()), (1, None, []))
        self.assertIn("nothing was changed", err)

    def test_a_key_replaced_while_it_is_checked_is_checked_again(self):
        self.keyed()
        real = managed_switch_command.live_check
        replaced = []

        def check(settings, person, client=None):
            found = real(settings, person, client)
            if not replaced:
                replaced.append(1)
                self.keyed(key="another-key-canary")
            return found

        with mock.patch.object(managed_switch_command, "live_check", side_effect=check):
            code, _, err = self.call("on", "--person", "jo")
        self.assertEqual((code, self.stored(), self.events()), (1, None, []))
        self.assertIn("Immich refused the person key", err)

    def test_a_key_that_keeps_changing_is_refused_without_a_change(self):
        self.keyed()
        count = []

        def check(settings, person, client=None):
            count.append(1)
            self.keyed(key=f"another-key-canary-{len(count)}")

        with mock.patch.object(managed_switch_command, "live_check", side_effect=check):
            code, _, err = self.call("on", "--person", "jo")
        self.assertEqual((code, self.stored(), self.events()), (1, None, []))
        self.assertIn(managed_switch_command.CHANGED, err)

    def test_on_again_changes_nothing_and_asks_immich_nothing(self):
        self.keyed()
        self.flag(backfill.ON)
        before = len(self.fake.requests())
        code, out, _ = self.call("on", "--person", "jo")
        self.assertEqual((code, len(self.fake.requests()), self.events(), self.stored()), (0, before, [], backfill.ON))
        self.assertIn("already on", out)

    def test_on_does_not_touch_the_managed_imports_switch_whatever_it_says(self):
        self.keyed()
        for state in (None, "pausing", "on", "stopped"):
            with self.subTest(state=state), db.session(self.engine, writing=True) as opened:
                person = opened.query(Person).one()
                person.managed_imports, person.managed_imports_since, person.managed_backfill = state, 1.0, None
            code, out, _ = self.call("on", "--person", "jo")
            self.assertEqual((code, self.stored()), (0, backfill.ON))
            with db.session(self.engine) as opened:
                self.assertEqual(opened.query(Person).one().managed_imports, state)
            self.assertIn(f"({managed_backfill_command.imports_state(Person(managed_imports=state))})", out)


class OptionTests(CommandCase):
    def option(self):
        with db.session(self.engine) as opened:
            return opened.query(Person).one().managed_backfill_skip_gps

    def test_on_with_skip_missing_gps_stores_the_option_and_says_what_it_does(self):
        self.keyed()
        code, out, err = self.call("on", "--person", "jo", "--skip-missing-gps")
        self.assertEqual((code, err, self.option(), self.stored()), (0, "", True, backfill.ON))
        self.assertIn(managed_backfill_command.SKIP_ON, out)
        self.assertIn("Skip photos with missing GPS: yes", out)
        self.assertEqual(self.events(), [(managed_backfill_command.EVENT, "jo", "on"), (managed_backfill_command.EVENT, "jo", "skip_missing_gps on")])

    def test_the_option_is_turned_off_with_keep_missing_gps_while_the_backfill_stays_on(self):
        self.keyed()
        self.call("on", "--person", "jo", "--skip-missing-gps")
        code, out, _ = self.call("on", "--person", "jo", "--keep-missing-gps")
        self.assertEqual((code, self.option(), self.stored()), (0, None, backfill.ON))
        self.assertIn(managed_backfill_command.SKIP_OFF, out)
        self.assertIn("Skip photos with missing GPS: no", out)
        self.assertEqual(self.events()[-1], (managed_backfill_command.EVENT, "jo", "skip_missing_gps off"))

    def test_the_same_option_again_changes_nothing(self):
        self.keyed()
        self.call("on", "--person", "jo", "--skip-missing-gps")
        events = self.events()
        code, out, _ = self.call("on", "--person", "jo", "--skip-missing-gps")
        self.assertEqual((code, self.events()), (0, events))
        self.assertIn("already on", out)

    def test_a_refused_on_stores_no_option(self):
        code, _, _ = self.call("on", "--person", "jo", "--skip-missing-gps")
        self.assertEqual((code, self.option(), self.stored(), self.events()), (1, None, None, []))

    def test_the_option_survives_off_and_conflicting_or_misplaced_flags_are_usage_errors(self):
        self.keyed()
        self.call("on", "--person", "jo", "--skip-missing-gps")
        self.call("off", "--person", "jo")
        self.assertEqual(self.option(), True)
        for args in (("on", "--person", "jo", "--skip-missing-gps", "--keep-missing-gps"), ("status", "--person", "jo", "--skip-missing-gps"),
                     ("off", "--person", "jo", "--keep-missing-gps")):
            with self.subTest(args=args):
                self.assertEqual(self.call(*args)[0], 1)
        self.assertEqual(self.option(), True)


class OffTests(CommandCase):
    def test_off_clears_the_flag_records_an_event_and_says_a_run_in_flight_finishes(self):
        self.flag(backfill.ON)
        code, out, _ = self.call("off", "--person", "jo")
        self.assertEqual((code, self.stored(), self.events()), (0, None, [(managed_backfill_command.EVENT, "jo", "off")]))
        self.assertIn("Immich backfill off", out)
        self.assertIn(managed_backfill_command.OFF_NOTE, out)

    def test_off_again_changes_nothing(self):
        code, out, _ = self.call("off", "--person", "jo")
        self.assertEqual((code, self.stored(), self.events()), (0, None, []))
        self.assertIn("already off", out)

    def test_off_keeps_the_mapped_and_exception_state(self):
        self.flag(backfill.ON)
        self.record("missing")
        self.call("off", "--person", "jo")
        with db.session(self.engine) as opened:
            self.assertEqual(opened.query(ManagedBackfillItem).count(), 1)

    def record(self, reason, name=FILE, outcome="exception", item_id=None):
        with db.session(self.engine, writing=True) as opened:
            person = opened.query(Person).one()
            item = MediaItem(person_id=person.id, source="takeout", path=f"jo/google-only/{name}", sha1=SHA, bytes=5, indexed_at=1.0)
            opened.add(item)
            opened.flush()
            version_id = None
            if outcome == "mapped":
                version = ManagedAssetVersion(person_id=person.id, owner_id=OWNER, asset_id="asset-canary", sha1=SHA, bytes=5, kind="IMAGE", metadata_snapshot="{}", seen_at=1.0)
                opened.add(version)
                opened.flush()
                version_id = version.id
            opened.add(ManagedBackfillItem(person_id=person.id, item_id=item.id, outcome=outcome, reason=reason, version_id=version_id, checked_at=1.0, since=1.0))
            return item.id


class StatusTests(OffTests):
    def test_status_of_a_new_person_prints_the_state_and_changes_nothing(self):
        code, out, err = self.call("status", "--person", "jo")
        self.assertEqual((code, err, self.stored(), self.events()), (0, "", None, []))
        self.assertIn("Immich backfill off", out)
        self.assertIn("Immich user and key: missing", out)
        self.assertIn("Mapped to Immich: 0", out)
        self.assertIn("Exceptions: none", out)
        self.assertIn("Last backfill run: never", out)
        self.assertIn("Local items left to process: 0", out)
        self.assertIn("Same-shot photos held for a decision: 0", out)

    def test_status_counts_mapped_items_and_exceptions_by_reason_and_what_is_left(self):
        self.keyed()
        self.flag(backfill.ON)
        self.record(None, "a.JPG", outcome="mapped")
        self.record("missing", "b.JPG")
        self.record("missing", "c.JPG")
        self.record("same_shot", "d.JPG")
        self.record("pending", "e.JPG")
        with db.session(self.engine, writing=True) as opened:
            opened.add(MediaItem(person_id=opened.query(Person).one().id, source="takeout", path="jo/google-only/f.JPG", sha1=SHA, bytes=5, indexed_at=1.0))
            opened.add(Event(time=1000.0, type="managed_backfill_run", subject="jo", detail="mapped 1, exceptions 4"))
        code, out, _ = self.call("status", "--person", "jo")
        self.assertEqual(code, 0)
        self.assertIn("Immich backfill on", out)
        self.assertIn("Immich user and key: saved", out)
        self.assertIn("Mapped to Immich: 1", out)
        self.assertIn("not uploaded again): 0", out)
        self.assertIn(f"missing: 2 ({backfill.REASONS['missing']})", out)
        self.assertIn(f"same_shot: 1 ({backfill.REASONS['same_shot']})", out)
        self.assertIn("Last backfill run: ", out)
        self.assertNotIn("never", out)
        self.assertIn("Local items left to process: 3", out)

    def test_status_counts_pending_same_shot_holds_by_reason(self):
        with db.session(self.engine, writing=True) as opened:
            person = opened.query(Person).one()
            intent = ManagedImportIntent(person_id=person.id, export_id=None, owner_id=OWNER, resource_manifest="{}", created_at=1.0, kind="backfill")
            opened.add(intent)
            opened.flush()
            for number, (status, candidates) in enumerate((("pending", '{"edited": true}'), ("pending", "{}"), ("pending", "{}"), ("upload", "{}"))):
                receipt = ManagedImportReceipt(intent_id=intent.id, resource_key=f"k{number}", compound_key=f"k{number}", source_sha1=SHA, expected_bytes=1,
                                               expected_metadata="{}", updated_at=1.0)
                opened.add(receipt)
                opened.flush()
                opened.add(ManagedSameShotHold(person_id=person.id, owner_id=OWNER, receipt_id=receipt.id, found_at=1.0, candidates=candidates, status=status,
                                               resolved_at=None if status == "pending" else 2.0))
        _, out, _ = self.call("status", "--person", "jo")
        self.assertIn("Same-shot photos held for a decision: 3; edited copy: 1; not edited: 2", out)

    def test_status_says_the_managed_imports_state_is_independent(self):
        with db.session(self.engine, writing=True) as opened:
            opened.query(Person).one().managed_imports = "stopped"
        _, out, _ = self.call("status", "--person", "jo")
        self.assertIn(managed_backfill_command.INDEPENDENT.format(state="stopped"), out)
        self.assertEqual(managed_switch.state_of(Person(managed_imports="stopped")), "stopped")

    def test_an_unknown_managed_imports_state_is_named_unknown(self):
        with mock.patch.object(managed_switch, "state_of", return_value=None):
            _, out, _ = self.call("status", "--person", "jo")
        self.assertIn("(unknown)", out)

    def test_an_unknown_reason_is_described_without_failing(self):
        self.record("from_the_future")
        _, out, _ = self.call("status", "--person", "jo")
        self.assertIn(f"from_the_future: 1 ({managed_backfill_command.UNKNOWN_REASON})", out)

    def test_status_never_prints_a_file_name_or_path(self):
        self.record("missing", FILE)
        self.record(None, "mapped-canary.JPG", outcome="mapped")
        _, out, err = self.call("status", "--person", "jo")
        for private in (FILE, "mapped-canary", "google-only", "asset-canary"):
            self.assertNotIn(private, out + err)


class UsageTests(CommandCase):
    def test_missing_person_flag_or_action_and_unknown_person(self):
        for args in ((), ("on",), ("--person", "jo"), ("maybe", "--person", "jo")):
            with self.subTest(args=args):
                self.assertEqual(self.call(*args)[0], 1)
        code, _, err = self.call("on", "--person", "nobody")
        self.assertEqual((code, err.strip()), (1, "no person called nobody"))

    def test_managed_imports_still_reports_its_own_name_in_its_usage(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(run.main(["managed-imports"]), 1)
        self.assertIn("managed-imports needs", err.getvalue())

    def test_nothing_private_is_printed_or_stored(self):
        self.keyed()
        with db.session(self.engine, writing=True) as opened:
            export = Export(account_id=self.account(opened), kind="manual", google_id="g", status="imported", stage="placed")
            opened.add(export)
        with no_leaks(self, KEY, SECRET + "-unused-canary", self.fake.url, FILE, database=self.engine):
            for action in ("on", "status", "off", "status"):
                self.call(action, "--person", "jo")

    def account(self, opened):
        person = opened.query(Person).one()
        account = GoogleAccount(email="jo@example.com", default_person_id=person.id, created=1.0)
        opened.add(account)
        opened.flush()
        return account.id

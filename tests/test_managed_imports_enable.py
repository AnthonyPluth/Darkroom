import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import run
from darkroom import config
from darkroom.domain import managed_switch, managed_switch_command
from darkroom.storage import db, secretbox
from darkroom.storage.models import Event, Export, GoogleAccount, ManagedImportIntent, Person
from tests.fakes.immich import FakeImmich, FakePerson
from tests.privacy import no_leaks
from tests.shared import add_person

OWNER = "11111111-1111-4111-8111-111111111111"
KEY = "managed-person-key-canary"
SECRET = "k"
GRANTS = ("asset.download", "asset.read", "asset.upload", "server.about", "user.read")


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

    def state(self, state, intent=False):
        with db.session(self.engine, writing=True) as opened:
            person = opened.query(Person).one()
            person.managed_imports, person.managed_imports_since = state, 1.0
            if intent:
                opened.flush()
                opened.add(ManagedImportIntent(person_id=person.id, export_id=self.export("imported", opened), owner_id=OWNER, resource_manifest="{}", created_at=1.0, kind="import"))

    def export(self, status, opened=None):
        if opened is None:
            with db.session(self.engine, writing=True) as inside:
                return self.export(status, inside)
        person = opened.query(Person).one()
        account = GoogleAccount(email="jo@example.com", default_person_id=person.id, created=1.0)
        opened.add(account)
        opened.flush()
        found = Export(account_id=account.id, kind="manual", google_id="g", status=status, stage="placed", owner_person_id=person.id)
        opened.add(found)
        opened.flush()
        return found.id

    def now(self):
        with db.session(self.engine) as opened:
            return opened.query(Person).one().managed_imports

    def events(self):
        with db.session(self.engine) as opened:
            return [(row.type, row.detail) for row in opened.query(Event).filter(Event.type.in_(("managed_imports_set", "managed_imports_on"))).order_by(Event.id)]

    def waiting(self):
        with db.session(self.engine) as opened:
            return opened.query(Person).one().managed_switch_waiting

    def enable(self, at=5.0):
        with db.session(self.engine) as opened:
            person = opened.query(Person).one()
            return managed_switch_command.enable(opened, config.load(), person, at)

    def tick(self, at=5.0):
        with db.session(self.engine) as opened:
            return managed_switch_command.enable_waiting(opened, config.load(), at)

    def facts(self):
        with db.session(self.engine) as opened:
            return managed_switch_command.facts(opened, config.load(), opened.query(Person).one())


class EnableTests(CommandCase):
    def test_a_person_held_back_by_the_removed_pixel_source_setting_is_enabled_whatever_it_is_still_set_to(self):
        for value in ("0", "1", ""):
            with self.subTest(value=value):
                self.keyed()
                with db.session(self.engine, writing=True) as opened:
                    person = opened.query(Person).one()
                    person.managed_imports, person.managed_switch_waiting = None, "pixel_source"
                    opened.query(Event).delete()
                with mock.patch.dict(os.environ, {"DARKROOM_PIXEL_IMMICH_SOURCE": value}):
                    done = self.enable()
                self.assertTrue(done.ok, done.lines)
                self.assertEqual((self.now(), self.waiting(), [kind for kind, _ in self.events()][:1]), ("pausing", None, ["managed_imports_set"]))

    def test_a_person_with_a_valid_binding_is_switched_at_once_when_nothing_is_running(self):
        self.keyed()
        self.assertEqual(self.tick(), 1)
        with db.session(self.engine) as opened:
            managed_switch.advance(opened, config.load(), opened.query(Person).one(), 6.0)
        self.assertEqual((self.now(), self.waiting()), ("on", None))
        self.assertEqual(self.events(), [("managed_imports_set", "pausing"), ("managed_imports_on", "on")])

    def test_an_administrators_key_is_accepted_with_any_grants(self):
        self.fake.state.admins = ("jo-managed",)
        for permissions in (GRANTS, ("all",), (*GRANTS, "asset.delete")):
            self.fake.state.permissions = permissions
            with self.subTest(permissions=permissions):
                self.keyed()
                self.state(None)
                self.assertTrue(self.enable().ok)
                self.assertEqual(self.now(), "pausing")

    def test_the_person_stays_pausing_and_the_reason_names_the_old_way_export_that_is_running(self):
        self.keyed()
        export = self.export("downloading")
        self.tick()
        with db.session(self.engine) as opened:
            waited = managed_switch.advance(opened, config.load(), opened.query(Person).one(), 6.0)
        self.assertEqual((self.now(), waited), ("pausing", managed_switch.Waiting("old_way_export", (export,))))
        found = self.facts()
        self.assertEqual((found.state, found.waiting.code, found.waiting.exports), ("pausing", "old_way_export", (export,)))

    def test_a_person_without_a_user_and_key_keeps_the_old_way_and_the_status_says_why(self):
        done = self.enable()
        self.assertEqual((done.ok, self.now(), self.waiting(), self.events()), (False, None, "no_key", []))
        found = self.facts()
        self.assertEqual((found.state, found.key_saved, found.waiting.code, found.waiting.text), ("not_ready", False, "no_key", managed_switch.WAITING_REASONS["no_key"]))

    def test_a_key_that_belongs_to_someone_else_is_refused_and_recorded(self):
        self.keyed(user="22222222-2222-4222-8222-222222222222")
        done = self.enable()
        self.assertEqual((done.ok, self.now(), self.waiting(), self.events()), (False, None, "key_refused", []))
        self.assertIn("does not belong to the expected person", done.lines[0])

    def test_a_key_with_the_wrong_grants_is_refused_and_recorded(self):
        self.keyed()
        self.fake.state.permissions = (*GRANTS, "asset.delete")
        done = self.enable()
        self.assertEqual((done.ok, self.now(), self.waiting()), (False, None, "key_refused"))
        self.assertIn("approved import permissions", done.lines[0])

    def test_a_person_is_not_enabled_while_immich_is_down(self):
        self.keyed()
        self.fake.stop()
        done = self.enable()
        self.assertEqual((done.ok, self.now(), self.waiting()), (False, None, "immich_unavailable"))

    def test_an_immich_that_cannot_be_reached_is_not_a_refused_key_and_is_tried_again(self):
        self.keyed()
        self.fake.stop()
        done = self.enable(at=100.0)
        self.assertEqual((done.ok, self.now(), self.waiting()), (False, None, "immich_unavailable"))
        self.assertIn("could not be asked", done.lines[0])
        found = self.facts()
        self.assertEqual((found.waiting.code, found.waiting.text), ("immich_unavailable", managed_switch.WAITING_REASONS["immich_unavailable"]))
        self.assertNotIn("did not accept", found.waiting.text)
        self.assertFalse(self.enable(at=100.0 + managed_switch_command.RETRY_AFTER - 1).ok)
        self.assertEqual(self.waiting(), "immich_unavailable")

    def test_an_immich_server_error_is_unavailable_and_a_401_is_a_refused_key(self):
        self.keyed()
        self.fake.mode("500")
        self.enable(at=100.0)
        self.assertEqual(self.waiting(), "immich_unavailable")
        self.fake.mode("401")
        self.enable(at=100.0 + managed_switch_command.RETRY_AFTER)
        self.assertEqual(self.waiting(), "key_refused")

    def test_a_missing_immich_url_or_secret_key_is_unavailable_not_a_refused_key(self):
        self.keyed()
        with mock.patch.dict(os.environ, {"IMMICH_URL": ""}):
            self.assertFalse(self.enable(at=100.0).ok)
        self.assertEqual(self.waiting(), "immich_unavailable")
        self.state(None)
        with mock.patch.dict(os.environ, {"DARKROOM_SECRET_KEY": "another-secret"}):
            self.assertFalse(self.enable(at=1000.0).ok)
        self.assertEqual(self.waiting(), "immich_unavailable")

    def test_a_saved_immich_user_that_is_not_a_user_id_says_so_and_nothing_is_asked(self):
        self.keyed(user="demo-user-jo")
        before = len(self.fake.requests())
        done = self.enable()
        self.assertEqual((done.ok, self.now(), self.waiting(), len(self.fake.requests())), (False, None, "bad_user", before))
        self.assertEqual(self.facts().waiting.code, "bad_user")

    def test_a_refused_key_is_not_asked_about_again_for_five_minutes_and_then_is(self):
        self.keyed()
        self.fake.state.permissions = (*GRANTS, "asset.delete")
        self.enable(at=100.0)
        asked = len(self.fake.requests())
        self.fake.state.permissions = GRANTS
        self.assertFalse(self.enable(at=100.0 + managed_switch_command.RETRY_AFTER - 1).ok)
        self.assertEqual((len(self.fake.requests()), self.now()), (asked, None))
        self.assertTrue(self.enable(at=100.0 + managed_switch_command.RETRY_AFTER).ok)
        self.assertEqual((self.now(), self.waiting()), ("pausing", None))

    def test_a_key_replaced_while_it_is_checked_is_checked_again(self):
        self.keyed()
        real = managed_switch_command.live_refusal
        replaced = []

        def check(settings, person, client=None):
            found = real(settings, person, client)
            if not replaced:
                replaced.append(1)
                self.keyed(key="another-key-canary")
            return found

        with mock.patch.object(managed_switch_command, "live_refusal", side_effect=check):
            done = self.enable()
        self.assertEqual((done.ok, self.now(), self.waiting()), (False, None, "key_refused"))
        self.assertIn("Immich refused the person key", done.lines[0])

    def test_a_key_that_keeps_changing_is_refused_without_a_change(self):
        self.keyed()
        count = []

        def check(settings, person, client=None):
            count.append(1)
            self.keyed(key=f"another-key-canary-{len(count)}")

        with mock.patch.object(managed_switch_command, "live_refusal", side_effect=check):
            done = self.enable()
        self.assertEqual((done.ok, self.now(), self.events()), (False, None, []))
        self.assertIn(managed_switch_command.CHANGED, done.lines[0])

    def test_a_person_already_on_or_pausing_is_left_alone_and_immich_is_not_asked(self):
        self.keyed()
        for state in ("on", "pausing"):
            self.state(state)
            before = len(self.fake.requests())
            self.assertEqual((self.tick(), len(self.fake.requests()), self.events(), self.now()), (0, before, [], state))

    def test_a_failure_for_one_person_does_not_stop_the_tick(self):
        self.keyed()
        with mock.patch.object(managed_switch_command, "enable", side_effect=RuntimeError("boom")):
            self.assertEqual(self.tick(), 0)
        self.assertEqual(self.now(), None)

    def test_the_import_tick_enables_a_person_with_a_binding_before_it_imports(self):
        from darkroom.server import jobs

        self.keyed()
        jobs.build(config.load(), self.engine).run_one("imports", 5.0)
        self.assertEqual(self.now(), "on")

    def test_the_import_tick_leaves_a_person_without_a_binding_on_the_old_way(self):
        from darkroom.server import jobs

        jobs.build(config.load(), self.engine).run_one("imports", 5.0)
        self.assertEqual((self.now(), self.waiting(), self.events()), (None, "no_key", []))


class StatusTests(CommandCase):
    def test_each_state_is_described_without_changing_anything(self):
        for state, chip in ((None, "not_ready"), ("pausing", "pausing"), ("on", "on")):
            with self.subTest(state=state):
                self.state(state)
                found = self.facts()
                self.assertEqual((found.state, self.now(), found.since is None), (chip, state, state is None))
        self.assertEqual(self.events(), [])

    def test_not_ready_has_no_side_effect_and_a_recorded_reason(self):
        found = self.facts()
        self.assertEqual((found.side_effect, found.waiting.code, found.waiting.text), (None, None, managed_switch_command.NOTHING_RECORDED))

    def test_pausing_shows_the_side_effect_and_the_waiting_reason_and_on_does_not(self):
        self.state("pausing")
        with db.session(self.engine, writing=True) as opened:
            opened.query(Person).one().managed_switch_waiting = "reconcile"
        found = self.facts()
        self.assertEqual((found.side_effect, found.waiting.text), (managed_switch_command.SIDE_EFFECT, managed_switch.WAITING_REASONS["reconcile"]))
        self.state("on")
        self.keyed()
        found = self.facts()
        self.assertEqual((found.side_effect, found.waiting), (None, None))

    def test_an_on_person_who_lost_the_key_says_so(self):
        self.state("on")
        found = self.facts()
        self.assertEqual((found.state, found.key_saved, found.waiting.code), ("on", False, "no_key"))

    def test_pausing_before_the_first_try_and_with_an_unknown_reason(self):
        self.state("pausing")
        self.assertEqual(self.facts().waiting.text, managed_switch_command.NOTHING_RECORDED)
        with db.session(self.engine, writing=True) as opened:
            opened.query(Person).one().managed_switch_waiting = "from_the_future"
        self.assertEqual(self.facts().waiting.text, managed_switch_command.UNKNOWN_WAITING)

    def test_failed_old_way_exports_are_listed(self):
        self.state("pausing")
        export = self.export("failed")
        self.assertEqual(self.facts().given_up, (export,))

    def test_an_unknown_stored_state_is_reported(self):
        with mock.patch.object(managed_switch, "state_of", return_value=None):
            found = self.facts()
        self.assertIsNone(found.state)

    def test_durations_read_as_days_hours_or_minutes(self):
        self.assertEqual([managed_switch_command.duration(s) for s in (30, 300, 7500, 200000)], ["0 min", "5 min", "2 h 5 min", "2 d 7 h"])

    def test_nothing_private_is_printed_or_stored(self):
        self.keyed()
        with no_leaks(self, KEY, SECRET + "-unused-canary", self.fake.url, database=self.engine):
            self.tick()
            self.facts()

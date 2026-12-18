import ast
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sqlalchemy.exc import IntegrityError

import run
from darkroom import config, oidc
from darkroom.domain import enrich_gate, enrichment_command, immich_reconcile, managed_backfill_command, managed_switch_command, people, transfer_library
from darkroom.server import jobs
from darkroom.storage import db, secretbox
from darkroom.storage.models import Alert, AuthSession, Event, Person, User
from tests.fakes.immich import FakeImmich, FakePerson
from tests.privacy import no_leaks
from tests.shared import add_person, settings_from

OWNER = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
KEY = "enrichment-all-key-canary-0123"
OLD_KEY = "enrichment-scoped-key-canary-4567"
SECRET = "k"
EMAIL = "jo@example.test"
DAY = 86_400.0
NOW = 1_800_000_000.0
SIGN_IN = {"OIDC_ISSUER": "https://id.example", "OIDC_CLIENT_ID": "darkroom", "OIDC_ALLOWED_EMAILS": EMAIL, "OIDC_ALLOWED_GROUPS": "parents"}


class World(unittest.TestCase):
    sign_in = True

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.fake = FakeImmich([FakePerson("jo", OWNER, "lib-jo", KEY), FakePerson("sam", OTHER, "lib-sam", OLD_KEY)]).start()
        self.addCleanup(self.fake.stop)
        self.fake.state.admins = ("jo",)
        self.values = {"DARKROOM_PHOTOS_ROOT": str(self.root / "photos"), "DARKROOM_DATA_DIR": str(self.root / "data"), "DARKROOM_SECRET_KEY": SECRET,
                       "DARKROOM_PUBLIC_URL": "https://d.example", "IMMICH_URL": self.fake.url, "IMMICH_ADMIN_KEY": "admin-key", **(SIGN_IN if self.sign_in else {})}
        patcher = mock.patch.dict(os.environ, self.values, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        with contextlib.redirect_stderr(io.StringIO()):
            run.migrate()
        self.settings = config.load()
        self.engine = db.make_engine(db.database_url(self.settings))
        self.addCleanup(self.engine.dispose)
        with db.session(self.engine) as opened:
            person_id = add_person(opened, "jo")
            person = opened.get(Person, person_id)
            person.email, person.immich_user_id, person.immich_api_key_sealed = EMAIL, OWNER, secretbox.seal(OLD_KEY, SECRET)
            self.person_id = person_id

    def user(self, sub="jo-sub", email=EMAIL, groups=(), last_seen=NOW, **marks):
        with db.session(self.engine) as opened:
            opened.add(User(sub=sub, email=email, email_verified=True, groups=json.dumps(list(groups)), last_seen=last_seen, **marks))

    def opted_in(self, set_at=NOW - DAY, key=KEY):
        with db.session(self.engine) as opened:
            person = opened.get(Person, self.person_id)
            enrich_gate.opt_in(opened, self.settings, person, secretbox.seal(key, SECRET), set_at, "test")

    def person(self):
        with db.session(self.engine) as opened:
            return opened.get(Person, self.person_id)

    def events(self, *kinds):
        with db.session(self.engine) as opened:
            return [(row.type, row.subject, row.detail) for row in opened.query(Event).filter(Event.type.in_(kinds)).order_by(Event.id)]

    def alerts(self):
        with db.session(self.engine) as opened:
            return [(row.key, row.kind, row.closed is None, row.message) for row in opened.query(Alert).order_by(Alert.id)]

    def call(self, *args, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch("sys.stdin", io.StringIO(stdin)):
            code = run.main(["enrichment", *args])
        return code, out.getvalue(), err.getvalue()

    def sweep(self, at=NOW):
        with db.session(self.engine) as opened:
            return enrich_gate.sweep_keys(opened, self.settings, at)

    def assert_ended(self, reason):
        person = self.person()
        self.assertEqual((person.immich_api_key_sealed, person.immich_key_form, person.managed_enrichment, person.immich_key_ended_reason),
                         (None, None, None, reason))
        self.assertIn((f"enrich:key:{self.person_id}", enrich_gate.ALERT_KIND, True), [found[:3] for found in self.alerts()])
        message = next(found[3] for found in self.alerts() if found[0] == f"enrich:key:{self.person_id}")
        for words in ("reconcile, imports, backfill and Pixel copies", "revoke it in Immich"):
            self.assertIn(words, message)


class SignInTests(World):
    def test_an_email_admitted_person_idle_for_a_year_keeps_the_key(self):
        self.user(last_seen=NOW - 365 * DAY)
        self.opted_in()
        self.assertEqual(self.sweep(), 0)
        self.assertEqual(self.person().managed_enrichment, "on")

    def test_a_group_admitted_person_keeps_it_for_thirty_days_and_loses_it_after(self):
        self.user(email="jo@example.test", groups=("parents",), last_seen=NOW - 29 * DAY)
        with mock.patch.dict(os.environ, {**self.values, "OIDC_ALLOWED_EMAILS": "someone-else@example.test"}, clear=True):
            self.settings = config.load()
        self.opted_in()
        self.assertEqual(self.sweep(), 0)
        self.assertEqual(self.sweep(NOW + 2 * DAY), 1)
        self.assert_ended("sign_in_ended")

    def test_removal_from_the_allowed_emails_ends_the_key(self):
        self.user()
        self.opted_in()
        with mock.patch.dict(os.environ, {**self.values, "OIDC_ALLOWED_EMAILS": "someone-else@example.test"}, clear=True):
            self.settings = config.load()
        self.assertEqual(self.sweep(), 1)
        self.assert_ended("sign_in_ended")
        self.assertEqual(self.events(enrich_gate.KEY_ENDED, "immich_key_removed"),
                         [(enrich_gate.KEY_ENDED, "jo", "sign_in_ended"), ("immich_key_removed", "jo", None)])

    def test_no_matching_user_or_sign_in_not_configured_ends_the_key(self):
        self.user()
        self.opted_in()
        with db.session(self.engine) as opened:
            opened.get(User, "jo-sub").email_verified = False
        self.assertEqual(self.sweep(), 1)
        self.assert_ended("sign_in_ended")
        self.user(sub="jo-again")
        self.opted_in(set_at=NOW)
        self.settings = settings_from(**{name: value for name, value in self.values.items() if not name.startswith("OIDC_")})
        self.assertEqual(self.sweep(), 1)
        self.assert_ended("sign_in_ended")

    def test_a_refusal_marker_ends_a_key_set_before_it_and_not_one_set_after(self):
        self.user(access_refused_at=NOW - DAY)
        self.opted_in(set_at=NOW - DAY)
        self.assertEqual(self.sweep(), 1)
        self.assert_ended("sign_in_ended")
        self.opted_in(set_at=NOW - DAY + 1)
        self.assertEqual(self.sweep(), 0)
        self.assertEqual(self.person().managed_enrichment, "on")

    def test_a_provider_outage_ends_nothing(self):
        self.user()
        self.opted_in()
        with db.session(self.engine) as opened:
            found = AuthSession(token_hash="h", sub="jo-sub", created=NOW, refresh_token_sealed=secretbox.seal("r", SECRET), last_checked=NOW)
            opened.add(found)
            opened.flush()
            self.assertEqual(oidc.apply_answer(opened, self.settings, found, oidc.Asked("unreachable"), NOW), "unreachable")
        self.assertEqual(self.sweep(), 0)

    def test_an_unreadable_seal_ends_the_key(self):
        self.user()
        self.opted_in()
        self.settings = settings_from(**{**self.values, "DARKROOM_SECRET_KEY": "another"})
        self.assertEqual(self.sweep(), 1)
        self.assert_ended("key_unreadable")

    def test_a_missing_secret_key_ends_nothing(self):
        self.user()
        self.opted_in()
        self.settings = settings_from(**{name: value for name, value in self.values.items() if name != "DARKROOM_SECRET_KEY"})
        self.assertEqual(self.sweep(), 0)
        self.assertEqual(self.person().managed_enrichment, "on")

    def test_nobody_in_the_all_form_is_one_query_and_ends_nothing(self):
        self.assertEqual(self.sweep(), 0)
        self.assertEqual(self.alerts(), [])
        self.assertEqual(self.person().immich_api_key_sealed is not None, True)

    def test_the_sessions_job_sweeps_whatever_the_recheck_does(self):
        self.user()
        self.opted_in()
        with db.session(self.engine) as opened:
            opened.get(User, "jo-sub").access_refused_at = NOW
        with (mock.patch.object(jobs, "recheck_sessions", side_effect=RuntimeError("provider down")), self.assertRaises(RuntimeError),
              mock.patch.object(jobs.monitoring, "log") as logged):
            jobs.build(self.settings, self.engine, NOW).jobs["sessions.recheck"].run(NOW)
        self.assert_ended("sign_in_ended")
        logged.assert_any_call("enrichment keys ended", ended=1)


class MarkerTests(World):
    def session_of(self, token, sealed=True):
        with db.session(self.engine) as opened:
            opened.add(AuthSession(token_hash=token, sub="jo-sub", created=NOW, refresh_token_sealed=secretbox.seal("r", SECRET) if sealed else None,
                                   last_checked=NOW, expires=None if sealed else NOW + DAY))

    def answer(self, token, asked):
        with db.session(self.engine) as opened:
            return oidc.apply_answer(opened, self.settings, opened.get(AuthSession, token), asked, NOW + 10)

    def marks(self):
        with db.session(self.engine) as opened:
            found = opened.get(User, "jo-sub")
            return found.access_ended_at, found.access_refused_at

    def healthy(self):
        return oidc.Asked("answered", {"refresh_token": "r2"}, {"sub": "jo-sub", "email": EMAIL, "email_verified": True})

    def test_a_refusal_sets_both_marks_even_with_another_session_without_a_refresh_token(self):
        self.user()
        self.session_of("a")
        self.session_of("b", sealed=False)
        self.assertEqual(self.answer("a", oidc.Asked("refused")), "ended")
        self.assertEqual(self.marks(), (NOW + 10, NOW + 10))

    def test_both_orders_of_a_refused_and_a_healthy_session_end_a_key_set_before(self):
        for order in (("refused", "healthy"), ("healthy", "refused")):
            with self.subTest(order=order):
                with db.session(self.engine) as opened:
                    opened.query(AuthSession).delete()
                    opened.query(User).delete()
                self.user()
                self.opted_in(set_at=NOW)
                self.session_of("a")
                self.session_of("b")
                for token, kind in zip(("a", "b"), order, strict=True):
                    self.answer(token, oidc.Asked("refused") if kind == "refused" else self.healthy())
                ended, refused = self.marks()
                self.assertEqual(refused, NOW + 10)
                self.assertEqual(ended, None if order[-1] == "healthy" else NOW + 10)
                self.assertEqual(self.sweep(NOW + 20), 1)
                self.assert_ended("sign_in_ended")

    def test_not_allowed_after_remember_user_leaves_the_marks_set(self):
        self.user()
        self.session_of("a")
        outsider = oidc.Asked("answered", {}, {"sub": "jo-sub", "email": "out@example.test", "email_verified": True})
        self.assertEqual(self.answer("a", outsider), "ended")
        self.assertEqual(self.marks(), (NOW + 10, NOW + 10))

    def test_a_later_sign_in_clears_the_ended_mark_but_not_the_refusal_and_revives_no_key(self):
        self.user()
        self.opted_in(set_at=NOW)
        self.session_of("a")
        self.answer("a", oidc.Asked("not_allowed"))
        self.sweep(NOW + 20)
        with db.session(self.engine) as opened:
            oidc.remember_user(opened, oidc.Identity("jo-sub", EMAIL, None, (), True), NOW + 30)
        self.assertEqual(self.marks(), (None, NOW + 10))
        self.assertEqual((self.person().immich_api_key_sealed, self.person().managed_enrichment), (None, None))


class UsableKeyTests(World):
    def test_a_scoped_person_gets_their_key_as_before(self):
        with db.session(self.engine) as opened:
            person = opened.get(Person, self.person_id)
            self.assertEqual(enrich_gate.usable_key(self.settings, person, NOW), enrich_gate.UsableKey(OLD_KEY, "scoped"))
            self.assertEqual(immich_reconcile.person_key(self.settings, person), OLD_KEY)

    def test_an_opted_in_person_gets_the_all_form_only_while_they_can_sign_in(self):
        self.user()
        self.opted_in()
        with db.session(self.engine) as opened:
            person = opened.get(Person, self.person_id)
            self.assertEqual(enrich_gate.usable_key(self.settings, person, NOW), enrich_gate.UsableKey(KEY, "all"))
            opened.get(User, "jo-sub").access_ended_at = NOW
            with self.assertRaises(enrich_gate.KeyEnded):
                enrich_gate.usable_key(self.settings, person, NOW)
            with self.assertRaisesRegex(immich_reconcile.NotReady, "ended"):
                immich_reconcile.person_key(self.settings, person)

    def test_the_photo_browser_says_the_key_is_missing_for_an_ended_all_form_key(self):
        self.user(access_ended_at=NOW)
        self.opted_in()
        with db.session(self.engine) as opened, self.assertRaises(transfer_library.NotReady) as refused:
            transfer_library.open_source(self.settings, opened.get(Person, self.person_id))
        self.assertEqual(str(refused.exception), transfer_library.NO_KEY)
        self.assertEqual(self.fake.requests(), [])

    def test_a_detached_person_in_the_all_form_is_refused(self):
        self.user()
        self.opted_in()
        detached = self.person()
        with self.assertRaises(enrich_gate.KeyEnded):
            enrich_gate.usable_key(self.settings, detached, NOW)

    def test_a_backfill_switch_for_an_ended_all_form_key_is_refused_without_asking_immich(self):
        self.user()
        self.opted_in()
        with db.session(self.engine) as opened:
            opened.get(User, "jo-sub").access_refused_at = NOW
        before = len(self.fake.requests())
        with db.session(self.engine) as opened:
            done = managed_backfill_command.turn_on(opened, self.settings, opened.get(Person, self.person_id), NOW)
        self.assertEqual((done.ok, done.lines), (False, (f"jo: {enrich_gate.ENDED_TEXT}",)))
        self.assertEqual(len(self.fake.requests()), before)

    def test_a_managed_switch_for_an_ended_all_form_key_is_refused_without_asking_immich(self):
        self.user()
        self.opted_in()
        with db.session(self.engine) as opened:
            opened.get(User, "jo-sub").access_refused_at = NOW
        before = len(self.fake.requests())
        with db.session(self.engine) as opened:
            done = managed_switch_command.enable(opened, self.settings, opened.get(Person, self.person_id), NOW)
        self.assertEqual((done.ok, done.lines), (False, (f"jo: {enrich_gate.ENDED_TEXT}",)))
        with db.session(self.engine) as opened:
            self.assertEqual(managed_switch_command.enable_waiting(opened, self.settings, NOW), 0)
        self.assertEqual(len(self.fake.requests()), before)
        self.assertIsNone(self.person().managed_imports)

    def test_the_check_constraints_hold_the_all_form_to_an_opt_in_and_a_key(self):
        self.user()
        self.opted_in()
        with self.assertRaises(IntegrityError), db.session(self.engine) as opened:
            opened.get(Person, self.person_id).managed_enrichment = None
        with self.assertRaises(IntegrityError), db.session(self.engine) as opened:
            opened.get(Person, self.person_id).immich_api_key_sealed = None


class KeyThroughTheGateTests(unittest.TestCase):
    def test_only_the_gate_unseals_a_persons_immich_key(self):
        root = Path(enrich_gate.__file__).resolve().parents[2]
        found = []
        for path in [*(root / "darkroom").rglob("*.py"), root / "run.py"]:
            for node in ast.walk(ast.parse(path.read_text())):
                if (isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", None)) == "unseal"
                        and any(isinstance(part, ast.Attribute) and part.attr == "immich_api_key_sealed" for arg in node.args for part in ast.walk(arg))):
                    found.append(path.relative_to(root).as_posix())
        self.assertEqual(set(found), {"darkroom/domain/enrich_gate.py"})


class PersonFormTests(World):
    def test_an_opted_in_persons_key_user_and_email_are_refused_and_left_as_they_are(self):
        self.user()
        self.opted_in()
        for changes, change_key in (({}, True), ({"immich_user_id": OTHER}, False), ({"email": "new@example.test"}, False)):
            with self.subTest(changes=changes, change_key=change_key):
                with self.assertRaisesRegex(people.LockedWhileOn, "turn enrichment off"), db.session(self.engine) as opened:
                    people.update(opened, self.person_id, changes, change_key, None, NOW)
                person = self.person()
                self.assertEqual((person.immich_user_id, person.email, person.managed_enrichment), (OWNER, EMAIL, "on"))
                self.assertEqual(secretbox.unseal(person.immich_api_key_sealed or "", SECRET), KEY)
        with db.session(self.engine) as opened:
            people.update(opened, self.person_id, {"name": "Joanna", "email": EMAIL, "immich_user_id": OWNER}, False, None, NOW)
        self.assertEqual(self.person().name, "Joanna")

    def test_an_opted_in_person_cannot_be_deleted_until_enrichment_is_off(self):
        self.user()
        self.opted_in()
        with self.assertRaisesRegex(people.LockedWhileOn, "turn enrichment off"), db.session(self.engine) as opened:
            people.delete(opened, self.person_id, NOW)
        person = self.person()
        self.assertEqual((person.managed_enrichment, person.immich_key_form), ("on", "all"))
        self.assertEqual(secretbox.unseal(person.immich_api_key_sealed or "", SECRET), KEY)
        self.assertEqual(self.events("person_deleted"), [])
        with db.session(self.engine) as opened:
            enrich_gate.opt_out(opened, self.settings, opened.get(Person, self.person_id), NOW, "test")
        with db.session(self.engine) as opened:
            people.delete(opened, self.person_id, NOW + 1)
        self.assertEqual([found[0] for found in self.events("person_deleted", enrich_gate.KEY_ENDED)], [enrich_gate.KEY_ENDED, "person_deleted"])

    def test_a_key_entered_after_an_end_clears_the_end_and_closes_its_alert(self):
        self.user()
        self.opted_in()
        with db.session(self.engine) as opened:
            enrich_gate.opt_out(opened, self.settings, opened.get(Person, self.person_id), NOW, "test")
        with db.session(self.engine) as opened:
            people.update(opened, self.person_id, {}, True, secretbox.seal(OLD_KEY, SECRET), NOW + 1)
        person = self.person()
        self.assertEqual((person.immich_key_ended_at, person.immich_key_ended_reason, person.immich_key_form), (None, None, None))
        self.assertEqual([found[:3] for found in self.alerts()], [(f"enrich:key:{self.person_id}", enrich_gate.ALERT_KIND, False)])


class CommandTests(World):
    def test_on_with_the_persons_administrator_key_opts_in_and_says_what_the_key_now_is(self):
        self.user()
        with no_leaks(self, KEY, OLD_KEY, database=self.engine):
            code, out, err = self.call("on", "--person", "jo", stdin=KEY + "\n")
        self.assertEqual((code, err), (0, ""))
        self.assertIn(enrichment_command.ON_NOTE, out)
        person = self.person()
        self.assertEqual((person.managed_enrichment, person.immich_key_form), ("on", "all"))
        self.assertEqual(secretbox.unseal(person.immich_api_key_sealed or "", SECRET), KEY)
        self.assertEqual(self.events(enrich_gate.OPTED_IN), [(enrich_gate.OPTED_IN, "jo", "command line")])
        self.assertEqual([method for method, _ in self.fake.requests() if method != "GET"], [])
        code, out, _ = self.call("on", "--person", "jo", stdin=KEY + "\n")
        self.assertEqual(code, 0)
        self.assertIn(enrichment_command.ALREADY_ON, out)

    def test_on_is_refused_and_stores_nothing_for_each_failed_check(self):
        cases = (("a non-administrator's key", OLD_KEY, None, enrichment_command.NOT_ADMIN),
                 ("a key of another Immich user", "not-this-persons-key-0000", None, enrichment_command.REFUSED),
                 ("no sign-in user", KEY, "nobody", "no sign-in of their own"))
        for label, key, who, refusal in cases:
            with self.subTest(label):
                with db.session(self.engine) as opened:
                    opened.query(User).delete()
                if who is None:
                    self.user()
                if label == "a non-administrator's key":
                    with db.session(self.engine) as opened:
                        opened.get(Person, self.person_id).immich_user_id = OTHER
                code, out, err = self.call("on", "--person", "jo", stdin=key + "\n")
                self.assertEqual((code, out), (1, ""))
                self.assertIn(refusal, err)
                person = self.person()
                self.assertEqual((person.managed_enrichment, person.immich_key_form), (None, None))
                self.assertEqual(secretbox.unseal(person.immich_api_key_sealed or "", SECRET), OLD_KEY)
                with db.session(self.engine) as opened:
                    opened.get(Person, self.person_id).immich_user_id = OWNER
        self.assertEqual(self.events(enrich_gate.OPTED_IN), [])

    def test_on_needs_the_key_on_standard_input_and_a_person(self):
        self.assertEqual(self.call("on", "--person", "jo")[0:2], (1, ""))
        self.assertIn("standard input", self.call("on", "--person", "jo")[2])
        self.assertIn("--person", self.call("off")[2])
        self.assertIn("on, off, resume or status", self.call("maybe", "--person", "jo")[2])
        self.assertIn("no person called nobody", self.call("off", "--person", "nobody")[2])

    def test_off_erases_the_key_cancels_nothing_written_and_opens_the_alert(self):
        self.user()
        self.opted_in()
        with no_leaks(self, KEY, database=self.engine):
            code, out, err = self.call("off", "--person", "jo")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("revoke it in Immich", out)
        self.assert_ended("opted_out")
        self.assertEqual(self.events(enrich_gate.OPTED_OUT, enrich_gate.KEY_ENDED),
                         [(enrich_gate.OPTED_OUT, "jo", "command line"), (enrich_gate.KEY_ENDED, "jo", "opted_out")])
        with db.session(self.engine) as opened:
            with self.assertRaisesRegex(immich_reconcile.NotReady, "no Immich user and key"):
                immich_reconcile.person_key(self.settings, opened.get(Person, self.person_id))

    def test_off_for_a_person_who_is_not_opted_in_keeps_their_key(self):
        code, out, _ = self.call("off", "--person", "jo")
        self.assertEqual(code, 0)
        self.assertIn(enrichment_command.ALREADY_OFF, out)
        self.assertEqual(secretbox.unseal(self.person().immich_api_key_sealed or "", SECRET), OLD_KEY)
        self.assertEqual(self.alerts(), [])

    def test_status_counts_without_names_or_keys(self):
        self.user()
        self.opted_in()
        with no_leaks(self, KEY, OLD_KEY, database=self.engine):
            code, out, _ = self.call("status")
        self.assertEqual(code, 0)
        self.assertNotIn(EMAIL, out)
        self.assertIn("1 on, 0 paused", out)
        self.call("off", "--person", "jo")
        self.assertIn("opted_out 1", self.call("status")[1])


class NoSignInTests(World):
    sign_in = False

    def test_on_is_refused_when_sign_in_is_not_set_up(self):
        self.user()
        code, out, err = self.call("on", "--person", "jo", stdin=KEY + "\n")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("Sign-in is not set up", err)
        self.assertEqual(self.person().managed_enrichment, None)
        self.assertEqual([path for _, path in self.fake.requests()], [])

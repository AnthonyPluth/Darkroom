import ast
import contextlib
import io
import json
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

import run
from darkroom import oidc
from darkroom.domain import alerts, enrich_gate, enrichment_command, hold_automatic, immich_reconcile, managed_enrich, people
from darkroom.providers import immich
from darkroom.storage import db, secretbox
from darkroom.storage.models import Alert, AuthSession, ManagedEnrichment, ManagedImportIntent, ManagedImportReceipt, Person, User
from darkroom.storage.paths import Photos
from tests.fakes.immich import FakeAsset, FakePerson
from tests.privacy import no_leaks
from tests.shared import settings_from
from tests.test_managed_enrich_plan import ASSET, DAY, EMAIL, EMPTY, KEY, NOW, OTHER_DATA, OTHER_SHA1, OWNER, SECOND, SECRET
from tests.test_managed_enrich_send import FILLED, Crash, SendWorld

SAM = "22222222-2222-4222-8222-222222222222"
SAM_KEY = "enrichment-sam-key-canary-4567"
NEW_KEY = "enrichment-new-key-canary-8901"
READ_GRANTS = ("asset.download", "asset.read", "server.about", "user.read")
IMPORT_GRANTS = (*READ_GRANTS, "asset.upload")
FILL_GRANTS = (*IMPORT_GRANTS, "asset.update")
KEY_ROUTE = ("GET", "/api/api-keys/me")


class DefaultOnWorld(SendWorld):
    def permit(self, *permissions, key=KEY):
        self.fake.state.key_permissions = {**self.fake.state.key_permissions, key: permissions}

    def alerts(self):
        with db.session(self.engine) as opened:
            return [(row.key, row.closed) for row in opened.execute(select(Alert).order_by(Alert.id)).scalars()]

    def person(self, person_id=None):
        with db.session(self.engine) as opened:
            return opened.get(Person, person_id or self.person_id)

    def change(self, **values):
        with db.session(self.engine) as opened:
            for name, value in values.items():
                setattr(opened.get(Person, self.person_id), name, value)

    def held(self, **changes):
        asset = self.immich_asset(**changes)
        receipt_id = self.receipt()
        with db.session(self.engine) as opened:
            opened.get(ManagedImportReceipt, receipt_id).hold_facts = json.dumps({"differs": ["capture_time"]})
        return asset, receipt_id

    def due(self):
        with db.session(self.engine) as opened:
            return hold_automatic.due(opened)

    def told(self):
        return f"enrich:permission:{self.person_id}"

    def call(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch("sys.stdin", mock.Mock(**{"readline.side_effect": AssertionError})):
            code = run.main(["enrichment", *args])
        return code, out.getvalue(), err.getvalue()


class DefaultOnTests(DefaultOnWorld):
    def test_a_person_added_with_an_immich_user_and_key_is_filled_with_no_command(self):
        self.fake.state.people.append(FakePerson("sam", SAM, "lib-sam", SAM_KEY))
        self.fake.state.admins = ("jo", "sam")
        self.permit("asset.update", key=SAM_KEY)
        with db.session(self.engine) as opened:
            photos = Photos(self.settings.photos_root)
            photos.root.mkdir(parents=True, exist_ok=True)
            sam = people.create(opened, photos, "Sam", "", None, SAM, None, people.seal_key(SAM_KEY, SECRET), NOW - DAY)
            self.assertIsNone(sam.managed_enrichment)
            intent = ManagedImportIntent(person_id=sam.id, kind="backfill", owner_id=SAM, resource_manifest="{}", created_at=NOW - DAY)
            opened.add(intent)
            opened.flush()
            self.intent_id = intent.id
        self.fake.add_asset(FakeAsset(ASSET, SAM, b"generated enrichment plan original bytes", exif=dict(EMPTY)))
        self.receipt()
        self.assertEqual(self.send().verified, 1)
        self.assertEqual(self.fake.updates(), [(ASSET, FILLED)])

    def test_a_person_without_an_immich_user_or_key_is_never_asked_about(self):
        self.held()
        for values in ({"immich_api_key_sealed": None}, {"immich_api_key_sealed": secretbox.seal(KEY, SECRET), "immich_user_id": None}, {"immich_user_id": "not-an-id"}):
            with self.subTest(values=values):
                self.change(**values)
                self.assertEqual((self.send().sent, self.fake.requests(), self.alerts()), (0, [], []))

    def test_a_stored_key_that_cannot_be_unsealed_is_skipped_without_a_request(self):
        self.held()
        self.settings = settings_from(**{**self.values, "DARKROOM_SECRET_KEY": "another"})
        report = self.send()
        self.assertEqual((report.sent, report.paused, self.fake.requests(), self.enrichment_state()), (0, 0, [], None))

    def test_the_persons_sign_in_neither_starts_nor_stops_the_fill_and_never_erases_their_key(self):
        def ended(opened):
            opened.execute(select(User)).scalar_one().access_ended_at = NOW

        def refused(opened):
            opened.execute(select(User)).scalar_one().access_refused_at = NOW

        def removed(opened):
            opened.delete(opened.execute(select(User)).scalar_one())

        for how in (ended, refused, removed):
            with self.subTest(how=how.__name__):
                self.setUp()
                self.held()
                sealed = self.person().immich_api_key_sealed
                with db.session(self.engine) as opened:
                    how(opened)
                self.assertEqual(self.send().verified, 1)
                self.assertEqual((self.person().immich_api_key_sealed, self.enrichment_state()), (sealed, None))

    def test_only_on_off_and_paused_can_be_stored_and_on_is_stored_as_nothing(self):
        for value in ("on", "maybe", ""):
            with self.subTest(value=value), self.assertRaises(IntegrityError):
                self.change(managed_enrichment=value)
        for value in ("paused", "off", None):
            self.change(managed_enrichment=value)


class PermissionTests(DefaultOnWorld):
    def test_an_administrators_key_that_may_not_edit_is_skipped_with_one_alert_and_recovers_by_itself(self):
        self.permit(*IMPORT_GRANTS)
        self.held()
        with no_leaks(self, KEY, database=self.engine), no_leaks(self, OWNER, ASSET):
            reports = [self.send(NOW + 300 * number) for number in range(3)]
        self.assertEqual([(report.not_permitted, report.planned, report.sent, report.paused, report.unreachable) for report in reports], [(1, 0, 0, 0, 0)] * 3)
        self.assertEqual((set(self.fake.requests()), self.rows(), self.enrichment_state()), ({KEY_ROUTE}, [], None))
        self.assertEqual(self.alerts(), [(self.told(), None)])
        with db.session(self.engine) as opened:
            alert = opened.execute(select(Alert)).scalar_one()
            self.assertEqual((alert.kind, alert.person_id), ("enrich_permission", self.person_id))
            for words in ("can't fill in what Immich lacks", "may not edit photos", "allow asset.update", "People page", ", ".join(sorted(FILL_GRANTS))):
                self.assertIn(words, alert.message)
            for private in (KEY, OWNER, ASSET):
                self.assertNotIn(private, alert.message)
        self.assertEqual(alerts.TITLES[enrich_gate.ALERT_KIND], "Immich key can't edit photos")
        self.assertFalse(managed_enrich.Report(not_permitted=1).notable())
        self.permit("asset.update")
        report = self.send(NOW + 900)
        self.assertEqual((report.verified, report.not_permitted, self.fake.updates()), (1, 0, [(ASSET, FILLED)]))
        self.assertEqual(self.alerts(), [(self.told(), NOW + 900)])

    def test_a_permission_taken_away_after_planning_keeps_the_plan_and_the_hold_waiting(self):
        self.held()
        self.run_once()
        self.permit("asset.read")
        self.assertEqual((self.send(NOW + 300).sent, self.row()["state"], self.row()["attempts"], self.puts(), self.due()), (0, "planned", 0, [], []))
        self.assertEqual((self.enrichment_state(), self.open_alerts()), (None, [self.told()]))
        self.permit("all")
        self.assertEqual((self.send(NOW + 600).verified, self.open_alerts()), (1, []))

    def test_a_person_with_nothing_to_fill_is_not_asked_about_and_gets_no_alert(self):
        self.permit("asset.read")
        self.assertEqual((self.send().not_permitted, self.fake.requests(), self.alerts()), (0, [], []))

    def test_an_open_alert_closes_once_the_key_may_edit_even_with_nothing_left_to_fill(self):
        self.permit("asset.read")
        _, receipt_id = self.held()
        self.send()
        with db.session(self.engine) as opened:
            opened.get(ManagedImportReceipt, receipt_id).metadata_hold = None
        self.send(NOW + 300)
        self.assertEqual(self.open_alerts(), [self.told()])
        self.permit("all")
        self.send(NOW + 600)
        self.assertEqual((self.open_alerts(), self.puts()), ([], []))

    def test_a_new_key_on_the_people_page_is_used_on_the_next_run(self):
        self.permit("asset.read")
        self.held()
        self.send()
        self.fake.state.people = [FakePerson("jo", OWNER, "lib-jo", NEW_KEY)]
        self.permit("asset.update", key=NEW_KEY)
        with db.session(self.engine) as opened:
            people.update(opened, self.person_id, {}, True, people.seal_key(NEW_KEY, SECRET), NOW + 100)
        self.assertEqual((self.send(NOW + 300).verified, self.open_alerts()), (1, []))

    def test_the_alert_closes_when_the_key_is_removed_when_turned_off_and_when_the_person_goes(self):
        def removed(opened):
            people.update(opened, self.person_id, {}, True, None, NOW + 100)

        def turned_off(opened):
            enrich_gate.turn_off(opened, opened.get(Person, self.person_id), NOW + 100, "test")

        for how in (removed, turned_off):
            with self.subTest(how=how.__name__):
                self.setUp()
                self.permit("asset.read")
                self.held()
                self.send()
                self.assertEqual(self.open_alerts(), [self.told()])
                with db.session(self.engine) as opened:
                    how(opened)
                self.send(NOW + 300)
                self.assertEqual(self.open_alerts(), [])

    def test_permissions_that_cannot_be_read_send_nothing_open_nothing_and_close_nothing(self):
        self.held()
        self.fake.state.intercept = lambda method, path, slug: 500 if (method, path) == KEY_ROUTE else None
        report = self.send()
        self.assertEqual((report.unreachable, report.planned, self.alerts(), set(self.fake.requests()), self.enrichment_state()), (1, 0, [], {KEY_ROUTE}, None))
        self.fake.state.intercept = None
        self.permit("asset.read")
        self.send(NOW + 300)
        self.fake.state.intercept = lambda method, path, slug: 500 if (method, path) == KEY_ROUTE else None
        self.permit("all")
        self.send(NOW + 600)
        self.assertEqual((self.open_alerts(), self.puts()), ([self.told()], []))

    def test_a_key_immich_refuses_at_the_permission_read_pauses_as_at_any_other_read(self):
        self.held()
        self.fake.state.intercept = lambda method, path, slug: 401 if (method, path) == KEY_ROUTE else None
        report = self.send()
        self.assertEqual((report.paused, report.planned, self.enrichment_state(), self.open_alerts()), (1, 0, "paused", [enrich_gate.paused_alert(self.person_id)]))

    def test_one_persons_key_that_may_not_edit_does_not_stop_anothers_fill(self):
        self.permit("asset.read")
        self.held()
        self.fake.state.people.append(FakePerson("sam", SAM, "lib-sam", SAM_KEY))
        self.fake.state.admins = ("jo", "sam")
        self.permit("all", key=SAM_KEY)
        with db.session(self.engine) as opened:
            sam = Person(name="Sam", slug="sam", originals_path="sam/originals", google_only_path="sam/google-only", created=NOW, immich_user_id=SAM,
                         immich_api_key_sealed=secretbox.seal(SAM_KEY, SECRET))
            opened.add(sam)
            opened.flush()
            intent = ManagedImportIntent(person_id=sam.id, kind="backfill", owner_id=SAM, resource_manifest="{}", created_at=NOW - DAY)
            opened.add(intent)
            opened.flush()
            self.intent_id = intent.id
        self.fake.add_asset(FakeAsset(SECOND, SAM, OTHER_DATA, exif=dict(EMPTY)))
        self.receipt(asset_id=SECOND, sha1=OTHER_SHA1, key="takeout-entry:2")
        report = self.send()
        self.assertEqual((report.verified, report.not_permitted, self.fake.updates(), self.open_alerts()), (1, 1, [(SECOND, FILLED)], [self.told()]))


class NotAdministratorTests(DefaultOnWorld):
    def setUp(self):
        super().setUp()
        self.fake.state.admins = ()
        self.fake.state.permissions = FILL_GRANTS

    def test_the_import_grants_with_asset_update_fill(self):
        self.permit(*FILL_GRANTS)
        self.held()
        self.assertEqual((self.send().verified, self.fake.updates(), self.alerts()), (1, [(ASSET, FILLED)], []))
        self.assert_allowed_only()

    def test_the_plain_import_grants_keep_importing_and_only_get_the_alert(self):
        self.permit(*IMPORT_GRANTS)
        self.held()
        report = self.send()
        self.assertEqual((report.not_permitted, report.paused, self.puts(), self.open_alerts()), (1, 0, [], [self.told()]))
        with db.session(self.engine) as opened:
            key = immich_reconcile.person_key(self.settings, opened.get(Person, self.person_id))
        reader = immich.ManagedReader(immich.Client.at(self.settings), key, OWNER, access="import")
        self.assertEqual(reader.get_asset(ASSET).id, ASSET)

    def test_any_other_grants_that_name_the_permission_are_refused_and_nothing_is_planned_or_sent(self):
        for permissions in (("all",), (*FILL_GRANTS, "all"), (*FILL_GRANTS, "asset.delete"), (*READ_GRANTS, "asset.update")):
            with self.subTest(permissions=permissions):
                self.setUp()
                self.permit(*permissions)
                self.held()
                report = self.send()
                self.assertEqual((report.planned, report.sent, report.paused, self.rows(), self.puts()), (0, 0, 1, [], []))
                self.assertNotIn(("GET", f"/api/assets/{ASSET}"), self.fake.requests())


class ChangedPersonTests(DefaultOnWorld):
    def left(self, state):
        self.held()
        crashing = (immich.Client, "update_asset") if state == "outcome_unknown" else (managed_enrich, "read_back")
        with mock.patch.object(*crashing, side_effect=Crash), self.assertRaises(Crash):
            self.send()
        self.assertEqual(self.row()["state"], state)
        return len(self.fake.requests()), len(self.fake.updates())

    def test_a_send_left_unsettled_for_an_earlier_immich_user_is_closed_without_a_request_or_a_pause(self):
        for state in ("outcome_unknown", "written"):
            with self.subTest(state=state):
                self.setUp()
                requests, updates = self.left(state)
                with db.session(self.engine) as opened:
                    people.update(opened, self.person_id, {"immich_user_id": SAM}, False, None, NOW + 100)
                report = self.send(NOW + 1000)
                self.assertEqual((self.row()["state"], self.row()["result"], report.paused, report.failed), ("cancelled", {"row": "not_authorized"}, 0, 0))
                self.assertEqual((len(self.fake.requests()), len(self.fake.updates()), self.enrichment_state()), (requests, updates, None))

    def test_a_filled_photo_of_a_person_turned_off_is_still_read_back_and_nothing_more_is_sent(self):
        _, updates = self.left("written")
        with db.session(self.engine) as opened:
            enrich_gate.turn_off(opened, opened.get(Person, self.person_id), NOW + 100, "test")
        report = self.send(NOW + 1000)
        self.assertEqual((report.verified, report.sent, len(self.fake.updates()), self.row()["state"]), (1, 0, updates, "verified"))

    def test_turning_off_between_the_plan_and_the_claim_sends_nothing(self):
        self.held()
        real = immich.EnrichReader.check_access
        calls = []

        def turned_off(reader):
            calls.append(1)
            if len(calls) == 2:
                self.change(managed_enrichment="off")
            return real(reader)

        with mock.patch.object(immich.EnrichReader, "check_access", turned_off):
            self.send()
        self.assertEqual((len(calls), self.puts(), self.row()["attempts"]), (2, [], 0))

    def test_the_key_the_immich_user_and_the_email_change_and_the_person_goes_while_it_is_on_or_paused(self):
        for state in (None, "paused"):
            with self.subTest(state=state):
                self.setUp()
                self.change(managed_enrichment=state)
                with db.session(self.engine) as opened:
                    people.update(opened, self.person_id, {"email": "new@example.test", "immich_user_id": SAM}, True, people.seal_key(NEW_KEY, SECRET), NOW)
                person = self.person()
                self.assertEqual((person.email, person.immich_user_id, person.managed_enrichment), ("new@example.test", SAM, state))
                self.assertEqual(secretbox.unseal(person.immich_api_key_sealed or "", SECRET), NEW_KEY)
                with db.session(self.engine) as opened:
                    opened.delete(opened.get(ManagedImportIntent, self.intent_id))
                    for key in (enrich_gate.paused_alert(self.person_id), self.told()):
                        opened.add(Alert(key=key, kind="enrich_paused", subject="jo", message="m", opened=NOW, person_id=self.person_id))
                with db.session(self.engine) as opened:
                    people.delete(opened, self.person_id, NOW + 1)
                self.assertIsNone(self.person())
                self.assertEqual(self.open_alerts(), [])

    def test_a_key_entered_again_closes_an_alert_that_an_earlier_version_opened_for_an_ended_key(self):
        with db.session(self.engine) as opened:
            opened.add(Alert(key=f"enrich:key:{self.person_id}", kind="enrich_key", subject="jo", message="m", opened=NOW, person_id=self.person_id))
        with db.session(self.engine) as opened:
            people.update(opened, self.person_id, {}, True, people.seal_key(NEW_KEY, SECRET), NOW + 1)
        self.assertEqual(self.alerts(), [(f"enrich:key:{self.person_id}", NOW + 1)])


class HoldsWaitTests(DefaultOnWorld):
    def test_a_hold_with_a_fill_open_waits_by_default_and_while_paused_and_is_released_when_off(self):
        _, receipt_id = self.held()
        self.assertEqual(self.due(), [receipt_id])
        self.run_once()
        for open_state in ("planned", "outcome_unknown", "written"):
            with db.session(self.engine) as opened:
                row = opened.get(ManagedEnrichment, 1)
                row.state, row.before_snapshot, row.written_fields, row.send_attempts = open_state, "{}", "[]", 1
            for state, due in ((None, []), ("paused", []), ("off", [receipt_id])):
                with self.subTest(open_state=open_state, state=state):
                    self.change(managed_enrichment=state)
                    self.assertEqual(self.due(), due)


class MarkerTests(DefaultOnWorld):
    def session_of(self, token, sealed=True):
        with db.session(self.engine) as opened:
            opened.add(AuthSession(token_hash=token, sub="jo-sub", created=NOW, refresh_token_sealed=secretbox.seal("r", SECRET) if sealed else None,
                                   last_checked=NOW, expires=None if sealed else NOW + DAY))

    def answer(self, token, asked):
        with db.session(self.engine) as opened, mock.patch.object(oidc, "utc_now", return_value=datetime.fromtimestamp(NOW + 10, UTC)):
            return oidc.apply_answer(opened, self.settings, opened.get(AuthSession, token), asked, NOW + 10)

    def marks(self):
        with db.session(self.engine) as opened:
            found = opened.get(User, "jo-sub")
            return found.access_ended_at, found.access_refused_at

    def test_a_refusal_sets_both_marks_even_with_another_session_without_a_refresh_token(self):
        self.session_of("a")
        self.session_of("b", sealed=False)
        self.assertEqual(self.answer("a", oidc.Asked("refused")), "ended")
        self.assertEqual(self.marks(), (NOW + 10, NOW + 10))

    def test_not_allowed_after_remember_user_leaves_the_marks_set(self):
        self.session_of("a")
        outsider = oidc.Asked("answered", {}, {"sub": "jo-sub", "email": "out@example.test", "email_verified": True})
        self.assertEqual(self.answer("a", outsider), "ended")
        self.assertEqual(self.marks(), (NOW + 10, NOW + 10))

    def test_a_later_sign_in_clears_the_ended_mark_but_not_the_refusal(self):
        self.session_of("a")
        self.answer("a", oidc.Asked("not_allowed"))
        with db.session(self.engine) as opened:
            oidc.remember_user(opened, oidc.Identity("jo-sub", EMAIL, None, (), True), NOW + 30)
        self.assertEqual(self.marks(), (None, NOW + 10))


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

    def test_the_gate_and_the_enrichment_modules_never_change_a_persons_key(self):
        for module in (enrich_gate, enrichment_command, managed_enrich):
            stored = [node for node in ast.walk(ast.parse(Path(module.__file__).read_text()))
                      if isinstance(node, ast.Attribute) and node.attr == "immich_api_key_sealed" and not isinstance(node.ctx, ast.Load)]
            with self.subTest(module=module.__name__):
                self.assertEqual(stored, [])


class CommandTests(DefaultOnWorld):
    def test_off_and_on_ask_for_no_key_and_leave_the_saved_one_as_it_was(self):
        _, receipt_id = self.held()
        self.run_once()
        sealed = self.person().immich_api_key_sealed
        with no_leaks(self, KEY, database=self.engine):
            code, out, err = self.call("off", "--person", "jo")
        self.assertEqual((code, err, self.enrichment_state(), self.person().immich_api_key_sealed), (0, "", "off", sealed))
        self.assertIn(enrichment_command.OFF_NOTE, out)
        self.assertEqual((self.row()["state"], self.row()["result"], self.due()), ("cancelled", {"row": "turned_off"}, [receipt_id]))
        self.assertEqual((self.send(NOW + 300).sent, self.puts()), (0, []))
        with no_leaks(self, KEY, database=self.engine):
            code, out, err = self.call("on", "--person", "jo")
        self.assertEqual((code, err, self.enrichment_state(), self.person().immich_api_key_sealed), (0, "", None, sealed))
        self.assertIn(enrichment_command.ON_NOTE, out)
        self.assertEqual(self.events(enrich_gate.TURNED_OFF, enrich_gate.TURNED_ON),
                         [("enrichment_turned_off", "jo", "command line"), ("enrichment_turned_on", "jo", "command line")])
        self.assertEqual(self.send(NOW + 600).verified, 1)

    def test_on_and_off_say_when_there_is_nothing_to_change(self):
        self.assertIn(enrichment_command.ALREADY_ON, self.call("on", "--person", "jo")[1])
        self.call("off", "--person", "jo")
        self.assertIn(enrichment_command.ALREADY_OFF, self.call("off", "--person", "jo")[1])
        self.change(managed_enrichment="paused")
        self.assertIn(enrichment_command.STILL_PAUSED, self.call("on", "--person", "jo")[1])
        self.assertEqual(self.enrichment_state(), "paused")
        self.change(managed_enrichment="off", immich_api_key_sealed=None)
        self.assertIn(enrichment_command.NO_KEY_YET, self.call("on", "--person", "jo")[1])

    def test_resume_leaves_a_person_who_is_off_as_they_are(self):
        self.call("off", "--person", "jo")
        self.assertIn(enrichment_command.NOT_PAUSED, self.call("resume", "--person", "jo")[1])
        self.assertEqual(self.enrichment_state(), "off")

    def test_the_command_needs_a_person_and_a_known_word(self):
        self.assertIn("--person", self.call("off")[2])
        self.assertIn("on, off, resume or status", self.call("maybe", "--person", "jo")[2])
        self.assertIn("no person called nobody", self.call("off", "--person", "nobody")[2])

    def test_status_counts_on_off_paused_no_key_and_a_key_that_may_not_edit_without_names_or_keys(self):
        self.permit("asset.read")
        self.held()
        self.send()
        with db.session(self.engine) as opened:
            for slug, state in (("kim", None), ("lee", "off"), ("max", "paused")):
                opened.add(Person(name=slug, slug=slug, originals_path=slug, google_only_path=slug, created=NOW, managed_enrichment=state))
        with no_leaks(self, KEY, database=self.engine), no_leaks(self, OWNER):
            code, out, _ = self.call("status")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines()[:2], ["Enrichment: 2 on (the default), 1 off, 1 paused",
                                                "Of those on: 1 with no Immich user and key saved, 1 whose Immich key may not edit photos"])
        self.assertNotIn("kim", out)

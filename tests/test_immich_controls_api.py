import sqlite3
import tempfile
import unittest
from unittest import mock

from darkroom.domain import managed_backfill_command, managed_switch, managed_switch_command
from darkroom.server.api import immich_controls
from darkroom.storage import db
from darkroom.storage.models import Event, Export, GoogleAccount, ManagedBackfillItem, ManagedImportIntent, MediaItem, Person
from tests.api_world import ApiCase
from tests.fakes.immich import FakeImmich, FakePerson
from tests.privacy import no_leaks

OWNER = "11111111-1111-4111-8111-111111111111"
KEY = "controls-person-key-canary-0123456789"
FILE = "IMG_4242-canary.JPG"
GRANTS = ("asset.download", "asset.read", "asset.upload", "server.about", "user.read")
SHA = "a" * 40


class ControlsCase(ApiCase):
    pixel_source = "1"

    def setUp(self):
        self.fake = FakeImmich([FakePerson("jo-managed", OWNER, "lib-managed", KEY)]).start()
        self.addCleanup(self.fake.stop)
        self.fake.state.version, self.fake.state.permissions = "v3.4.1", GRANTS
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        self.extra_env = {"DARKROOM_DATA_DIR": data.name, "IMMICH_URL": self.fake.url, "IMMICH_ADMIN_KEY": "admin-key", "DARKROOM_PIXEL_IMMICH_SOURCE": self.pixel_source}
        super().setUp()

    def keyed(self):
        return self.person("Jo", immich_user_id=OWNER, immich_api_key=KEY)

    def switch(self, person, **body):
        return self.call("POST", f"/api/people/{person['id']}/managed-imports", body)

    def backfill(self, person, **body):
        return self.call("POST", f"/api/people/{person['id']}/managed-backfill", body)

    def shown(self, person):
        status, reply = self.call("GET", "/api/immich/people")
        self.assertEqual(status, 200)
        return next(found for found in reply["people"] if found["person_id"] == person["id"])

    def export(self, person):
        with db.session(self.engine, writing=True) as opened:
            account = GoogleAccount(email="jo@example.com", default_person_id=person["id"], created=1.0)
            opened.add(account)
            opened.flush()
            export = Export(account_id=account.id, kind="manual", google_id="g", status="imported", stage="placed", owner_person_id=person["id"])
            opened.add(export)
            opened.flush()
            return export.id

    def intent(self, person):
        export_id = self.export(person)
        with db.session(self.engine, writing=True) as opened:
            opened.add(ManagedImportIntent(person_id=person["id"], export_id=export_id, owner_id=OWNER, resource_manifest="{}", created_at=1.0, kind="import"))

    def record(self, person, reason, name=FILE):
        with db.session(self.engine, writing=True) as opened:
            item = MediaItem(person_id=person["id"], source="takeout", path=f"jo/google-only/{name}", sha1=SHA, bytes=5, indexed_at=1.0)
            opened.add(item)
            opened.flush()
            opened.add(ManagedBackfillItem(person_id=person["id"], item_id=item.id, outcome="exception", reason=reason, checked_at=1.0, since=1.0))


class StatusTests(ControlsCase):
    def test_a_new_person_is_off_with_nothing_to_report(self):
        person = self.keyed()
        found = self.shown(person)
        self.assertEqual(found["switch"], {"state": "off", "since": None, "key_saved": True, "waiting": None,
                                           "side_effect": None, "given_up": [], "stops_when_off": False})
        self.assertEqual(found["backfill"], {"on": False, "skip_missing_gps": False, "mapped": 0, "already_in_immich": 0, "left": 0, "exceptions": [], "held": [],
                                             "last_run": None})

    def test_pausing_says_what_it_waits_for_and_what_that_costs(self):
        person = self.keyed()
        with db.session(self.engine, writing=True) as opened:
            row = opened.get(Person, person["id"])
            row.managed_imports, row.managed_switch_waiting, row.managed_imports_since = "pausing", "reconcile", 5.0
        found = self.shown(person)["switch"]
        self.assertEqual((found["state"], found["since"], found["side_effect"]), ("pausing", 5.0, managed_switch_command.SIDE_EFFECT))
        self.assertEqual(found["waiting"], {"code": "reconcile", "text": managed_switch.WAITING_REASONS["reconcile"], "exports": []})

    def test_exceptions_come_with_the_plain_sentences(self):
        person = self.keyed()
        self.record(person, "missing")
        self.record(person, "no_gps", "other.JPG")
        found = self.shown(person)["backfill"]
        self.assertEqual([(row["reason"], row["count"]) for row in found["exceptions"]], [("missing", 1), ("no_gps", 1)])
        self.assertIn("not a plain file", found["exceptions"][0]["text"])

    def test_a_person_with_import_intent_stops_rather_than_turns_off(self):
        person = self.keyed()
        self.intent(person)
        self.assertEqual(self.switch(person, on=True)[0], 200)
        self.assertTrue(self.shown(person)["switch"]["stops_when_off"])


class SwitchTests(ControlsCase):
    def test_on_switches_at_once_when_nothing_runs_and_is_idempotent(self):
        person = self.keyed()
        status, reply = self.switch(person, on=True)
        self.assertEqual((status, reply["person"]["switch"]["state"]), (200, "on"))
        self.assertEqual(self.switch(person, on=True)[1]["person"]["switch"]["state"], "on")
        self.assertEqual(self.events(), [("managed_imports_set", "pausing"), ("managed_imports_on", "on")])

    def test_on_without_a_key_is_refused_with_the_fixed_text_and_changes_nothing(self):
        person = self.person("Jo")
        status, reply = self.switch(person, on=True)
        self.assertEqual((status, reply["error"]), (409, managed_switch_command.LIVE_REFUSED.format(reason="this person has no Immich user and key")))
        self.assertEqual((self.shown(person)["switch"]["state"], self.events()), ("off", []))

    def test_on_with_a_key_immich_refuses_is_refused_and_changes_nothing(self):
        person = self.keyed()
        self.fake.mode("401")
        status, reply = self.switch(person, on=True)
        self.assertEqual(status, 409)
        self.assertTrue(reply["error"].startswith("Immich did not accept this person's user and key"))
        self.assertEqual((self.shown(person)["switch"]["state"], self.events()), ("off", []))

    def test_off_from_on_is_off_and_idempotent(self):
        person = self.keyed()
        self.switch(person, on=True)
        status, reply = self.switch(person, on=False)
        self.assertEqual((status, reply["person"]["switch"]["state"]), (200, "off"))
        self.assertEqual(self.switch(person, on=False)[1]["person"]["switch"]["state"], "off")

    def test_off_after_something_went_to_immich_asks_first_then_stops(self):
        person = self.keyed()
        self.intent(person)
        self.switch(person, on=True)
        status, reply = self.switch(person, on=False)
        self.assertEqual((status, reply["error"], self.shown(person)["switch"]["state"]), (409, immich_controls.NEEDS_CONFIRMATION, "on"))
        status, reply = self.switch(person, on=False, confirmed=True)
        self.assertEqual((status, reply["person"]["switch"]["state"], reply["notes"]), (200, "stopped", [managed_switch_command.STOPPED_NOTE]))
        self.assertEqual(self.switch(person, on=True)[1]["person"]["switch"]["state"], "on")

    def test_the_confirmation_check_holds_the_write_lock_so_an_import_cannot_start_meanwhile(self):
        person = self.keyed()
        self.switch(person, on=True)
        export_id = self.export(person)
        real_facts = managed_switch_command.facts
        raced = []

        def facts_while_an_import_tries_to_start(*args):
            if self.engine.dialect.name == "sqlite":
                other = sqlite3.connect(self.engine.url.database, timeout=0.2)
                try:
                    other.execute("INSERT INTO managed_import_intents (person_id, export_id, owner_id, resource_manifest, created_at, kind) VALUES (?, ?, ?, '{}', 1.0, 'import')",
                                  (person["id"], export_id, OWNER))
                except sqlite3.OperationalError as error:
                    raced.append(str(error))
                finally:
                    other.close()
            return real_facts(*args)

        with mock.patch.object(managed_switch_command, "facts", side_effect=facts_while_an_import_tries_to_start):
            self.assertEqual(self.switch(person, on=False)[0], 200)
        self.assertEqual(raced, ["database is locked"] if self.engine.dialect.name == "sqlite" else [])
        self.assertEqual(self.shown(person)["switch"]["state"], "off")

    def test_a_bad_body_or_an_unknown_person_changes_nothing(self):
        person = self.keyed()
        self.assertEqual(self.switch(person)[0], 400)
        self.assertEqual(self.switch(person, on="yes")[0], 400)
        self.assertEqual(self.call("POST", "/api/people/9999/managed-imports", {"on": True}), (404, {"error": immich_controls.NO_PERSON}))
        self.assertEqual(self.call("POST", "/api/people/x/managed-imports", {"on": True}), (404, {"error": immich_controls.NO_PERSON}))
        self.assertEqual(self.shown(person)["switch"]["state"], "off")

    def events(self):
        with db.session(self.engine) as opened:
            return [(row.type, row.detail) for row in opened.query(Event).filter(Event.type.in_(("managed_imports_set", "managed_imports_on"))).order_by(Event.id)]


class PixelSourceOffTests(ControlsCase):
    pixel_source = "0"

    def test_on_is_refused_while_pixel_copies_from_immich_are_off(self):
        person = self.keyed()
        status, reply = self.switch(person, on=True)
        self.assertEqual((status, reply["error"], self.shown(person)["switch"]["state"]), (409, managed_switch.PIXEL_SOURCE_OFF, "off"))


class BackfillTests(ControlsCase):
    def test_start_stops_and_is_idempotent(self):
        person = self.keyed()
        status, reply = self.backfill(person, on=True)
        self.assertEqual((status, reply["person"]["backfill"]["on"], managed_backfill_command.ON_NOTE in reply["notes"]), (200, True, True))
        again = self.backfill(person, on=True)[1]
        self.assertEqual((again["person"]["backfill"]["on"], managed_backfill_command.ALREADY.format(state="on") in again["notes"]), (True, True))
        status, reply = self.backfill(person, on=False)
        self.assertEqual((status, reply["person"]["backfill"]["on"], managed_backfill_command.OFF_NOTE in reply["notes"]), (200, False, True))
        self.assertEqual(managed_backfill_command.ALREADY.format(state="off") in self.backfill(person, on=False)[1]["notes"], True)

    def test_the_skip_option_goes_with_start_and_can_change_while_on(self):
        person = self.keyed()
        reply = self.backfill(person, on=True, skip_missing_gps=True)[1]
        self.assertEqual((reply["person"]["backfill"]["skip_missing_gps"], managed_backfill_command.SKIP_ON in reply["notes"]), (True, True))
        reply = self.backfill(person, on=True, skip_missing_gps=False)[1]
        self.assertEqual((reply["person"]["backfill"]["on"], reply["person"]["backfill"]["skip_missing_gps"], managed_backfill_command.SKIP_OFF in reply["notes"]), (True, False, True))

    def test_the_skip_option_with_off_is_refused_and_changes_nothing(self):
        person = self.keyed()
        status, reply = self.backfill(person, on=False, skip_missing_gps=True)
        self.assertEqual((status, reply["error"], self.shown(person)["backfill"]["skip_missing_gps"]), (400, immich_controls.OPTION_WITH_ON, False))

    def test_start_without_a_key_or_with_a_refused_key_is_refused(self):
        person = self.person("Jo")
        status, reply = self.backfill(person, on=True)
        self.assertEqual((status, reply["error"]), (409, managed_backfill_command.NO_KEY))
        keyed = self.person("Sam", immich_user_id=OWNER, immich_api_key=KEY)
        self.fake.mode("401")
        status, reply = self.backfill(keyed, on=True)
        self.assertEqual(status, 409)
        self.assertTrue(reply["error"].startswith("Immich did not accept this person's user and key"))
        self.assertFalse(self.shown(keyed)["backfill"]["on"])

    def test_an_unknown_person_or_a_bad_body_changes_nothing(self):
        person = self.keyed()
        self.assertEqual(self.call("POST", "/api/people/9999/managed-backfill", {"on": True}), (404, {"error": immich_controls.NO_PERSON}))
        self.assertEqual(self.backfill(person)[0], 400)
        self.assertEqual(self.backfill(person, on=True, skip_missing_gps="yes")[0], 400)
        self.assertFalse(self.shown(person)["backfill"]["on"])

    def test_the_backfill_does_not_depend_on_the_imports_switch(self):
        person = self.keyed()
        self.backfill(person, on=True)
        self.assertEqual(self.shown(person)["switch"]["state"], "off")


class PrivacyTests(ControlsCase):
    def test_no_key_url_file_name_or_path_is_in_any_reply_or_the_database(self):
        person = self.keyed()
        self.record(person, "missing")
        with no_leaks(self, KEY, self.fake.url, FILE, "jo/google-only", replies=self.replies):
            self.fake.mode("401")
            self.switch(person, on=True)
            self.backfill(person, on=True)
            self.fake.mode("ok")
            self.shown(person)
            self.switch(person, on=True)
            self.backfill(person, on=True, skip_missing_gps=True)
            self.shown(person)
            self.switch(person, on=False)
            self.backfill(person, on=False)
        self.assertGreater(len(self.replies), 8)


if __name__ == "__main__":
    unittest.main()

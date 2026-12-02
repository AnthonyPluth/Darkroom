import tempfile
import unittest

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

    def tick(self, at=5.0):
        with db.session(self.engine) as opened:
            managed_switch_command.enable_waiting(opened, self.settings, at)
            for person in managed_switch.pausing(opened):
                managed_switch.advance(opened, self.settings, person, at)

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

    def events(self):
        with db.session(self.engine) as opened:
            return [(row.type, row.detail) for row in opened.query(Event).filter(Event.type.in_(("managed_imports_set", "managed_imports_on"))).order_by(Event.id)]

    def record(self, person, reason, name=FILE):
        with db.session(self.engine, writing=True) as opened:
            item = MediaItem(person_id=person["id"], source="takeout", path=f"jo/google-only/{name}", sha1=SHA, bytes=5, indexed_at=1.0)
            opened.add(item)
            opened.flush()
            opened.add(ManagedBackfillItem(person_id=person["id"], item_id=item.id, outcome="exception", reason=reason, checked_at=1.0, since=1.0))


class StatusTests(ControlsCase):
    def test_a_new_person_is_not_ready_with_nothing_to_report(self):
        person = self.keyed()
        found = self.shown(person)
        self.assertEqual(found["switch"], {"state": "not_ready", "since": None, "key_saved": True,
                                           "waiting": {"code": None, "text": managed_switch_command.NOTHING_RECORDED, "exports": []},
                                           "side_effect": None, "given_up": []})
        self.assertEqual(found["backfill"], {"on": False, "mapped": 0, "already_in_immich": 0, "left": 0, "exceptions": [], "held": [],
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

    def test_a_person_without_a_key_is_not_ready_and_says_why_once_the_tick_has_looked(self):
        person = self.person("Jo")
        self.tick()
        found = self.shown(person)["switch"]
        self.assertEqual((found["state"], found["key_saved"], found["waiting"]),
                         ("not_ready", False, {"code": "no_key", "text": managed_switch.WAITING_REASONS["no_key"], "exports": []}))
        self.assertEqual(self.events(), [])

    def test_a_key_immich_refuses_is_not_ready_and_says_so(self):
        person = self.keyed()
        self.fake.mode("401")
        self.tick()
        found = self.shown(person)["switch"]
        self.assertEqual((found["state"], found["waiting"]["code"]), ("not_ready", "key_refused"))
        self.assertEqual(self.events(), [])


class SwitchTests(ControlsCase):
    def test_the_tick_switches_a_person_with_a_valid_binding_on_and_the_page_shows_it(self):
        person = self.keyed()
        self.tick()
        self.assertEqual(self.shown(person)["switch"]["state"], "on")
        self.assertEqual(self.events(), [("managed_imports_set", "pausing"), ("managed_imports_on", "on")])
        self.tick(at=9.0)
        self.assertEqual(len(self.events()), 2)

    def test_the_route_that_turned_managed_imports_on_or_off_is_gone(self):
        person = self.keyed()
        for body in ({"on": True}, {"on": False}, {"on": False, "confirmed": True}):
            status, _ = self.call("POST", f"/api/people/{person['id']}/managed-imports", body)
            self.assertEqual(status, 404)
        self.assertEqual(self.shown(person)["switch"]["state"], "not_ready")

class PixelSourceOffTests(ControlsCase):
    pixel_source = "0"

    def test_a_person_stays_not_ready_while_pixel_copies_from_immich_are_off(self):
        person = self.keyed()
        self.tick()
        found = self.shown(person)["switch"]
        self.assertEqual((found["state"], found["waiting"]["code"], found["waiting"]["text"]), ("not_ready", "pixel_source", managed_switch.WAITING_REASONS["pixel_source"]))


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

    def test_the_skip_option_is_gone_from_the_view_and_the_request(self):
        person = self.keyed()
        self.assertNotIn("skip_missing_gps", self.shown(person)["backfill"])
        self.assertNotIn("skip_missing_gps", self.backfill(person, on=True)[1]["person"]["backfill"])
        self.assertEqual(self.backfill(person, on=False, skip_missing_gps=True)[0], 200)
        self.assertFalse(self.shown(person)["backfill"]["on"])
        with db.session(self.engine) as opened:
            self.assertIsNone(opened.get(Person, person["id"]).managed_backfill_skip_gps)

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
        self.assertFalse(self.shown(person)["backfill"]["on"])

    def test_the_backfill_does_not_depend_on_the_imports_switch(self):
        person = self.keyed()
        self.backfill(person, on=True)
        self.assertEqual(self.shown(person)["switch"]["state"], "not_ready")


class PrivacyTests(ControlsCase):
    def test_no_key_url_file_name_or_path_is_in_any_reply_or_the_database(self):
        person = self.keyed()
        self.record(person, "missing")
        with no_leaks(self, KEY, self.fake.url, FILE, "jo/google-only", replies=self.replies):
            self.fake.mode("401")
            self.tick()
            self.backfill(person, on=True)
            self.fake.mode("ok")
            self.shown(person)
            self.tick(at=900.0)
            self.backfill(person, on=True)
            self.shown(person)
            self.backfill(person, on=False)
        self.assertGreater(len(self.replies), 4)


if __name__ == "__main__":
    unittest.main()

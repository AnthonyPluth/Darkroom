import contextlib
import dataclasses
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import run
from darkroom import config
from darkroom.domain import app_settings
from darkroom.providers import exiftool
from darkroom.server.api import settings as app_settings_api
from darkroom.storage import db, stored_settings
from darkroom.storage.models import Event, StoredSetting
from tests.api_world import ApiCase
from tests.privacy import no_leaks
from tests.shared import own_database, settings_from

VARIABLES = {"import_stall_minutes": "DARKROOM_IMPORT_STALL_MINUTES", "alerts_off": "DARKROOM_ALERTS_OFF", "pixel_folder_cap_gb": "PIXEL_FOLDER_CAP_GB", "assistants_act": None}
DEFAULTS = {"import_stall_minutes": 30, "alerts_off": (), "pixel_folder_cap_gb": 50, "assistants_act": False}
RETIRED = {"third_copy_removal": "DARKROOM_THIRD_COPY_REMOVAL", "third_copy_min_age_days": "DARKROOM_THIRD_COPY_MIN_AGE_DAYS",
           "third_copy_per_run": "DARKROOM_THIRD_COPY_PER_RUN"}
ENV_CANARY = "settings-env-canary-0123456789"


def stored(engine, **values):
    with db.session(engine, writing=True) as opened:
        for name, text in values.items():
            db.upsert(opened, StoredSetting, {"name": name, "value": text, "value_sealed": None, "updated": 1.0}, ("name",))


def stored_rows(engine):
    with db.session(engine) as opened:
        return {row.name: row.value for row in opened.query(StoredSetting) if row.name in VARIABLES or row.name in RETIRED}


def setting_events(engine):
    with db.session(engine) as opened:
        return [(row.subject, row.detail) for row in opened.query(Event).filter(Event.type == app_settings.CHANGED_EVENT).order_by(Event.id)]


class RegistryTests(unittest.TestCase):
    def test_the_page_holds_exactly_these_values_with_the_old_variables_and_defaults(self):
        self.assertEqual({tunable.name: tunable.variable for tunable in config.TUNABLES}, VARIABLES)
        self.assertEqual({tunable.name: config.default_of(tunable) for tunable in config.TUNABLES}, DEFAULTS)

    def test_the_bounds_are_the_ones_config_had(self):
        bounds = {tunable.name: (tunable.least, tunable.most) for tunable in config.TUNABLES if tunable.kind == "number"}
        self.assertEqual(bounds, {"import_stall_minutes": (5, 1440), "pixel_folder_cap_gb": (1, None)})

    def test_third_copy_removal_has_no_value_on_the_page_or_in_the_settings(self):
        fields = {field.name for field in dataclasses.fields(config.Settings)}
        for name in RETIRED:
            with self.subTest(name=name):
                self.assertNotIn(name, app_settings.BY_NAME)
                self.assertNotIn(name, fields)

    def test_a_stored_text_is_read_strictly_and_anything_unreadable_is_none(self):
        by_name = {tunable.name: tunable for tunable in config.TUNABLES}
        cases = {
            "import_stall_minutes": (("5", 5), ("1440", 1440), ("4", None), ("1441", None), ("30d", None), ("-5", None), ("1.5", None), ("", None), ("²", None)),
            "pixel_folder_cap_gb": (("1", 1), ("5000", 5000), ("0", None), ("50GB", None), ("1234567890", None)),
            "alerts_off": (("", ()), ("pixel_held", ("pixel_held",)), ("pixel_held, syncthing_down", ("syncthing_down", "pixel_held")), ("nope", None),
                           ("pixel_held,nope", None), (None, None)),
        }
        for name, pairs in cases.items():
            for raw, read in pairs:
                with self.subTest(name=name, raw=raw):
                    self.assertEqual(config.tunable_value(by_name[name], raw), read)


class NoLongerFromTheEnvironmentTests(unittest.TestCase):
    def test_the_environment_changes_none_of_these_values(self):
        values = {"DARKROOM_THIRD_COPY_REMOVAL": "1", "DARKROOM_THIRD_COPY_MIN_AGE_DAYS": "45", "DARKROOM_THIRD_COPY_PER_RUN": "5",
                  "DARKROOM_IMPORT_STALL_MINUTES": "10", "DARKROOM_ALERTS_OFF": "pixel_held", "PIXEL_FOLDER_CAP_GB": "7"}
        settings = settings_from(**values)
        self.assertEqual({name: getattr(settings, name) for name in DEFAULTS}, DEFAULTS)
        engine = own_database(self)
        found = stored_settings.effective(settings, engine).settings
        self.assertEqual({name: getattr(found, name) for name in DEFAULTS}, DEFAULTS)

    def test_a_stored_value_is_what_darkroom_uses_and_an_unreadable_one_is_the_default(self):
        engine = own_database(self)
        stored(engine, import_stall_minutes="10", alerts_off="pixel_held", pixel_folder_cap_gb="7", assistants_act="1")
        found = stored_settings.effective(settings_from(), engine).settings
        self.assertEqual({name: getattr(found, name) for name in DEFAULTS},
                         {"import_stall_minutes": 10, "alerts_off": ("pixel_held",), "pixel_folder_cap_gb": 7, "assistants_act": True})
        stored(engine, import_stall_minutes="", alerts_off="nope", pixel_folder_cap_gb="0", assistants_act="on")
        found = stored_settings.effective(settings_from(), engine).settings
        self.assertEqual({name: getattr(found, name) for name in DEFAULTS}, DEFAULTS)

    def test_the_problems_no_longer_mention_the_old_variables(self):
        with tempfile.TemporaryDirectory() as folder:
            settings = settings_from(DARKROOM_PHOTOS_ROOT=folder, DARKROOM_DATA_DIR=folder, PIXEL_FOLDER_CAP_GB="0", DARKROOM_IMPORT_STALL_MINUTES="1",
                                     DARKROOM_THIRD_COPY_MIN_AGE_DAYS="x", DARKROOM_ALERTS_OFF="nope")
        said = " ".join(config.problems(settings) + config.refuses_to_start(settings))
        for variable in (*filter(None, VARIABLES.values()), *RETIRED.values()):
            self.assertNotIn(variable, said)


class CarryOverTests(unittest.TestCase):
    def setUp(self):
        self.engine = own_database(self)

    def carry(self, values, at=5.0):
        return app_settings.carry_over(self.engine, values, at)

    def test_a_set_variable_with_no_stored_value_is_stored_once_and_recorded(self):
        notes = self.carry({"DARKROOM_IMPORT_STALL_MINUTES": " 10 ", "PIXEL_FOLDER_CAP_GB": "7", "DARKROOM_ALERTS_OFF": "pixel_held, syncthing_down"})
        self.assertEqual(stored_rows(self.engine), {"import_stall_minutes": "10", "pixel_folder_cap_gb": "7", "alerts_off": "syncthing_down,pixel_held"})
        self.assertEqual(len(notes), 3)
        self.assertTrue(all("moved to the Settings page" in note and "remove" in note for note in notes))
        self.assertEqual(setting_events(self.engine), [("import_stall_minutes", "30 → 10, carried over from DARKROOM_IMPORT_STALL_MINUTES"),
                                                       ("alerts_off", "none → syncthing_down, pixel_held, carried over from DARKROOM_ALERTS_OFF"),
                                                       ("pixel_folder_cap_gb", "50 → 7, carried over from PIXEL_FOLDER_CAP_GB")])

    def test_a_stored_value_is_never_replaced_and_the_variable_is_named_as_ignored(self):
        stored(self.engine, alerts_off="pixel_held", import_stall_minutes="60")
        notes = self.carry({"DARKROOM_ALERTS_OFF": "syncthing_down", "DARKROOM_IMPORT_STALL_MINUTES": "10"})
        self.assertEqual(stored_rows(self.engine), {"alerts_off": "pixel_held", "import_stall_minutes": "60"})
        self.assertEqual(setting_events(self.engine), [])
        self.assertEqual(len(notes), 2)
        self.assertTrue(all("set and ignored" in note and "Settings page" in note for note in notes))

    def test_an_unreadable_stored_value_is_never_replaced(self):
        stored(self.engine, import_stall_minutes="maybe", pixel_folder_cap_gb="")
        notes = self.carry({"DARKROOM_IMPORT_STALL_MINUTES": "10", "PIXEL_FOLDER_CAP_GB": "5"})
        self.assertEqual(stored_rows(self.engine), {"import_stall_minutes": "maybe", "pixel_folder_cap_gb": ""})
        self.assertEqual(setting_events(self.engine), [])
        self.assertTrue(all("set and ignored" in note for note in notes))
        found = stored_settings.effective(settings_from(), self.engine).settings
        self.assertEqual((found.import_stall_minutes, found.pixel_folder_cap_gb), (30, 50))
        self.assertEqual(app_settings.environment_notes(stored_settings.stored_values(self.engine), {"DARKROOM_IMPORT_STALL_MINUTES": "10"}), [notes[0]])

    def test_the_retired_third_copy_variables_are_never_carried_over_stored_or_recorded(self):
        for text in ("0", "1", "45", "maybe"):
            with self.subTest(text=text):
                given = {variable: text for variable in RETIRED.values()}
                self.assertEqual(self.carry(given), [])
                self.assertEqual(app_settings.environment_notes(stored_settings.stored_values(self.engine), given), [])
                self.assertEqual(stored_rows(self.engine), {})
                self.assertEqual(setting_events(self.engine), [])

    def test_carrying_over_twice_stores_once(self):
        self.carry({"DARKROOM_IMPORT_STALL_MINUTES": "10"})
        notes = self.carry({"DARKROOM_IMPORT_STALL_MINUTES": "20"})
        self.assertEqual(stored_rows(self.engine), {"import_stall_minutes": "10"})
        self.assertEqual(len(setting_events(self.engine)), 1)
        self.assertIn("set and ignored", notes[0])

    def test_an_invalid_value_is_not_carried_over_and_the_note_says_the_default_applies(self):
        values = {"DARKROOM_IMPORT_STALL_MINUTES": ENV_CANARY, "DARKROOM_ALERTS_OFF": "pixel_held,nope", "PIXEL_FOLDER_CAP_GB": "0"}
        with no_leaks(self, ENV_CANARY):
            notes = self.carry(values)
        self.assertEqual(stored_rows(self.engine), {})
        self.assertEqual(setting_events(self.engine), [])
        self.assertEqual(len(notes), 3)
        for note in notes:
            with self.subTest(note=note):
                self.assertIn("not a valid value", note)
                self.assertIn("the default", note)
                self.assertNotIn(ENV_CANARY, note)
        found = stored_settings.effective(settings_from(), self.engine).settings
        self.assertEqual({name: getattr(found, name) for name in DEFAULTS}, DEFAULTS)

    def test_nothing_set_means_nothing_stored_and_no_note(self):
        self.assertEqual(self.carry({"DARKROOM_IMPORT_STALL_MINUTES": "  ", "PATH": "/bin"}), [])
        self.assertEqual(stored_rows(self.engine), {})

    def test_serve_carries_over_before_it_reads_the_stored_settings_and_logs_the_note(self):
        with tempfile.TemporaryDirectory() as folder:
            values = {"DARKROOM_PHOTOS_ROOT": folder, "DARKROOM_DATA_DIR": folder, "DARKROOM_ALLOW_NO_AUTH": "1", "DARKROOM_PUBLIC_URL": "http://127.0.0.1",
                      "DARKROOM_IMPORT_STALL_MINUTES": "10", "DARKROOM_THIRD_COPY_REMOVAL": "0", "DARKROOM_THIRD_COPY_PER_RUN": "5",
                      "DATABASE_URL": f"sqlite:///{folder}/darkroom.db"}
            seen = []

            def stop(settings, engine, now):
                seen.append(settings.import_stall_minutes)
                raise SystemExit(7)

            with contextlib.redirect_stderr(io.StringIO()) as err, mock.patch.dict(os.environ, values, clear=True), mock.patch.object(run.jobs, "for_serving", side_effect=stop):
                with self.assertRaises(SystemExit):
                    run.main(["serve"])
            engine = db.make_engine(f"sqlite:///{folder}/darkroom.db")
            self.addCleanup(engine.dispose)
            self.assertEqual(stored_rows(engine), {"import_stall_minutes": "10"})
        self.assertEqual(seen, [10])
        line = next(line for line in err.getvalue().splitlines() if "DARKROOM_IMPORT_STALL_MINUTES" in line)
        self.assertIn('"level": "warning"', line)
        self.assertIn("moved to the Settings page", line)
        retired = [line for line in err.getvalue().splitlines() if "DARKROOM_THIRD_COPY_REMOVAL" in line]
        self.assertEqual(len(retired), 1, retired)
        self.assertIn('"level": "warning"', retired[0])
        self.assertIn("DARKROOM_THIRD_COPY_PER_RUN", retired[0])
        self.assertIn("set and ignored", retired[0])
        self.assertIn("once Immich is proven to hold it", retired[0])

    def test_check_config_names_each_variable_and_stores_nothing(self):
        with tempfile.TemporaryDirectory() as folder:
            url = f"sqlite:///{folder}/darkroom.db"
            engine = db.make_engine(url)
            self.addCleanup(engine.dispose)
            db.migrate(engine)
            stored(engine, import_stall_minutes="60")
            values = {"DARKROOM_PHOTOS_ROOT": folder, "DARKROOM_DATA_DIR": folder, "DARKROOM_PUBLIC_URL": "https://d.example", "DARKROOM_ALLOW_NO_AUTH": "1",
                      "DATABASE_URL": url, "DARKROOM_SECRET_KEY": "k", "DARKROOM_THIRD_COPY_REMOVAL": "1", "DARKROOM_IMPORT_STALL_MINUTES": "10", "PIXEL_FOLDER_CAP_GB": "0"}
            with contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()) as out, mock.patch.dict(os.environ, values, clear=True), \
                    mock.patch.object(exiftool, "version", return_value="13.0"):
                run.main(["check-config"])
            self.assertEqual(stored_rows(engine), {"import_stall_minutes": "60"})
        warned = [line for line in err.getvalue().splitlines() if line.startswith("config: warning:")]
        self.assertTrue(any("DARKROOM_THIRD_COPY_REMOVAL" in line and "set and ignored" in line and "once Immich is proven to hold it" in line for line in warned), warned)
        self.assertFalse(any("DARKROOM_THIRD_COPY_REMOVAL" in line and "Settings page" in line and "moved" in line for line in warned), warned)
        self.assertTrue(any("DARKROOM_IMPORT_STALL_MINUTES" in line and "set and ignored" in line for line in warned), warned)
        self.assertTrue(any("PIXEL_FOLDER_CAP_GB" in line and "not a valid value" in line for line in warned), warned)
        self.assertIn("  import_stall_minutes: 60 (stored)", out.getvalue().splitlines())
        self.assertIn("  pixel_folder_cap_gb: 50 (default)", out.getvalue().splitlines())
        self.assertNotIn("third_copy", out.getvalue())


class SettingsApiTests(ApiCase):
    def view(self):
        status, reply = self.call("GET", "/api/settings")
        self.assertEqual(status, 200, reply)
        return reply

    def test_the_view_gives_every_value_with_its_default_and_bounds(self):
        reply = self.view()
        self.assertFalse(set(RETIRED) & set(reply))
        self.assertEqual(reply["import_stall_minutes"], {"value": 30, "default": 30, "least": 5, "most": 1440})
        self.assertEqual(reply["pixel_folder_cap_gb"], {"value": 50, "default": 50, "least": 1, "most": None})
        self.assertEqual([alert["kind"] for alert in reply["alerts"]], list(config.SWITCHABLE_ALERTS))
        self.assertTrue(all(alert["on"] and alert["title"] for alert in reply["alerts"]))
        self.assertEqual(reply["assistants_act"], {"on": False, "default": False})

    def test_letting_assistants_run_jobs_is_stored_and_recorded_and_turns_off_again(self):
        status, reply = self.call("POST", "/api/settings", {"assistants_act": True})
        self.assertEqual((status, reply["assistants_act"]["on"]), (200, True))
        self.assertEqual(stored_rows(self.engine), {"assistants_act": "1"})
        status, reply = self.call("POST", "/api/settings", {"assistants_act": False})
        self.assertEqual((status, reply["assistants_act"]["on"]), (200, False))
        self.assertEqual(setting_events(self.engine), [("assistants_act", "off → on"), ("assistants_act", "on → off")])
        for body in ({"assistants_act": 1}, {"assistants_act": "on"}, {"assistants_act": None}):
            with self.subTest(body=body):
                self.assertEqual(self.call("POST", "/api/settings", body)[0], 400)

    def test_a_change_is_stored_shown_and_recorded_with_who_and_old_and_new(self):
        status, reply = self.call("POST", "/api/settings", {"import_stall_minutes": 45, "pixel_folder_cap_gb": 60, "alerts_off": ["pixel_held"]})
        self.assertEqual(status, 200, reply)
        self.assertEqual((reply["import_stall_minutes"]["value"], reply["pixel_folder_cap_gb"]["value"]), (45, 60))
        self.assertEqual([alert["kind"] for alert in reply["alerts"] if not alert["on"]], ["pixel_held"])
        self.assertEqual(stored_rows(self.engine), {"import_stall_minutes": "45", "pixel_folder_cap_gb": "60", "alerts_off": "pixel_held"})
        self.assertEqual(setting_events(self.engine), [("import_stall_minutes", "30 → 45"), ("alerts_off", "none → pixel_held"), ("pixel_folder_cap_gb", "50 → 60")])
        self.assertEqual(self.view()["import_stall_minutes"]["value"], 45)

    def test_the_change_names_the_person_signed_in(self):
        jo = self.person("Jo Example", email="jo@example.test")
        with mock.patch.object(app_settings_api, "acting_person", return_value=jo["id"]):
            self.call("POST", "/api/settings", {"pixel_folder_cap_gb": 60})
        self.assertEqual(setting_events(self.engine), [("pixel_folder_cap_gb", f"50 → 60, by person {jo['id']}")])

    def test_the_same_value_again_records_nothing(self):
        self.call("POST", "/api/settings", {"import_stall_minutes": 60})
        status, _ = self.call("POST", "/api/settings", {"import_stall_minutes": 60})
        self.assertEqual(status, 200)
        self.assertEqual(len(setting_events(self.engine)), 1)

    def test_out_of_range_and_wrong_values_are_refused_and_change_nothing(self):
        refused = ({"import_stall_minutes": 4}, {"import_stall_minutes": 1441}, {"pixel_folder_cap_gb": 0}, {"pixel_folder_cap_gb": -1},
                   {"pixel_folder_cap_gb": 1_000_000_000}, {"import_stall_minutes": "5"}, {"import_stall_minutes": 5.5}, {"import_stall_minutes": True},
                   {"alerts_off": ["nope"]}, {"alerts_off": "pixel_held"}, {"alerts_off": ["pixel_held", "pixel_held"]}, {"something_else": 1}, {},
                   {"pixel_folder_cap_gb": 5, "import_stall_minutes": 1}, {"third_copy_removal": False}, {"third_copy_removal": True},
                   {"third_copy_min_age_days": 30}, {"third_copy_per_run": 20}, {"import_stall_minutes": 60, "third_copy_removal": False})
        for body in refused:
            with self.subTest(body=body):
                status, reply = self.call("POST", "/api/settings", body)
                self.assertEqual(status, 400, reply)
                self.assertTrue(reply["error"])
        self.assertEqual(stored_rows(self.engine), {})
        self.assertEqual(setting_events(self.engine), [])

    def test_a_refusal_names_the_bounds(self):
        status, reply = self.call("POST", "/api/settings", {"import_stall_minutes": 5000})
        self.assertEqual(status, 400)
        self.assertIn("5", reply["error"])
        self.assertIn("1440", reply["error"])


class SettingsApiSignInTests(unittest.TestCase):
    def test_both_routes_are_session_routes(self):
        from darkroom.server import routes

        found = {f"{route.method} {route.path}": route.auth for route in routes.ROUTES}
        self.assertEqual((found.get("GET /api/settings"), found.get("POST /api/settings")), ("session", "session"))


class JobsReadTheStoredValueTests(unittest.TestCase):
    def setUp(self):
        self.engine = own_database(self)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.settings = dataclasses.replace(settings_from(), photos_root=self.root, demo=False)

    def seen_by(self, job, target, attribute, at=5.0):
        from darkroom.server import jobs

        seen = []
        scheduler = jobs.build(self.settings, self.engine, at)
        for text in ("12", "13"):
            stored(self.engine, **{attribute: text})
            with mock.patch.object(*target, side_effect=lambda *args, **kwargs: seen.append(next(arg for arg in args if isinstance(arg, config.Settings)))):
                scheduler.run_one(job, at)
        return [getattr(found, attribute) for found in seen]

    def test_the_import_watch_reads_the_stall_minutes_at_each_run(self):
        from darkroom.domain.ingest import heartbeat

        self.assertEqual(self.seen_by("imports.watch", (heartbeat.StallWatch, "review"), "import_stall_minutes"), [12, 13])

    def test_the_alert_tick_reads_the_alerts_switched_off_at_each_run(self):
        from darkroom.domain import transport_status
        from darkroom.server import jobs

        seen = []
        scheduler = jobs.build(self.settings, self.engine, 5.0)
        for text in ("pixel_held", "syncthing_down,pixel_held"):
            stored(self.engine, alerts_off=text)
            with mock.patch.object(transport_status, "review", side_effect=lambda opened, current, at: seen.append(current.alerts_off)):
                scheduler.run_one("alerts.tick", 5.0)
        self.assertEqual(seen, [("pixel_held",), ("syncthing_down", "pixel_held")])

    def test_the_pixel_job_reads_the_folder_cap_at_each_run(self):
        from darkroom.domain import pixel_folder
        from darkroom.server import jobs
        from tests.shared import bound_share

        bound_share(self.engine, self.root)
        caps = []

        def tend(opened, photos, cap, at, readers, pixels):
            caps.append(cap)
            return pixel_folder.Tended()

        scheduler = jobs.build(self.settings, self.engine, 5.0)
        for text in ("3", "4"):
            stored(self.engine, pixel_folder_cap_gb=text)
            with mock.patch.object(pixel_folder, "tend", side_effect=tend):
                scheduler.run_one("pixels.tend", 5.0)
        self.assertEqual(caps, [3 * pixel_folder.GIGABYTE, 4 * pixel_folder.GIGABYTE])


class DomainChangeTests(unittest.TestCase):
    def test_a_change_takes_effect_for_the_next_read_without_a_restart(self):
        engine = own_database(self)
        settings = settings_from()
        with db.session(engine, writing=True) as opened:
            app_settings.change(opened, {"import_stall_minutes": 12}, None, 3.0)
        self.assertEqual(stored_settings.effective(settings, engine).settings.import_stall_minutes, 12)
        with db.session(engine, writing=True) as opened:
            app_settings.change(opened, {"import_stall_minutes": 13}, 4, 4.0)
        self.assertEqual(stored_settings.effective(settings, engine).settings.import_stall_minutes, 13)
        self.assertEqual(setting_events(engine)[-1], ("import_stall_minutes", "12 → 13, by person 4"))

    def test_settings_replace_keeps_every_other_field(self):
        engine = own_database(self)
        settings = dataclasses.replace(settings_from(), immich_url="http://immich.test")
        stored(engine, pixel_folder_cap_gb="9")
        found = stored_settings.effective(settings, engine).settings
        self.assertEqual(dataclasses.replace(found, pixel_folder_cap_gb=50), settings)


if __name__ == "__main__":
    unittest.main()

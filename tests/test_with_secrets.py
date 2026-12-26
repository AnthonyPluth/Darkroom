import contextlib
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import with_secrets
from darkroom import config
from darkroom.storage import db, secretbox
from darkroom.storage.models import StoredSetting
from darkroom_init import plan
from tests.privacy import no_leaks

ROOT = Path(__file__).resolve().parent.parent
CLIENT_ID = "canary-client-id-5581"
LOGIN_CANARY = "canary-client-secret-7720"
TOKEN = "canary-access-token-9934"
KEY = "canary-darkroom-secret-key-0123456789"
DATABASE = "postgresql://darkroom:canary-password-3307@db:5432/darkroom"
CREDENTIAL = f"INFISICAL_UNIVERSAL_AUTH_CLIENT_ID={CLIENT_ID}\nINFISICAL_UNIVERSAL_AUTH_CLIENT_SECRET={LOGIN_CANARY}\n"
CANARIES = (CLIENT_ID, LOGIN_CANARY, TOKEN, KEY, DATABASE, "canary-password-3307")

FAKE_CLI = f"""#!{sys.executable}
import json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
kind = sys.argv[1]
with open(os.path.join(here, "calls"), "a+") as calls:
    calls.seek(0)
    before = sum(json.loads(line)["argv"][0] == kind for line in calls)
    calls.write(json.dumps({{"argv": sys.argv[1:], "env": dict(os.environ), "pid": os.getpid()}}) + "\\n")
with open(os.path.join(here, "plan.json"), encoding="utf-8") as plan:
    steps = json.load(plan)[kind]
step = steps[min(before, len(steps) - 1)]
sys.stdout.buffer.write(step.get("out", "").encode())
sys.stdout.flush()
sys.stderr.write(step.get("err", ""))
sys.stderr.flush()
time.sleep(step.get("sleep", 0))
sys.exit(step.get("code", 0))
"""

START = """
import sys, with_secrets
with_secrets.CREDENTIAL_FILE = sys.argv[1]
with_secrets.CALL_TIMEOUT = float(sys.argv[2])
with_secrets.FIRST_WAIT = float(sys.argv[3])
with_secrets.main(sys.argv[4:])
"""
APP = "import json, os, sys; print(json.dumps({'env': dict(os.environ), 'pid': os.getpid(), 'args': sys.argv[1:]}))"

SIGNED_IN = {"out": TOKEN + "\n"}
WRONG_CREDENTIAL = {"code": 1, "err": f'error: unable to authenticate [status-code=401] [message="Invalid credentials {LOGIN_CANARY}"]\n'}
UNREACHABLE = {"code": 1, "err": f"error: Post http://infisical.example.com: connection refused {CLIENT_ID}\n"}
NOT_FOUND = {"code": 1, "err": f"Request: GET http://infisical.example.com\nResponse Code: 404 Not Found\nMessage: {TOKEN}\n"}


def entry(name, value, **more):
    return {"key": name, "workspace": "p", "value": value, "type": "shared", "secretPath": "/", "secretValueHidden": False} | more


def exported(*entries):
    return {"out": json.dumps(list(entries))}


NEEDED = (entry("DATABASE_URL", DATABASE), entry("DARKROOM_SECRET_KEY", KEY))


class Container(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.dir = Path(scratch.name)
        self.credential = self.dir / "credential"
        self.data = self.dir / "data"
        self.data.mkdir()
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        cli = self.bin / "infisical"
        cli.write_text(FAKE_CLI)
        cli.chmod(0o755)
        self.plan(login=[SIGNED_IN], export=[exported(*NEEDED)])
        self.env = {"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.dir), "LC_ALL": "C.UTF-8", "DARKROOM_DATA_DIR": str(self.data),
                    "INFISICAL_DOMAIN": "https://infisical.example.com", "INFISICAL_PROJECT_ID": "made-up-project"}

    def plan(self, **steps):
        (self.bin / "plan.json").write_text(json.dumps(steps), encoding="utf-8")

    def calls(self):
        log = self.bin / "calls"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def begin(self, *command, timeout=30, wait=0.01, **env):
        args = [sys.executable, "-c", START, str(self.credential), str(timeout), str(wait), *(command or (sys.executable, "-c", APP))]
        started = subprocess.Popen(args, cwd=ROOT, env={k: v for k, v in (self.env | env).items() if v is not None},
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(started.communicate)
        self.addCleanup(started.kill)
        return started

    def run_to_the_end(self, *command, **options):
        started = self.begin(*command, **options)
        started.out, started.err = started.communicate(timeout=60)
        for canary in CANARIES:
            self.assertNotIn(canary, started.err)
        return started

    def app(self, **options):
        done = self.run_to_the_end(**options)
        self.assertEqual(done.returncode, 0, done.err)
        seen = json.loads(done.out)
        self.assertEqual(seen["pid"], done.pid)
        return seen, done.err

    def refused(self, says, **options):
        done = self.run_to_the_end(**options)
        self.assertEqual((done.returncode, done.out), (1, ""))
        self.assertIn("Darkroom didn't start.", done.err)
        self.assertIn(says, done.err)


class WithoutCredentialFileTests(Container):
    def test_the_command_replaces_the_wrapper_with_the_environment_untouched(self):
        env = self.env | {"INFISICAL_TOKEN": "left-alone", "DATABASE_URL": "postgresql://own", "EMPTY": ""}
        seen, err = self.app(INFISICAL_TOKEN="left-alone", DATABASE_URL="postgresql://own", EMPTY="")
        self.assertEqual((seen["env"], err, self.calls()), (env, "", []))

    def test_nothing_is_required_of_the_environment(self):
        _, err = self.app(INFISICAL_DOMAIN=None, INFISICAL_PROJECT_ID=None)
        self.assertEqual(err, "")

    def test_the_commands_own_arguments_and_exit_status_come_through(self):
        done = self.run_to_the_end(sys.executable, "-c", "import sys; print(sys.argv[1:]); sys.exit(7)", "--yes", "a b")
        self.assertEqual((done.returncode, done.out), (7, "['--yes', 'a b']\n"))

    def test_the_command_gets_back_the_signals_python_ignores(self):
        done = self.run_to_the_end("/bin/sh", "-c", "kill -PIPE $$; echo ignored")
        self.assertEqual((done.returncode, done.out), (-signal.SIGPIPE, ""))

    def test_a_command_that_is_not_there_ends_as_in_a_shell(self):
        done = self.run_to_the_end("no-such-command")
        self.assertEqual((done.returncode, done.err), (127, "no-such-command can't be run (No such file or directory).\n"))


class CredentialFileTests(Container):
    def test_a_file_that_cannot_be_used_stops_the_start_without_a_retry(self):
        for name, text, says in (
            ("empty", "", "doesn't hold a usable INFISICAL_UNIVERSAL_AUTH_CLIENT_ID"),
            ("no secret", f"INFISICAL_UNIVERSAL_AUTH_CLIENT_ID={CLIENT_ID}\n", "doesn't hold a usable INFISICAL_UNIVERSAL_AUTH_CLIENT_SECRET"),
            ("blank secret", CREDENTIAL + "INFISICAL_UNIVERSAL_AUTH_CLIENT_SECRET=''\n", "doesn't hold a usable INFISICAL_UNIVERSAL_AUTH_CLIENT_SECRET"),
            ("not NAME=value", CREDENTIAL + LOGIN_CANARY, "Line 3 of"),
        ):
            with self.subTest(name):
                self.credential.write_text(text)
                self.refused(says)
        self.assertEqual(self.calls(), [])

    def test_a_folder_that_docker_made_for_a_missing_host_file_is_named_as_such(self):
        self.credential.mkdir()
        self.refused("is a folder. Docker makes one when the host file it should mount doesn't exist.")

    def test_a_link_to_nothing_is_not_taken_for_no_file(self):
        self.credential.symlink_to(self.dir / "gone")
        self.refused("is a link to a file that isn't there")

    def test_a_file_the_user_may_not_read_says_which_user(self):
        self.credential.write_bytes(b"\xff\xfe")
        self.refused(f"It must be a text file that UID {os.getuid()} can read.")
        with mock.patch("builtins.open", side_effect=PermissionError), self.assertRaisesRegex(with_secrets.ConfigError, "can't be read"):
            with_secrets.read_credential()

    def test_the_dotenv_forms_people_write(self):
        self.credential.write_bytes(f"\ufeff# the machine identity\r\n\r\nexport INFISICAL_UNIVERSAL_AUTH_CLIENT_ID = '{CLIENT_ID}'\r\n"
                                    f"INFISICAL_UNIVERSAL_AUTH_CLIENT_SECRET=\"{LOGIN_CANARY}=\"\r\nOTHER=x\r\n".encode())
        with mock.patch.object(with_secrets, "CREDENTIAL_FILE", str(self.credential)):
            self.assertEqual(with_secrets.read_credential(), {"INFISICAL_UNIVERSAL_AUTH_CLIENT_ID": CLIENT_ID,
                                                              "INFISICAL_UNIVERSAL_AUTH_CLIENT_SECRET": f"{LOGIN_CANARY}="})

    def test_the_address_and_the_project_are_required_with_it(self):
        self.credential.write_text(CREDENTIAL)
        self.refused("INFISICAL_DOMAIN must be set", INFISICAL_DOMAIN=None)
        self.refused("INFISICAL_DOMAIN must be set", INFISICAL_DOMAIN=" ")
        self.refused("INFISICAL_PROJECT_ID must be set", INFISICAL_PROJECT_ID="")
        self.refused("INFISICAL_DOMAIN must be the full address", INFISICAL_DOMAIN="infisical.example.com")
        self.assertEqual(self.calls(), [])

    def test_an_image_without_the_cli_says_so(self):
        self.credential.write_text(CREDENTIAL)
        (self.bin / "infisical").unlink()
        self.refused("The Infisical CLI can't be run (No such file or directory).")


class NormalStartTests(Container):
    def setUp(self):
        super().setUp()
        self.credential.write_text(CREDENTIAL)

    def test_the_app_gets_the_secrets_and_no_credential(self):
        self.plan(login=[SIGNED_IN], export=[exported(*NEEDED, entry("OIDC_CLIENT_SECRET", "from Infisical"))])
        seen, err = self.app(OIDC_CLIENT_SECRET="from the container", TZ="Europe/Paris", INFISICAL_TOKEN="canary-stray-token",
                             INFISICAL_UNIVERSAL_AUTH_CLIENT_SECRET="canary-stray-secret", INFISICAL_UNIVERSAL_AUTH_ACCESS_TOKEN="canary-stray-access")
        self.assertEqual(seen["env"], self.env | {"TZ": "Europe/Paris", "OIDC_CLIENT_SECRET": "from Infisical", "DATABASE_URL": DATABASE,
                                                  "DARKROOM_SECRET_KEY": KEY})
        self.assertEqual(err, "Getting Darkroom's secrets from Infisical.\nSecrets read from Infisical: 3.\n")

    def test_awkward_values_arrive_as_they_are(self):
        awkward = {"PEM": "-----BEGIN-----\nab+/=\n", "QUOTES": "it's \"$HOME\" `x` \\n", "UNICODE": "’é漢", "EMPTY": "", "SPACES": "  a b  "}
        self.plan(login=[SIGNED_IN], export=[exported(*NEEDED, *(entry(*pair) for pair in awkward.items()))])
        seen, _ = self.app()
        self.assertEqual({name: seen["env"][name] for name in awkward}, awkward)

    def test_names_the_container_needs_cannot_come_from_infisical(self):
        kept = ("PATH", "HOME", "PYTHONPATH", "PYTHONSTARTUP", "LD_PRELOAD", "LD_LIBRARY_PATH", "INFISICAL_TOKEN", "INFISICAL_DOMAIN")
        self.plan(login=[SIGNED_IN], export=[exported(*NEEDED, *(entry(name, "/hostile") for name in kept))])
        seen, err = self.app()
        self.assertEqual(seen["env"], self.env | {"DATABASE_URL": DATABASE, "DARKROOM_SECRET_KEY": KEY})
        self.assertIn("Ignored 8 more", err)

    def test_what_the_cli_is_given(self):
        self.app(DATABASE_URL="postgresql://not-for-the-cli", LOG_LEVEL="trace", INFISICAL_TOKEN="stray", HTTPS_PROXY="http://proxy.example.com")
        login, export = self.calls()
        self.assertEqual(login["argv"], ["login", "--method=universal-auth", "--plain", "--silent"])
        self.assertEqual(export["argv"], ["export", "--format=json", "--projectId=made-up-project", "--env=prod", "--path=/", "--silent"])
        both = {"PATH": self.env["PATH"], "HOME": self.env["HOME"], "HTTPS_PROXY": "http://proxy.example.com", "INFISICAL_DOMAIN": self.env["INFISICAL_DOMAIN"],
                "INFISICAL_DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1", "INFISICAL_DISABLE_UPDATE_CHECK": "1"}
        for call in (login, export):
            call["env"].pop("LC_CTYPE", None)
        self.assertEqual(login["env"], both | {"INFISICAL_UNIVERSAL_AUTH_CLIENT_ID": CLIENT_ID, "INFISICAL_UNIVERSAL_AUTH_CLIENT_SECRET": LOGIN_CANARY})
        self.assertEqual(export["env"], both | {"INFISICAL_UNIVERSAL_AUTH_ACCESS_TOKEN": TOKEN})

    def test_another_environment_and_path(self):
        self.app(INFISICAL_ENVIRONMENT="staging", INFISICAL_SECRET_PATH="/darkroom")
        self.assertEqual(self.calls()[1]["argv"][3:5], ["--env=staging", "--path=/darkroom"])

    def test_the_wrapper_inside_the_wrapper_works(self):
        again = [sys.executable, "-c", START, str(self.credential), "30", "0.01", sys.executable, "-c", APP]
        done = self.run_to_the_end(*again)
        self.assertEqual(done.returncode, 0, done.err)
        self.assertEqual(json.loads(done.out)["env"]["DATABASE_URL"], DATABASE)


class MissingDatabaseTests(Container):
    def setUp(self):
        super().setUp()
        self.credential.write_text(CREDENTIAL)
        self.plan(login=[SIGNED_IN], export=[exported(NEEDED[1])])
        self.database = self.data / with_secrets.DATABASE_FILE

    def held(self):
        return sorted(path.name for path in self.data.iterdir())

    def test_a_folder_in_use_without_a_database_stops_the_start_rather_than_making_an_empty_one(self):
        (self.data / "syncthing").mkdir()
        self.refused("DATABASE_URL is in neither Infisical nor the container's environment.")
        self.refused("for a new install, set it to sqlite:////data/darkroom.db, or to that file in DARKROOM_DATA_DIR if you set one.", DATABASE_URL="  ")
        self.assertEqual(self.held(), ["syncthing"])

    def test_the_address_it_names_for_a_new_install_is_that_same_file(self):
        (self.data / "syncthing").mkdir()
        address = f"sqlite:///{self.database}"
        seen, _ = self.app(DATABASE_URL=address)
        self.assertEqual(seen["env"]["DATABASE_URL"], address)
        engine = db.make_engine(address)
        self.addCleanup(engine.dispose)
        self.assertEqual(engine.url.database, str(self.database))

    def test_a_file_that_holds_no_tables_is_not_a_database_to_start_with(self):
        self.database.touch()
        self.refused("DATABASE_URL is in neither")
        self.database.write_text("made up, not SQLite")
        self.refused("DATABASE_URL is in neither")

    def test_what_a_command_run_without_the_wrapper_leaves_is_not_a_database_to_start_with(self):
        engine = db.make_engine(f"sqlite:///{self.database}")
        with engine.connect():
            pass
        engine.dispose()
        self.assertTrue(self.database.exists())
        self.refused("DATABASE_URL is in neither")

    def test_a_blank_address_in_infisical_does_not_hide_a_missing_one(self):
        (self.data / "syncthing").mkdir()
        self.plan(login=[SIGNED_IN], export=[exported(NEEDED[1], entry("DATABASE_URL", ""))])
        self.refused("DATABASE_URL is in neither", DATABASE_URL=DATABASE)

    def test_a_folder_that_is_not_there_stops_the_start(self):
        self.data.rmdir()
        self.refused("DATABASE_URL is in neither")

    def test_an_address_in_the_containers_environment_is_enough(self):
        (self.data / "syncthing").mkdir()
        seen, _ = self.app(DATABASE_URL="postgresql://own")
        self.assertEqual(seen["env"]["DATABASE_URL"], "postgresql://own")

    def test_an_install_on_sqlite_goes_on_with_its_own_database_and_the_log_says_which(self):
        db.create_fresh(f"sqlite:///{self.database}").dispose()
        before = self.database.read_bytes()
        seen, err = self.app()
        self.assertNotIn("DATABASE_URL", seen["env"])
        self.assertIn("There is no DATABASE_URL, so Darkroom uses its own database, darkroom.db in the data folder.", err)
        self.assertEqual(self.database.read_bytes(), before)

    def test_a_database_in_use_by_a_running_app_is_seen(self):
        with contextlib.closing(sqlite3.connect(self.database)) as running:
            running.execute("PRAGMA journal_mode=WAL")
            running.execute("CREATE TABLE people (id INTEGER)")
            running.execute("BEGIN IMMEDIATE")
            _, err = self.app()
        self.assertIn("uses its own database", err)

    def test_an_empty_folder_is_a_new_install(self):
        seen, err = self.app()
        self.assertNotIn("DATABASE_URL", seen["env"])
        self.assertIn("There is no DATABASE_URL and the data folder is empty, so Darkroom starts as a new install", err)

    def test_no_message_shows_where_the_data_folder_is(self):
        folder = self.dir / "canary-private-folder-4416"
        folder.mkdir()
        elsewhere = [entry("DARKROOM_DATA_DIR", str(folder)), NEEDED[1]]
        for state, says in (("empty", "starts as a new install"), ("in use", "is in neither"), ("with a database", "uses its own database")):
            if state == "in use":
                (folder / "syncthing").mkdir()
            if state == "with a database":
                db.create_fresh(f"sqlite:///{folder / with_secrets.DATABASE_FILE}").dispose()
            for export, container in ([NEEDED[1]], str(folder)), (elsewhere, str(self.data)):
                with self.subTest(state, container=container):
                    self.plan(login=[SIGNED_IN], export=[exported(*export)])
                    done = self.run_to_the_end(DARKROOM_DATA_DIR=container)
                    self.assertEqual(done.returncode, 1 if state == "in use" else 0)
                    self.assertIn(says, done.err)
                    self.assertNotIn("canary-private-folder", done.err)

    def test_the_folder_and_the_file_are_the_ones_darkroom_uses(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            settings = config.load()
        self.assertEqual(str(settings.data_dir), with_secrets.DEFAULT_DATA_DIR)
        self.assertEqual(db.database_url(settings), f"sqlite:///{with_secrets.DEFAULT_DATA_DIR}/{with_secrets.DATABASE_FILE}")
        with mock.patch.dict(os.environ, {with_secrets.DATA_DIR: "/elsewhere", with_secrets.DATABASE: DATABASE}, clear=True):
            self.assertEqual((str(config.load().data_dir), config.load().database_url), ("/elsewhere", DATABASE))


GET_A_KEY = """
import run
from darkroom import config
from darkroom.storage import db, secret_key
settings = config.load()
run.migrate(settings)
engine = db.make_engine(db.database_url(settings))
print(secret_key.ensure(settings, engine).key_origin)
engine.dispose()
"""


class SecretKeyTests(Container):
    def setUp(self):
        super().setUp()
        self.credential.write_text(CREDENTIAL)
        self.plan(login=[SIGNED_IN], export=[exported(entry("IMMICH_ADMIN_KEY", "canary-immich-admin-key"))])

    def test_a_brand_new_install_makes_its_own_key(self):
        done = self.run_to_the_end(sys.executable, "-c", GET_A_KEY)
        self.assertEqual((done.returncode, done.out), (0, "file\n"), done.err)
        self.assertTrue((self.data / config.SECRET_KEY_FILE).read_text().strip())

    def test_without_the_key_that_saved_values_were_sealed_with_darkroom_refuses_and_makes_none(self):
        engine = db.make_engine(f"sqlite:///{self.data / with_secrets.DATABASE_FILE}")
        db.migrate(engine)
        with db.session(engine) as opened:
            opened.add(StoredSetting(name="OIDC_CLIENT_SECRET", value=None, value_sealed=secretbox.seal("made up", KEY), updated=0.0))
        engine.dispose()
        for env in ({}, {"DARKROOM_SECRET_KEY": ""}):
            with self.subTest(env):
                done = self.run_to_the_end(sys.executable, "run.py", "serve", DARKROOM_PHOTOS_ROOT=str(self.dir), **env)
                self.assertEqual(done.returncode, 1)
                self.assertIn("config: there is no secret key, but sealed values are already stored", done.err)
                self.assertFalse((self.data / config.SECRET_KEY_FILE).exists())


class ProcessTests(Container):
    def test_only_the_app_gets_what_came_from_infisical_and_no_process_gets_an_infisical_name(self):
        self.credential.write_text(CREDENTIAL)
        secrets = {"DATABASE_URL": DATABASE, "PGPASSWORD": "canary-postgres-password", "DARKROOM_SECRET_KEY": KEY, "OIDC_CLIENT_SECRET": "canary-oidc-secret",
                   "IMMICH_ADMIN_KEY": "canary-immich-admin-key", "RESEND_API_KEY": "canary-resend-key"}
        self.plan(login=[SIGNED_IN], export=[exported(*(entry(*pair) for pair in secrets.items()), entry("ANOTHER_APPS_SECRET", "canary-of-another-app"))])
        given, _ = self.app(INFISICAL_ENVIRONMENT="prod", INFISICAL_SECRET_PATH="/darkroom", TZ="Europe/Paris")
        started = {spec.name: spec for spec in plan.specs(given["env"], bool, bool)}
        self.assertEqual(set(started), {"syncthing", "app", "display", "vnc", "viewer", "worker"})
        app = started.pop("app")
        self.assertEqual({name: app.env.get(name) for name in secrets}, secrets)
        self.assertEqual([name for name in app.env if name.startswith("INFISICAL_") or name == "ANOTHER_APPS_SECRET"], [])
        for name, spec in started.items():
            with self.subTest(name):
                self.assertEqual([key for key in spec.env if key.startswith("INFISICAL_") or key in secrets or key == "ANOTHER_APPS_SECRET"], [])
                seen = " ".join((*spec.env.values(), *spec.argv))
                self.assertEqual([value for value in (*secrets.values(), "canary-of-another-app", CLIENT_ID, LOGIN_CANARY, TOKEN) if value in seen], [])


class FailureTests(Container):
    def setUp(self):
        super().setUp()
        self.credential.write_text(CREDENTIAL)
        environment = mock.patch.dict(os.environ, self.env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def fetch_fails(self, says):
        with mock.patch.object(with_secrets, "CREDENTIAL_FILE", str(self.credential)), no_leaks(self, *CANARIES), \
                self.assertRaises(with_secrets.FetchFailed) as failed:
            with_secrets.fetch(with_secrets.read_credential(), with_secrets.read_settings())
        self.assertEqual(str(failed.exception), says)

    def test_every_failure_says_one_fixed_thing(self):
        unreadable = "Infisical's list of secrets couldn't be read."
        nothing = "Infisical has no secrets to use in that project, environment and path."
        for says, login, export in (
            ("Infisical answered the sign-in with HTTP 401.", WRONG_CREDENTIAL, None),
            ("No usable answer from Infisical to the sign-in. Is it running, and is INFISICAL_DOMAIN right?", UNREACHABLE, None),
            ("Infisical answered the sign-in without a token.", {"out": "\n"}, None),
            ("Infisical answered the sign-in without a token.", {"out": f"Welcome {TOKEN}\n"}, None),
            ("Infisical answered the request for secrets with HTTP 404.", SIGNED_IN, NOT_FOUND),
            ("No usable answer from Infisical to the request for secrets. Is it running, and is INFISICAL_DOMAIN right?", SIGNED_IN, UNREACHABLE),
            (nothing, SIGNED_IN, exported()),
            (nothing, SIGNED_IN, exported(entry("PATH", "/x"))),
            (unreadable, SIGNED_IN, {"out": ""}),
            (unreadable, SIGNED_IN, {"out": "null"}),
            (unreadable, SIGNED_IN, {"out": f"[{KEY}"}),
            (unreadable, SIGNED_IN, {"out": json.dumps({"DATABASE_URL": DATABASE})}),
            (unreadable, SIGNED_IN, exported(entry("A=B", KEY))),
            (unreadable, SIGNED_IN, exported(entry("", KEY))),
            (unreadable, SIGNED_IN, exported(entry("NUL", f"{KEY}\0"))),
            (unreadable, SIGNED_IN, exported(entry("NUMBER", 5))),
            (unreadable, SIGNED_IN, exported(entry("HALF", "\ud800"))),
            ("Infisical hides the secrets' values from this machine identity: it needs permission to read them.", SIGNED_IN,
             exported(*NEEDED, entry("OIDC_CLIENT_SECRET", "<hidden-by-infisical>", secretValueHidden=True))),
        ):
            with self.subTest(says, export=export):
                self.plan(login=[login], export=[export])
                self.fetch_fails(says)

    def test_a_call_that_hangs_is_given_up_on(self):
        self.plan(login=[{"sleep": 60}])
        with mock.patch.object(with_secrets, "CALL_TIMEOUT", 0.2):
            self.fetch_fails("Infisical didn't answer the sign-in within 0.2 s.")

    def test_it_waits_longer_each_time_up_to_a_minute(self):
        waits = []
        answers = [with_secrets.FetchFailed("No.")] * 9 + [{"A": "b"}]
        with mock.patch.object(with_secrets, "fetch", side_effect=answers), mock.patch.object(with_secrets.time, "sleep", waits.append), \
                no_leaks(self, *CANARIES):
            self.assertEqual(with_secrets.fetch_until_it_works({}, {}), {"A": "b"})
        self.assertEqual(waits, [1, 2, 4, 8, 16, 32, 60, 60, 60])

    def test_the_app_starts_only_once_the_secrets_are_there(self):
        self.plan(login=[UNREACHABLE, WRONG_CREDENTIAL, SIGNED_IN], export=[NOT_FOUND, exported(), exported(*NEEDED)])
        seen, err = self.app()
        self.assertEqual(seen["env"]["DARKROOM_SECRET_KEY"], KEY)
        self.assertEqual([call["argv"][0] for call in self.calls()], ["login", "login", "login", "export", "login", "export", "login", "export"])
        self.assertEqual(err.count("Darkroom starts once it has its secrets; trying again in"), 4)
        for raw in ("Invalid credentials", "connection refused", "infisical.example.com"):
            self.assertNotIn(raw, err)


class StopTests(Container):
    def setUp(self):
        super().setUp()
        self.credential.write_text(CREDENTIAL)

    def stopped(self, started, signum=signal.SIGTERM):
        asked = time.monotonic()
        started.send_signal(signum)
        out, err = started.communicate(timeout=30)
        self.assertLess(time.monotonic() - asked, 10)
        self.assertEqual((started.returncode, out), (128 + signum, ""))
        self.assertTrue(err.endswith("Stopped before Darkroom started.\n"), err)

    def test_while_it_waits_to_try_again(self):
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signum):
                self.plan(login=[UNREACHABLE])
                started = self.begin(wait=60)
                self.assertIn("Getting Darkroom's secrets", started.stderr.readline())
                self.assertIn("trying again in 60.0 s.", started.stderr.readline())
                self.stopped(started, signum)

    def test_during_a_call_to_the_cli(self):
        self.plan(login=[{"sleep": 60}])
        started = self.begin()
        until = time.monotonic() + 30
        while not self.calls() and time.monotonic() < until:
            time.sleep(0.02)
        cli = self.calls()[0]["pid"]
        self.stopped(started)
        with self.assertRaises(ProcessLookupError):
            os.kill(cli, 0)


class ImageTests(unittest.TestCase):
    def setUp(self):
        self.dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

    def test_every_command_in_the_image_goes_through_tini_and_then_the_wrapper(self):
        self.assertIn('\nENTRYPOINT ["/usr/bin/tini", "--", "python", "/app/with_secrets.py"]\n'
                      'CMD ["/usr/bin/env", "PYTHONPATH=/opt/init", "python", "-m", "darkroom_init"]\n', self.dockerfile)
        self.assertRegex(self.dockerfile, r"(?m)^COPY .*\bwith_secrets\.py\b.* \./$")

    def test_the_cli_comes_from_a_pinned_image(self):
        self.assertRegex(self.dockerfile, r"(?m)^FROM infisical/cli:\d+\.\d+\.\d+@sha256:[0-9a-f]{64} AS infisical$")
        self.assertRegex(self.dockerfile, r"(?m)^COPY --from=infisical /bin/infisical /usr/local/bin/infisical$")


class DocumentationTests(unittest.TestCase):
    def test_the_page_names_the_four_settings_and_the_credentials_two_names_and_no_other(self):
        self.assertEqual(with_secrets.SETTINGS, ("INFISICAL_DOMAIN", "INFISICAL_PROJECT_ID", "INFISICAL_ENVIRONMENT", "INFISICAL_SECRET_PATH"))
        page = (ROOT / "docs/deploy/infisical.md").read_text(encoding="utf-8")
        self.assertEqual(set(re.findall(r"\bINFISICAL_[A-Z_]*[A-Z]\b", page)), {*with_secrets.SETTINGS, with_secrets.CLIENT_ID, with_secrets.CLIENT_SECRET})
        self.assertIn(with_secrets.CREDENTIAL_FILE, page)


if __name__ == "__main__":
    unittest.main()

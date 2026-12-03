import io
import json
import os
import socket
import stat
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree

from darkroom import config as app_config
from darkroom_init import __main__ as init_main
from darkroom_init import plan, supervisor, syncthing
from tests.fakes.syncthing import FakeSyncthing
from tests.privacy import no_leaks

ROOT = Path(__file__).resolve().parent.parent.parent
OLD = "generated-key-canary-0123456789abcdef"
NEW = "rotated-key-canary-0123456789abcdef0123456"
OWN = "PP2OO7B-2FRGILR-MSIJEZX-6KTCQJN-2VUJME3-NY3V3OD-5XW7TBJ-Y4OF4A2"
GENERATED = textwrap.dedent(f"""\
    <configuration version="51">
        <device id="{OWN}" name="made-up-host" compression="metadata" introducer="false">
            <address>dynamic</address>
            <paused>false</paused>
        </device>
        <gui enabled="true" tls="false" sendBasicAuthPrompt="false">
            <address>127.0.0.1:8384</address>
            <apikey>{OLD}</apikey>
            <theme>default</theme>
        </gui>
        <options>
            <listenAddress>default</listenAddress>
            <globalAnnounceServer>default</globalAnnounceServer>
            <globalAnnounceEnabled>true</globalAnnounceEnabled>
            <localAnnounceEnabled>true</localAnnounceEnabled>
            <relaysEnabled>true</relaysEnabled>
            <startBrowser>true</startBrowser>
            <natEnabled>true</natEnabled>
            <urAccepted>0</urAccepted>
            <autoUpgradeIntervalH>12</autoUpgradeIntervalH>
            <setLowPriority>true</setLowPriority>
            <crashReportingEnabled>true</crashReportingEnabled>
        </options>
    </configuration>
    """)
GIVEN = {"PATH": "/x", "HOME": "/home/darkroom", "LANG": "C.UTF-8", "TZ": "Europe/Paris", "DARKROOM_DATA_DIR": "/appdata/",
         "HTTPS_PROXY": "http://proxy.example:3128", "http_proxy": "http://proxy.example:3128", "DARKROOM_SECRET_KEY": "key-canary", "STGUIAPIKEY": "someone-set-this",
         "IMMICH_ADMIN_KEY": "immich-canary"}


def fake_generate(argv, timeout):
    home = Path(next(part for part in argv if part.startswith("--home=")).removeprefix("--home="))
    (home / "config.xml").write_text(GENERATED)
    (home / "key.pem").write_text("made-up key")
    os.chmod(home / "config.xml", 0o600)


def options_of(config):
    found = ElementTree.parse(config).getroot()
    return ({entry.tag: entry.text for entry in found.find("options") if entry.tag != "listenAddress"},
            [entry.text for entry in found.find("options").findall("listenAddress")], {entry.tag: entry.text for entry in found.find("gui")})


class Folders(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name)
        self.home = self.data / "syncthing"
        self.run_folder = self.data / "run"
        self.run_folder.mkdir(mode=0o700)
        self.socket = self.run_folder / "syncthing.sock"


class FirstStartTests(Folders):
    def prepare(self, run=fake_generate):
        recorded = mock.Mock(side_effect=run)
        with no_leaks(self, OLD):
            syncthing.prepare(self.home, self.socket, "/opt/made-up/syncthing", recorded)
        return recorded

    def test_a_fresh_identity_gets_every_outward_option_off_and_the_api_on_a_private_socket_before_the_first_serve(self):
        generate = self.prepare()
        argv = generate.call_args.args[0]
        self.assertEqual(argv[:2], ["/opt/made-up/syncthing", "generate"])
        self.assertEqual(argv[3:], ["--no-port-probing"])
        self.assertTrue(argv[2].startswith(f"--home={self.data}/.syncthing-"))
        self.assertEqual(generate.call_args.args[1], syncthing.GENERATE_SECONDS)
        options, listen, gui = options_of(self.home / "config.xml")
        self.assertEqual({name: options[name] for name in syncthing.FIRST_START}, syncthing.FIRST_START)
        self.assertEqual(options["globalAnnounceServer"], "default")
        self.assertEqual(listen, ["tcp://0.0.0.0:22000", "quic://0.0.0.0:22000"])
        self.assertEqual((gui["address"], gui["unixSocketPermissions"], gui["apikey"]), (str(self.socket), "0600", OLD))
        self.assertEqual(sorted(path.name for path in self.data.iterdir()), ["run", "syncthing"])
        self.assertEqual(stat.S_IMODE(os.stat(self.home).st_mode), 0o700)

    def test_an_existing_identity_is_kept_and_never_generated_again(self):
        self.prepare()
        before = (self.home / "config.xml").read_bytes()
        self.assertFalse(self.prepare().called)
        self.assertEqual((self.home / "config.xml").read_bytes(), before)

    def test_an_empty_home_folder_is_filled_and_one_with_files_but_no_configuration_is_refused(self):
        self.home.mkdir(mode=0o700)
        self.prepare()
        self.assertTrue((self.home / "key.pem").exists())
        (self.home / "config.xml").unlink()
        with self.assertRaisesRegex(syncthing.Refused, "holds files but no configuration"):
            self.prepare()
        self.assertTrue((self.home / "key.pem").exists())

    def test_a_failed_generate_leaves_no_half_made_home(self):
        def broken(argv, timeout):
            fake_generate(argv, timeout)
            raise supervisor.CommandFailed("CalledProcessError")

        self.assertRaises(supervisor.CommandFailed, self.prepare, broken)
        self.assertEqual([path.name for path in self.data.iterdir()], ["run"])

    def test_a_configuration_that_turns_an_outward_option_back_on_or_moves_the_api_off_the_socket_is_refused_at_every_start(self):
        self.prepare()
        config = self.home / "config.xml"
        for name in syncthing.OFF:
            with self.subTest(name=name):
                original = config.read_text()
                config.write_text(original.replace(f"<{name}>{syncthing.OFF[name]}</{name}>", f"<{name}>1</{name}>"))
                with self.assertRaisesRegex(syncthing.Refused, f"differs from what Darkroom keeps: {name}$"):
                    self.prepare()
                config.write_text(original)
        config.write_text(config.read_text().replace("<localAnnounceEnabled>false", "<localAnnounceEnabled>true"))
        self.prepare()
        original = config.read_text()
        config.write_text(original.replace(f"<address>{self.socket}</address>", "<address>0.0.0.0:8384</address>").replace(">0600<", ">0666<"))
        self.assertRaisesRegex(syncthing.Refused, "differs from what Darkroom keeps: gui address, gui unixSocketPermissions$", self.prepare)
        config.write_text(original)
        config.write_text("<configuration><gui/></configuration>")
        self.assertRaisesRegex(syncthing.Refused, "no options or GUI section", self.prepare)

    def test_the_socket_folder_must_be_private_and_a_stale_socket_is_cleared(self):
        os.chmod(self.run_folder, 0o750)
        self.assertRaisesRegex(syncthing.Refused, "not private", self.prepare)
        self.assertFalse(self.home.exists())
        os.chmod(self.run_folder, 0o700)
        with socket.socket(socket.AF_UNIX) as stale:
            stale.bind(str(self.socket))
        self.prepare()
        self.assertFalse(self.socket.exists())
        self.socket.write_text("not a socket")
        self.assertRaisesRegex(syncthing.Refused, "something other than a socket", self.prepare)
        self.socket.unlink()
        self.socket.parent.rmdir()
        self.socket.parent.symlink_to(self.data)
        self.assertRaisesRegex(syncthing.Refused, "not private", self.prepare)

    def test_syncthing_is_served_paused_on_the_socket_with_no_key_on_its_command_line_or_in_its_environment(self):
        argv = syncthing.serve_argv(self.home)
        self.assertEqual(argv, [syncthing.BINARY, "serve", f"--home={self.home}", "--no-browser", "--no-upgrade", "--no-restart", "--paused"])
        env = plan.syncthing_env(GIVEN)
        self.assertEqual(env, {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/home/darkroom", "LANG": "C.UTF-8", "TZ": "Europe/Paris", "PYTHONPATH": plan.INIT_HOME,
                               "PYTHONDONTWRITEBYTECODE": "1", "STNOUPGRADE": "1", "STNODEFAULTFOLDER": "1"})
        source = (ROOT / "darkroom_init/syncthing.py").read_text() + (ROOT / "darkroom_init/plan.py").read_text()
        self.assertNotIn("gui-apikey", source)
        self.assertNotIn("STGUIAPIKEY", source)


class RunQuietlyTests(unittest.TestCase):
    def test_only_the_supervisor_runs_a_program_and_a_failure_or_timeout_is_an_os_error_with_no_output(self):
        with no_leaks(self, "printed-canary-0123") as watched:
            supervisor.run_quietly([sys.executable, "-c", "print('printed-canary-0123')"], 10)
            with self.assertRaisesRegex(supervisor.CommandFailed, "^CalledProcessError$"):
                supervisor.run_quietly([sys.executable, "-c", "import sys; print('printed-canary-0123'); sys.exit(3)"], 10)
            with self.assertRaisesRegex(supervisor.CommandFailed, "^TimeoutExpired$"):
                supervisor.run_quietly([sys.executable, "-c", "import time; time.sleep(5)"], 0.2)
        self.assertTrue(watched)
        self.assertNotIn("import subprocess", (ROOT / "darkroom_init/syncthing.py").read_text())


class WrapperTests(Folders):
    def test_the_wrapper_prepares_then_becomes_syncthing_with_its_output_dropped(self):
        with mock.patch.object(syncthing, "prepare") as prepare, mock.patch("os.execv") as execv, mock.patch("os.dup2") as dup2, \
                mock.patch("os.open", return_value=99):
            syncthing.main(["wrapper", str(self.home)])
        prepare.assert_called_once_with(self.home)
        self.assertEqual([call.args for call in dup2.call_args_list], [(99, 1), (99, 2)])
        execv.assert_called_once_with(syncthing.BINARY, syncthing.serve_argv(self.home))
        source = (ROOT / "darkroom_init/syncthing.py").read_text()
        self.assertFalse([name for name in ("os.exec", "os.spawn", "os.system", "os.popen", "os.fork") if name in source])

    def test_a_refused_or_failed_start_exits_with_a_fixed_reason_for_the_init_to_retry(self):
        with no_leaks(self, "unusable-home-canary") as watched, mock.patch("os.execv") as execv:
            self.assertEqual(syncthing.main(["wrapper", "unusable-home-canary"]), 2)
            with mock.patch.object(syncthing, "prepare", side_effect=syncthing.Refused("a fixed reason")):
                self.assertEqual(syncthing.main(["wrapper", str(self.home)]), 1)
            with mock.patch.object(syncthing, "prepare", side_effect=PermissionError(13, "denied", "/appdata/unusable-home-canary")):
                self.assertEqual(syncthing.main(["wrapper", str(self.home)]), 1)
        self.assertTrue(watched)
        execv.assert_not_called()


class RotationTests(Folders):
    def setUp(self):
        super().setUp()
        self.home.mkdir(mode=0o700)
        (self.home / "config.xml").write_text(GENERATED)

    def test_the_key_is_rotated_over_the_socket_and_the_old_one_stops_working_at_once(self):
        fake = FakeSyncthing(self, OLD, OWN, str(self.socket))
        with no_leaks(self, OLD, NEW):
            self.assertTrue(syncthing.key_rotated(self.home, {"syncthing": NEW}, self.socket)())
        self.assertEqual(fake.key, NEW)
        self.assertEqual(syncthing.status(self.socket, "GET", "/rest/system/version", OLD), 403)
        patched = [received for received in fake.requests if received.method == "PATCH"]
        self.assertEqual([(received.path, received.headers["x-api-key"], received.body) for received in patched],
                         [("/rest/config/gui", OLD, b'{"apiKey": "' + NEW.encode() + b'"}')])

    def test_not_ready_until_syncthing_answers_and_not_rotated_when_it_refuses_the_old_key(self):
        ready = syncthing.key_rotated(self.home, {"syncthing": NEW}, self.socket)
        self.assertFalse(ready())
        fake = FakeSyncthing(self, "another-key-canary-0123456789", OWN, str(self.socket))
        self.assertFalse(ready())
        self.assertEqual(fake.key, "another-key-canary-0123456789")
        fake.key = OLD
        fake.status = 500
        self.assertFalse(ready())
        fake.status = 0
        with no_leaks(self, OLD, NEW):
            self.assertTrue(ready())
            patches = sum(received.method == "PATCH" for received in fake.requests)
            self.assertTrue(ready())
        self.assertEqual(sum(received.method == "PATCH" for received in fake.requests), patches)

    def test_a_key_that_cannot_go_in_a_header_and_a_reply_that_is_not_http_are_refused(self):
        (self.home / "config.xml").write_text(GENERATED.replace(OLD, "bad key\r\nX-Other: 1"))
        self.assertFalse(syncthing.key_rotated(self.home, {"syncthing": NEW}, self.socket)())
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(self.socket))
            listener.listen(1)

            def answer():
                connection, _ = listener.accept()
                connection.recv(4096)
                connection.sendall(b"nonsense\r\n")
                connection.close()

            threading.Thread(target=answer, daemon=True).start()
            self.assertRaisesRegex(syncthing.Refused, "did not answer in HTTP", syncthing.status, self.socket, "GET", "/rest/system/version", NEW)


class SupervisedTests(Folders):
    def test_syncthing_starts_before_the_app_and_the_app_gets_the_rotated_key_on_a_pipe(self):
        (self.home).mkdir(mode=0o700)
        (self.home / "config.xml").write_text(GENERATED)
        fake = FakeSyncthing(self, OLD, OWN, str(self.socket))
        held = {"token": "t" * 43, "viewer": "v" * 43, "syncthing": NEW}
        out = self.data / "app-got"
        app = plan.Spec("app", (sys.executable, "-c", f"import os; open({str(out)!r}, 'w').write(os.read(int(os.environ['DARKROOM_SYNCTHING_KEY_FD']), 100).decode())"),
                        {"PATH": "/usr/bin:/bin", plan.SYNCTHING_KEY_FD: plan.PIPE["syncthing"]}, secrets=("syncthing",))
        st = plan.Spec("syncthing", (sys.executable, "-c", "import time; time.sleep(30)"), {"PATH": "/usr/bin:/bin"},
                       ready=syncthing.key_rotated(self.home, held, self.socket))
        running = supervisor.Supervisor([st, app], held, base=5.0, stop_seconds=1.0, tick=0.02)
        thread = threading.Thread(target=running.run)
        with no_leaks(self, OLD, NEW):
            thread.start()
            deadline = time.monotonic() + 10
            while not out.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            running.stop()
            thread.join(10)
        self.assertEqual(out.read_text(), NEW)
        self.assertEqual(fake.key, NEW)


class RecoveryTests(Folders):
    def setUp(self):
        super().setUp()
        self.home.mkdir(mode=0o700)
        (self.home / "config.xml").write_text(GENERATED)
        self.held = {"token": "t" * 43, "viewer": "v" * 43, "syncthing": NEW}

    def supervise(self, syncthing_script, during, rotation_seconds=10):
        out = self.data / "app-got"
        app = plan.Spec("app", (sys.executable, "-c", f"import os, time; open({str(out)!r}, 'w').write(os.read(int(os.environ['DARKROOM_SYNCTHING_KEY_FD']), 100).decode()); time.sleep(30)"),
                        {"PATH": "/usr/bin:/bin", plan.SYNCTHING_KEY_FD: plan.PIPE["syncthing"]}, secrets=("syncthing",))
        st = plan.Spec("syncthing", (sys.executable, "-c", syncthing_script), {"PATH": "/usr/bin:/bin"}, ready=syncthing.key_rotated(self.home, self.held, self.socket),
                       recheck=True)
        running = supervisor.Supervisor([st, app], self.held, base=0.1, cap=0.2, stop_seconds=1.0, ready_seconds=0.3, tick=0.02, recheck_seconds=0.05)
        thread = threading.Thread(target=running.run)
        with no_leaks(self, OLD, NEW) as watched:
            thread.start()
            try:
                fake = during(running)
                deadline = time.monotonic() + rotation_seconds
                while fake.key != NEW and time.monotonic() < deadline:
                    time.sleep(0.05)
            finally:
                running.stop()
                thread.join(10)
        self.assertTrue(watched)
        self.assertEqual(out.read_text(), NEW)
        return fake, running

    def until(self, condition):
        deadline = time.monotonic() + 10
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(condition())

    def test_syncthing_that_exits_before_the_rotation_is_rotated_once_the_supervisor_restarts_it(self):
        marker = self.data / "first-run"
        script = f"import os, sys, time\nif not os.path.exists({str(marker)!r}):\n    open({str(marker)!r}, 'w').close()\n    sys.exit(1)\ntime.sleep(30)"

        def during(running):
            self.until(lambda: (self.data / "app-got").exists() and running.children[0].failures >= 1 and running.children[0].process is not None)
            self.assertFalse(running.children[0].ready)
            return FakeSyncthing(self, OLD, OWN, str(self.socket))

        fake, running = self.supervise(script, during)
        self.assertEqual(fake.key, NEW)
        self.assertEqual(syncthing.status(self.socket, "GET", "/rest/system/version", OLD), 403)
        self.assertTrue(running.children[0].ready)

    def test_a_start_slower_than_the_readiness_window_is_rotated_when_syncthing_answers(self):
        def during(running):
            self.until(lambda: (self.data / "app-got").exists())
            time.sleep(0.2)
            self.assertFalse(running.children[0].ready)
            return FakeSyncthing(self, OLD, OWN, str(self.socket))

        fake, running = self.supervise("import time; time.sleep(30)", during)
        self.assertEqual(fake.key, NEW)
        self.assertEqual(running.children[0].failures, 0)

    def test_a_rotation_that_cannot_succeed_leaves_the_old_key_and_never_hands_it_to_the_app(self):
        def during(running):
            fake = FakeSyncthing(self, "a-key-the-config-does-not-hold-0123", OWN, str(self.socket))
            self.until(lambda: (self.data / "app-got").exists())
            time.sleep(0.3)
            return fake

        fake, running = self.supervise("import time; time.sleep(30)", during, rotation_seconds=0.5)
        self.assertEqual(fake.key, "a-key-the-config-does-not-hold-0123")
        self.assertFalse(running.children[0].ready)
        self.assertNotIn(OLD, (self.data / "app-got").read_text())


SWITCH_CANARY = "a-switch-value-canary-0123456789abcdef0123"


class PlanAndMainTests(unittest.TestCase):
    def test_syncthing_always_comes_first_and_only_the_app_is_handed_its_key_whatever_the_removed_switch_says(self):
        for given in (GIVEN, GIVEN | {"DARKROOM_SYNCTHING": "0"}, GIVEN | {"DARKROOM_SYNCTHING": ""}, GIVEN | {"DARKROOM_SYNCTHING": "1"},
                      GIVEN | {"DARKROOM_SYNCTHING": SWITCH_CANARY}):
            with self.subTest(switch=given.get("DARKROOM_SYNCTHING")):
                specs = plan.specs(given, bool, bool, bool)
                self.assertEqual([spec.name for spec in specs], ["syncthing", "app", "display", "vnc", "viewer", "worker"])
                self.assertEqual([spec.secrets for spec in specs], [(), ("token", "viewer", "syncthing"), (), (), ("viewer",), ("token",)])
                self.assertEqual(specs[0].argv, ("python3", "-P", "-m", "darkroom_init.syncthing", "/appdata/syncthing"))
                self.assertIs(specs[0].ready, bool)
                self.assertEqual([spec.name for spec in specs if spec.recheck], ["syncthing"])
                self.assertEqual(specs[1].env[plan.SYNCTHING_KEY_FD], plan.PIPE["syncthing"])
                self.assertIn(plan.SYNCTHING_KEY_FD, plan.FD_VARIABLES)
                self.assertFalse({plan.SYNCTHING_KEY_FD} & {name for spec in specs[2:] for name in spec.env})
                self.assertFalse({"DARKROOM_SYNCTHING"} & {name for spec in specs for name in spec.env})
                self.assertNotIn(SWITCH_CANARY, {value for spec in specs for value in spec.env.values()})

    def test_the_app_is_given_neither_the_removed_switch_nor_a_variable_it_does_not_read(self):
        given = GIVEN | {"DARKROOM_SYNCTHING": "0", "DARKROOM_SOMETHING_NEW": "stray-canary-0123456789", "FOO": "bar"}
        env = plan.app_env(given)
        self.assertNotIn("DARKROOM_SYNCTHING", plan.APP_SETTINGS)
        self.assertFalse({"DARKROOM_SYNCTHING", "DARKROOM_SOMETHING_NEW", "FOO", "STGUIAPIKEY", "HTTPS_PROXY", "http_proxy"} & set(env))
        self.assertNotIn("stray-canary-0123456789", env.values())
        self.assertEqual(env["DARKROOM_SECRET_KEY"], "key-canary")

    def test_main_logs_one_fixed_warning_when_the_removed_release_switch_is_set_and_starts_anyway(self):
        canary = "a-release-value-canary-0123456789abcdef0123"
        held, err = self.run_main(GIVEN | {"DARKROOM_MANAGED_RELEASE_VERIFIED": canary})
        warnings = [json.loads(line) for line in err.splitlines() if "DARKROOM_MANAGED_RELEASE_VERIFIED" in line]
        self.assertEqual(warnings, [{"event": plan.MANAGED_RELEASE_IGNORED, "level": "warning"}])
        self.assertNotIn(canary, err)
        self.assertIn("syncthing", held)
        self.assertIn('"event": "init started"', err)
        for given in (GIVEN, GIVEN | {"DARKROOM_MANAGED_RELEASE_VERIFIED": ""}, GIVEN | {"DARKROOM_MANAGED_RELEASE_VERIFIED": "  "}):
            with self.subTest(switch=given.get("DARKROOM_MANAGED_RELEASE_VERIFIED")):
                _, err = self.run_main(given)
                self.assertNotIn("DARKROOM_MANAGED_RELEASE_VERIFIED", err)

    def test_the_app_is_not_given_the_removed_release_switch_and_the_init_and_the_app_warn_in_the_same_words(self):
        env = plan.app_env(GIVEN | {"DARKROOM_MANAGED_RELEASE_VERIFIED": "1"})
        self.assertNotIn("DARKROOM_MANAGED_RELEASE_VERIFIED", plan.APP_SETTINGS)
        self.assertNotIn("DARKROOM_MANAGED_RELEASE_VERIFIED", env)
        self.assertEqual(plan.MANAGED_RELEASE_IGNORED, app_config.MANAGED_RELEASE_IGNORED)
        self.assertEqual(plan.MANAGED_RELEASE_SWITCH, app_config.MANAGED_RELEASE_SWITCH)
        for value in ("0", "1", " 1 ", "", "  ", "x"):
            given = {"DARKROOM_MANAGED_RELEASE_VERIFIED": value}
            with self.subTest(value=value), mock.patch.dict(os.environ, given, clear=True):
                self.assertEqual(plan.managed_release_switch_set(given), app_config.managed_release_switch_set())

    def test_main_logs_one_fixed_warning_when_the_removed_pixel_source_switch_is_set_and_starts_anyway(self):
        canary = "a-pixel-source-value-canary-0123456789abcdef"
        held, err = self.run_main(GIVEN | {"DARKROOM_PIXEL_IMMICH_SOURCE": canary})
        warnings = [json.loads(line) for line in err.splitlines() if "DARKROOM_PIXEL_IMMICH_SOURCE" in line]
        self.assertEqual(warnings, [{"event": plan.PIXEL_SOURCE_IGNORED, "level": "warning"}])
        self.assertNotIn(canary, err)
        self.assertIn("syncthing", held)
        self.assertIn('"event": "init started"', err)
        for given in (GIVEN, GIVEN | {"DARKROOM_PIXEL_IMMICH_SOURCE": ""}, GIVEN | {"DARKROOM_PIXEL_IMMICH_SOURCE": "  "}):
            with self.subTest(switch=given.get("DARKROOM_PIXEL_IMMICH_SOURCE")):
                _, err = self.run_main(given)
                self.assertNotIn("DARKROOM_PIXEL_IMMICH_SOURCE", err)

    def test_the_app_is_not_given_the_removed_pixel_source_switch_and_the_init_and_the_app_warn_in_the_same_words(self):
        env = plan.app_env(GIVEN | {"DARKROOM_PIXEL_IMMICH_SOURCE": "1"})
        self.assertNotIn("DARKROOM_PIXEL_IMMICH_SOURCE", plan.APP_SETTINGS)
        self.assertNotIn("DARKROOM_PIXEL_IMMICH_SOURCE", env)
        self.assertEqual(plan.PIXEL_SOURCE_IGNORED, app_config.PIXEL_SOURCE_IGNORED)
        self.assertEqual(plan.PIXEL_SOURCE_SWITCH, app_config.PIXEL_SOURCE_SWITCH)
        for value in ("0", "1", " 1 ", "", "  ", "x"):
            given = {"DARKROOM_PIXEL_IMMICH_SOURCE": value}
            with self.subTest(value=value), mock.patch.dict(os.environ, given, clear=True):
                self.assertEqual(plan.pixel_source_switch_set(given), app_config.pixel_source_switch_set())

    def test_the_init_and_the_app_agree_on_the_socket_and_the_home_is_under_appdata(self):
        self.assertEqual(syncthing.SOCKET, app_config.SYNCTHING_SOCKET)
        self.assertEqual(plan.syncthing_home({}), "/data/syncthing")
        image = (ROOT / "Dockerfile").read_text()
        self.assertIn("mkdir -p /data /photos /tmp/.X11-unix /run/darkroom", image)
        self.assertIn("&& chmod 0700 /run/darkroom", image)
        self.assertIn("COPY --from=syncthing /syncthing /usr/local/bin/syncthing", image)

    def test_the_init_and_the_app_warn_about_the_removed_switch_in_the_same_words_and_for_the_same_values(self):
        self.assertEqual(plan.SYNCTHING_SWITCH_IGNORED, app_config.SYNCTHING_SWITCH_IGNORED)
        self.assertEqual(plan.SYNCTHING_SWITCH, "DARKROOM_SYNCTHING")
        for value in ("0", "false", "no", "off", "yes", " 0 ", SWITCH_CANARY, "", "  ", "1", " 1 ", None):
            given = {} if value is None else {"DARKROOM_SYNCTHING": value}
            with self.subTest(value=value), mock.patch.dict(os.environ, given, clear=True):
                self.assertEqual(plan.syncthing_switch_set_off(given), app_config.syncthing_switch_set_off())

    def run_main(self, given):
        held = {}

        def run(self, held=held):
            held.update(self.secrets)
            return 0

        with no_leaks(self, "never-a-real-key-value", SWITCH_CANARY) as watched, mock.patch.object(supervisor, "prctl", return_value=True), \
                mock.patch.object(supervisor.Supervisor, "run", run), mock.patch("signal.signal"), mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(init_main.main(given), 0)
            watched.update(held.values())
        return held, err.getvalue()

    def test_main_always_holds_a_third_fresh_key_for_syncthing(self):
        for given in (GIVEN, GIVEN | {"DARKROOM_SYNCTHING": ""}, GIVEN | {"DARKROOM_SYNCTHING": "0"}):
            with self.subTest(switch=given.get("DARKROOM_SYNCTHING")):
                held, _ = self.run_main(given)
                self.assertEqual(sorted(held), ["syncthing", "token", "viewer"])
                self.assertEqual(len(set(held.values())), 3)
                self.assertTrue(all(len(value) == 43 for value in held.values()))

    def test_main_logs_one_fixed_warning_when_the_removed_switch_would_have_turned_syncthing_off_and_starts_anyway(self):
        held, err = self.run_main(GIVEN | {"DARKROOM_SYNCTHING": SWITCH_CANARY})
        warnings = [json.loads(line) for line in err.splitlines() if "DARKROOM_SYNCTHING" in line]
        self.assertEqual(warnings, [{"event": plan.SYNCTHING_SWITCH_IGNORED, "level": "warning"}])
        self.assertNotIn(SWITCH_CANARY, err)
        self.assertIn("syncthing", held)
        self.assertIn('"event": "init started"', err)
        for given in (GIVEN, GIVEN | {"DARKROOM_SYNCTHING": "1"}, GIVEN | {"DARKROOM_SYNCTHING": ""}):
            with self.subTest(switch=given.get("DARKROOM_SYNCTHING")):
                _, err = self.run_main(given)
                self.assertNotIn("DARKROOM_SYNCTHING", err)


if __name__ == "__main__":
    unittest.main()

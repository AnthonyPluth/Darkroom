import contextlib
import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from darkroom_browser.launch import BrowserLaunchFailed, choose_channel, launch_failure_reason, launch_options
from darkroom_browser.runner import failure_message

PROFILE = Path("/photos/_browser/3/profile")
DOWNLOADS = Path("/photos/_inbox/.downloads/3")


class ChannelTests(unittest.TestCase):
    def test_chrome_is_used_when_installed_on_amd64(self):
        for machine in ("x86_64", "AMD64", "amd64"):
            with self.subTest(machine=machine):
                self.assertEqual(choose_channel("chrome", machine, True), "chrome")

    def test_the_channel_defaults_are_case_and_space_tolerant(self):
        self.assertEqual(choose_channel(" Chrome ", "x86_64", True), "chrome")

    def test_bundled_chromium_when_chrome_is_not_installed(self):
        self.assertIsNone(choose_channel("chrome", "x86_64", False))

    def test_bundled_chromium_on_other_architectures(self):
        for machine in ("aarch64", "arm64", "armv7l"):
            with self.subTest(machine=machine):
                self.assertIsNone(choose_channel("chrome", machine, True))

    def test_bundled_chromium_when_asked_for(self):
        for requested in ("", "chromium", "bundled", "msedge"):
            with self.subTest(requested=requested):
                self.assertIsNone(choose_channel(requested, "x86_64", True))

    def test_the_machine_and_the_install_are_looked_up_when_not_given(self):
        self.assertIn(choose_channel("chrome"), (None, "chrome"))


class OptionTests(unittest.TestCase):
    def test_the_options_with_chrome(self):
        options = launch_options(PROFILE, DOWNLOADS, "chrome")
        self.assertEqual(options, {
            "user_data_dir": str(PROFILE),
            "headless": False,
            "viewport": {"width": 1280, "height": 900},
            "accept_downloads": True,
            "chromium_sandbox": True,
            "downloads_path": str(DOWNLOADS),
            "ignore_default_args": ["--enable-automation"],
            "args": ["--disable-blink-features=AutomationControlled"],
            "channel": "chrome",
        })

    def test_no_channel_key_for_bundled_chromium(self):
        options = launch_options(PROFILE, DOWNLOADS, None)
        self.assertNotIn("channel", options)
        self.assertEqual(options["ignore_default_args"], ["--enable-automation"])
        self.assertEqual(options["args"], ["--disable-blink-features=AutomationControlled"])

    def test_the_sandbox_is_enabled_explicitly(self):
        for channel in ("chrome", None):
            with self.subTest(channel=channel):
                options = launch_options(PROFILE, DOWNLOADS, channel)
                self.assertIs(options["chromium_sandbox"], True)
                self.assertFalse([arg for arg in options["args"] if "sandbox" in arg])

    def test_nothing_is_shared_between_calls(self):
        first = launch_options(PROFILE, DOWNLOADS, None)
        first["args"].append("--x")
        first["viewport"]["width"] = 1
        second = launch_options(PROFILE, DOWNLOADS, None)
        self.assertEqual(second["args"], ["--disable-blink-features=AutomationControlled"])
        self.assertEqual(second["viewport"]["width"], 1280)


class LaunchError(Exception):
    pass


class LaunchDiagnosticTests(unittest.TestCase):
    def test_known_startup_failures_have_fixed_reasons(self):
        for text, reason in (
            ("Failed to move to new namespace: Operation not permitted", "sandbox_unavailable"),
            ("No usable sandbox!", "sandbox_unavailable"),
            ("Check failed: sys_chroot: Operation not permitted", "sandbox_unavailable"),
            ("Failed to create a ProcessSingleton for your profile directory", "profile_in_use"),
            ("The profile appears to be in use by another Google Chrome process", "profile_in_use"),
            ("Missing X server or $DISPLAY", "display_unavailable"),
            ("Permission denied", "permission_denied"),
            ("chrome_crashpad_handler: --database is required", "permission_denied"),
            ("Executable doesn't exist at /private/browser", "browser_missing"),
            ("Target page, context or browser has been closed", "browser_exited"),
        ):
            with self.subTest(reason=reason, text=text):
                self.assertEqual(launch_failure_reason(LaunchError(text)), reason)


class FakePlaywright:
    def __init__(self, failures):
        self.failures = list(failures)
        self.calls = []
        self.stopped = 0
        self.chromium = self
        self.page = mock.Mock()
        self.context = mock.Mock(pages=[self.page])

    def launch_persistent_context(self, **options):
        self.calls.append(options)
        failure = self.failures.pop(0)
        if failure is not None:
            raise failure
        return self.context

    def start(self):
        return self

    def stop(self):
        self.stopped += 1


class OpenContextTests(unittest.TestCase):
    def open(self, fake, requested="chrome"):
        from darkroom_browser import live

        module = types.SimpleNamespace(sync_playwright=lambda: fake)
        stderr = io.StringIO()
        with (tempfile.TemporaryDirectory() as directory, mock.patch.dict(sys.modules, {"playwright.sync_api": module, "playwright": types.SimpleNamespace(sync_api=module)}),
              mock.patch.dict("os.environ", {"BROWSER_CHANNEL": "chromium"}), mock.patch.object(live, "choose_channel", lambda r: "chrome" if r == "chrome" else None),
              contextlib.redirect_stderr(stderr)):
            try:
                opened = live.open_context(Path(directory) / "_browser" / "3" / "profile", Path(directory)) if requested == "chrome" else \
                    live.open_context(Path(directory) / "_browser" / "3" / "profile", Path(directory), requested)
                return opened, stderr.getvalue()
            except Exception as error:
                return error, stderr.getvalue()

    def test_chrome_launches_without_a_retry(self):
        fake = FakePlaywright([None])
        result, log = self.open(fake)
        self.assertEqual([call.get("channel") for call in fake.calls], ["chrome"])
        self.assertEqual(result.page, fake.page)
        self.assertEqual(fake.stopped, 0)
        self.assertEqual(log, "")

    def test_a_failed_chrome_is_logged_and_chromium_is_used(self):
        fake = FakePlaywright([LaunchError("secret path /photos/_browser/3"), None])
        result, log = self.open(fake)
        self.assertEqual([call.get("channel") for call in fake.calls], ["chrome", None])
        self.assertEqual(result.page, fake.page)
        self.assertEqual(fake.stopped, 0)
        self.assertEqual(json.loads(log), {"event": "chrome_launch_failed", "error": "LaunchError", "channel": "chrome", "reason": "browser_exited"})
        self.assertNotIn("secret", log)

    def test_both_failing_stops_playwright_and_raises_the_last_error(self):
        fake = FakePlaywright([LaunchError("chrome"), ValueError("chromium")])
        result, log = self.open(fake)
        self.assertIsInstance(result, BrowserLaunchFailed)
        self.assertEqual(fake.stopped, 1)
        self.assertEqual([json.loads(line)["event"] for line in log.splitlines()], ["chrome_launch_failed", "chromium_launch_failed"])

    def test_bundled_chromium_failing_is_not_retried(self):
        fake = FakePlaywright([LaunchError("x")])
        result, log = self.open(fake, requested="chromium")
        self.assertIsInstance(result, BrowserLaunchFailed)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.stopped, 1)
        self.assertEqual(json.loads(log)["reason"], "browser_exited")

    def test_open_context_watches_every_tab_for_downloads_with_handlers_playwright_can_wrap(self):
        fake = WatchingPlaywright()
        result, _ = self.open(fake)
        self.assertNotIsInstance(result, Exception, result)
        self.assertEqual(fake.context.handlers, ["page"])
        self.assertEqual((fake.page.handlers, fake.popup.handlers), (["download"], ["download"]))

    def test_launch_failure_reaches_the_job_without_private_browser_output(self):
        private = "canary@example.invalid /private/profile token=canary-value"
        fake = FakePlaywright([LaunchError("No usable sandbox! " + private), LaunchError("Failed to move to new namespace " + private)])
        result, log = self.open(fake)
        self.assertIsInstance(result, BrowserLaunchFailed)
        self.assertIn("seccomp.json", failure_message(result))
        self.assertIn("unprivileged user namespaces", failure_message(result))
        self.assertEqual([json.loads(line)["reason"] for line in log.splitlines()], ["sandbox_unavailable"] * 2)
        for value in ("canary", "/private/profile"):
            self.assertNotIn(value, log + failure_message(result))


class WrappingTarget:
    def __init__(self):
        self.handlers = []
        self.pages = []

    def on(self, event, handler):
        from tests.browser.test_late_download import as_playwright_wraps

        as_playwright_wraps(handler)
        self.handlers.append(event)


class WatchingPlaywright(FakePlaywright):
    def __init__(self):
        super().__init__([None])
        self.page = WrappingTarget()
        self.popup = WrappingTarget()
        self.context = WrappingTarget()
        self.context.pages = [self.page, self.popup]


if __name__ == "__main__":
    unittest.main()

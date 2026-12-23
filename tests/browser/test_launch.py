import contextlib
import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from darkroom_browser.context import PageMoving
from darkroom_browser.launch import LAUNCH_FAILURES, BrowserLaunchFailed, choose_channel, launch_failure_reason, launch_options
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
            "timeout": 60_000,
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

    def test_a_start_that_never_finished_is_a_timeout_whatever_the_browser_printed(self):
        text = "BrowserType.launch_persistent_context: Timeout 60000ms exceeded.\nCall log:\n  - [pid=9][err] Failed to connect to the bus: Operation not permitted"
        self.assertEqual(launch_failure_reason(LaunchError(text)), "launch_timeout")
        self.assertIn("60 seconds", LAUNCH_FAILURES["launch_timeout"])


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
    def open(self, fake, requested="chrome", locked=True, saving_off=True):
        from darkroom_browser import live, policy

        module = types.SimpleNamespace(sync_playwright=lambda: fake)
        stderr = io.StringIO()
        with (tempfile.TemporaryDirectory() as directory, mock.patch.dict(sys.modules, {"playwright.sync_api": module, "playwright": types.SimpleNamespace(sync_api=module)}),
              mock.patch.dict("os.environ", {"BROWSER_CHANNEL": "chromium"}), mock.patch.object(live, "choose_channel", lambda r: "chrome" if r == "chrome" else None),
              mock.patch.object(policy, "in_force", return_value=locked), mock.patch.object(live, "never_offer_to_save", return_value=saving_off), contextlib.redirect_stderr(stderr)):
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

    def test_it_may_type_only_with_the_policy_in_force_and_the_offer_to_save_off(self):
        for locked, saving_off in ((True, True), (True, False), (False, True), (False, False)):
            with self.subTest(locked=locked, saving_off=saving_off):
                result, log = self.open(FakePlaywright([None]), locked=locked, saving_off=saving_off)
                self.assertIs(result.may_type, locked and saving_off)
                if not result.may_type:
                    self.assertEqual(json.loads(log), {"event": "this browser is not locked down, so every prompt is left to a person", "saving_off": saving_off, "policy": locked})

    def test_how_long_the_folders_and_the_start_took_is_kept_apart(self):
        from darkroom_browser import live

        fake = FakePlaywright([None])
        with mock.patch.object(live.time, "monotonic", side_effect=[10.0, 13.0, 15.5]):
            result, _ = self.open(fake)
        self.assertEqual((result.folders_seconds, result.start_seconds), (3.0, 2.5))

    def test_a_lock_left_by_a_stopped_container_is_gone_before_the_browser_starts(self):
        from darkroom_browser import live

        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / "_browser" / "3" / "profile" / "SingletonLock"
            lock.parent.mkdir(parents=True)
            lock.symlink_to("a-container-that-is-gone-41")
            fake = FakePlaywright([None])
            seen = []
            with mock.patch.object(fake, "launch_persistent_context", side_effect=lambda **_: seen.append(lock.is_symlink()) or fake.context), \
                    mock.patch.dict(sys.modules, {"playwright.sync_api": types.SimpleNamespace(sync_playwright=lambda: fake)}), contextlib.redirect_stderr(io.StringIO()) as log:
                live.open_context(lock.parent, Path(directory))
        self.assertEqual(seen, [False])
        self.assertIn("cleared the profile lock", log.getvalue())
        self.assertNotIn("a-container", log.getvalue())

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


class ReadingAPageTests(unittest.TestCase):
    def live(self, *answers):
        from darkroom_browser.live import Live

        page = mock.Mock()
        page.content.side_effect = answers
        return Live(page), page

    def test_a_page_on_its_way_to_another_is_read_again_and_then_fails_as_still_moving(self):
        moving = LaunchError("Page.content: Unable to retrieve content because the page is navigating and changing the content.")
        live, page = self.live(moving, moving, "<p>here</p>")
        self.assertEqual((live.content(), page.wait_for_timeout.call_count), ("<p>here</p>", 2))
        live, _ = self.live(*[moving] * 50)
        with self.assertRaises(PageMoving) as caught:
            live.content()
        self.assertEqual(failure_message(caught.exception), "PageMoving: Google's page was still moving to another one when Darkroom read it; try again")

    def test_any_other_failure_to_read_the_page_still_fails(self):
        live, page = self.live(LaunchError("Target page, context or browser has been closed"))
        with self.assertRaises(LaunchError):
            live.content()
        self.assertEqual(page.wait_for_timeout.call_count, 0)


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

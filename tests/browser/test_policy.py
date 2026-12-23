import json
import os
import shutil
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from darkroom_browser import policy

ROOT = Path(__file__).resolve().parent.parent.parent
REAL_LSTAT = os.lstat


class Folders(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.folders = tuple(Path(holder.name) / name for name in ("chrome", "testing", "chromium"))
        for folder in self.folders:
            folder.mkdir(mode=0o755)
            shutil.copyfile(policy.WANTED, folder / policy.FILE)
            (folder / policy.FILE).chmod(0o644)
        self.owner = {}
        patched = mock.patch.object(policy.os, "lstat", self.lstat)
        patched.start()
        self.addCleanup(patched.stop)

    def lstat(self, path):
        return types.SimpleNamespace(st_uid=self.owner.get(path, 0), st_mode=REAL_LSTAT(path).st_mode)


class InstalledTests(Folders):
    def test_the_same_files_in_all_three_folders_count(self):
        self.assertTrue(policy.installed(self.folders))

    def test_any_folder_or_file_that_is_not_exactly_so_does_not(self):
        last = self.folders[-1]
        file = last / policy.FILE
        wanted = json.loads(policy.WANTED.read_bytes())

        def linked():
            file.rename(last / "other.json")
            file.symlink_to(last / "other.json")

        cases = {
            "missing": file.unlink, "another's file": lambda: self.owner.update({file: 1000}), "another's folder": lambda: self.owner.update({last: 1000}),
            "anyone may write the file": lambda: file.chmod(0o646), "its group may write the file": lambda: file.chmod(0o664), "anyone may write the folder": lambda: last.chmod(0o757),
            "a link": linked, "not JSON": lambda: file.write_text("{"), "one rule short": lambda: file.write_text(json.dumps({**wanted, "URLBlocklist": wanted["URLBlocklist"][1:]})),
            "one rule more": lambda: file.write_text(json.dumps({**wanted, "URLAllowlist": ["*"]})),
        }
        for label, change in cases.items():
            with self.subTest(label):
                self.assertTrue(policy.installed(self.folders))
                change()
                self.assertFalse(policy.installed(self.folders))
                self.owner.clear()
                last.chmod(0o755)
                file.unlink(missing_ok=True)
                shutil.copyfile(policy.WANTED, file)
                file.chmod(0o644)


class Visiting:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.visited = []
        self.waits = 0

    def goto(self, address, timeout):
        self.visited.append(address)
        outcome = self.outcomes.pop(0)
        if outcome is not None:
            raise RuntimeError(outcome)

    def wait_for_timeout(self, milliseconds):
        self.waits += 1


class RefusesTests(unittest.TestCase):
    def test_only_the_browsers_own_refusal_counts_and_the_tab_is_left_blank(self):
        for outcome, refused in ((f"Page.goto: net::{policy.REFUSED} at {policy.PROBE}", True), (None, False), ("Page.goto: Timeout 10000ms exceeded", False), ("net::ERR_ABORTED", False)):
            with self.subTest(outcome=outcome):
                page = Visiting(outcome, None)
                self.assertIs(policy.refuses(page), refused)
                self.assertEqual(page.visited, [policy.PROBE, "about:blank"])

    def test_a_refusal_still_settling_is_waited_out(self):
        page = Visiting(policy.REFUSED, "interrupted by another navigation", "interrupted by another navigation", None)
        self.assertTrue(policy.refuses(page))
        self.assertEqual((page.visited[-1], page.waits), ("about:blank", 2))

    def test_both_the_files_and_the_browser_have_to_say_so(self):
        for installed, refuses in ((True, True), (True, False), (False, True), (False, False)):
            with self.subTest(installed=installed, refuses=refuses), mock.patch.object(policy, "installed", return_value=installed), mock.patch.object(policy, "refuses", return_value=refuses):
                self.assertIs(policy.in_force(Visiting()), installed and refuses)


class WordingTests(unittest.TestCase):
    def test_what_could_read_the_field_from_the_screen_is_blocked(self):
        wanted = json.loads(policy.WANTED.read_bytes())
        self.assertLessEqual({"devtools://*", "javascript://*", "view-source:*", "chrome://*", "chrome-untrusted://*", "file://*"}, set(wanted["URLBlocklist"]))
        self.assertEqual((wanted["URLAllowlist"], wanted["ExtensionInstallBlocklist"], wanted["PasswordManagerEnabled"]), (["chrome://omnibox-popup.top-chrome"], ["*"], False))
        self.assertNotIn("DeveloperToolsAvailability", wanted, "that rule also cuts Playwright off from the page, so nothing starts")

    def test_the_image_puts_it_where_each_browser_looks_before_it_stops_being_root(self):
        text = (ROOT / "Dockerfile").read_text()
        step = text[text.index("RUN for browser in "):].partition("done\n")[0]
        named = step.partition(" in ")[2].partition(";")[0].split()
        self.assertEqual([Path("/etc") / name / "policies/managed" for name in named], list(policy.FOLDERS))
        self.assertIn(f'install -D -o root -g root -m 0644 darkroom_browser/chrome-policy.json "/etc/$browser/policies/managed/{policy.FILE}" || exit 1', step)
        self.assertLess(text.index(step), text.index("\nUSER darkroom"))
        self.assertGreater(text.index(step), text.index("COPY darkroom_browser ./darkroom_browser"))


if __name__ == "__main__":
    unittest.main()

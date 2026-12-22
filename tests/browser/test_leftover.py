import os
import tempfile
import unittest
from pathlib import Path

from darkroom_browser import leftover


class StaleLockTests(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.proc = Path(held.name) / "proc"
        self.profile = Path(held.name) / "browser" / "1" / "profile"
        self.profile.mkdir(parents=True)
        self.process(1, b"init\0")

    def process(self, pid, line):
        (self.proc / str(pid)).mkdir(parents=True)
        (self.proc / str(pid) / "cmdline").write_bytes(line)

    def lock(self):
        (self.profile / "SingletonLock").symlink_to("a-container-that-is-gone-41")
        (self.profile / "SingletonSocket").symlink_to("/tmp/gone/SingletonSocket")
        (self.profile / "SingletonCookie").symlink_to("123")
        (self.profile / "Cookies").write_text("kept")

    def left(self):
        return sorted(os.listdir(self.profile))

    def test_a_lock_no_running_browser_holds_goes_and_the_session_stays(self):
        self.lock()
        self.process(2, b"/chrome\0--user-data-dir=" + os.fsencode(self.profile.parent.parent / "2" / "profile") + b"\0")
        self.assertTrue(leftover.clear_stale_lock(self.profile, self.proc))
        self.assertEqual(self.left(), ["Cookies"])

    def test_a_lock_of_a_browser_still_running_on_this_profile_stays(self):
        self.lock()
        self.process(2, b"/chrome\0--user-data-dir=" + os.fsencode(self.profile) + b"\0")
        self.assertFalse(leftover.clear_stale_lock(self.profile, self.proc))
        self.assertEqual(self.left(), ["Cookies", "SingletonCookie", "SingletonLock", "SingletonSocket"])

    def test_a_lock_stays_when_the_running_processes_cannot_be_read(self):
        self.lock()
        self.assertFalse(leftover.clear_stale_lock(self.profile, self.proc / "missing"))
        self.assertIn("SingletonLock", self.left())

    def test_a_profile_without_a_lock_is_left_alone(self):
        (self.profile / "Cookies").write_text("kept")
        self.assertFalse(leftover.clear_stale_lock(self.profile, self.proc))
        self.assertEqual(self.left(), ["Cookies"])

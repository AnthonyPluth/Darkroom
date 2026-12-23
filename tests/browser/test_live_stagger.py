import tempfile
import unittest
from pathlib import Path
from unittest import mock

from darkroom_browser import live
from darkroom_browser.jobs import download
from darkroom_browser.context import DownloadInterrupted, PartClick
from darkroom_browser.stall import FolderState
from tests.browser.test_late_download import PART_1, PART_2, REDIRECTED_1, REDIRECTED_2, Context, Tab
from tests.browser.test_stall import Clock

class BringToFrontTests(unittest.TestCase):
    def test_the_live_browser_brings_its_page_to_the_front(self):
        page = mock.Mock()
        live.Live(page).bring_to_front()
        page.bring_to_front.assert_called_once_with()


CLICK_1 = PartClick('a[href="1"]', PART_1, 1)
CLICK_2 = PartClick('a[href="2"]', PART_2, 2)


class Download:
    def __init__(self, folder, guid, url, name, page):
        self.folder = folder
        self.guid = guid
        self.url = url
        self.suggested_filename = name
        self.page = page
        self.cancelled = False
        self.error = None
        self.saved_as = guid

    def cancel(self):
        self.cancelled = True
        (self.folder / f"{self.guid}.crdownload").unlink(missing_ok=True)

    def failure(self):
        return "canceled" if self.cancelled else self.error

    def path(self):
        return self.folder / self.saved_as


class Expecting:
    def __init__(self, tab):
        self.tab = tab

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def is_done(self):
        return bool(self.tab.started)

    @property
    def value(self):
        return self.tab.started[-1]


class TimedOutClick:
    def is_done(self):
        return True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        raise TimeoutError("no download within 30 seconds")


class StaggerTab(Tab):
    def __init__(self, clock, folder):
        super().__init__(clock, folder, "https://takeout.google.com/manage/archive/x", "<h1>Takeout</h1>")
        self.started = []
        self.files_per_click = 1
        self.file_after_polls = 0
        self.pending_files = []

    def expect_download(self, timeout):
        return Expecting(self)

    def click(self, selector, timeout):
        self.clicked.append(selector)
        number = int(selector.split('"')[1])
        guid = f"guid-{len(self.started) + 1}"
        download = Download(self.folder, guid, REDIRECTED_1 if number == 1 else REDIRECTED_2, f"takeout-20261102T031000Z-00{number}.zip", self)
        self.started.append(download)
        self.emit("download", download)
        names = [guid] + [f"stray-{len(self.started)}-{n}" for n in range(1, self.files_per_click)]
        self.pending_files = [(self.file_after_polls, name) for name in names]
        self.drop_files()

    def drop_files(self):
        due = [name for polls, name in self.pending_files if polls <= 0]
        self.pending_files = [(polls - 1, name) for polls, name in self.pending_files if polls > 0]
        for name in due:
            (self.folder / f"{name}.crdownload").write_bytes(b"x" * 10)

    def wait_for_timeout(self, ms):
        super().wait_for_timeout(ms)
        self.drop_files()


class LiveStaggerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.downloads = self.root / "_inbox" / ".downloads" / "3"
        self.downloads.mkdir(parents=True)
        self.target = Path(folder.name) / "partial"
        self.clock = Clock()
        self.tab = StaggerTab(self.clock, self.downloads)
        self.browser = live.Live(self.tab, Context([self.tab]), None, self.downloads, None)
        self.browser.watch_downloads()

    def finish(self, handle, size=50):
        (self.downloads / f"{handle}.crdownload").unlink()
        (self.downloads / handle).write_bytes(b"z" * size)

    def names(self):
        return sorted(path.name for path in self.downloads.iterdir())

    def test_each_download_is_matched_to_its_own_file_and_judged_on_it(self):
        first = self.browser.start_download(CLICK_1.selector, CLICK_1)
        (self.downloads / f"{first}.crdownload").write_bytes(b"x" * 30)
        second = self.browser.start_download(CLICK_2.selector, CLICK_2)
        self.assertEqual((first, second), ("guid-1", "guid-2"))
        self.assertEqual((self.browser.download_state(first), self.browser.download_state(second)), (FolderState(30, 1, True), FolderState(10, 1, True)))
        self.finish(second, 70)
        self.assertEqual(self.browser.download_state(second), FolderState(70, 1, False))
        path = self.browser.keep_download(second, self.target)
        self.assertEqual((path.name, path.read_bytes()), ("takeout-20261102T031000Z-002.zip", b"z" * 70))
        self.assertEqual(self.names(), ["guid-1.crdownload"])
        self.assertEqual(self.browser.download_state(second), FolderState(0, 0, False))
        self.assertEqual(self.browser.drop_strays(), 0)
        self.assertEqual(self.names(), ["guid-1.crdownload"])

    def test_a_file_that_appears_a_little_after_the_event_is_waited_for(self):
        self.tab.file_after_polls = 3
        self.assertEqual(self.browser.start_download(CLICK_1.selector, CLICK_1), "guid-1")

    def test_no_file_or_two_new_files_cancel_the_download(self):
        self.tab.file_after_polls = 1000
        with self.assertRaisesRegex(DownloadInterrupted, "could not tell which file"):
            self.browser.start_download(CLICK_1.selector, CLICK_1)
        self.assertTrue(self.tab.started[-1].cancelled)
        self.tab.file_after_polls, self.tab.files_per_click = 0, 2
        with self.assertRaisesRegex(DownloadInterrupted, "could not tell which file"):
            self.browser.start_download(CLICK_2.selector, CLICK_2)
        self.assertTrue(self.tab.started[-1].cancelled)
        self.assertEqual(self.browser.flights, {})

    def test_a_failed_or_misplaced_download_removes_only_its_own_files(self):
        first = self.browser.start_download(CLICK_1.selector, CLICK_1)
        second = self.browser.start_download(CLICK_2.selector, CLICK_2)
        self.tab.started[0].error = "network"
        self.finish(first)
        with self.assertRaisesRegex(DownloadInterrupted, "network"):
            self.browser.keep_download(first, self.target)
        self.assertEqual(self.names(), ["guid-2.crdownload"])
        self.tab.started[1].saved_as = "guid-1"
        self.finish(second)
        with self.assertRaisesRegex(DownloadInterrupted, "under another file"):
            self.browser.keep_download(second, self.target)
        self.assertEqual(self.names(), [])

    def test_a_failure_chromium_reports_is_interrupted_with_the_first_200_characters_of_its_text(self):
        first = self.browser.start_download(CLICK_1.selector, CLICK_1)
        self.tab.started[0].error = "net::ERR_CONNECTION_RESET" + "!" * 400
        self.finish(first)
        with self.assertRaises(DownloadInterrupted) as raised:
            self.browser.keep_download(first, self.target)
        self.assertEqual(len(str(raised.exception)), 200)
        self.assertTrue(str(raised.exception).startswith("net::ERR_CONNECTION_RESET"))
        self.assertEqual(self.names(), [])

    def test_no_thread_is_started_to_watch_a_download(self):
        import threading

        before = threading.active_count()
        handle = self.browser.start_download(CLICK_1.selector, CLICK_1)
        self.browser.download_state(handle)
        self.finish(handle)
        self.browser.keep_download(handle, self.target)
        self.assertEqual(threading.active_count(), before)

    def test_cancelling_one_download_leaves_the_others_file(self):
        first = self.browser.start_download(CLICK_1.selector, CLICK_1)
        self.browser.start_download(CLICK_2.selector, CLICK_2)
        self.browser.cancel_download(first)
        self.assertTrue(self.tab.started[0].cancelled)
        self.assertFalse(self.tab.started[1].cancelled)
        self.assertEqual(self.names(), ["guid-2.crdownload"])
        self.browser.cancel_download(first)

    def gone_after_the_check(self, name):
        is_file = Path.is_file

        def checked(path):
            found = is_file(path)
            if path.name == name and found:
                path.unlink()
            return found

        return mock.patch.object(Path, "is_file", autospec=True, side_effect=checked)

    def test_cancelling_after_chromium_already_removed_the_crdownload_succeeds_and_the_other_download_runs_to_the_end(self):
        first = self.browser.start_download(CLICK_1.selector, CLICK_1)
        second = self.browser.start_download(CLICK_2.selector, CLICK_2)
        (self.downloads / "foreign").write_bytes(b"f")
        cancelled = self.tab.started[0]
        cancelled.cancel = lambda: setattr(cancelled, "cancelled", True)
        with self.gone_after_the_check(f"{first}.crdownload"):
            self.browser.cancel_download(first)
        self.assertTrue(self.tab.started[0].cancelled)
        self.assertFalse(self.tab.started[1].cancelled)
        self.assertEqual(self.names(), ["foreign", f"{second}.crdownload"])
        self.finish(second, 70)
        self.assertEqual(self.browser.download_state(second), FolderState(70, 1, False))
        path = self.browser.keep_download(second, self.target)
        self.assertEqual((path.name, path.read_bytes()), ("takeout-20261102T031000Z-002.zip", b"z" * 70))
        self.assertEqual(self.names(), ["foreign"])

    def test_a_crdownload_already_gone_counts_as_removed_and_other_files_are_left_alone(self):
        outside = self.root / "held.jpg"
        outside.write_bytes(b"held")
        (self.downloads / "guid-5.crdownload").write_bytes(b"x")
        (self.downloads / "guid-6.crdownload").write_bytes(b"x")
        (self.downloads / "guid-5-link").symlink_to(outside)
        (self.downloads / "foreign").write_bytes(b"f")
        with self.gone_after_the_check("guid-5.crdownload"):
            self.assertEqual(download.remove_download(self.downloads, "guid-5"), 1)
        self.assertEqual(self.names(), ["foreign", "guid-5-link", "guid-6.crdownload"])
        self.assertEqual(outside.read_bytes(), b"held")

    def test_an_error_other_than_the_file_being_gone_still_fails_the_removal(self):
        (self.downloads / "guid-5.crdownload").write_bytes(b"x")
        with mock.patch.object(Path, "unlink", autospec=True, side_effect=PermissionError("made-up")):
            with self.assertRaises(PermissionError):
                download.remove_download(self.downloads, "guid-5")
        self.assertEqual(self.names(), ["guid-5.crdownload"])

    def test_strays_are_cancelled_and_no_file_is_removed(self):
        own = self.browser.start_download(CLICK_1.selector, CLICK_1)
        stray = Download(self.downloads, "guid-x", REDIRECTED_2, "takeout-20261102T031000Z-002.zip", self.tab)
        self.tab.emit("download", stray)
        outside = self.root / "held.jpg"
        outside.write_bytes(b"held")
        (self.downloads / "left-over").write_bytes(b"s")
        (self.downloads / "a-link").symlink_to(outside)
        (self.downloads / "a-folder").mkdir()
        self.assertEqual(self.browser.drop_strays(), 1)
        self.assertTrue(stray.cancelled)
        self.assertFalse(self.tab.started[0].cancelled)
        self.assertEqual(self.names(), ["a-folder", "a-link", f"{own}.crdownload", "left-over"])
        self.assertEqual(outside.read_bytes(), b"held")

    def test_a_downloads_own_files_are_removed_but_never_a_link_or_a_folder_in_their_place(self):
        outside = self.root / "held.jpg"
        outside.write_bytes(b"held")
        (self.downloads / "guid-7").symlink_to(outside)
        (self.downloads / "guid-7.crdownload").mkdir()
        (self.downloads / "guid-8.crdownload").write_bytes(b"x")
        (self.downloads / "foreign").write_bytes(b"f")
        self.assertEqual(download.remove_download(self.downloads, "guid-7"), 0)
        self.assertEqual(download.remove_download(self.downloads, "guid-8"), 1)
        self.assertEqual(self.names(), ["foreign", "guid-7", "guid-7.crdownload"])
        self.assertEqual(outside.read_bytes(), b"held")
        for bad in ("../foreign", "", ".hidden", "guid/8", "x" * 65):
            with self.assertRaises(download.DownloadsFolderRefused):
                download.remove_download(self.downloads, bad)
        self.assertEqual(self.names(), ["foreign", "guid-7", "guid-7.crdownload"])

    def test_no_file_is_removed_once_the_download_folder_or_a_folder_above_it_is_a_link(self):
        victim = self.root / "_inbox" / "jo" / "review" / "export-1"
        victim.mkdir(parents=True)
        (victim / "guid-9").write_bytes(b"held")
        cases = {"the account's folder": self.downloads, ".downloads": self.downloads.parent, "_inbox": self.downloads.parent.parent}
        for name, swapped in cases.items():
            with self.subTest(name):
                moved = swapped.with_name(swapped.name + "-moved")
                swapped.rename(moved)
                swapped.symlink_to(moved if name == "_inbox" else victim)
                if name == "_inbox":
                    target = moved / ".downloads" / "3"
                    (target / "guid-9").write_bytes(b"held")
                with self.assertRaises(download.DownloadsFolderRefused):
                    download.remove_download(self.downloads, "guid-9")
                with self.assertRaises(download.DownloadsFolderRefused):
                    self.browser.cancel_download("guid-9")
                self.assertEqual((victim / "guid-9").read_bytes(), b"held")
                swapped.unlink()
                moved.rename(swapped)

    def test_a_folder_that_is_not_an_accounts_download_folder_is_refused(self):
        for folder in (self.root / "downloads", self.root / "_inbox" / ".downloads" / "not-an-id", self.root / "_inbox" / "jo" / "3"):
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "guid-1").write_bytes(b"x")
            with self.subTest(folder=str(folder)):
                with self.assertRaises(download.DownloadsFolderRefused):
                    download.remove_download(folder, "guid-1")
                self.assertTrue((folder / "guid-1").is_file())

    def test_dropping_strays_keeps_a_late_download_of_the_part_last_clicked_and_cancels_the_rest(self):
        self.tab.expect_download = lambda timeout: TimedOutClick()
        self.tab.file_after_polls = 1000
        with self.assertRaises(TimeoutError):
            self.browser.start_download(CLICK_1.selector, CLICK_1)
        own = Download(self.downloads, "guid-late-1", REDIRECTED_1, "takeout-20261102T031000Z-001.zip", self.tab)
        other = Download(self.downloads, "guid-late-2", REDIRECTED_2, "takeout-20261102T031000Z-002.zip", self.tab)
        self.tab.emit("download", own)
        self.tab.emit("download", other)
        self.assertEqual(self.browser.drop_strays(), 1)
        self.assertEqual((own.cancelled, other.cancelled), (False, True))
        (self.downloads / "guid-late-1.crdownload").write_bytes(b"l")
        self.assertEqual(self.browser.late_download(CLICK_1), "guid-late-1")

    def test_a_second_download_of_a_part_already_downloading_is_cancelled_by_drop_strays(self):
        first = self.browser.start_download(CLICK_1.selector, CLICK_1)
        again = Download(self.downloads, "guid-again", REDIRECTED_1, "takeout-20261102T031000Z-001.zip", self.tab)
        self.tab.emit("download", again)
        self.assertEqual(self.browser.drop_strays(), 1)
        self.assertTrue(again.cancelled)
        self.assertFalse(self.tab.started[0].cancelled)
        self.assertIn(first, self.browser.flights)

    def test_a_second_download_of_a_part_kept_late_is_cancelled_by_drop_strays(self):
        self.tab.expect_download = lambda timeout: TimedOutClick()
        self.tab.file_after_polls = 1000
        with self.assertRaises(TimeoutError):
            self.browser.start_download(CLICK_1.selector, CLICK_1)
        late = self.tab.started[0]
        (self.downloads / "guid-1.crdownload").write_bytes(b"l")
        self.assertEqual(self.browser.late_download(CLICK_1), "guid-1")
        again = Download(self.downloads, "guid-again", REDIRECTED_1, "takeout-20261102T031000Z-001.zip", self.tab)
        self.tab.emit("download", again)
        self.browser.drop_strays()
        self.assertEqual((late.cancelled, again.cancelled), (False, True))
        self.assertEqual(self.browser.arrived, [])

    def test_a_late_download_is_kept_only_for_the_part_last_clicked(self):
        self.browser.clicked = CLICK_1.selector
        self.assertIsNone(self.browser.late_download(CLICK_1))
        other = Download(self.downloads, "guid-late-2", REDIRECTED_2, "takeout-20261102T031000Z-002.zip", self.tab)
        self.tab.emit("download", other)
        self.assertIsNone(self.browser.late_download(CLICK_1))
        late = Download(self.downloads, "guid-late-1", REDIRECTED_1, "takeout-20261102T031000Z-001.zip", self.tab)
        self.tab.emit("download", late)
        (self.downloads / "guid-late-1.crdownload").write_bytes(b"l")
        self.assertEqual(self.browser.late_download(CLICK_1), "guid-late-1")
        self.assertEqual(self.browser.arrived, [other])
        self.assertIsNone(self.browser.late_download(CLICK_2))

    def test_staggering_needs_chromiums_download_folder(self):
        browser = live.Live(self.tab)
        with self.assertRaisesRegex(DownloadInterrupted, "download folder"):
            browser.start_download(CLICK_1.selector, CLICK_1)
        self.assertEqual(browser.download_state("guid-1"), FolderState(0, 0, False))
        browser.remove_files("guid-1")


ASKING = "https://accounts.google.com/v3/signin/challenge/pwd?continue=https%3A%2F%2Ftakeout.google.com%2F"


class ShownField:
    def __init__(self, shown=True):
        self.shown = shown

    def is_visible(self):
        return self.shown

    def evaluate(self, script, *arguments):
        return ""


class AskingTab(StaggerTab):
    def __init__(self, clock, folder, on_click):
        super().__init__(clock, folder)
        self.on_click = on_click
        self.fields = []

    def query_selector_all(self, selector):
        return self.fields

    def ask(self, *fields):
        self.url, self.fields = ASKING, list(fields)

    def let_through(self):
        super().click('a[href="1"]', 0)

    def expect_download(self, timeout):
        return Until(self, self.clock.now + timeout / 1000)

    def click(self, selector, timeout):
        self.on_click(self)


class Until(Expecting):
    def __init__(self, tab, until):
        super().__init__(tab)
        self.until = until

    def is_done(self):
        return super().is_done() or self.tab.clock.now >= self.until

    def __exit__(self, kind, error, trace):
        while kind is None and not self.is_done():
            self.tab.wait_for_timeout(500)
        if kind is None and not self.tab.started:
            raise TimeoutError("no download within 30 seconds")
        return False


class AskedWhileWaitingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.downloads = Path(folder.name) / "_inbox" / ".downloads" / "3"
        self.downloads.mkdir(parents=True)
        self.clock = Clock()

    def click(self, on_click, *already_open):
        self.tab = AskingTab(self.clock, self.downloads, on_click)
        self.context = Context([self.tab, *already_open])
        self.browser = live.Live(self.tab, self.context, None, self.downloads, None)
        self.browser.watch_downloads()
        started = self.clock.now
        try:
            found = self.browser.start_download(CLICK_1.selector, CLICK_1)
        except Exception as error:
            found = type(error)
        return found, self.clock.now - started

    def another_tab(self, *fields):
        tab = AskingTab(self.clock, self.downloads, None)
        tab.ask(*fields)
        return tab

    def test_a_prompt_in_the_jobs_own_tab_ends_the_wait_at_the_second_look(self):
        self.assertEqual(self.click(lambda tab: tab.ask(ShownField())), (live.AskedInstead, 0.5))
        self.assertFalse(self.browser.clicking)

    def test_a_prompt_in_the_tab_the_click_opened_ends_the_wait_too(self):
        self.assertEqual(self.click(lambda tab: self.context.open(self.another_tab(ShownField()))), (live.AskedInstead, 0.5))

    def test_a_page_seen_once_or_without_a_shown_field_does_not_end_the_wait(self):
        def passes_through(tab):
            tab.ask(ShownField())
            tab.steps.append(tab.let_through)
            tab.steps.append(lambda: None)

        def once(tab):
            tab.ask(ShownField())
            tab.steps.append(lambda: tab.fields.clear())

        self.assertEqual(self.click(passes_through), ("guid-1", 0.5))
        self.assertEqual(self.click(once), (TimeoutError, 30.0))
        for fields in ([], [ShownField(False)]):
            with self.subTest(fields=len(fields)):
                self.assertEqual(self.click(lambda tab, fields=fields: tab.ask(*fields)), (TimeoutError, 30.0))

    def test_a_prompt_a_person_already_had_open_or_one_that_cannot_be_read_does_not_end_the_wait(self):
        self.assertEqual(self.click(lambda tab: None, self.another_tab(ShownField())), (TimeoutError, 30.0))
        self.assertEqual(self.click(lambda tab: tab.ask(mock.Mock(is_visible=mock.Mock(side_effect=RuntimeError("navigating"))))), (TimeoutError, 30.0))

    def test_an_answered_prompt_counts_as_gone_once_the_clicked_parts_own_download_started_and_not_anothers(self):
        self.click(lambda tab: tab.ask(ShownField()))
        self.browser.answered = self.tab
        self.assertTrue(self.browser.prompt_there())
        self.tab.emit("download", Download(self.downloads, "guid-2", REDIRECTED_2, "takeout-20261102T031000Z-002.zip", self.tab))
        self.assertTrue(self.browser.prompt_there())
        self.tab.emit("download", Download(self.downloads, "guid-1", REDIRECTED_1, "takeout-20261102T031000Z-001.zip", self.tab))
        self.assertFalse(self.browser.prompt_there())

    def test_a_download_that_had_started_before_the_password_was_typed_does_not_count_as_accepted(self):
        self.click(lambda tab: tab.ask(ShownField()))
        early, later = (Download(self.downloads, guid, REDIRECTED_1, "takeout-20261102T031000Z-001.zip", self.tab) for guid in ("guid-1", "guid-2"))
        self.tab.emit("download", early)
        field = mock.Mock(evaluate=mock.Mock(return_value=ASKING))
        with mock.patch.object(self.browser, "empty_prompt", return_value=(self.tab, field)):
            self.assertTrue(self.browser.answer_prompt("jo@example.test", True, "made-up-canary"))
        self.assertTrue(self.browser.prompt_there())
        self.tab.emit("download", later)
        self.assertFalse(self.browser.prompt_there())

    def test_a_download_that_starts_during_the_second_look_is_kept(self):
        def lets_through_while_looked_at(tab):
            field = ShownField()
            looks = iter((lambda: None, tab.let_through))
            field.is_visible = lambda: next(looks)() is None
            tab.ask(field)

        self.assertEqual(self.click(lets_through_while_looked_at), ("guid-1", 1.0))


if __name__ == "__main__":
    unittest.main()

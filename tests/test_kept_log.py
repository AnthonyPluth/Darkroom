import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import run
from darkroom import monitoring
from darkroom.storage import kept_log


def made_folder(case):
    folder = tempfile.TemporaryDirectory()
    case.addCleanup(folder.cleanup)
    return Path(folder.name)


def kept_lines(data_dir, name="app.jsonl"):
    return [json.loads(raw) for raw in (data_dir / kept_log.FOLDER / name).read_text().splitlines()]


class KeeperTests(unittest.TestCase):
    def setUp(self):
        self.data = made_folder(self)
        self.keeper = kept_log.Keeper(self.data, "app")

    def test_a_line_is_kept_with_its_time_process_event_and_fields(self):
        self.keeper.keep(1700000000.25, "pixel folders tended", {"placed": 3, "held": False, "reason": "none"})
        self.assertEqual(kept_lines(self.data), [{"time": 1700000000.25, "process": "app", "event": "pixel folders tended", "fields": {"placed": 3, "held": False, "reason": "none"}}])
        self.assertEqual(os.stat(self.data / kept_log.FOLDER).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(self.data / kept_log.FOLDER / "app.jsonl").st_mode & 0o777, 0o600)

    def test_a_process_name_must_be_a_short_lowercase_word(self):
        for name in ("", "App", "../app", "a" * 40, "app.1", "app/x"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                kept_log.Keeper(self.data, name)

    def test_the_file_is_rotated_once_it_passes_its_size_and_only_one_older_file_is_kept(self):
        with mock.patch.object(kept_log, "MOST_BYTES", 400):
            for index in range(40):
                self.keeper.keep(1700000000 + index, "tick", {"n": index})
        folder = self.data / kept_log.FOLDER
        self.assertEqual(sorted(path.name for path in folder.iterdir()), ["app.1.jsonl", "app.jsonl"])
        self.assertLess((folder / "app.jsonl").stat().st_size, 400)
        self.assertLess((folder / "app.1.jsonl").stat().st_size, 400 + 100)
        newest = kept_log.recent(self.data, limit=500).lines
        self.assertEqual(newest[0].fields, {"n": 39})
        self.assertEqual([line.fields["n"] for line in newest], sorted((line.fields["n"] for line in newest), reverse=True))

    def test_a_long_value_is_clipped_and_a_huge_line_loses_its_fields(self):
        self.keeper.keep(1.0, "x" * 5000, {"text": "y" * 5000})
        line = kept_lines(self.data)[0]
        self.assertEqual(len(line["event"]), kept_log.LONGEST_TEXT + 1)
        self.assertEqual(len(line["fields"]["text"]), kept_log.LONGEST_TEXT + 1)
        self.keeper.keep(2.0, "many", {f"f{index}": "z" * 1000 for index in range(30)})
        self.assertEqual(kept_lines(self.data)[1]["fields"], {"clipped": True})

    def test_writing_never_raises_when_the_folder_cannot_be_used(self):
        missing = kept_log.Keeper(self.data / "not-there", "app")
        missing.keep(1.0, "event", {})
        (self.data / kept_log.FOLDER).write_text("a file where the folder goes")
        self.keeper.keep(1.0, "event", {})
        self.assertEqual((self.data / kept_log.FOLDER).read_text(), "a file where the folder goes")

    def test_a_link_in_place_of_the_folder_or_the_file_is_not_followed(self):
        elsewhere = made_folder(self)
        (self.data / kept_log.FOLDER).symlink_to(elsewhere)
        self.keeper.keep(1.0, "event", {})
        self.assertEqual(list(elsewhere.iterdir()), [])
        (self.data / kept_log.FOLDER).unlink()
        (self.data / kept_log.FOLDER).mkdir()
        target = elsewhere / "target"
        target.write_text("")
        (self.data / kept_log.FOLDER / "app.jsonl").symlink_to(target)
        self.keeper.keep(1.0, "event", {})
        self.assertEqual(target.read_text(), "")
        self.assertEqual(kept_log.recent(self.data).lines, [])

    def test_a_hard_linked_file_is_neither_written_nor_read_and_the_call_never_raises(self):
        elsewhere = made_folder(self)
        photo = elsewhere / "photo.jpg"
        photo.write_bytes(b"\xff\xd8\xff made-up photo bytes")
        before = photo.read_bytes()
        (self.data / kept_log.FOLDER).mkdir()
        os.link(photo, self.data / kept_log.FOLDER / "app.jsonl")
        with mock.patch.object(kept_log, "MOST_BYTES", 1):
            self.keeper.keep(1.0, "event", {"n": 1})
        self.assertEqual(photo.read_bytes(), before)
        self.assertEqual(sorted(path.name for path in (self.data / kept_log.FOLDER).iterdir()), ["app.jsonl"])
        line = json.dumps({"time": 2.0, "process": "app", "event": "from the other file", "fields": {}}) + "\n"
        photo.write_text(line)
        self.assertEqual(kept_log.recent(self.data).lines, [])

    def test_lines_from_many_threads_each_arrive_whole(self):
        def write(thread):
            for index in range(50):
                self.keeper.keep(float(index), "busy", {"thread": thread, "n": index})
        threads = [threading.Thread(target=write, args=(name,)) for name in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(kept_lines(self.data)), 400)


class ReadingTests(unittest.TestCase):
    def setUp(self):
        self.data = made_folder(self)
        self.app = kept_log.Keeper(self.data, "app")
        self.jobs = kept_log.Keeper(self.data, "jobs")

    def test_nothing_kept_yet_is_an_empty_page(self):
        self.assertEqual(kept_log.recent(self.data), kept_log.Page([], None))
        self.assertEqual(kept_log.recent(self.data / "missing"), kept_log.Page([], None))

    def test_a_logs_folder_that_cannot_be_read_is_an_error_not_an_empty_page(self):
        folder = self.data / kept_log.FOLDER
        folder.write_text("a file where the folder goes")
        with self.assertRaises(kept_log.Unreadable):
            kept_log.recent(self.data)
        folder.unlink()
        folder.symlink_to(made_folder(self))
        with self.assertRaises(kept_log.Unreadable):
            kept_log.recent(self.data)
        folder.unlink()
        folder.mkdir()
        with mock.patch.object(kept_log.os, "listdir", side_effect=PermissionError("denied")), self.assertRaises(kept_log.Unreadable):
            kept_log.recent(self.data)
        with mock.patch.object(kept_log.os, "open", side_effect=PermissionError("denied")), self.assertRaises(kept_log.Unreadable):
            kept_log.recent(self.data)

    def test_a_log_file_that_cannot_be_read_is_an_error_not_a_partial_page(self):
        self.app.keep(1.0, "kept", {})
        self.jobs.keep(2.0, "kept", {})
        real_open = os.open

        def refusing(path, flags, *args, **kwargs):
            if path == "jobs.jsonl" and not flags & os.O_DIRECTORY:
                raise PermissionError("denied")
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(kept_log.os, "open", side_effect=refusing), self.assertRaises(kept_log.Unreadable):
            kept_log.recent(self.data)
        with mock.patch.object(kept_log.os, "pread", side_effect=OSError("I/O error")), self.assertRaises(kept_log.Unreadable):
            kept_log.recent(self.data)

    def test_a_log_file_gone_between_listing_and_opening_is_skipped(self):
        self.app.keep(1.0, "kept", {})
        self.jobs.keep(2.0, "rotated away", {})
        real_open = os.open

        def gone(path, flags, *args, **kwargs):
            if path == "jobs.jsonl" and not flags & os.O_DIRECTORY:
                raise FileNotFoundError("rotated")
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(kept_log.os, "open", side_effect=gone):
            self.assertEqual([line.event for line in kept_log.recent(self.data).lines], ["kept"])

    def test_a_linked_log_file_is_still_skipped_without_an_error(self):
        self.app.keep(1.0, "kept", {})
        elsewhere = made_folder(self) / "other.jsonl"
        elsewhere.write_text(json.dumps({"time": 2.0, "process": "jobs", "event": "linked", "fields": {}}) + "\n")
        (self.data / kept_log.FOLDER / "jobs.jsonl").symlink_to(elsewhere)
        os.link(elsewhere, self.data / kept_log.FOLDER / "sync.jsonl")
        self.assertEqual([line.event for line in kept_log.recent(self.data).lines], ["kept"])

    def test_lines_of_every_process_come_newest_first(self):
        self.app.keep(10.0, "darkroom started", {})
        self.jobs.keep(20.0, "pixel backlog swept", {"queued": 2})
        self.app.keep(30.0, "syncthing reconciled", {"corrected": 0})
        page = kept_log.recent(self.data)
        self.assertEqual([(line.time, line.process, line.event) for line in page.lines], [(30.0, "app", "syncthing reconciled"), (20.0, "jobs", "pixel backlog swept"), (10.0, "app", "darkroom started")])
        self.assertIsNone(page.older)

    def test_the_filter_matches_the_event_the_process_and_the_fields_ignoring_case(self):
        self.app.keep(1.0, "pixel folders tended", {"placed": 1})
        self.app.keep(2.0, "syncthing reconciled", {"corrected": 0})
        self.jobs.keep(3.0, "import tick", {"outcome": "Pixel-held"})
        self.assertEqual([line.time for line in kept_log.recent(self.data, matching="PIXEL").lines], [3.0, 1.0])
        self.assertEqual([line.time for line in kept_log.recent(self.data, matching=" syncthing ").lines], [2.0])
        self.assertEqual([line.time for line in kept_log.recent(self.data, matching="jobs").lines], [3.0])
        self.assertEqual([line.time for line in kept_log.recent(self.data, matching="corrected=0").lines], [2.0])

    def test_paging_by_older_than_reaches_every_line_once_even_across_equal_times(self):
        for index, time in enumerate((1.0, 2.0, 3.0, 3.0, 3.0, 4.0, 5.0)):
            self.app.keep(time, "tick", {"n": index})
        first = kept_log.recent(self.data, limit=3)
        self.assertEqual([line.fields["n"] for line in first.lines], [6, 5, 2, 3, 4])
        self.assertEqual(first.older, 3.0)
        second = kept_log.recent(self.data, limit=3, before=first.older)
        self.assertEqual([line.fields["n"] for line in second.lines], [1, 0])
        self.assertIsNone(second.older)

    def test_broken_or_foreign_lines_and_files_are_skipped(self):
        self.app.keep(1.0, "good", {})
        folder = self.data / kept_log.FOLDER
        with (folder / "app.jsonl").open("a") as kept:
            kept.write("not json\n")
            kept.write(json.dumps({"time": 2.0, "process": "jobs", "event": "wrong process", "fields": {}}) + "\n")
            kept.write(json.dumps({"time": True, "process": "app", "event": "bool time", "fields": {}}) + "\n")
            kept.write(json.dumps({"time": 3.0, "process": "app", "event": "nested", "fields": {"x": {"y": 1}}}) + "\n")
            kept.write(json.dumps({"time": 4.0, "process": "app", "event": 5, "fields": {}}) + "\n")
        (folder / "notes.txt").write_text(json.dumps({"time": 9.0, "process": "notes", "event": "x", "fields": {}}))
        (folder / "other.jsonl").mkdir()
        self.assertEqual([line.event for line in kept_log.recent(self.data).lines], ["good"])

    def test_only_the_tail_of_an_overgrown_file_is_read(self):
        with mock.patch.object(kept_log, "MOST_BYTES", 10 ** 9):
            for index in range(30):
                self.app.keep(float(index), "tick", {"n": index})
        with mock.patch.object(kept_log, "READ_AT_MOST", 300):
            found = [line.fields["n"] for line in kept_log.recent(self.data).lines]
        self.assertTrue(found)
        self.assertEqual(found[0], 29)
        self.assertLess(len(found), 30)


class MonitoringKeepsTests(unittest.TestCase):
    def setUp(self):
        self.data = made_folder(self)
        self.addCleanup(monitoring.stop_keeping)

    def test_without_keeping_nothing_is_written_and_stderr_is_unchanged(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            monitoring.log("pixel backlog swept", queued=1)
        self.assertEqual(err.getvalue(), '{"event": "pixel backlog swept", "queued": 1}\n')
        self.assertFalse((self.data / kept_log.FOLDER).exists())

    def test_a_logged_line_goes_to_stderr_exactly_as_before_and_is_kept_scrubbed(self):
        monitoring.keep_in(self.data, "app")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            monitoring.log("syncthing reconciled token=kept-canary-0123456789", corrected=0, url="https://user:pw-canary-0123@host/x?code=code-canary-0123")
        self.assertEqual(err.getvalue(), '{"corrected": 0, "event": "syncthing reconciled token=[removed]", "url": "https://[removed]@host/x?[removed]"}\n')
        line = kept_lines(self.data)[0]
        self.assertEqual((line["process"], line["event"], line["fields"]), ("app", "syncthing reconciled token=[removed]", {"corrected": 0, "url": "https://[removed]@host/x?[removed]"}))
        self.assertNotIn("canary", (self.data / kept_log.FOLDER / "app.jsonl").read_text())

    def test_a_report_keeps_its_scrubbed_traceback(self):
        monitoring.keep_in(self.data, "app")
        err = io.StringIO()
        value = "secret-value-canary-0123"
        try:
            raise RuntimeError(value)
        except RuntimeError as error:
            with contextlib.redirect_stderr(err):
                monitoring.report(error)
        line = kept_lines(self.data)[0]
        self.assertEqual(line["event"], monitoring.TRACEBACK_EVENT)
        self.assertIn("builtins.RuntimeError: [removed]", line["fields"]["text"])
        self.assertNotIn("secret-value-canary", (self.data / kept_log.FOLDER / "app.jsonl").read_text())
        self.assertIn("Traceback (most recent call last)", err.getvalue())

    def test_a_long_traceback_keeps_its_end(self):
        monitoring.keep_in(self.data, "app")
        with mock.patch.object(monitoring, "types_only", return_value=["x" * 10000 + "THE END\n"]), contextlib.redirect_stderr(io.StringIO()):
            monitoring.report(RuntimeError())
        text = kept_lines(self.data)[0]["fields"]["text"]
        self.assertTrue(text.endswith("THE END"))
        self.assertEqual(len(text), monitoring.LONGEST_TRACEBACK + 1)

    def test_a_keeper_that_fails_never_reaches_the_caller(self):
        monitoring.keep_in(self.data, "app")
        with mock.patch.object(kept_log.Keeper, "append", side_effect=OSError("disk full")), contextlib.redirect_stderr(io.StringIO()):
            monitoring.log("still fine")
        with mock.patch.object(monitoring.Keeping, "keeper", mock.Mock(keep=mock.Mock(side_effect=ValueError))), contextlib.redirect_stderr(io.StringIO()):
            monitoring.log("still fine")


class RunKeepsTests(unittest.TestCase):
    def setUp(self):
        self.data = made_folder(self)
        self.addCleanup(monitoring.stop_keeping)

    def test_serve_keeps_as_the_app_and_other_commands_under_their_name(self):
        seen = []
        with mock.patch.dict(os.environ, {"DARKROOM_DATA_DIR": str(self.data)}), mock.patch.object(monitoring, "keep_in", side_effect=lambda folder, name: seen.append((folder, name))):
            for argv in (["serve"], ["jobs", "pixels.tend"], ["third-copies", "dry-run"], ["demo"], ["nonsense"], []):
                run.keep_logs(argv)
        self.assertEqual(seen, [(self.data, "app"), (self.data, "jobs"), (self.data, "third-copies")])

    def test_every_command_name_is_a_process_name(self):
        for command in run.COMMANDS:
            with self.subTest(command=command):
                self.assertRegex(run.process_of(command), kept_log.PROCESS)

    def test_keeping_stops_when_the_command_returns(self):
        with mock.patch.dict(os.environ, {"DARKROOM_DATA_DIR": str(self.data)}), mock.patch.object(run, "migrate", side_effect=lambda: monitoring.log("migrated") or 0), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run.main(["migrate"]), 0)
        self.assertIsNone(monitoring.Keeping.keeper)
        self.assertEqual(kept_lines(self.data, "migrate.jsonl")[0]["event"], "migrated")

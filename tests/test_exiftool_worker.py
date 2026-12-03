import json
import os
import select
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from darkroom.domain import thumbs, xmp
from darkroom.providers import exiftool
from darkroom.storage import paths
from tests.fixtures import media as fixtures

FAKE = """#!{python}
import json, os, sys, time

def mode():
    with open(os.environ["FAKE_EXIFTOOL_MODE"]) as given:
        return given.read().strip()

args = sys.argv[1:]
if "-stay_open" in args:
    lines = []
    for line in sys.stdin:
        line = line.rstrip("\\n")
        if lines[-1:] == ["-stay_open"] and line == "False":
            sys.exit(0)
        if not line.startswith("-execute"):
            lines.append(line)
            continue
        ident, now = line[len("-execute"):], mode()
        echo, files, lines = lines[lines.index("-echo4") + 1], lines[:lines.index("-echo4")], []
        if now == "hang":
            time.sleep(3600)
        if now == "crash":
            sys.exit(3)
        if now == "garble":
            sys.stdout.write("[]\\n{{ready1}}\\n")
            sys.stdout.flush()
            continue
        status = 1 if now == "fail" else 0
        out = {{"junk": "[{{", "fail": ""}}.get(now, json.dumps([{{"SourceFile": files[-1], "Via": "worker"}}]))
        if "-o" in files:
            with open(files[files.index("-o") + 1], "w") as made:
                made.write("<x:xmpmeta/>")
            out = ""
        trailer = ("Error: made-up failure\\n" if now == "fail" else "") + echo.replace("${{status}}", str(status)) + "\\n"
        ready = out + "{{ready" + ident + "}}\\n"
        how, _, point = now.partition(":")
        if how in ("split", "late"):
            cut = {{"brace": 5, "token": trailer.index(" ", 10) + 1, "status": trailer.index("}}"), "newline": len(trailer) - 1}}[point]
            sys.stderr.write(trailer[:cut])
            sys.stderr.flush()
            if how == "late":
                sys.stdout.write(ready)
                sys.stdout.flush()
            time.sleep(0.2)
            sys.stderr.write(trailer[cut:])
            sys.stderr.flush()
            if how == "split":
                sys.stdout.write(ready)
                sys.stdout.flush()
            continue
        sys.stderr.write(trailer)
        sys.stderr.flush()
        if how == "readysplit":
            sys.stdout.write(ready[:-4])
            sys.stdout.flush()
            time.sleep(0.2)
            ready = ready[-4:]
        sys.stdout.write(ready)
        sys.stdout.flush()
    sys.exit(0)
if "-o" in args:
    sys.exit(1)
print(json.dumps([{{"SourceFile": args[-1], "Via": "process"}}]))
"""


def counted():
    starts = []
    real = subprocess.Popen

    def counting(*args, **kwargs):
        process = real(*args, **kwargs)
        starts.append(process)
        return process

    return starts, mock.patch.object(subprocess, "Popen", counting)


def without_dates(stdout):
    return [{name: value for name, value in entry.items() if not name.startswith("System:File") or not name.endswith("Date")} for entry in json.loads(stdout)]


class Folder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        exiftool.stop_workers()
        self.addCleanup(exiftool.stop_workers)


class ProcessStartTests(Folder):
    def test_placing_photos_starts_one_exiftool_for_all_their_reads_and_writes(self):
        photos = [fixtures.make_jpeg(self.folder / f"{n}.jpg", make="Apple") for n in range(5)]
        google = xmp.GoogleMetadata(51.5, -0.1, None, "A made-up canal")
        starts, patch = counted()
        with patch:
            for photo in photos:
                self.assertTrue(xmp.fill(photo, google, True))
        self.assertEqual(len(starts), 1)
        for photo in photos:
            self.assertEqual(exiftool.read([paths.sidecar_of(photo)])[paths.sidecar_of(photo)]["XMP-dc:Description"], "A made-up canal")

    def test_a_video_thumbnail_starts_one_exiftool(self):
        video = fixtures.make_video(self.folder / "clip.mov")
        starts, patch = counted()
        with patch:
            self.assertEqual(thumbs.Image.open(thumbs.io.BytesIO(thumbs.render(video, exiftool.embedded_preview))).size, thumbs.PLACEHOLDER_SIZE)
        self.assertEqual(len(starts), 1)

    def test_a_pinned_descriptor_is_read_by_a_process_of_its_own_that_holds_it(self):
        photo = fixtures.make_jpeg(self.folder / "a.jpg", make="Apple")
        exiftool.version()
        starts, patch = counted()
        with photo.open("rb") as handle, patch:
            pinned = paths.OPEN_FILES / str(handle.fileno())
            self.assertEqual(exiftool.read([pinned])[pinned]["IFD0:Make"], "Apple")
        self.assertEqual(len(starts), 1)

    def test_a_changed_environment_starts_a_new_worker(self):
        photo = fixtures.make_jpeg(self.folder / "a.jpg", make="Apple")
        exiftool.read([photo])
        starts, patch = counted()
        with patch, mock.patch.dict(os.environ, {"TZ": "Pacific/Auckland"}):
            exiftool.read([photo])
            exiftool.read([photo])
        self.assertEqual(len(starts), 1)

    def test_a_forked_child_never_shares_the_parents_worker(self):
        photo = fixtures.make_jpeg(self.folder / "a.jpg", make="Apple")
        exiftool.read([photo])
        (parents,) = exiftool.POOL.idle
        child = os.fork()
        if child == 0:
            fine = exiftool.POOL.idle == [] and exiftool.read([photo])[photo]["IFD0:Make"] == "Apple" and exiftool.POOL.idle[0] is not parents
            exiftool.stop_workers()
            os._exit(0 if fine else 1)
        _, status = os.waitpid(child, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 0)
        self.assertEqual(exiftool.POOL.idle, [parents])
        self.assertEqual(exiftool.read([photo])[photo]["IFD0:Make"], "Apple")

    def test_stopping_ends_every_idle_worker(self):
        exiftool.version()
        (worker,) = exiftool.POOL.idle
        exiftool.stop_workers()
        self.assertEqual(worker.process.returncode, 0)
        self.assertEqual(exiftool.POOL.idle, [])


class SameAnswerTests(Folder):
    def answers(self, command):
        self.assertTrue(exiftool.stays_open(command))
        exiftool.run_binary([exiftool.executable(), "-ver"])
        starts, patch = counted()
        with patch:
            worker = exiftool.run_binary(command)
        self.assertEqual(len(starts), 0)
        return worker, exiftool.run_process(command, exiftool.TIMEOUT, ())

    def test_a_read_is_the_same_as_a_separate_process(self):
        first = fixtures.make_jpeg(self.folder / "a b.jpg", taken="2019:07:04 08:30:15", gps=(51.5, -0.1), make="Apple")
        second = fixtures.make_video(self.folder / "c.mov", creation="2019-07-04T08:30:15+0200")
        command = [exiftool.executable(), "-j", "-n", "-G1", "-api", "largefilesupport=1", "-fast2", str(first), str(second)]
        worker, process = self.answers(command)
        self.assertEqual((without_dates(worker.stdout), worker.stderr, worker.returncode), (without_dates(process.stdout), process.stderr, process.returncode))

    def test_a_missing_file_fails_the_same_way(self):
        command = [exiftool.executable(), "-j", "-n", "-G1", "-api", "largefilesupport=1", "-fast2", str(self.folder / "missing.jpg")]
        worker, process = self.answers(command)
        self.assertEqual((worker.stdout, worker.stderr, worker.returncode), (process.stdout, process.stderr, process.returncode))
        self.assertNotEqual(worker.returncode, 0)
        with self.assertRaises(exiftool.Unreadable):
            exiftool.read([self.folder / "missing.jpg"])

    def test_a_sidecar_is_the_same_as_a_separate_process_writes(self):
        existing = self.folder / "existing.xmp"
        exiftool.write_xmp(existing, {"XMP-dc:Description": "First"})
        for value in ("A made-up canal", "100% $HOME @night {ready1} \"quoted\" \\ back", "Café ☕", "-overwrite_original", "\ttab", "# hash", "a  = b"):
            for source in ([], [str(existing)]):
                with self.subTest(value=value, source=bool(source)):
                    by_worker, by_process = self.folder / "worker.xmp", self.folder / "process.xmp"
                    by_worker.unlink(missing_ok=True)
                    by_process.unlink(missing_ok=True)

                    def command(target, value=value, source=source):
                        return [exiftool.executable(), "-q", "-n", "-o", str(target), f"-XMP-dc:Description={value}", "-XMP-exif:GPSLatitude=51.5", *source]

                    self.assertTrue(exiftool.stays_open(command(by_worker)))
                    starts, patch = counted()
                    with patch:
                        self.assertEqual(exiftool.run_binary(command(by_worker)).returncode, 0)
                    self.assertEqual(len(starts), 0)
                    self.assertEqual(exiftool.run_process(command(by_process), exiftool.TIMEOUT, ()).returncode, 0)
                    self.assertEqual(by_worker.read_bytes(), by_process.read_bytes())
                    self.assertEqual(exiftool.read([by_worker])[by_worker]["XMP-dc:Description"], value)

    def test_a_value_an_argument_file_would_change_is_written_by_a_process_of_its_own(self):
        for value in ("two\nlines", " leading space", "trailing\r"):
            with self.subTest(value=value):
                target = self.folder / "a.xmp"
                target.unlink(missing_ok=True)
                starts, patch = counted()
                with patch:
                    exiftool.write_xmp(target, {"XMP-dc:Description": value})
                self.assertEqual([process.args[0] for process in starts], [exiftool.executable()])
                self.assertEqual(exiftool.read([target])[target]["XMP-dc:Description"], value)

    def test_only_commands_an_argument_file_carries_unchanged_stay_open(self):
        program = exiftool.executable()
        self.assertTrue(exiftool.stays_open([program, "-j", "-n", "-G1", "-api", "largefilesupport=1", "-fast2", "/photos/a.jpg"]))
        self.assertTrue(exiftool.stays_open([program, "-q", "-n", "-o", "/x/a.xmp", "-XMP-dc:Description=a = b", "/x/b.xmp"]))
        refused = ["two\nlines", " /lead", "\t/lead", "#comment", "", "-", "-j=-", "/proc/self/fd/3", "/dev/fd/3", "/proc/1/fd/3", "-execute",
                   "-execute12", "−execute", "-stay_open", "-@", "-common_args", "-config", "-k", "-pause", "-echo3", "-ECHO4",
                   "-XMP-dc:Description= x", "-XMP-dc:Description =x", "-XMP-dc:Description\t=x", "nul\x00"]
        for argument in refused:
            with self.subTest(argument=argument):
                self.assertFalse(exiftool.stays_open([program, "-q", argument]))
        self.assertFalse(exiftool.stays_open([sys.executable, "-c", "print()"]))
        self.assertFalse(exiftool.stays_open([]))


class FakeExiftool(Folder):
    def setUp(self):
        super().setUp()
        self.program = self.folder / "bin" / "exiftool"
        self.program.parent.mkdir()
        self.program.write_text(FAKE.format(python=sys.executable))
        self.program.chmod(0o755)
        self.mode = self.folder / "mode"
        self.set_mode("good")
        for patch in (mock.patch.dict(os.environ, {"FAKE_EXIFTOOL_MODE": str(self.mode)}), mock.patch.object(exiftool, "executable", return_value=str(self.program)),
                      mock.patch.object(exiftool, "FILE_TIMEOUT", 1)):
            patch.start()
            self.addCleanup(patch.stop)

    def set_mode(self, mode):
        self.mode.write_text(mode)

    def via(self):
        photo = self.folder / "a.jpg"
        return exiftool.read([photo])[photo]["Via"]

    def worker(self):
        (worker,) = exiftool.POOL.idle
        return worker


class WorkerFailureTests(FakeExiftool):
    def test_a_worker_that_times_out_is_killed_and_the_read_times_out(self):
        self.assertEqual(self.via(), "worker")
        first = self.worker()
        self.set_mode("hang")
        with self.assertRaises(exiftool.TimedOut):
            self.via()
        self.assertIsNotNone(first.process.returncode)
        self.assertEqual(exiftool.POOL.idle, [])
        self.assertEqual(exiftool.POOL.busy, 0)
        self.set_mode("good")
        self.assertEqual(self.via(), "worker")
        self.assertNotEqual(self.worker().process.pid, first.process.pid)

    def test_a_garbled_answer_is_never_read_and_a_process_of_its_own_answers(self):
        for broken in ("garble", "crash"):
            with self.subTest(broken=broken):
                self.set_mode("good")
                self.assertEqual(self.via(), "worker")
                first = self.worker()
                self.set_mode(broken)
                self.assertEqual(self.via(), "process")
                self.assertIsNotNone(first.process.returncode)
                self.set_mode("good")
                self.assertEqual(self.via(), "worker")
                self.assertNotEqual(self.worker().process.pid, first.process.pid)

    def test_a_trailer_or_ready_marker_split_across_reads_is_one_answer_from_the_same_worker(self):
        self.assertEqual(self.via(), "worker")
        first = self.worker()
        modes = [f"{how}:{point}" for how in ("split", "late") for point in ("brace", "token", "status", "newline")] + ["readysplit"]
        for mode in modes:
            with self.subTest(mode=mode):
                self.set_mode(mode)
                self.assertEqual(self.via(), "worker")
                self.assertIs(self.worker(), first)

    def test_a_write_whose_trailer_arrives_in_pieces_is_not_replayed(self):
        for mode in ("good", "split:token", "late:status", "readysplit"):
            with self.subTest(mode=mode):
                self.set_mode(mode)
                target = self.folder / "a.xmp"
                target.unlink(missing_ok=True)
                self.assertTrue(exiftool.write_xmp(target, {"XMP-dc:Description": "x"}))
                self.assertEqual(target.read_text(), "<x:xmpmeta/>")

    def test_a_garbled_or_failed_write_is_a_failed_write(self):
        for broken in ("garble", "crash", "fail"):
            with self.subTest(broken=broken):
                self.set_mode(broken)
                with self.assertRaises(exiftool.WriteFailed):
                    exiftool.write_xmp(self.folder / "a.xmp", {"XMP-dc:Description": "x"})
                self.assertFalse((self.folder / "a.xmp").exists())

    def test_a_framed_answer_that_is_not_json_or_a_failure_is_unreadable_not_empty(self):
        self.set_mode("junk")
        with self.assertRaises(exiftool.Unreadable):
            self.via()
        self.set_mode("fail")
        with self.assertRaises(exiftool.Unreadable) as raised:
            self.via()
        self.assertEqual(str(raised.exception), "Error: made-up failure")
        self.assertEqual(self.worker().process.returncode, None)

    def test_when_every_worker_is_busy_a_call_runs_its_own_process(self):
        with mock.patch.object(exiftool.POOL, "size", 0):
            self.assertEqual(self.via(), "process")


class ConcurrencyTests(Folder):
    def test_reads_from_many_threads_each_get_their_own_files_tags(self):
        photos = [fixtures.make_jpeg(self.folder / f"{n}.jpg", make=f"Maker {n}") for n in range(8)]
        wrong, failed = [], []

        def reader(offset):
            try:
                for turn in range(6):
                    photo = photos[(offset + turn) % len(photos)]
                    made = exiftool.read([photo])[photo]["IFD0:Make"]
                    if made != f"Maker {photos.index(photo)}":
                        wrong.append((photo, made))
            except Exception as error:
                failed.append(error)

        starts, patch = counted()
        with patch:
            threads = [threading.Thread(target=reader, args=(n,)) for n in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual((wrong, failed), ([], []))
        self.assertLess(len(starts), 48)
        self.assertLessEqual(len(exiftool.POOL.idle), exiftool.WORKERS)
        self.assertEqual(exiftool.POOL.busy, 0)


class WaitTests(unittest.TestCase):
    def test_waits_on_the_process_instead_of_polling(self):
        with mock.patch.object(select, "select", side_effect=AssertionError("polled")):
            done = exiftool.run([sys.executable, "-c", "import time; time.sleep(0.2); print('ok')"])
        self.assertEqual(done.stdout, "ok\n")

    def test_without_pidfd_it_still_waits_and_times_out(self):
        with mock.patch.object(os, "pidfd_open", side_effect=OSError(38, "not here"), create=True):
            self.assertEqual(exiftool.run([sys.executable, "-c", "print('ok')"]).stdout, "ok\n")
            with self.assertRaises(subprocess.TimeoutExpired):
                exiftool.run([sys.executable, "-c", "import time; time.sleep(30)"], 0.2)

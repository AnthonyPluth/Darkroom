from __future__ import annotations

import http.server
import io
import json
import os
import subprocess
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

from tools.spikes import pixel_reupload


class PixelReuploadTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def invoke(self, *args: str | Path) -> tuple[int, str]:
        out = io.StringIO()
        status = pixel_reupload.main([str(arg) for arg in args], out)
        return status, out.getvalue()

    def test_fixture_roles_encode_different_bytes_in_each_run(self) -> None:
        def fake_encode(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            source = command[command.index("-i") + 1]
            Path(command[-1]).write_text(source)
            return subprocess.CompletedProcess(command, 0)

        runs = []
        with (mock.patch.object(pixel_reupload.shutil, "which", return_value="ffmpeg"),
              mock.patch.object(pixel_reupload.subprocess, "run", side_effect=fake_encode) as encode,
              mock.patch.object(pixel_reupload.secrets, "token_hex", side_effect=("first", "second")),
              mock.patch.object(pixel_reupload.secrets, "randbits", side_effect=(100, 200))):
            for name in ("private-one", "private-two"):
                destination = self.root / name
                status, output = self.invoke("prepare", "--out", destination, "--target-mb", "17")
                self.assertEqual(status, 0, output)
                self.assertNotIn(str(destination), output)
                videos = json.loads(output)["videos"]
                self.assertEqual(set(videos), {"live", "trash", "quota", "restore", "purge", "control"})
                self.assertEqual({video["file"] for video in videos.values()}, {path.name for path in destination.iterdir()})
                runs.extend(video["sha1"] for video in videos.values())
        self.assertEqual(len(set(runs)), 12)
        for call in encode.call_args_list:
            command = call.args[0]
            self.assertIn("-n", command)
            self.assertIn("libx264", command)
            expected_duration = "17" if command[-1].endswith(("-live.mp4", "-trash.mp4", "-quota.mp4")) else "2"
            self.assertEqual(command[command.index("-t") + 1], expected_duration)

    def test_prepare_refuses_to_write_into_an_existing_directory(self) -> None:
        sentinel = self.root / "private-input.mp4"
        sentinel.write_bytes(b"untouched")
        with (mock.patch.object(pixel_reupload.shutil, "which", return_value="ffmpeg"),
              mock.patch.object(pixel_reupload.subprocess, "run") as encode):
            status, output = self.invoke("prepare", "--out", self.root)
        self.assertEqual(status, 2)
        self.assertIn("new output directory", output)
        self.assertNotIn(str(self.root), output)
        self.assertEqual(sentinel.read_bytes(), b"untouched")
        encode.assert_not_called()

    def test_encoder_failure_keeps_paths_out_of_the_error(self) -> None:
        destination = self.root / "private-output"
        failure = subprocess.CalledProcessError(1, [str(destination)], stderr="private-value")
        with (mock.patch.object(pixel_reupload.shutil, "which", return_value="ffmpeg"),
              mock.patch.object(pixel_reupload.subprocess, "run", side_effect=failure)):
            status, output = self.invoke("prepare", "--out", destination)
        self.assertEqual(status, 2)
        self.assertIn("FFmpeg could not generate a fixture", output)
        self.assertNotIn("private", output)

    def test_compare_streams_matches_and_detects_changes_after_a_full_chunk(self) -> None:
        fixture = self.root / "private-fixture.mp4"
        download = self.root / "private-download.mp4"
        prefix = b"f" * pixel_reupload.CHUNK
        fixture.write_bytes(prefix + b"1")
        for observed, matches in ((prefix + b"1", True), (prefix + b"2", False), (prefix, False)):
            with self.subTest(length=len(observed), matches=matches):
                download.write_bytes(observed)
                status, output = self.invoke("compare", fixture, download)
                self.assertEqual(status, 0 if matches else 1)
                self.assertEqual(json.loads(output), {"exact_match": matches, "fixture_bytes": len(prefix) + 1, "observed_bytes": len(observed)})

    def test_compare_missing_or_empty_files_do_not_pass(self) -> None:
        fixture = self.root / "private-fixture.mp4"
        download = self.root / "private-download.mp4"
        fixture.touch()
        status, output = self.invoke("compare", fixture, download)
        self.assertEqual(status, 2)
        self.assertNotIn("private", output)
        download.touch()
        status, output = self.invoke("compare", fixture, download)
        self.assertEqual(status, 1)
        self.assertFalse(json.loads(output)["exact_match"])


DEVICE = "PIXELDEV-ICEIDXX"
SYNCED_FILE: dict[str, object] = {"global": {"version": ["AAA:3"], "blocksHash": "aGFzaA==", "size": 4096, "deleted": False},
                                  "local": {"version": ["AAA:3"], "blocksHash": "aGFzaA==", "size": 4096, "deleted": False},
                                  "availability": [{"id": DEVICE, "fromTemporary": False}]}
COMPLETE: dict[str, object] = {"completion": 100, "needItems": 0, "needDeletes": 0, "needBytes": 0}


class FakeSyncthing:
    def __init__(self, file: dict[str, object] | None, completion: dict[str, object], status: int = 200) -> None:
        self.file, self.completion, self.status = file, completion, status
        self.requests: list[tuple[str, str, dict[str, list[str]], str | None]] = []
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                fake.requests.append((self.command, parsed.path, urllib.parse.parse_qs(parsed.query), self.headers.get("X-API-Key")))
                if self.command != "GET":
                    self.send_response(405)
                    self.end_headers()
                    return
                body = fake.file if parsed.path == "/rest/db/file" else fake.completion
                code = fake.status if fake.status != 200 else (404 if body is None else 200)
                self.send_response(code)
                self.end_headers()
                if code == 200:
                    self.wfile.write(json.dumps(body).encode())

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = answer

            def log_message(self, *_args: object) -> None:
                return None

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.005}, daemon=True).start()
        self.address = f"http://127.0.0.1:{self.server.server_address[1]}"

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class SyncCheckTests(unittest.TestCase):
    def check(self, file: dict[str, object] | None, completion: dict[str, object], *extra: str, status: int = 200,
              key: str = "api-key-canary") -> tuple[int, str, FakeSyncthing]:
        fake = FakeSyncthing(file, completion, status)
        self.addCleanup(fake.stop)
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"SYNCTHING_API_KEY": key}):
            code = pixel_reupload.main(["sync-check", "--address", fake.address, "--folder", "darkroom-test", "--file", "stage/live.mp4", "--device", DEVICE, *extra],
                                       out)
        return code, out.getvalue(), fake

    def test_a_fully_synced_indexed_file_passes_and_only_gets_are_sent(self) -> None:
        code, output, fake = self.check(SYNCED_FILE, COMPLETE, "--bytes", "4096")
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(output)["passed"])
        self.assertEqual([(method, path) for method, path, _, _ in fake.requests], [("GET", "/rest/db/file"), ("GET", "/rest/db/completion")])
        self.assertEqual(fake.requests[0][2], {"folder": ["darkroom-test"], "file": ["stage/live.mp4"]})
        self.assertEqual(fake.requests[1][2], {"folder": ["darkroom-test"], "device": [DEVICE]})
        self.assertTrue(all(key == "api-key-canary" for _, _, _, key in fake.requests))
        self.assertNotIn("api-key-canary", output)

    def test_each_missing_piece_of_evidence_fails(self) -> None:
        def changed(where: str, **values: object) -> dict[str, object]:
            copy = json.loads(json.dumps(SYNCED_FILE))
            copy[where] = {**copy[where], **values}
            return copy

        cases: dict[str, tuple[dict[str, object], dict[str, object]]] = {
            "local_matches_global": (changed("local", version=["AAA:4"]), COMPLETE),
            "not_deleted": (changed("global", deleted=True), COMPLETE),
            "size_matches": (changed("global", size=4095), COMPLETE),
            "device_has_this_version": ({**SYNCED_FILE, "availability": [{"id": DEVICE, "fromTemporary": True}]}, COMPLETE),
            "folder_complete": (SYNCED_FILE, {**COMPLETE, "needItems": 1}),
        }
        for name, (file, completion) in cases.items():
            with self.subTest(name):
                code, output, _ = self.check(file, completion, "--bytes", "4096")
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(output)["missing"], [name])

    def test_another_device_holding_the_file_does_not_pass(self) -> None:
        code, output, _ = self.check({**SYNCED_FILE, "availability": [{"id": "SOMEONE-ELSE", "fromTemporary": False}]}, COMPLETE)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output)["missing"], ["device_has_this_version"])

    def test_a_file_syncthing_has_not_indexed_fails(self) -> None:
        code, output, _ = self.check(None, COMPLETE)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output), {"indexed": False, "passed": False, "missing": ["indexed"]})

    def test_a_refused_key_or_no_key_cannot_check(self) -> None:
        code, output, _ = self.check(SYNCED_FILE, COMPLETE, status=403)
        self.assertEqual(code, 2)
        self.assertIn("Syncthing answered 403", output)
        code, output, fake = self.check(SYNCED_FILE, COMPLETE, key="")
        self.assertEqual(code, 2)
        self.assertIn("SYNCTHING_API_KEY", output)
        self.assertEqual(fake.requests, [])

    def test_an_answer_that_is_not_json_cannot_check(self) -> None:
        with mock.patch.object(json, "loads", side_effect=ValueError):
            code, output, _ = self.check(SYNCED_FILE, COMPLETE)
        self.assertEqual(code, 2)
        self.assertIn("did not answer with JSON", output)

    def test_an_unreachable_syncthing_cannot_check(self) -> None:
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"SYNCTHING_API_KEY": "k"}):
            code = pixel_reupload.main(["sync-check", "--address", "http://127.0.0.1:9", "--folder", "f", "--file", "x", "--device", DEVICE], out)
        self.assertEqual(code, 2)
        self.assertIn("could not be reached", out.getvalue())

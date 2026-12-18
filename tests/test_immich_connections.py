import hashlib
import io
import json
import threading
import time
import unittest
import uuid
from unittest import mock

from darkroom import tls
from darkroom.providers import immich
from tests.fakes.counting_server import BIG, CountingServer

PERSON_KEY = "connections-person-key-canary"
ADMIN_KEY = "connections-admin-key-canary"
ASSET = "5f1c3e0a-7b2d-4c8e-9f10-2a3b4c5d6e7f"
DATA = b"generated original bytes for the connection tests"
SHA1 = hashlib.sha1(DATA, usedforsecurity=False).hexdigest()
TAKEN = "2024-01-02T03:04:05+00:00"
REQUESTS = 12


def uploaded(handler):
    handler.reply(201, json.dumps({"id": str(uuid.uuid4()), "status": "created"}).encode())


def hang_up(handler):
    handler.close_connection = True
    handler.connection.shutdown(2)


def upload_body() -> immich.MultipartUpload:
    return immich.MultipartUpload(immich.UploadSource(io.BytesIO(DATA), len(DATA), SHA1), "generated.jpg", TAKEN, TAKEN)


class ImmichConnectionTests(unittest.TestCase):
    def setUp(self):
        tls.KEPT.close_all()
        self.addCleanup(tls.KEPT.close_all)
        self.server = CountingServer({("POST", immich.UPLOAD_PATH): uploaded})
        self.server.__enter__()
        self.addCleanup(self.server.__exit__)
        self.client = immich.Client(self.server.url, ADMIN_KEY)

    def uploads(self) -> int:
        return sum(1 for method, path, _, _ in self.server.requests if (method, path) == ("POST", immich.UPLOAD_PATH))

    def test_sequential_requests_open_one_connection(self):
        for _ in range(REQUESTS):
            self.assertEqual(self.client.user_id(PERSON_KEY), "generated-user")
        self.assertEqual(len(self.server.requests), REQUESTS)
        self.assertEqual(self.server.connections, 1)

    def test_four_threads_open_at_most_one_connection_each(self):
        failures: list[BaseException] = []
        start = threading.Barrier(4)

        def work():
            try:
                start.wait()
                for _ in range(REQUESTS):
                    self.client.user_id(PERSON_KEY)
            except BaseException as error:
                failures.append(error)
        threads = [threading.Thread(target=work) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(failures, [])
        self.assertEqual(len(self.server.requests), 4 * REQUESTS)
        self.assertLessEqual(self.server.connections, 4)

    def test_a_read_on_a_stale_connection_recovers(self):
        self.client.user_id(PERSON_KEY)
        self.server.hang_up_all()
        with mock.patch.object(tls, "closed_while_idle", return_value=False):
            self.assertEqual(self.client.user_id(PERSON_KEY), "generated-user")
        self.assertEqual(self.server.connections, 2)
        self.assertEqual(len(self.server.requests), 2)

    def test_an_upload_never_rides_a_pooled_connection(self):
        self.client.user_id(PERSON_KEY)
        self.server.hang_up_all()
        with mock.patch.object(tls, "closed_while_idle", return_value=False):
            self.assertEqual(self.client.upload(PERSON_KEY, upload_body()).status, "created")
        self.assertEqual(self.uploads(), 1)
        self.assertEqual(self.server.connections, 2)
        self.client.user_id(PERSON_KEY)
        self.assertEqual(self.server.connections, 2)

    def test_a_dropped_upload_raises_as_before_and_is_sent_once(self):
        self.server.routes[("POST", immich.UPLOAD_PATH)] = hang_up
        self.client.user_id(PERSON_KEY)
        with self.assertRaisesRegex(immich.UploadUncertain, r"the upload's answer was lost \(RemoteDisconnected\)"):
            self.client.upload(PERSON_KEY, upload_body())
        self.assertEqual(self.uploads(), 1)
        sent = [body for method, path, _, body in self.server.requests if method == "POST"]
        self.assertEqual(len(sent), 1)
        self.assertIn(DATA, sent[0])

    def test_a_dropped_trash_call_raises_as_before_and_is_sent_once(self):
        self.server.routes[immich.TRASH_ROUTE] = hang_up
        self.client.user_id(PERSON_KEY)
        with self.assertRaisesRegex(immich.Unavailable, r"Immich could not be reached \(RemoteDisconnected\)"):
            self.client.trash_asset(PERSON_KEY, ASSET)
        self.assertEqual([method for method, _, _, _ in self.server.requests], ["GET", "DELETE"])

    def test_a_streamed_download_streams_and_then_keeps_its_connection(self):
        asset = immich.Asset(ASSET, "owner", None, hashlib.sha1(BIG, usedforsecurity=False).hexdigest(), "generated.jpg", "IMAGE", "timeline", None, False, False)
        self.server.routes[("GET", f"/api/assets/{ASSET}/original")] = lambda handler: handler.reply(200, BIG)
        chunks = list(self.client.original_chunks(PERSON_KEY, asset))
        self.assertEqual([len(chunk) for chunk in chunks], [immich.DOWNLOAD_CHUNK] * 3)
        self.client.user_id(PERSON_KEY)
        self.assertEqual(self.server.connections, 1)

    def test_an_abandoned_download_does_not_return_its_connection(self):
        asset = immich.Asset(ASSET, "owner", None, hashlib.sha1(BIG, usedforsecurity=False).hexdigest(), "generated.jpg", "IMAGE", "timeline", None, False, False)
        self.server.routes[("GET", f"/api/assets/{ASSET}/original")] = lambda handler: handler.reply(200, BIG)
        chunks = self.client.original_chunks(PERSON_KEY, asset)
        self.assertEqual(len(next(chunks)), immich.DOWNLOAD_CHUNK)
        chunks.close()
        self.client.user_id(PERSON_KEY)
        self.assertEqual(self.server.connections, 2)

    def test_a_redirect_is_refused_and_the_key_goes_nowhere_else(self):
        with CountingServer() as elsewhere:
            def redirect(handler):
                handler.send_response(307)
                handler.send_header("Location", f"{elsewhere.url}/api/users/me")
                handler.send_header("Content-Length", "0")
                handler.end_headers()
            self.server.routes[("GET", "/api/users/me")] = redirect
            with self.assertRaisesRegex(immich.Unavailable, "redirects are not followed"):
                self.client.user_id(PERSON_KEY)
            self.assertEqual(elsewhere.requests, [])
        self.assertTrue(all(headers.get("X-Api-Key") == PERSON_KEY for _, _, headers, _ in self.server.requests))

    def test_the_timeout_and_the_deadline_still_hold(self):
        released = threading.Event()
        self.addCleanup(released.set)

        def slow(handler):
            released.wait(5)
            handler.reply(200, b'{"id": "late"}')
        self.server.routes[("GET", "/api/users/me")] = slow
        started = time.monotonic()
        with self.assertRaisesRegex(immich.Unavailable, "could not be reached"):
            immich.Client(self.server.url, ADMIN_KEY, timeout=0.2).user_id(PERSON_KEY)
        self.assertLess(time.monotonic() - started, 0.9)
        released.set()
        with self.assertRaisesRegex(immich.ImmichFailed, "deadline passed"):
            immich.Client(self.server.url, ADMIN_KEY, deadline=time.monotonic() - 1).user_id(PERSON_KEY)
        self.assertEqual(len(self.server.requests), 1)


if __name__ == "__main__":
    unittest.main()

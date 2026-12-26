import contextlib
import datetime
import ipaddress
import os
import socket
import ssl
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from darkroom import tls
from tests.fakes.counting_server import BIG, CountingServer
from tests.shared import private_socket_folder

HOST = "127.0.0.1"


class TlsFloorTests(unittest.TestCase):
    def test_every_client_context_refuses_anything_older_than_tls_1_2(self):
        self.assertGreaterEqual(tls.client_context().minimum_version, ssl.TLSVersion.TLSv1_2)
        made: list[ssl.SSLContext] = []

        def recorded(cafile: str | None = None) -> ssl.SSLContext:
            made.append(real(cafile))
            return made[-1]

        real = tls.client_context
        with socket.socket() as unused:
            unused.bind((HOST, 0))
            port = unused.getsockname()[1]
        with mock.patch.object(tls, "client_context", side_effect=recorded):
            with self.assertRaises(OSError):
                tls.urlopen(f"https://{HOST}:{port}/", timeout=2)
        self.assertEqual(len(made), 1)
        for context in made:
            self.assertGreaterEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(context.check_hostname)

    def test_a_kept_alive_https_request_uses_the_shared_checked_context(self):
        made: list[ssl.SSLContext] = []
        real = tls.keyed_context

        def recorded(cafile: str | None = None):
            made.append(real(cafile)[1])
            return real(cafile)

        with socket.socket() as unused:
            unused.bind((HOST, 0))
            port = unused.getsockname()[1]
        with mock.patch.object(tls, "keyed_context", side_effect=recorded), self.assertRaises(OSError):
            tls.urlopen(f"https://{HOST}:{port}/", timeout=2, keep_alive=True, repeatable=True)
        self.assertEqual(len(made), 1)
        self.assertIs(made[0], tls.client_context())
        self.assertGreaterEqual(made[0].minimum_version, ssl.TLSVersion.TLSv1_2)
        self.assertEqual(made[0].verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(made[0].check_hostname)


class ContextCacheTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cafile = generated_certificate(Path(folder.name) / "one")[0]
        self.other = generated_certificate(Path(folder.name) / "two")[0]

    def test_the_context_is_built_once_and_reused(self):
        with mock.patch.object(tls, "fresh_context", wraps=tls.fresh_context) as built:
            first = tls.client_context()
            for _ in range(20):
                self.assertIs(tls.client_context(), first)
        self.assertLessEqual(built.call_count, 1)

    def test_a_changed_ca_file_or_setting_builds_a_new_context(self):
        first = tls.client_context(str(self.cafile))
        self.assertIs(tls.client_context(str(self.cafile)), first)
        self.assertIsNot(tls.client_context(str(self.other)), first)
        self.cafile.write_text(self.cafile.read_text() + "\n")
        os.utime(self.cafile, ns=(1, 1))
        changed = tls.client_context(str(self.cafile))
        self.assertIsNot(changed, first)
        default = tls.client_context()
        variable = ssl.get_default_verify_paths().openssl_cafile_env
        with mock.patch.dict(os.environ, {variable: str(self.other)}):
            self.assertIsNot(tls.client_context(), default)
        self.assertIs(tls.client_context(), default)
        for context in (first, changed):
            self.assertGreaterEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(context.check_hostname)


def generated_certificate(folder: Path) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "generated test server")])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(x509.random_serial_number())
                   .not_valid_before(now - datetime.timedelta(minutes=5)).not_valid_after(now + datetime.timedelta(hours=1))
                   .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(HOST))]), critical=False)
                   .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(key, hashes.SHA256()))
    folder.mkdir(exist_ok=True)
    cert, private = folder / "cert.pem", folder / "key.pem"
    cert.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return cert, private


class KeptHttpsTests(unittest.TestCase):
    def setUp(self):
        tls.KEPT.close_all()
        self.addCleanup(tls.KEPT.close_all)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cert, key = generated_certificate(Path(folder.name))
        served = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        served.minimum_version = ssl.TLSVersion.TLSv1_2
        served.load_cert_chain(self.cert, key)
        self.server = CountingServer(context=served)
        self.server.__enter__()
        self.addCleanup(self.server.__exit__)

    def get(self) -> bytes:
        with tls.urlopen(f"{self.server.url}/ok", keep_alive=True, repeatable=True, timeout=5) as response:
            return response.read()

    def test_requests_over_https_share_one_verified_connection(self):
        variable = ssl.get_default_verify_paths().openssl_cafile_env
        with mock.patch.dict(os.environ, {variable: str(self.cert)}):
            for _ in range(10):
                self.assertEqual(self.get(), b'{"id": "generated-user"}')
        self.assertEqual(self.server.connections, 1)
        self.assertEqual(len(self.server.requests), 10)

    def test_a_certificate_the_ca_setting_does_not_trust_is_refused(self):
        with self.assertRaises(urllib.error.URLError) as caught:
            self.get()
        self.assertTrue(tls.tls_failure(caught.exception))
        self.assertEqual(self.server.requests, [])

    def test_a_pooled_connection_is_not_reused_once_the_ca_setting_changes(self):
        variable = ssl.get_default_verify_paths().openssl_cafile_env
        with mock.patch.dict(os.environ, {variable: str(self.cert)}):
            self.get()
        with self.assertRaises(urllib.error.URLError) as caught:
            self.get()
        self.assertTrue(tls.tls_failure(caught.exception))
        self.assertEqual(len(self.server.requests), 1)

    def test_a_trusted_certificate_for_another_host_name_is_refused(self):
        variable = ssl.get_default_verify_paths().openssl_cafile_env
        elsewhere = self.server.url.replace(HOST, "localhost")
        with mock.patch.dict(os.environ, {variable: str(self.cert)}), self.assertRaises(urllib.error.URLError) as caught:
            tls.urlopen(f"{elsewhere}/ok", keep_alive=True, repeatable=True, timeout=5)
        self.assertTrue(tls.tls_failure(caught.exception))
        self.assertIsInstance(caught.exception.reason, ssl.SSLCertVerificationError)
        self.assertEqual(self.server.requests, [])

    def test_an_https_connection_is_never_made_without_a_verifying_context(self):
        origin = ("https", HOST, self.server.server.server_address[1], None)
        lax = ssl.create_default_context()
        lax.check_hostname = False
        unchecked = ssl.create_default_context()
        unchecked.check_hostname = False
        unchecked.verify_mode = ssl.CERT_NONE
        for context in (None, lax, unchecked):
            with self.subTest(context=context), self.assertRaisesRegex(tls.Refused, "checks certificates and host names"):
                tls.connect(origin, context, 5)
        self.assertIsInstance(tls.connect(origin, tls.client_context(), 5), tls.HTTPSConnection)
        self.assertEqual(self.server.connections, 0)


class KeptConnectionTests(unittest.TestCase):
    def setUp(self):
        tls.KEPT.close_all()
        self.addCleanup(tls.KEPT.close_all)
        self.server = CountingServer()
        self.server.__enter__()
        self.addCleanup(self.server.__exit__)

    def get(self, path: str = "/ok", **options) -> bytes:
        with tls.urlopen(f"{self.server.url}{path}", allow_http=True, keep_alive=True, repeatable=True, **options) as response:
            self.assertEqual(response.status, 200)
            return response.read()

    def test_sequential_requests_share_one_connection(self):
        for _ in range(10):
            self.assertEqual(self.get(), b'{"id": "generated-user"}')
        self.assertEqual(self.server.connections, 1)
        self.assertEqual(len(self.server.requests), 10)

    def test_without_keep_alive_every_request_opens_a_connection(self):
        for _ in range(5):
            with tls.urlopen(f"{self.server.url}/ok", allow_http=True) as response:
                response.read()
        self.assertEqual(self.server.connections, 5)

    def test_four_threads_open_at_most_one_connection_each(self):
        failures: list[BaseException] = []
        start = threading.Barrier(4)

        def work():
            try:
                start.wait()
                for _ in range(10):
                    self.get()
            except BaseException as error:
                failures.append(error)
        threads = [threading.Thread(target=work) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(failures, [])
        self.assertEqual(len(self.server.requests), 40)
        self.assertLessEqual(self.server.connections, 4)

    def test_a_request_not_safe_to_repeat_never_takes_a_pooled_connection(self):
        self.get()
        with tls.urlopen(f"{self.server.url}/write", data=b"{}", method="POST", allow_http=True, keep_alive=True) as response:
            response.read()
        self.assertEqual(self.server.connections, 2)
        self.get()
        self.assertEqual(self.server.connections, 2)

    def test_a_streamed_body_returns_its_connection_only_when_read_to_the_end(self):
        with tls.urlopen(f"{self.server.url}/big", allow_http=True, keep_alive=True, repeatable=True) as response:
            chunks = []
            while chunk := response.read(1024 * 1024):
                chunks.append(chunk)
                if sum(map(len, chunks)) < len(BIG):
                    self.assertEqual(tls.KEPT.idle.get(response.origin, []), [])
        self.assertEqual(len(chunks), 3)
        self.assertEqual(b"".join(chunks), BIG)
        self.get()
        self.assertEqual(self.server.connections, 1)
        with tls.urlopen(f"{self.server.url}/big", allow_http=True, keep_alive=True, repeatable=True) as response:
            self.assertEqual(len(response.read(1024)), 1024)
        self.get()
        self.assertEqual(self.server.connections, 2)

    def test_a_stale_pooled_connection_is_replaced_and_a_safe_request_retried_once(self):
        self.get()
        self.server.hang_up_all()
        with mock.patch.object(tls, "closed_while_idle", return_value=False):
            self.assertEqual(self.get(), b'{"id": "generated-user"}')
        self.assertEqual(self.server.connections, 2)
        self.assertEqual(self.server.paths(), ["/ok", "/ok"])

    def test_a_connection_the_server_closed_while_idle_is_not_reused(self):
        self.get()
        self.server.hang_up_all()
        time.sleep(0.05)
        self.get()
        self.assertEqual(self.server.connections, 2)
        self.assertEqual(self.server.paths(), ["/ok", "/ok"])

    def test_a_connection_idle_too_long_is_not_reused(self):
        self.get()
        with mock.patch.object(tls.time, "monotonic", return_value=time.monotonic() + tls.IDLE_SECONDS + 1):
            self.get()
        self.assertEqual(self.server.connections, 2)

    def test_a_request_that_is_not_safe_to_repeat_is_never_resent(self):
        with self.assertRaises(ConnectionResetError):
            tls.urlopen(f"{self.server.url}/hang-up", data=b"{}", method="POST", allow_http=True, keep_alive=True)
        self.assertEqual(self.server.paths(), ["/hang-up"])

    def test_a_redirect_is_refused_and_its_connection_dropped(self):
        with self.assertRaisesRegex(tls.Refused, "redirects are not followed"):
            self.get("/redirect")
        self.get()
        self.assertEqual(self.server.connections, 2)
        self.assertEqual(self.server.paths(), ["/redirect", "/ok"])

    def test_an_error_status_raises_the_same_http_error_and_drops_the_connection(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.get("/missing")
        self.assertEqual(caught.exception.code, 404)
        self.assertEqual(caught.exception.read(), b"not here")
        caught.exception.close()
        self.get()
        self.assertEqual(self.server.connections, 2)

    def test_the_timeout_is_still_enforced_and_the_connection_dropped(self):
        self.get()
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            self.get("/slow", timeout=0.2)
        self.assertLess(time.monotonic() - started, 0.9)
        self.get()
        self.assertEqual(self.server.connections, 2)

    def test_an_http_address_is_still_refused_without_allow_http(self):
        with self.assertRaisesRegex(tls.Refused, "only https"):
            tls.urlopen(f"{self.server.url}/ok", keep_alive=True, repeatable=True)
        self.assertEqual(self.server.connections, 0)

    def test_connections_are_kept_apart_by_origin(self):
        with CountingServer() as other:
            self.get()
            with tls.urlopen(f"{other.url}/ok", allow_http=True, keep_alive=True, repeatable=True) as response:
                response.read()
            self.get()
            self.assertEqual((self.server.connections, other.connections), (1, 1))
            self.assertEqual((len(self.server.requests), len(other.requests)), (2, 1))

    def test_closing_the_pool_closes_its_idle_connections(self):
        self.get()
        self.assertEqual(sum(len(waiting) for waiting in tls.KEPT.idle.values()), 1)
        tls.KEPT.close_all()
        self.assertEqual(tls.KEPT.idle, {})
        self.get()
        self.assertEqual(self.server.connections, 2)

    def test_a_proxy_from_the_environment_keeps_the_old_path(self):
        with mock.patch.object(tls.urllib.request, "getproxies", return_value={"http": "http://127.0.0.1:1"}), \
                mock.patch.object(tls.urllib.request, "proxy_bypass", return_value=False), \
                mock.patch.object(tls, "kept_urlopen") as kept, self.assertRaises(OSError):
            tls.urlopen(f"{self.server.url}/ok", allow_http=True, keep_alive=True, repeatable=True)
        kept.assert_not_called()

    def test_the_headers_are_those_urllib_sent_without_connection_close(self):
        with tls.urlopen(f"{self.server.url}/ok", data=b'{"a": 1}', method="POST", headers={"x-api-key": "k", "Content-Type": "application/json"},
                         allow_http=True) as response:
            response.read()
        with tls.urlopen(f"{self.server.url}/ok", data=b'{"a": 1}', method="POST", headers={"x-api-key": "k", "Content-Type": "application/json"},
                         allow_http=True, keep_alive=True) as response:
            response.read()
        old, new = (headers for _, _, headers, _ in self.server.requests)
        self.assertEqual(old.pop("Connection"), "close")
        self.assertEqual(old, new)


class ReadWithinTests(unittest.TestCase):
    def setUp(self):
        self.released = threading.Event()
        self.addCleanup(self.released.set)
        self.server = CountingServer({("GET", "/trickled-head"): self.trickled(b"HTTP/1.1 200 OK\r\nX-Pad: " + b"y" * 2000, b""),
                                      ("GET", "/trickled-body"): self.trickled(b"HTTP/1.1 200 OK\r\n\r\n", b"y" * 2000),
                                      ("GET", "/endless"): self.endless})
        self.server.__enter__()
        self.addCleanup(self.server.__exit__)

    def trickled(self, head: bytes, body: bytes):
        def answer(handler):
            handler.close_connection = True
            with contextlib.suppress(OSError):
                for byte in head + body:
                    handler.wfile.write(bytes([byte]))
                    handler.wfile.flush()
                    if self.released.wait(0.02):
                        return
        return answer

    def endless(self, handler):
        handler.close_connection = True
        with contextlib.suppress(OSError):
            handler.wfile.write(b"HTTP/1.1 200 OK\r\n\r\n")
            while not self.released.wait(0.005):
                handler.wfile.write(b"y" * 65536)
                handler.wfile.flush()

    def silent(self) -> int:
        listener = socket.create_server((HOST, 0))
        self.addCleanup(listener.close)
        return listener.getsockname()[1]

    def read(self, path: str = "/ok", seconds: float = 5, limit: int = 1000, **options) -> bytes:
        return tls.read_within(seconds, f"{self.server.url}{path}", limit=limit, allow_http=True, **options)

    def asking(self) -> list[threading.Thread]:
        return [thread for thread in threading.enumerate() if thread.name == "read-within"]

    def given_up_on(self, seconds: float, url: str) -> None:
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            tls.read_within(seconds, url, limit=5000, allow_http=True)
        self.assertLess(time.monotonic() - started, seconds + 1)

    def test_it_sends_the_body_and_headers_it_is_given_and_reads_the_answer(self):
        self.assertEqual(self.read(data=b'{"a": 1}', headers={"X-Api-Key": "generated"}), b'{"id": "generated-user"}')
        self.assertEqual(self.read(), b'{"id": "generated-user"}')
        (method, path, headers, body), asked_for = self.server.requests
        self.assertEqual((method, path, headers["X-Api-Key"], body), ("POST", "/ok", "generated", b'{"a": 1}'))
        self.assertEqual(asked_for[0], "GET")

    def test_no_more_than_the_limit_is_read_however_long_the_answer_is(self):
        self.assertEqual(self.read(limit=8), b'{"id": "')
        self.assertEqual(self.read("/endless", limit=100_000), b"y" * 100_000)

    def test_the_time_covers_headers_and_a_body_that_trickle_in(self):
        for path in ("/trickled-head", "/trickled-body"):
            with self.subTest(path):
                self.given_up_on(0.5, f"{self.server.url}{path}")

    def test_the_time_covers_looking_the_name_up(self):
        real = socket.getaddrinfo

        def stalled(host, *args, **kwargs):
            self.released.wait(20)
            return real(HOST, *args, **kwargs)

        with mock.patch.object(socket, "getaddrinfo", stalled):
            self.given_up_on(0.3, self.server.url.replace(HOST, "generated.invalid"))
            self.released.set()
            for thread in self.asking():
                thread.join(10)
        self.assertEqual((self.asking(), self.server.requests), ([], []))

    def test_the_time_covers_a_tls_handshake_that_never_answers(self):
        self.given_up_on(0.3, f"https://{HOST}:{self.silent()}/")

    def test_a_request_given_up_on_is_hung_up_and_leaves_no_thread(self):
        for path in ("/trickled-body", "/slow"):
            self.given_up_on(0.3, f"{self.server.url}{path}")
        self.given_up_on(0.3, f"https://{HOST}:{self.silent()}/")
        for thread in self.asking():
            thread.join(2)
        self.assertEqual(self.asking(), [])

    def test_a_redirect_is_refused_and_its_address_never_asked(self):
        with CountingServer() as elsewhere:
            def redirect(handler):
                handler.send_response(307)
                handler.send_header("Location", f"{elsewhere.url}/ok")
                handler.send_header("Content-Length", "0")
                handler.end_headers()

            self.server.routes.update({("GET", "/moved"): redirect, ("POST", "/moved"): redirect})
            for data in (None, b"{}"):
                with self.subTest(data=data), self.assertRaisesRegex(tls.Refused, "redirects are not followed"):
                    self.read("/moved", data=data, headers={"Authorization": "Bearer generated"})
            self.assertEqual((self.server.paths(), elsewhere.connections), (["/moved", "/moved"], 0))

    def test_an_error_status_and_an_answer_that_is_not_there_raise_as_urlopen_does(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.read("/missing")
        self.assertEqual((caught.exception.code, caught.exception.read()), (404, b"not here"))
        caught.exception.close()
        with self.assertRaises(tls.CONNECTION_PROBLEMS):
            self.read("/hang-up")

    def test_an_http_address_is_refused_without_allow_http(self):
        with self.assertRaisesRegex(tls.Refused, "only https"):
            tls.read_within(5, f"{self.server.url}/ok", limit=10)
        for url in ("file:///etc/passwd", "ftp://generated.invalid/"):
            with self.subTest(url), self.assertRaisesRegex(tls.Refused, "only https"):
                tls.read_within(5, url, limit=10, allow_http=True)
        self.assertEqual(self.server.connections, 0)

    def test_https_is_checked_against_the_ca_setting_and_the_host_name(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        cert, key = generated_certificate(Path(folder.name))
        served = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        served.minimum_version = ssl.TLSVersion.TLSv1_2
        served.load_cert_chain(cert, key)
        trusted = mock.patch.dict(os.environ, {ssl.get_default_verify_paths().openssl_cafile_env: str(cert)})
        with CountingServer(context=served) as secure:
            with self.assertRaises(urllib.error.URLError) as untrusted:
                tls.read_within(5, f"{secure.url}/ok", limit=1000)
            with trusted, self.assertRaises(urllib.error.URLError) as misnamed:
                tls.read_within(5, f"{secure.url.replace(HOST, 'localhost')}/ok", limit=1000)
            for caught in (untrusted, misnamed):
                self.assertIsInstance(caught.exception.reason, ssl.SSLCertVerificationError)
            self.assertEqual(secure.requests, [])
            with trusted:
                self.assertEqual(tls.read_within(5, f"{secure.url}/ok", limit=1000), b'{"id": "generated-user"}')

    def test_a_proxy_from_the_environment_is_used(self):
        with CountingServer() as proxy:
            for name, bypassed in (("http_proxy", False), ("no_proxy", True)):
                with self.subTest(name), mock.patch.dict(os.environ, {"http_proxy": proxy.url, "no_proxy": HOST if bypassed else ""}):
                    self.assertEqual(self.read(), b'{"id": "generated-user"}')
                    self.assertEqual((len(proxy.requests), len(self.server.requests)), (1, int(bypassed)))
            self.assertEqual(proxy.paths(), [f"{self.server.url}/ok"])
            address = f"https://{HOST}:{self.silent()}/"
            with mock.patch.dict(os.environ, {"https_proxy": proxy.url, "no_proxy": ""}), self.assertRaises(OSError):
                tls.read_within(5, address, limit=10)
            self.assertEqual(proxy.connections, 2)


if __name__ == "__main__":
    unittest.main()


class SocketFolderTests(unittest.TestCase):
    def test_the_folder_is_the_one_the_init_uses_and_the_image_makes_private(self):
        from darkroom_init import plan

        self.assertEqual(tls.SOCKET_FOLDER, Path("/run/darkroom"))
        self.assertEqual(tls.SOCKET_FOLDER, plan.SOCKET_FOLDER)
        image = (Path(__file__).resolve().parent.parent / "Dockerfile").read_text()
        self.assertIn("&& chmod 0700 /run/darkroom", image)


class PrivateSocketTests(unittest.TestCase):
    def setUp(self):
        self.folder = private_socket_folder(self)
        self.accepted = 0

    def listen(self, path):
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(path))
        listener.listen()
        self.addCleanup(listener.close)

        def accept():
            try:
                stream, _ = listener.accept()
            except OSError:
                return
            self.accepted += 1
            stream.close()
        threading.Thread(target=accept, daemon=True).start()
        return path

    def test_a_socket_directly_in_the_private_folder_is_connected_to(self):
        path = self.listen(self.folder / "viewer.sock")
        tls.unix_stream(str(path), 2).close()
        self.assertEqual(tls.private_socket(str(path)), str(path))

    def test_a_socket_path_outside_the_folder_is_refused_before_connecting(self):
        elsewhere = tempfile.TemporaryDirectory()
        self.addCleanup(elsewhere.cleanup)
        (self.folder / "nested").mkdir(mode=0o700)
        outside = [self.listen(Path(elsewhere.name) / "viewer.sock"), self.listen(self.folder / "nested" / "viewer.sock")]
        for path in (*map(str, outside), f"{self.folder}/nested/../viewer.sock", f"{self.folder}//viewer.sock", f"{self.folder}/./viewer.sock", "viewer.sock",
                     f"{self.folder}/viewer.sock\x00", str(self.folder), f"{self.folder}/"):
            with self.subTest(path=path):
                self.assertRaisesRegex(tls.Refused, "outside the private socket folder", tls.unix_stream, path, 2)
                self.assertRaises(tls.Refused, tls.unix_request, path, "GET", "/", limit=10)
        self.assertEqual(self.accepted, 0)

    def test_a_folder_others_can_enter_or_read_or_that_is_a_link_is_refused(self):
        path = self.listen(self.folder / "viewer.sock")
        for mode in (0o701, 0o710, 0o740, 0o755, 0o777):
            with self.subTest(mode=oct(mode)):
                self.folder.chmod(mode)
                self.assertRaisesRegex(tls.Refused, "not private", tls.unix_stream, str(path), 2)
        self.folder.chmod(0o700)
        linked = Path(tempfile.mkdtemp())
        self.addCleanup(os.rmdir, linked)
        link = linked / "run"
        link.symlink_to(self.folder)
        self.addCleanup(link.unlink)
        with mock.patch.object(tls, "SOCKET_FOLDER", link):
            self.assertRaisesRegex(tls.Refused, "not private", tls.unix_stream, str(link / "viewer.sock"), 2)
        with mock.patch.object(tls, "SOCKET_FOLDER", self.folder / "missing"):
            self.assertRaisesRegex(tls.Refused, "not private", tls.unix_stream, str(self.folder / "missing" / "viewer.sock"), 2)
        self.assertFalse(tls.socket_folder_private(path))
        self.assertEqual(self.accepted, 0)

    def test_a_folder_owned_by_another_user_is_refused(self):
        real = os.lstat(self.folder)
        with mock.patch.object(os, "getuid", return_value=real.st_uid + 1):
            self.assertFalse(tls.socket_folder_private(self.folder))
            self.assertRaisesRegex(tls.Refused, "not private", tls.unix_stream, str(self.listen(self.folder / "viewer.sock")), 2)
        self.assertEqual(self.accepted, 0)


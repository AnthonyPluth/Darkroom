from __future__ import annotations

import contextlib
import socket
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

BIG = bytes(range(256)) * 12 * 1024


class CountingServer:
    def __init__(self, routes: dict[tuple[str, str], Any] | None = None, context: ssl.SSLContext | None = None) -> None:
        self.lock = threading.Lock()
        self.connections = 0
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []
        self.open_streams: list[socket.socket] = []
        self.routes = routes or {}
        counting = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            wbufsize = 65536

            def setup(self) -> None:
                super().setup()
                with counting.lock:
                    counting.connections += 1
                    counting.open_streams.append(self.connection)

            def log_message(self, *args: object) -> None:
                pass

            def answer(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                with counting.lock:
                    counting.requests.append((self.command, self.path, dict(self.headers.items()), body))
                route = counting.routes.get((self.command, self.path.split("?")[0]))
                if route is not None:
                    route(self)
                    return
                if self.path.startswith("/big"):
                    self.reply(200, BIG)
                elif self.path.startswith("/slow"):
                    time.sleep(1.0)
                    self.reply(200, b"{}")
                elif self.path.startswith("/redirect"):
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:1/elsewhere")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif self.path.startswith("/missing"):
                    self.reply(404, b"not here")
                elif self.path.startswith("/hang-up"):
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                else:
                    self.reply(200, b'{"id": "generated-user"}')

            def reply(self, status: int, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_PUT = do_DELETE = answer

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.handle_error = lambda request, address: None
        self.scheme = "http" if context is None else "https"
        if context is not None:
            context.minimum_version = max(context.minimum_version, ssl.TLSVersion.TLSv1_2)
            self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)

    @property
    def url(self) -> str:
        return f"{self.scheme}://127.0.0.1:{self.server.server_address[1]}"

    def __enter__(self) -> CountingServer:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.hang_up_all()
        self.server.shutdown()
        self.server.server_close()

    def hang_up_all(self) -> None:
        with self.lock:
            streams, self.open_streams = self.open_streams, []
        for stream in streams:
            with contextlib.suppress(OSError):
                stream.shutdown(socket.SHUT_RDWR)

    def paths(self) -> list[str]:
        with self.lock:
            return [path for _, path, _, _ in self.requests]

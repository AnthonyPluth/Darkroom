from __future__ import annotations

import atexit
import contextlib
import os
import select
import socket
import ssl
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterable, Mapping
from http.client import HTTPConnection, HTTPException, HTTPMessage, HTTPResponse, HTTPSConnection
from pathlib import Path
from typing import Literal, overload
from urllib.parse import SplitResult, urlsplit

DEFAULT_TIMEOUT = 15.0
SOCKET_FOLDER = Path("/run/darkroom")
Stream = socket.socket


class Refused(Exception):
    pass


CONNECTION_PROBLEMS: tuple[type[Exception], ...] = (OSError, HTTPException)
NOT_HTTP_REPLIES: tuple[type[Exception], ...] = (HTTPException,)
OUT_OF_TIME = "the time for this request ran out"


class NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise Refused("redirects are not followed")


def tls_failure(error: BaseException) -> bool:
    return isinstance(error, ssl.SSLError) or isinstance(getattr(error, "reason", None), ssl.SSLError)


def fresh_context(cafile: str | None = None) -> ssl.SSLContext:
    context = ssl.create_default_context(cafile=cafile)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def file_identity(path: str | None) -> tuple[int, int, int, int] | None:
    if not path:
        return None
    try:
        found = os.stat(path)
    except OSError:
        return None
    return found.st_dev, found.st_ino, found.st_size, found.st_mtime_ns


ContextKey = tuple[object, ...]


def context_key(cafile: str | None) -> ContextKey:
    paths = ssl.get_default_verify_paths()
    return (cafile, file_identity(cafile), os.environ.get(paths.openssl_cafile_env), os.environ.get(paths.openssl_capath_env),
            paths.cafile, file_identity(paths.cafile), paths.capath)


CONTEXTS_KEPT = 8
_contexts: dict[ContextKey, ssl.SSLContext] = {}
_contexts_lock = threading.Lock()


def keyed_context(cafile: str | None = None) -> tuple[ContextKey, ssl.SSLContext]:
    key = context_key(cafile)
    with _contexts_lock:
        found = _contexts.get(key)
    if found is not None:
        return key, found
    made = fresh_context(cafile)
    with _contexts_lock:
        if len(_contexts) >= CONTEXTS_KEPT:
            _contexts.clear()
        return key, _contexts.setdefault(key, made)


def client_context(cafile: str | None = None) -> ssl.SSLContext:
    return keyed_context(cafile)[1]


IDLE_SECONDS = 10.0
IDLE_PER_ORIGIN = 8
WENT_AWAY: tuple[type[Exception], ...] = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)
REDIRECTS = frozenset({301, 302, 303, 307, 308})
URLLIB_AGENT = "Python-urllib/{}.{}".format(*sys.version_info[:2])
Origin = tuple[str, str, int, ContextKey | None]


def closed_while_idle(connection: HTTPConnection) -> bool:
    stream = connection.sock
    if stream is None:
        return True
    if isinstance(stream, ssl.SSLSocket) and stream.pending():
        return True
    try:
        poller = select.poll()
        poller.register(stream, select.POLLIN)
        return bool(poller.poll(0))
    except (OSError, ValueError):
        return True


class KeptConnections:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.idle: dict[Origin, list[tuple[float, HTTPConnection]]] = {}

    def take(self, origin: Origin) -> HTTPConnection | None:
        stale: list[HTTPConnection] = []
        taken: HTTPConnection | None = None
        now = time.monotonic()
        with self.lock:
            waiting = self.idle.get(origin, [])
            while waiting:
                since, connection = waiting.pop()
                if now - since <= IDLE_SECONDS and not closed_while_idle(connection):
                    taken = connection
                    break
                stale.append(connection)
        for connection in stale:
            connection.close()
        return taken

    def give(self, origin: Origin, connection: HTTPConnection) -> None:
        with self.lock:
            waiting = self.idle.setdefault(origin, [])
            if len(waiting) < IDLE_PER_ORIGIN:
                waiting.append((time.monotonic(), connection))
                return
        connection.close()

    def close_all(self) -> None:
        with self.lock:
            everything = [connection for waiting in self.idle.values() for _, connection in waiting]
            self.idle = {}
        for connection in everything:
            connection.close()


KEPT = KeptConnections()
atexit.register(KEPT.close_all)


class KeptResponse:
    def __init__(self, response: HTTPResponse, url: str, origin: Origin, connection: HTTPConnection) -> None:
        self.response = response
        self.url = url
        self.origin = origin
        self.connection: HTTPConnection | None = connection

    @property
    def status(self) -> int:
        return self.response.status

    @property
    def headers(self) -> HTTPMessage:
        return self.response.headers

    def getheader(self, name: str, default: str | None = None) -> str | None:
        return self.response.getheader(name, default)

    def read(self, amount: int | None = None) -> bytes:
        chunk = self.response.read(amount)
        self.settle()
        return chunk

    def settle(self) -> None:
        if self.connection is None or not self.response.isclosed():
            return
        connection, self.connection = self.connection, None
        if self.response.will_close or connection.sock is None:
            connection.close()
        else:
            KEPT.give(self.origin, connection)

    def close(self) -> None:
        self.settle()
        connection, self.connection = self.connection, None
        self.response.close()
        if connection is not None:
            connection.close()

    def __enter__(self) -> KeptResponse:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def went_away(error: BaseException) -> bool:
    return isinstance(error, WENT_AWAY) or (isinstance(error, urllib.error.URLError) and isinstance(error.reason, WENT_AWAY))


def kept_headers(netloc: str, data: bytes | Iterable[bytes] | None, headers: Mapping[str, str] | None) -> dict[str, str]:
    sent = {name.capitalize(): value for name, value in (headers or {}).items()}
    if data is not None:
        sent.setdefault("Content-type", "application/x-www-form-urlencoded")
        if "Content-length" not in sent and "Transfer-encoding" not in sent:
            if isinstance(data, bytes):
                sent["Content-length"] = str(len(data))
            else:
                sent["Transfer-encoding"] = "chunked"
    sent.setdefault("Host", netloc)
    sent.setdefault("User-agent", URLLIB_AGENT)
    return {name.title(): value for name, value in sent.items()}


def verified_https(host: str, port: int, context: ssl.SSLContext, timeout: float) -> HTTPSConnection:
    if not isinstance(context, ssl.SSLContext) or context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
        raise Refused("an https connection needs a context that checks certificates and host names")
    return HTTPSConnection(host, port, timeout=timeout, context=context)  # nosemgrep: python.lang.security.audit.httpsconnection-detected.httpsconnection-detected -- the context is required, and checked just above to verify certificates and host names


def connect(origin: Origin, context: ssl.SSLContext | None, timeout: float) -> HTTPConnection:
    scheme, host, port, _ = origin
    if scheme == "https":
        if context is None:
            raise Refused("an https connection needs a context that checks certificates and host names")
        return verified_https(host, port, context, timeout)
    return HTTPConnection(host, port, timeout=timeout)


def exchange(connection: HTTPConnection, method: str, target: str, data: bytes | Iterable[bytes] | None,
             headers: dict[str, str], timeout: float) -> HTTPResponse:
    connection.timeout = timeout
    try:
        if connection.sock is not None:
            connection.sock.settimeout(timeout)
        try:
            connection.request(method, target, data, headers, encode_chunked="Transfer-Encoding" in headers)
        except OSError as error:
            raise urllib.error.URLError(error) from error
        return connection.getresponse()
    except BaseException:
        connection.close()
        raise


def kept_urlopen(url: str, data: bytes | Iterable[bytes] | None, headers: Mapping[str, str] | None, method: str | None,
                 timeout: float, repeatable: bool) -> KeptResponse:
    parts = urlsplit(url)
    key, context = keyed_context() if parts.scheme == "https" else (None, None)
    origin: Origin = (parts.scheme, parts.hostname or "", parts.port or (443 if parts.scheme == "https" else 80), key)
    request = urllib.request.Request(url, data=data, method=method)
    verb = request.get_method()
    target = request.selector or "/"
    sent = kept_headers(parts.netloc, data, headers)
    repeatable = repeatable and (data is None or isinstance(data, bytes))
    until = time.monotonic() + timeout
    connection = KEPT.take(origin) if repeatable else None
    reused = connection is not None
    if connection is None:
        connection = connect(origin, context, timeout)
    try:
        response = exchange(connection, verb, target, data, sent, timeout)
    except Exception as error:
        left = until - time.monotonic()
        if not (reused and went_away(error)) or left <= 0:
            raise
        connection = connect(origin, context, left)
        response = exchange(connection, verb, target, data, sent, left)
    return answered(KeptResponse(response, url, origin, connection), request)


def answered(kept: KeptResponse, request: urllib.request.Request) -> KeptResponse:
    response = kept.response
    if 200 <= response.status < 300:
        return kept
    connection, kept.connection = kept.connection, None
    if connection is not None and connection.sock is not None:
        connection.sock.close()
        connection.sock = None
    if response.status in REDIRECTS:
        try:
            NoRedirects().http_error_302(request, response, response.status, response.reason, response.headers)
        except Refused:
            response.close()
            raise
    raise urllib.error.HTTPError(request.full_url, response.status, response.reason, response.headers, response)


def refuse_scheme(scheme: str, allow_http: bool) -> None:
    if scheme != "https" and not (scheme == "http" and allow_http):
        raise Refused("only https addresses are allowed here")


def proxied(parts: SplitResult) -> bool:
    return parts.scheme in urllib.request.getproxies() and not urllib.request.proxy_bypass(parts.netloc)


@overload
def urlopen(url: str, *, data: bytes | Iterable[bytes] | None = None, headers: Mapping[str, str] | None = None,
            method: str | None = None, timeout: float = DEFAULT_TIMEOUT, allow_http: bool = False,
            keep_alive: Literal[False] = False, repeatable: bool = False) -> HTTPResponse: ...


@overload
def urlopen(url: str, *, data: bytes | Iterable[bytes] | None = None, headers: Mapping[str, str] | None = None,
            method: str | None = None, timeout: float = DEFAULT_TIMEOUT, allow_http: bool = False,
            keep_alive: Literal[True], repeatable: bool = False) -> HTTPResponse | KeptResponse: ...


def urlopen(url: str, *, data: bytes | Iterable[bytes] | None = None, headers: Mapping[str, str] | None = None,
            method: str | None = None, timeout: float = DEFAULT_TIMEOUT, allow_http: bool = False,
            keep_alive: bool = False, repeatable: bool = False) -> HTTPResponse | KeptResponse:
    parts = urlsplit(url)
    refuse_scheme(parts.scheme, allow_http)
    if keep_alive and parts.hostname and parts.username is None and parts.password is None and not proxied(parts):
        return kept_urlopen(url, data, headers, method, timeout, repeatable)
    request = urllib.request.Request(url, data=data, headers=dict(headers or {}), method=method)
    context = client_context()
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=context), NoRedirects())
    response = opener.open(request, timeout=timeout)
    assert isinstance(response, HTTPResponse)
    return response


class EndableStreams:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.ended = False
        self.held: list[Stream] = []

    def connect(self, address: tuple[str, int], timeout: float, source_address: tuple[str, int] | None = None) -> Stream:
        stream = socket.create_connection(address, timeout, source_address)
        with self.lock:
            if not self.ended:
                self.held.append(stream.dup())
                return stream
        stream.close()
        raise TimeoutError(OUT_OF_TIME)

    def end(self) -> None:
        with self.lock:
            self.ended = True
            held, self.held = self.held, []
        for stream in held:
            hang_up(stream)


class EndableHandler(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
    def __init__(self, streams: EndableStreams) -> None:
        super().__init__()
        self.streams = streams

    def connecting(self, kind):
        def made(host, **options):
            connection = kind(host, **options)
            connection._create_connection = self.streams.connect
            return connection
        return made

    def http_open(self, req):
        return self.do_open(self.connecting(HTTPConnection), req)

    def https_open(self, req):
        return self.do_open(self.connecting(HTTPSConnection), req, context=client_context())


def read_within(seconds: float, url: str, *, limit: int, data: bytes | None = None, headers: Mapping[str, str] | None = None,
                allow_http: bool = False) -> bytes:
    refuse_scheme(urlsplit(url).scheme, allow_http)
    request = urllib.request.Request(url, data=data, headers=dict(headers or {}))
    streams = EndableStreams()
    outcome: list[bytes | BaseException] = []

    def ask() -> None:
        try:
            opener = urllib.request.build_opener(EndableHandler(streams), NoRedirects())
            with opener.open(request, timeout=seconds) as response:
                outcome.append(response.read(limit))
        except BaseException as error:
            outcome.append(error)

    asking = threading.Thread(target=ask, name="read-within", daemon=True)
    asking.start()
    try:
        asking.join(seconds)
        answer = outcome.pop() if outcome else TimeoutError(OUT_OF_TIME)
    finally:
        streams.end()
    if isinstance(answer, bytes):
        return answer
    try:
        raise answer
    finally:
        del answer


def socket_folder_private(folder: Path) -> bool:
    try:
        found = os.lstat(folder)
    except OSError:
        return False
    return stat.S_ISDIR(found.st_mode) and found.st_uid == os.getuid() and stat.S_IMODE(found.st_mode) & 0o077 == 0


def private_socket(socket_path: str) -> str:
    folder = SOCKET_FOLDER
    if not socket_path.startswith("/") or "\x00" in socket_path or os.path.normpath(socket_path) != socket_path or Path(socket_path).parent != folder:
        raise Refused("an internal socket outside the private socket folder")
    if not socket_folder_private(folder):
        raise Refused("the internal socket folder is not private to this user")
    return socket_path


def unix_stream(socket_path: str, timeout: float | None) -> Stream:
    checked = private_socket(socket_path)
    stream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stream.settimeout(timeout)
    try:
        stream.connect(checked)
    except OSError:
        stream.close()
        raise
    return stream


class UnixConnection(HTTPConnection):
    def __init__(self, socket_path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self.socket_path = socket_path

    def connect(self) -> None:
        self.sock = unix_stream(self.socket_path, self.timeout)


def unix_request(socket_path: str, method: str, target: str, *, data: bytes | None = None, headers: Mapping[str, str] | None = None,
                 timeout: float = DEFAULT_TIMEOUT, limit: int) -> tuple[int, bytes]:
    connection = UnixConnection(private_socket(socket_path), timeout)
    try:
        connection.request(method, target, body=data, headers=dict(headers or {}))
        reply = connection.getresponse()
        return reply.status, reply.read(limit)
    finally:
        connection.close()


def hang_up(stream: Stream) -> None:
    with contextlib.suppress(OSError):
        stream.shutdown(socket.SHUT_RDWR)
    stream.close()

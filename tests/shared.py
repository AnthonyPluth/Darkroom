from __future__ import annotations

import atexit
import contextlib
import dataclasses
import http.client
import os
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from email.message import Message
from pathlib import Path
from unittest import mock

from sqlalchemy import Engine, create_engine, event, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError
from sqlalchemy.orm import Session

from darkroom import config, tls
from darkroom.server import handler
from darkroom.storage import db


TEST_DATABASE_URL = "TEST_DATABASE_URL"
CREATE_TRIES = 50


def on_postgres() -> bool:
    return bool(os.environ.get(TEST_DATABASE_URL))


BLANK_DATABASE = "darkroom_test_blank"
ADMIN_ENGINES: dict[str, Engine] = {}


def admin_engine(server: str) -> Engine:
    engine = ADMIN_ENGINES.get(server)
    if engine is None:
        engine = ADMIN_ENGINES[server] = create_engine(db.normalise_url(server), isolation_level="AUTOCOMMIT")
    return engine


def url_of(server: str, name: str) -> str:
    return make_url(db.normalise_url(server)).set(database=name).render_as_string(hide_password=False)


def create_database(server: str, name: str, template: str, strategy: str = "") -> None:
    statement = f'CREATE DATABASE "{name}" TEMPLATE "{template}"{strategy}'
    for attempt in range(CREATE_TRIES):
        try:
            with admin_engine(server).connect() as connection:
                connection.exec_driver_sql(statement)
            return
        except OperationalError:
            if attempt == CREATE_TRIES - 1:
                raise
            time.sleep(0.1)


def drop_database(server: str, name: str) -> None:
    with admin_engine(server).connect() as connection:
        connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def ensure_blank_database(server: str) -> None:
    with admin_engine(server).connect() as connection:
        found = connection.execute(text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": BLANK_DATABASE}).scalar()
    if found is None:
        try:
            create_database(server, BLANK_DATABASE, "template0")
        except (OperationalError, ProgrammingError, IntegrityError):
            with admin_engine(server).connect() as connection:
                if connection.execute(text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": BLANK_DATABASE}).scalar() is None:
                    raise


def own_database_url(test: unittest.TestCase) -> str:
    server = os.environ.get(TEST_DATABASE_URL)
    if not server:
        folder = tempfile.TemporaryDirectory()
        test.addCleanup(folder.cleanup)
        return f"sqlite:///{Path(folder.name) / 'test.db'}"
    ensure_blank_database(server)
    name = f"darkroom_test_{uuid.uuid4().hex}"
    create_database(server, name, BLANK_DATABASE, " STRATEGY WAL_LOG")
    test.addCleanup(drop_database, server, name)
    return url_of(server, name)


class Scaffold(unittest.TestCase):
    def runTest(self) -> None:
        pass


KEPT = contextlib.ExitStack()
atexit.register(KEPT.close)
MIGRATED: dict[str | None, DatabaseTemplate] = {}


@dataclasses.dataclass(frozen=True)
class DatabaseTemplate:
    server: str | None
    location: str


def database_template(keep: Callable[[Callable[[], object]], object], engine: Engine) -> DatabaseTemplate:
    engine.dispose()
    server = os.environ.get(TEST_DATABASE_URL)
    if not server:
        return sqlite_template(keep, engine)
    name = f"darkroom_template_{uuid.uuid4().hex}"
    create_database(server, name, str(engine.url.database), " STRATEGY WAL_LOG")
    keep(lambda: drop_database(server, name))
    return DatabaseTemplate(server, name)


def sqlite_template(keep: Callable[[Callable[[], object]], object], engine: Engine) -> DatabaseTemplate:
    engine.dispose()
    folder = tempfile.TemporaryDirectory()
    keep(folder.cleanup)
    target = Path(folder.name) / "template.db"
    source = sqlite3.connect(engine.url.database)
    copy = sqlite3.connect(target)
    try:
        source.backup(copy)
    finally:
        copy.close()
        source.close()
    return DatabaseTemplate(None, str(target))


MIGRATED_SQLITE: list[DatabaseTemplate] = []


def migrated_data_dir(data_dir: Path) -> None:
    if not MIGRATED_SQLITE:
        folder = tempfile.TemporaryDirectory()
        engine = db.make_engine(f"sqlite:///{Path(folder.name) / 'migrating.db'}")
        try:
            db.migrate(engine)
            MIGRATED_SQLITE.append(sqlite_template(KEPT.callback, engine))
        finally:
            engine.dispose()
            folder.cleanup()
    data_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(MIGRATED_SQLITE[0].location, data_dir / "darkroom.db")


TEMPLATES: dict[object, DatabaseTemplate] = {}


def shared_database(test: unittest.TestCase, key: object, prepare: Callable[[Engine], object], migrate: bool = False) -> Engine:
    if key not in TEMPLATES:
        scaffold = Scaffold()
        try:
            engine = db.make_engine(own_database_url(scaffold))
            if migrate:
                db.migrate(engine)
            else:
                db.Base.metadata.create_all(engine)
            prepare(engine)
            TEMPLATES[key] = database_template(atexit.register, engine)
        finally:
            scaffold.doCleanups()
    return own_database_from(test, TEMPLATES[key])


def own_database_from(test: unittest.TestCase, template: DatabaseTemplate) -> Engine:
    if template.server is None:
        folder = tempfile.TemporaryDirectory()
        test.addCleanup(folder.cleanup)
        target = Path(folder.name) / "test.db"
        shutil.copyfile(template.location, target)
        url = f"sqlite:///{target}"
    else:
        name = f"darkroom_test_{uuid.uuid4().hex}"
        create_database(template.server, name, template.location, " STRATEGY WAL_LOG")
        test.addCleanup(drop_database, template.server, name)
        url = url_of(template.server, name)
    engine = db.make_engine(url)
    test.addCleanup(engine.dispose)
    return engine


PLENTY_OF_SPACE = 1000 * 10**9


def plenty_of_space(test: unittest.TestCase) -> None:
    patch = mock.patch("darkroom.storage.paths.Photos.free_bytes", return_value=PLENTY_OF_SPACE)
    patch.start()
    test.addCleanup(patch.stop)


SCHEMA_TEMPLATE = "schema"


def own_database(test: unittest.TestCase) -> Engine:
    return shared_database(test, SCHEMA_TEMPLATE, lambda engine: None)


def own_migrated_database(test: unittest.TestCase) -> Engine:
    server = os.environ.get(TEST_DATABASE_URL)
    template = MIGRATED.get(server)
    if template is None:
        scaffold = Scaffold()
        try:
            engine = db.make_engine(own_database_url(scaffold))
            db.migrate(engine)
            template = MIGRATED[server] = database_template(KEPT.callback, engine)
        finally:
            scaffold.doCleanups()
    return own_database_from(test, template)


def own_sqlite_database(test: unittest.TestCase) -> Engine:
    folder = tempfile.TemporaryDirectory()
    test.addCleanup(folder.cleanup)
    engine = db.make_engine(f"sqlite:///{Path(folder.name) / 'test.db'}")
    db.Base.metadata.create_all(engine)
    test.addCleanup(engine.dispose)
    return engine


def impatient_engine(test: unittest.TestCase, engine: Engine, seconds: float) -> Engine:
    if engine.dialect.name == "sqlite":
        other = create_engine(engine.url, connect_args={"timeout": seconds})
        event.listen(other, "connect", db.set_sqlite_pragmas)
    else:
        other = create_engine(engine.url, connect_args={"options": f"-c lock_timeout={int(seconds * 1000)}"})
        db.serialise_writes(other)
    test.addCleanup(other.dispose)
    return other


def try_elsewhere(test: unittest.TestCase, engine: Engine, work: Callable[[Session], object]) -> str:
    other = impatient_engine(test, engine, 0.1)
    try:
        with db.session(other) as opened:
            work(opened)
    except OperationalError as error:
        if not db.is_busy(error):
            raise
        return "locked"
    return "committed"


def write_elsewhere(test: unittest.TestCase, engine: Engine, statement: str, **values: object) -> str:
    return try_elsewhere(test, engine, lambda opened: opened.execute(text(statement), values))


@contextmanager
def writers_during(test: unittest.TestCase, engine: Engine, target: object, attribute: str,
                   statement: str = "UPDATE users SET last_seen = last_seen WHERE sub = ''") -> Iterator[list[str]]:
    original = getattr(target, attribute)
    seen: list[str] = []

    def watched(*args: object, **kwargs: object) -> object:
        seen.append(write_elsewhere(test, engine, statement))
        return original(*args, **kwargs)

    with mock.patch.object(target, attribute, watched):
        yield seen


@contextmanager
def another_writer_holds_the_lock(engine: Engine) -> Iterator[None]:
    if engine.dialect.name == "sqlite":
        holder = sqlite3.connect(engine.url.database, timeout=0, isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")
        try:
            yield
        finally:
            holder.execute("ROLLBACK")
            holder.close()
        return
    with engine.connect() as connection:
        connection.exec_driver_sql(f"SELECT pg_advisory_xact_lock({db.WRITE_LOCK_KEY})")
        try:
            yield
        finally:
            connection.rollback()


def counts_by_person(opened: Session) -> list[tuple[str, str, int]]:
    from sqlalchemy import func

    from darkroom.storage import models
    from darkroom.storage.models import MediaItem, Person

    phone = (MediaItem.person_id == Person.id) & (MediaItem.source == "phone") & models.known_contents() & models.on_unraid()
    query = (select(Person.slug, Person.name, func.count(MediaItem.id)).outerjoin(MediaItem, phone)
             .group_by(Person.id, Person.slug, Person.name).order_by(Person.id))
    return [(slug, name, int(count)) for slug, name, count in opened.execute(query).all()]


def add_person(opened: Session, slug: str, name: str = "") -> int:
    from darkroom.storage.models import Person

    person = Person(name=name or slug.title(), slug=slug, originals_path=f"{slug}/originals", google_only_path=f"{slug}/google-only", created=1.0)
    opened.add(person)
    opened.flush()
    return person.id


VIEWER_SECRET = "shared-viewer-secret-canary-0123456789abcdef"


def no_managed_reads(person: object) -> object:
    raise AssertionError("this test places no Pixel copy from Immich")


def every_pixel(opened: Session) -> frozenset[int]:
    from darkroom.storage.models import Pixel

    return frozenset(opened.scalars(select(Pixel.id)))


def settings_from(browser_token: str = "", viewer_secret: str = "", **values: str) -> config.Settings:
    with mock.patch.dict(os.environ, values, clear=True):
        loaded = config.load()
    handed = {"browser_token": browser_token} if browser_token else {}
    handed |= {"viewer_secret": viewer_secret} if viewer_secret else {}
    return dataclasses.replace(loaded, **handed) if handed else loaded


class NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch(base: str, method: str, path: str, headers: dict[str, str] | None = None, body: bytes | None = None) -> tuple[int, Message, bytes]:
    request = urllib.request.Request(base + path, data=body, headers=headers or {}, method=method)
    opener = urllib.request.build_opener(NoRedirects())
    try:
        with opener.open(request, timeout=10) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as error:
        with error:
            return error.code, error.headers, error.read()


WORKER_SOCKETS: dict[str, Path] = {}


class OnSocket(http.client.HTTPConnection):
    def __init__(self, socket_path: Path) -> None:
        super().__init__("localhost", timeout=10)
        self.socket_path = socket_path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(self.socket_path))


def worker_socket_of(base: str) -> Path:
    return WORKER_SOCKETS[base]


def worker_fetch(base: str, method: str, path: str, headers: dict[str, str] | None = None, body: bytes | None = None) -> tuple[int, Message, bytes]:
    connection = OnSocket(worker_socket_of(base))
    try:
        connection.request(method, path, body=body, headers=headers or {})
        reply = connection.getresponse()
        return reply.status, reply.headers, reply.read()
    finally:
        connection.close()


def serve_in_thread(test: unittest.TestCase, server: handler.ThreadingHTTPServer | handler.WorkerSocketServer) -> None:
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.005}, daemon=True)
    thread.start()

    def stop() -> None:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    test.addCleanup(stop)


def start_server(test: unittest.TestCase, settings: config.Settings, engine: Engine | None = None, wake: Callable[[str], None] | None = None,
                 backfill: Callable[[Collection[int], Collection[int]], None] | None = None) -> tuple[str, config.Settings]:
    engine = engine or own_database(test)
    server = handler.make_server(settings, host="127.0.0.1", port=0, engine=engine, wake=wake, backfill=backfill)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    bound = dataclasses.replace(settings, public_url=settings.public_url or base)
    server.RequestHandlerClass.settings = bound
    serve_in_thread(test, server)
    folder = tempfile.TemporaryDirectory()
    test.addCleanup(folder.cleanup)
    socket_path = Path(folder.name) / config.WORKER_SOCKET.name
    with mock.patch.object(tls, "SOCKET_FOLDER", Path(folder.name)):
        worker = handler.make_worker_server(bound, socket_path, engine)
    serve_in_thread(test, worker)
    WORKER_SOCKETS[base] = socket_path
    return base, bound


def cookies_set(headers: Message) -> dict[str, str]:
    found = {}
    for line in headers.get_all("Set-Cookie") or []:
        name, _, value = line.split(";")[0].partition("=")
        found[name.strip()] = value
    return found


def bound_share(engine: Engine, root: Path, token: str = "a" * 32) -> None:
    from darkroom.storage import share, stored_settings

    with db.session(engine) as opened:
        stored_settings.record_share(opened, token, 1.0)
    share.write_sentinel(root, share.sentinel_content(token))


def private_socket_folder(test: unittest.TestCase) -> Path:
    folder = tempfile.TemporaryDirectory()
    test.addCleanup(folder.cleanup)
    path = Path(folder.name)
    patched = mock.patch.object(tls, "SOCKET_FOLDER", path)
    patched.start()
    test.addCleanup(patched.stop)
    return path

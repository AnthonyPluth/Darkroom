from __future__ import annotations

import atexit
import base64
import binascii
import contextlib
import hashlib
import json
import os
import re
import secrets
import select
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterable, Mapping
from pathlib import Path

from darkroom.storage import paths
from darkroom.storage.paths import pinned_fds

BATCH = 100
TIMEOUT = 300
FILE_TIMEOUT = 60
PREVIEW_TIMEOUT = 30
PREVIEW_TAGS = ("PreviewImage", "ThumbnailImage", "CoverArt")
EMBEDDED_VIDEO_TAGS = ("EmbeddedVideo", "EmbeddedVideoFile", "MotionPhotoVideo")
EMBEDDED_VIDEO_TIMEOUT = 120
IMAGE_MAGIC = (b"\xff\xd8\xff", b"\x89PNG")
XMP_TAG = re.compile(r"^XMP-[A-Za-z]+:[A-Za-z]+$")
WORKERS = 4
STOP_SECONDS = 2.0
CHUNK = 65536
POLL_SECONDS = 0.02
STAY_OPEN_OPTIONS = re.compile(r"^(?:execute\d*|stay_open|@|common_args|config|k|pause|echo\d*)$", re.IGNORECASE)
ARGFILE_TIDY = (re.compile(r"^(-[-:\w]+#?)\s*([-+<]?=) ?", re.ASCII), re.compile(r"^(-[-:\w]+#?)\s*([-+<]?=) ?"))
DESCRIPTOR_PATHS = ("/proc/", "/dev/fd")
READY_TAIL = re.compile(rb"\{ready\d*\}\n\Z")


class Missing(RuntimeError):
    pass


class Unreadable(RuntimeError):
    pass


class TimedOut(Unreadable):
    pass


class WriteFailed(RuntimeError):
    pass


def executable() -> str:
    path = shutil.which("exiftool")
    if path is None:
        raise Missing("exiftool is not installed; install it (libimage-exiftool-perl) and try again")
    return path


def run(command: list[str], timeout: float = TIMEOUT, keep: tuple[int, ...] = ()) -> subprocess.CompletedProcess[str]:
    done = run_binary(command, timeout, keep)
    return subprocess.CompletedProcess(command, done.returncode, done.stdout.decode(errors="replace"), done.stderr.decode(errors="replace"))


def run_binary(command: list[str], timeout: float = TIMEOUT, keep: tuple[int, ...] = ()) -> subprocess.CompletedProcess[bytes]:
    if not keep and stays_open(command):
        answered = POOL.run(command, timeout)
        if answered is not None:
            return answered
    return run_process(command, timeout, keep)


def run_process(command: list[str], timeout: float, keep: tuple[int, ...]) -> subprocess.CompletedProcess[bytes]:
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=out, stderr=err, pass_fds=keep)
        try:
            if not exited(process, timeout):
                raise subprocess.TimeoutExpired(command, timeout)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
        out.seek(0)
        err.seek(0)
        return subprocess.CompletedProcess(command, process.returncode, out.read(), err.read())


def exited(process: subprocess.Popen[bytes], timeout: float) -> bool:
    try:
        handle = os.pidfd_open(process.pid)
    except (AttributeError, OSError):
        return polled(process, timeout)
    try:
        waiting = select.poll()
        waiting.register(handle, select.POLLIN)
        waiting.poll(max(timeout, 0) * 1000)
    finally:
        os.close(handle)
    return process.poll() is not None


def polled(process: subprocess.Popen[bytes], timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while process.poll() is None:
        if time.monotonic() > deadline:
            return False
        select.select([], [], [], POLL_SECONDS)
    return True


def readable(fd: int) -> bool:
    waiting = select.poll()
    waiting.register(fd, select.POLLIN)
    return bool(waiting.poll(0))


def stays_open(command: list[str]) -> bool:
    return bool(command) and Path(command[0]).name == "exiftool" and all(map(argfile_safe, command[1:]))


def argfile_safe(argument: str) -> bool:
    if not argument or argument.startswith("#") or argument[0].isspace() or any(char in argument for char in "\n\r\x00"):
        return False
    if argument == "-" or argument.endswith("=-") or any(part in argument for part in DESCRIPTOR_PATHS):
        return False
    if argument[0] in "-−" and STAY_OPEN_OPTIONS.match(argument[1:]):
        return False
    return all(tidy.sub(r"\1\2", argument, count=1) == argument for tidy in ARGFILE_TIDY)


class Worker:
    def __init__(self, program: str) -> None:
        self.program = program
        self.folder = os.getcwd()
        self.process = subprocess.Popen([program, "-stay_open", "True", "-@", "-"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.environment = dict(os.environ)
        self.streams = (self.process.stdin, self.process.stdout, self.process.stderr)
        for stream in self.streams:
            if stream is not None:
                os.set_blocking(stream.fileno(), False)

    def fits(self, program: str) -> bool:
        try:
            folder = os.getcwd()
        except OSError:
            return False
        return self.process.poll() is None and program == self.program and folder == self.folder and dict(os.environ) == self.environment

    def ask(self, command: list[str], timeout: float) -> subprocess.CompletedProcess[bytes] | None:
        stdin, stdout, stderr = (stream.fileno() for stream in self.streams if stream is not None)
        ident, token = secrets.randbelow(10 ** 9) + 1, secrets.token_hex(8)
        ready = b"{ready%d}\n" % ident
        trailer = b"{darkroom " + token.encode() + b" "
        finished = re.compile(re.escape(trailer) + rb"(-?\d+)\}\n\Z")
        pending = b"".join(os.fsencode(line) + b"\n" for line in [*command[1:], "-echo4", f"{{darkroom {token} ${{status}}}}", f"-execute{ident}"])
        out, err = bytearray(), bytearray()
        deadline = time.monotonic() + timeout
        waiting = select.poll()
        waiting.register(stdout, select.POLLIN)
        waiting.register(stderr, select.POLLIN)
        waiting.register(stdin, select.POLLOUT)
        scanned = 0
        while True:
            if out.endswith(ready):
                status = finished.search(err)
                if status is not None:
                    return subprocess.CompletedProcess(command, int(status.group(1)), bytes(out[:-len(ready)]), bytes(err[:status.start()]))
                begun = err.find(trailer)
                if begun >= 0 and b"\n" in err[begun:]:
                    return None
                if begun < 0 and not any(err.endswith(trailer[:size]) for size in range(1, len(trailer))) and not readable(stderr):
                    return None
            elif READY_TAIL.search(out[-len(ready) - 16:]) or out.find(ready, scanned) >= 0:
                return None
            scanned = max(0, len(out) - len(ready))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(command, timeout)
            for fd, events in waiting.poll(remaining * 1000):
                if fd == stdin:
                    if events & (select.POLLERR | select.POLLHUP | select.POLLNVAL):
                        return None
                    try:
                        pending = pending[os.write(stdin, pending):]
                    except BlockingIOError:
                        continue
                    except OSError:
                        return None
                    if not pending:
                        waiting.unregister(stdin)
                    continue
                try:
                    chunk = os.read(fd, CHUNK)
                except BlockingIOError:
                    continue
                except OSError:
                    return None
                if not chunk:
                    return None
                (out if fd == stdout else err).extend(chunk)

    def stop(self) -> None:
        stdin = self.process.stdin
        if self.process.poll() is None and stdin is not None:
            with contextlib.suppress(OSError):
                os.write(stdin.fileno(), b"-stay_open\nFalse\n")
        if self.process.poll() is None and not exited(self.process, STOP_SECONDS):
            self.kill()
        self.close()

    def kill(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()
        self.close()

    def close(self) -> None:
        for stream in self.streams:
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()


class Pool:
    def __init__(self, size: int) -> None:
        self.size, self.lock, self.busy = size, threading.Lock(), 0
        self.idle: list[Worker] = []

    def run(self, command: list[str], timeout: float) -> subprocess.CompletedProcess[bytes] | None:
        worker = self.take(command[0])
        if worker is None:
            return None
        answered = None
        try:
            answered = worker.ask(command, timeout)
            return answered
        finally:
            self.give(worker, answered is not None)

    def take(self, program: str) -> Worker | None:
        stale: list[Worker] = []
        found = None
        with self.lock:
            while self.idle and found is None:
                candidate = self.idle.pop()
                if candidate.fits(program):
                    found = candidate
                else:
                    stale.append(candidate)
            full = found is None and self.busy >= self.size
            if not full:
                self.busy += 1
        for worker in stale:
            worker.kill()
        if found is not None or full:
            return found
        try:
            return Worker(program)
        except OSError:
            with self.lock:
                self.busy -= 1
            return None

    def give(self, worker: Worker, healthy: bool) -> None:
        with self.lock:
            self.busy -= 1
            if healthy:
                self.idle.append(worker)
        if not healthy:
            worker.kill()

    def stop(self) -> None:
        with self.lock:
            idle, self.idle = self.idle, []
        for worker in idle:
            worker.stop()


POOL = Pool(WORKERS)


def stop_workers() -> None:
    POOL.stop()


def fresh_pool_after_fork() -> None:
    global POOL
    POOL = Pool(WORKERS)


atexit.register(stop_workers)
os.register_at_fork(after_in_child=fresh_pool_after_fork)


def version() -> str:
    command = [executable(), "-ver"]
    done = run(command, 30)
    if done.returncode != 0:
        raise subprocess.CalledProcessError(done.returncode, command, done.stdout, done.stderr)
    return done.stdout.strip()


def batches(paths: list[Path]) -> Iterable[list[Path]]:
    for start in range(0, len(paths), BATCH):
        yield paths[start:start + BATCH]


def read(paths: list[Path]) -> dict[Path, dict[str, object]]:
    found: dict[Path, dict[str, object]] = {}
    program = executable()
    for group in batches(paths):
        try:
            done = run([program, "-j", "-n", "-G1", "-api", "largefilesupport=1", "-fast2", *map(str, group)], min(TIMEOUT, FILE_TIMEOUT * len(group)), pinned_fds(group))
        except subprocess.TimeoutExpired as error:
            raise TimedOut("exiftool took too long to read the files") from error
        if not done.stdout.strip():
            if done.returncode != 0:
                raise Unreadable(done.stderr.strip().splitlines()[-1] if done.stderr.strip() else "exiftool failed")
            continue
        try:
            entries = json.loads(done.stdout)
        except ValueError as error:
            raise Unreadable("exiftool wrote output that is not JSON") from error
        if not isinstance(entries, list):
            raise Unreadable("exiftool wrote output that is not a list")
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("SourceFile"), str):
                found[Path(entry["SourceFile"])] = entry
    return found


def embedded_preview(path: Path) -> bytes | None:
    program = executable()
    try:
        done = run_binary([program, "-j", "-b", *(f"-{name}" for name in PREVIEW_TAGS), "-api", "largefilesupport=1", str(path)], PREVIEW_TIMEOUT, pinned_fds([path]))
    except subprocess.TimeoutExpired as error:
        raise Unreadable("exiftool took too long to read the preview") from error
    if done.returncode != 0:
        return None
    try:
        entries = json.loads(done.stdout)
    except ValueError:
        return None
    entry = entries[0] if isinstance(entries, list) and entries and isinstance(entries[0], dict) else {}
    for name in PREVIEW_TAGS:
        data = binary_value(entry.get(name))
        if data is not None and data.startswith(IMAGE_MAGIC):
            return data
    return None


def embedded_video(path: Path) -> tuple[str, int] | None:
    program = executable()
    try:
        done = run_binary([program, "-j", "-b", "-ee", *(f"-{name}" for name in EMBEDDED_VIDEO_TAGS), "-api", "largefilesupport=1", str(path)],
                          EMBEDDED_VIDEO_TIMEOUT, pinned_fds([path]))
    except subprocess.TimeoutExpired as error:
        raise TimedOut("exiftool took too long to read the embedded video") from error
    if done.returncode != 0:
        raise Unreadable("exiftool could not read the embedded video")
    try:
        entries = json.loads(done.stdout)
    except ValueError as error:
        raise Unreadable("exiftool wrote output that is not JSON") from error
    entry = entries[0] if isinstance(entries, list) and len(entries) == 1 and isinstance(entries[0], dict) else None
    if entry is None:
        raise Unreadable("exiftool wrote output that is not one file")
    found = {(hashlib.sha1(data, usedforsecurity=False).hexdigest(), len(data))  # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
             for name in EMBEDDED_VIDEO_TAGS if (data := binary_value(entry.get(name)))}
    return found.pop() if len(found) == 1 else None


def binary_value(value: object) -> bytes | None:
    if not isinstance(value, str) or not value.startswith("base64:"):
        return None
    try:
        return base64.b64decode(value.removeprefix("base64:"), validate=True)
    except (binascii.Error, ValueError):
        return None


def write_xmp(sidecar_path: Path, fields: Mapping[str, str]) -> bool:
    paths.checked_sidecar(sidecar_path)
    if not fields:
        return False
    for name, value in fields.items():
        if not XMP_TAG.match(name) or not value or "\x00" in value:
            raise WriteFailed("only XMP tags with a value are written to a sidecar")
    program = executable()

    def render(temp: Path, source: Path | None) -> None:
        assignments = [f"-{name}={value}" for name, value in sorted(fields.items())]
        sources = [] if source is None else [str(source)]
        done = run([program, "-q", "-n", "-o", str(temp), *assignments, *sources])
        if done.returncode != 0:
            raise WriteFailed("exiftool could not write the sidecar")

    paths.write_sidecar(sidecar_path, render)
    return True

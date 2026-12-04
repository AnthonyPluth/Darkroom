from __future__ import annotations

import argparse
import contextlib
import ctypes
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from typing import Any, NamedTuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "artifacts", "verify")
IMAGES = os.path.join(ROOT, "docs", "screenshots")
MAX_JOBS = 4
JOBS_ENV = "VERIFY_JOBS"
FROZEN_NOW = "2026-06-15 12:00:00"
FROZEN_NOW_ISO = "2026-06-15T12:00:00Z"
FAKETIME_LIBRARIES = (
    "/usr/lib/x86_64-linux-gnu/faketime/libfaketime.so.1",
    "/usr/lib/aarch64-linux-gnu/faketime/libfaketime.so.1",
    "/usr/lib/faketime/libfaketime.so.1",
    "/usr/local/lib/faketime/libfaketime.so.1",
)
FAKETIME_INSTALL = "sudo apt-get install libfaketime"
KEPT_ENV = frozenset({"PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "TMPDIR", "LANG", "LANGUAGE", "TZDIR", "VIRTUAL_ENV", "LD_LIBRARY_PATH",
                      "NODE_PATH", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "SSL_CERT_DIR", "CI"})
KEPT_ENV_PREFIXES = ("LC_", "PYTHON", "PLAYWRIGHT_", "XDG_", "FONTCONFIG_")
DEMO_SECRET = "demo-secret-key-not-real"
NO_OUTSIDE = "http://127.0.0.1:9"
LOOPBACK_ONLY = "127.0.0.1,localhost"
DEMO_SESSION_FILE = "demo-session.json"
SETUP_PAGE = "setup"
SETUP_SERVERS = 2
BUSY = 1.5
PR_SET_PDEATHSIG = 1


class Instance(NamedTuple):
    root: str
    url: str
    server: subprocess.Popen[bytes]
    log: str


def data_dir(root: str) -> str:
    return os.path.join(root, "data")


def photos_root(root: str) -> str:
    return os.path.join(root, "photos")


def clean_env(root: str, base: dict[str, str] | None = None, port: int | None = None) -> dict[str, str]:
    env = {k: v for k, v in (os.environ if base is None else base).items() if k in KEPT_ENV or k.startswith(KEPT_ENV_PREFIXES)}
    public = f"http://127.0.0.1:{port}" if port else "http://127.0.0.1"
    env.update(DARKROOM_DEMO="1", DARKROOM_HOST="127.0.0.1", DARKROOM_DATA_DIR=data_dir(root), DARKROOM_PHOTOS_ROOT=photos_root(root),
               DARKROOM_PUBLIC_URL=public, DARKROOM_SECRET_KEY=DEMO_SECRET, PYTHONUNBUFFERED="1",
               HTTP_PROXY=NO_OUTSIDE, HTTPS_PROXY=NO_OUTSIDE, http_proxy=NO_OUTSIDE, https_proxy=NO_OUTSIDE, NO_PROXY=LOOPBACK_ONLY, no_proxy=LOOPBACK_ONLY)
    if port:
        env["DARKROOM_PORT"] = str(port)
    return env


def wizard_env(root: str, port: int) -> dict[str, str]:
    env = clean_env(root, port=port)
    for name in ("DARKROOM_DEMO", "DARKROOM_PUBLIC_URL"):
        env.pop(name)
    env["DARKROOM_WIZARD"] = "1"
    return env


def wants_setup(pages: list[str], flows: list[str]) -> bool:
    return not flows and (not pages or any(page == SETUP_PAGE or page.startswith(SETUP_PAGE + "-") for page in pages))


def find_faketime(candidates: tuple[str, ...] = FAKETIME_LIBRARIES) -> str | None:
    return next((c for c in candidates if os.path.isfile(c)), None)


def frozen_env(env: dict[str, str], library: str) -> dict[str, str]:
    return {**env, "LD_PRELOAD": library, "FAKETIME": FROZEN_NOW, "FAKETIME_DONT_FAKE_MONOTONIC": "1", "TZ": "UTC"}


def missing_faketime_message() -> str:
    return (f"verify: libfaketime isn't installed, and verify needs it to freeze the clock so a screenshot changes only when the UI or its data does. "
            f"Install it with: {FAKETIME_INSTALL} (Debian and Ubuntu; verify runs on Linux, as macOS doesn't support LD_PRELOAD)")


def demo_command(root: str) -> list[str]:
    return [sys.executable, os.path.join(ROOT, "run.py"), "demo", "--data", root]


def server_command() -> list[str]:
    return [sys.executable, "-m", "tools.demo_syncthing"]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_ready(url: str, server: subprocess.Popen[bytes], timeout: float = 60) -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if server.poll() is not None:
            raise RuntimeError(f"the server exited with code {server.returncode} before it was ready")
        try:
            with opener.open(url + "/healthz", timeout=2):
                return
        except (urllib.error.URLError, OSError):
            time.sleep(0.2)
    raise RuntimeError(f"the server wasn't answering at {url} after {timeout:.0f} seconds")


def wait_ticked(log: str, server: subprocess.Popen[bytes], timeout: float = 120) -> None:
    end = time.monotonic() + timeout
    while True:
        if server.poll() is not None:
            raise RuntimeError(f"the server exited with code {server.returncode} before its first import tick finished")
        try:
            with open(log) as f:
                if '"import tick finished"' in f.read():
                    return
        except OSError:
            pass
        if time.monotonic() >= end:
            raise RuntimeError(f"the server's first import tick hadn't finished after {timeout:.0f} seconds")
        time.sleep(0.2)


def log_tail(path: str) -> str:
    try:
        with open(path) as f:
            return f.read()[-2000:]
    except OSError:
        return ""


def import_command(root: str) -> list[str]:
    return [sys.executable, "-m", "tools.demo_import", "--data", root]


def seed_demo(root: str, library: str, with_import: bool = False) -> subprocess.CompletedProcess[str]:
    env = frozen_env(clean_env(root), library)
    seeded = subprocess.run(demo_command(root), env=env, cwd=ROOT, capture_output=True, text=True)
    if seeded.returncode or not with_import:
        return seeded
    imported = subprocess.run(import_command(root), env=env, cwd=ROOT, capture_output=True, text=True)
    return subprocess.CompletedProcess(imported.args, imported.returncode, seeded.stdout + imported.stdout, seeded.stderr + imported.stderr)


def die_with_parent(parent: int | None = None, sig: int = signal.SIGTERM) -> None:
    with contextlib.suppress(OSError, AttributeError):
        ctypes.CDLL(None, use_errno=True).prctl(PR_SET_PDEATHSIG, int(sig))
    if parent is not None and os.getppid() != parent:
        os.kill(os.getpid(), sig)


def seed(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="python tools/verify.py seed")
    p.add_argument("--data", required=True)
    p.add_argument("--with-import", action="store_true", help="also import a made-up Takeout export against a fake Immich")
    a = p.parse_args(argv)
    library = find_faketime()
    if not library:
        print(missing_faketime_message(), file=sys.stderr)
        return 2
    try:
        os.makedirs(a.data)
    except OSError as e:
        print(f"verify: couldn't make {a.data} for the demo data: {e.strerror or e}", file=sys.stderr)
        return 2
    done = seed_demo(a.data, library, a.with_import)
    if done.returncode:
        shutil.rmtree(a.data, ignore_errors=True)
        print(f"verify: couldn't fill the demo database:\n{done.stdout}{done.stderr}", file=sys.stderr)
        return 2
    print(f"verify: demo data seeded in {a.data}; the demo member's session cookie is in {os.path.join(data_dir(a.data), DEMO_SESSION_FILE)}")
    return 0


def serve(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="python tools/verify.py serve")
    p.add_argument("--parent", type=int, required=True)
    p.add_argument("--seed", required=True)
    p.add_argument("--data", required=True)
    p.add_argument("--port", type=int, required=True)
    a = p.parse_args(argv)
    die_with_parent(a.parent)
    library = find_faketime()
    if not library:
        print(missing_faketime_message(), file=sys.stderr)
        return 2
    made = not os.path.lexists(a.data)
    try:
        shutil.copytree(a.seed, a.data)
    except OSError as e:
        if made:
            shutil.rmtree(a.data, ignore_errors=True)
        print(f"verify: couldn't copy the demo data into {a.data}: {e.strerror or e}", file=sys.stderr)
        return 2
    try:
        with os.fdopen(os.open(os.path.join(a.data, "server.log"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as log:
            server = subprocess.Popen(server_command(), cwd=ROOT, env=frozen_env(clean_env(a.data, port=a.port), library), stdout=log, stderr=subprocess.STDOUT)

            def ended(signum: int, _frame: object) -> None:
                server.terminate()
            signal.signal(signal.SIGTERM, ended)
            signal.signal(signal.SIGINT, ended)
            code = server.wait()
            return 128 - code if code < 0 else code
    except OSError as e:
        print(f"verify: couldn't start the demo server: {e.strerror or e}", file=sys.stderr)
        return 2
    finally:
        if made:
            shutil.rmtree(a.data, ignore_errors=True)


def cpu_count() -> int:
    return os.process_cpu_count() or 1


def busy_now() -> float:
    return os.getloadavg()[0] / cpu_count()


def default_jobs(cpus: int | None = None) -> int:
    return max(1, min(MAX_JOBS, cpu_count() if cpus is None else cpus))


def resolve_jobs(flag: int | None, env: Mapping[str, str] | None = None, cpus: int | None = None) -> int:
    given = os.environ if env is None else env
    if flag is None and not given.get(JOBS_ENV, "").strip():
        return default_jobs(cpus)
    text = str(flag) if flag is not None else given[JOBS_ENV].strip()
    try:
        jobs = int(text)
    except ValueError:
        jobs = 0
    if jobs < 1:
        raise ValueError(f"{'--jobs' if flag is not None else JOBS_ENV} must be a whole number of 1 or more, not {text!r}")
    return jobs


def node_command(node: str, frontend: str, urls: list[str], session: str, pages: list[str], flows: list[str], setup: list[str] | None = None, sign_in: str = "",
                 immich: str = "") -> list[str]:
    command = [node, os.path.join(frontend, "verify", "verify.mjs")]
    for url in urls:
        command += ["--url", url]
    for url in setup or []:
        command += ["--setup", url]
    if sign_in:
        command += ["--sign-in", sign_in]
    if immich:
        command += ["--immich", immich]
    for flow in flows:
        command += ["--flow", flow]
    return [*command, "--session", session, "--out", OUT, "--images", IMAGES, "--now", FROZEN_NOW_ISO, *pages]


def stop_instances(instances: list[Instance]) -> None:
    for instance in instances:
        instance.server.terminate()
    for instance in instances:
        try:
            instance.server.wait(10)
        except subprocess.TimeoutExpired:
            instance.server.kill()


def start_instances(root: str, jobs: int, library: str) -> list[Instance]:
    folders = [os.path.join(root, f"instance-{i + 1}") for i in range(jobs)]
    os.mkdir(folders[0])
    seeded = seed_demo(folders[0], library, with_import=True)
    if seeded.returncode:
        raise RuntimeError(f"couldn't fill the demo database:\n{seeded.stdout}{seeded.stderr}")
    for folder in folders[1:]:
        shutil.copytree(folders[0], folder)
    started: list[Instance] = []
    try:
        for folder in folders:
            port = free_port()
            log = os.path.join(folder, "server.log")
            with open(log, "w") as out:
                server = subprocess.Popen(server_command(), env=frozen_env(clean_env(folder, port=port), library), cwd=ROOT, stdout=out, stderr=subprocess.STDOUT)
            started.append(Instance(folder, f"http://127.0.0.1:{port}", server, log))
        for instance in started:
            try:
                wait_ready(instance.url, instance.server)
                wait_ticked(instance.log, instance.server)
            except RuntimeError as e:
                raise RuntimeError(f"{e}\n{log_tail(instance.log)}") from e
    except BaseException:
        stop_instances(started)
        raise
    return started


def start_sign_in(root: str, library: str) -> tuple[subprocess.Popen[str], str, str]:
    provider = subprocess.Popen([sys.executable, "-m", "tools.verify_sign_in"], cwd=ROOT, env=frozen_env(clean_env(root), library), stdout=subprocess.PIPE, text=True)
    line = provider.stdout.readline().split() if provider.stdout else []
    if len(line) < 3:
        provider.terminate()
        raise RuntimeError("the made-up sign-in provider for the setup pages didn't start")
    return provider, line[0], line[2]


def start_wizards(root: str, library: str) -> list[Instance]:
    started: list[Instance] = []
    try:
        for i in range(SETUP_SERVERS):
            folder = os.path.join(root, f"setup-{i + 1}")
            os.makedirs(data_dir(folder))
            os.makedirs(photos_root(folder))
            port = free_port()
            log = os.path.join(folder, "server.log")
            with open(log, "w") as out:
                server = subprocess.Popen(server_command(), env=frozen_env(wizard_env(folder, port), library), cwd=ROOT, stdout=out, stderr=subprocess.STDOUT)
            started.append(Instance(folder, f"http://127.0.0.1:{port}", server, log))
        for instance in started:
            try:
                wait_ready(instance.url, instance.server)
            except RuntimeError as e:
                raise RuntimeError(f"{e}\n{log_tail(instance.log)}") from e
    except BaseException:
        stop_instances(started)
        raise
    return started


def run(pages: list[str], jobs: int | None = None, flows: list[str] | None = None) -> int:
    frontend = os.path.join(ROOT, "frontend")
    if not os.path.isdir(os.path.join(frontend, "node_modules", "@playwright")):
        print("verify: the web app's packages aren't installed. Run: cd frontend && npm ci", file=sys.stderr)
        return 2
    if not os.path.isfile(os.path.join(ROOT, "darkroom", "static", "app", "index.html")):
        print("verify: the web app isn't built. Run: cd frontend && npm run build (make verify does it)", file=sys.stderr)
        return 2
    node = shutil.which("node")
    if not node:
        print("verify: Node isn't installed (the web app needs it too).", file=sys.stderr)
        return 2
    library = find_faketime()
    if not library:
        print(missing_faketime_message(), file=sys.stderr)
        return 2
    try:
        count = resolve_jobs(jobs)
    except ValueError as e:
        print(f"verify: {e}", file=sys.stderr)
        return 2
    root = tempfile.mkdtemp(prefix="darkroom-verify-")
    instances: list[Instance] = []
    wizards: list[Instance] = []
    provider: subprocess.Popen[str] | None = None
    sign_in = immich = ""
    try:
        try:
            instances = start_instances(root, count, library)
            if wants_setup(pages, flows or []):
                provider, sign_in, immich = start_sign_in(root, library)
                wizards = start_wizards(root, library)
        except RuntimeError as e:
            print(f"verify: {e}", file=sys.stderr)
            return 2
        urls = [i.url for i in instances]
        print(f"verify: demo data served at {', '.join(urls)}" + (f" ({count} servers, each with its own copy of the data)" if count > 1 else ""))
        session = os.path.join(data_dir(instances[0].root), DEMO_SESSION_FILE)
        command = node_command(node, frontend, urls, session, pages, flows or [], [w.url for w in wizards], sign_in, immich)
        code = subprocess.run(command, cwd=frontend, env=clean_env(instances[0].root)).returncode
        for instance in [*instances, *wizards]:
            if instance.server.poll() is not None:
                print(f"verify: the server at {instance.url} exited with code {instance.server.returncode}\n{log_tail(instance.log)}", file=sys.stderr)
                code = code or 1
        return code
    finally:
        stop_instances([*instances, *wizards])
        if provider is not None:
            provider.terminate()
            provider.wait(10)
        shutil.rmtree(root, ignore_errors=True)


def is_verify(argv: list[str]) -> bool:
    names = [os.path.basename(a) for a in argv]
    return "verify.mjs" in names or ("verify.py" in names and "run" in argv)


def verify_running(proc: str = "/proc") -> str | None:
    try:
        pids = sorted(int(n) for n in os.listdir(proc) if n.isdigit())
    except OSError:
        return None
    for pid in pids:
        try:
            with open(f"{proc}/{pid}/cmdline", "rb") as f:
                argv = f.read().decode(errors="replace").split("\0")
        except OSError:
            continue
        if pid != os.getpid() and is_verify(argv):
            return f"pid {pid}: {' '.join(argv).strip()[:120]}"
    return None


def status() -> dict[str, Any]:
    ratio = busy_now()
    return {"libfaketime": find_faketime(), "libfaketime_install": FAKETIME_INSTALL, "exiftool": shutil.which("exiftool"),
            "frozen_now": FROZEN_NOW, "frozen_now_iso": FROZEN_NOW_ISO, "cpus": cpu_count(), "busy_per_cpu": round(ratio, 2), "busy_limit": BUSY,
            "busy": ratio > BUSY, "verify_running": verify_running()}


def run_command(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="python tools/verify.py run")
    p.add_argument("pages", nargs="*", help="the pages to visit (default all)")
    p.add_argument("--jobs", "-j", type=int, help="how many servers and browsers to run at once (default VERIFY_JOBS, else the CPU count, at most 4)")
    p.add_argument("--flow", action="append", default=[], help="run only this scripted flow (repeat for more), with no page visits")
    a = p.parse_args(argv)
    return run(a.pages, a.jobs, a.flow)


def main(argv: list[str]) -> int:
    if argv[:1] == ["serve"]:
        return serve(argv[1:])
    if argv[:1] == ["seed"]:
        return seed(argv[1:])
    if argv[:1] == ["run"]:
        return run_command(argv[1:])
    if argv[:1] == ["status"]:
        print(json.dumps(status()))
        return 0
    print("usage: python tools/verify.py run [PAGE...] (make verify), seed --data D [--with-import] (D must not exist yet), serve --parent PID --seed S --data D --port P, or status", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

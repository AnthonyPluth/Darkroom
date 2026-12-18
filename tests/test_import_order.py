import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from tests.shared import on_postgres

ROOT = Path(__file__).resolve().parent.parent
PROJECT = ("darkroom", "darkroom_browser", "darkroom_init", "tests", "tools")

SCOUT = """
import json, os, sys
root, project, names = os.path.realpath(sys.argv[1]), tuple(sys.argv[2].split(",")), sys.argv[3:]
for name in names:
    try:
        __import__(name)
    except BaseException:
        pass
def outside_the_project(module):
    location = getattr(module, "__file__", None)
    if not location:
        return True
    path = os.path.realpath(location)
    return "site-packages" in path.split(os.sep) or not path.startswith(root + os.sep)
found = [name for name, module in list(sys.modules.items())
         if name != "__main__" and name.split(".")[0] not in project and outside_the_project(module)]
sys.stdout.write(json.dumps(found))
"""

CHILD = """
import importlib, json, os, sys, tempfile, traceback
import sqlalchemy, sqlalchemy.orm, alembic
project = tuple(sys.argv[1].split(","))
for name in json.loads(sys.argv[2]):
    try:
        importlib.import_module(name)
    except BaseException:
        pass
early = sorted(name for name in sys.modules if name.split(".")[0] in project)
if early:
    sys.stdout.write("project modules imported before the forks: " + ", ".join(early))
    sys.exit(1)
failed = []
names = sys.argv[3:]
reports = tempfile.mkdtemp()
running = {}
def collect():
    pid, _ = os.wait()
    name, path = running.pop(pid)
    with open(path, "rb") as kept:
        report = kept.read().decode()
    os.unlink(path)
    if report:
        failed.append(name + "\\n" + report)
for index, name in enumerate(names):
    if len(running) == 4:
        collect()
    path = os.path.join(reports, str(index))
    open(path, "wb").close()
    pid = os.fork()
    if pid == 0:
        code = 0
        try:
            __import__(name)
        except BaseException:
            with open(path, "wb") as kept:
                kept.write(traceback.format_exc().encode())
            code = 1
        os._exit(code)
    running[pid] = (name, path)
while running:
    collect()
os.rmdir(reports)
failed.sort()
sys.stdout.write("\\n".join(failed))
sys.exit(1 if failed else 0)
"""


def modules_under(package: str) -> list[str]:
    names = []
    for path in sorted((ROOT / package).rglob("*.py")):
        parts = list(path.relative_to(ROOT).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        if parts and parts != ["darkroom", "storage", "migrations", "env"]:
            names.append(".".join(parts))
    return names


def run_child(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-c", *arguments], cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT)}, capture_output=True, text=True, timeout=600)


class ImportOrder(unittest.TestCase):
    preload: list[str] = []

    @classmethod
    def setUpClass(cls) -> None:
        if on_postgres():
            return
        scouted = run_child(SCOUT, str(ROOT), ",".join(PROJECT), *modules_under("darkroom"), *modules_under("tests"))
        if scouted.returncode != 0:
            raise AssertionError("the scout that lists the modules to preload failed:\n" + scouted.stdout + scouted.stderr)
        cls.preload = json.loads(scouted.stdout)

    def import_each_alone(self, package: str) -> None:
        self.assertEqual([name for name in self.preload if name.split(".")[0] in PROJECT], [])
        done = run_child(CHILD, ",".join(PROJECT), json.dumps(self.preload), *modules_under(package))
        self.assertEqual(done.returncode, 0, "modules that fail to import first in a fresh interpreter:\n" + done.stdout + done.stderr)

    @unittest.skipIf(on_postgres(), "imports need no database, so the SQLite run covers them")
    def test_every_darkroom_module_imports_alone(self) -> None:
        self.import_each_alone("darkroom")

    @unittest.skipIf(on_postgres(), "imports need no database, so the SQLite run covers them")
    def test_every_test_module_imports_alone(self) -> None:
        self.import_each_alone("tests")


if __name__ == "__main__":
    unittest.main()

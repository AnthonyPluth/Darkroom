import os
import subprocess
import sys
import unittest
from pathlib import Path

from tests.shared import on_postgres

ROOT = Path(__file__).resolve().parent.parent

CHILD = """
import os, sys, traceback
import sqlalchemy, sqlalchemy.orm, alembic
failed = []
names = sys.argv[1:]
for start in range(0, len(names), 4):
    running = []
    for name in names[start:start + 4]:
        read, write = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(read)
            code = 0
            try:
                __import__(name)
            except BaseException:
                os.write(write, traceback.format_exc().encode())
                code = 1
            os._exit(code)
        os.close(write)
        running.append((name, pid, read))
    for name, pid, read in running:
        with os.fdopen(read, "rb") as pipe:
            report = pipe.read().decode()
        os.waitpid(pid, 0)
        if report:
            failed.append(name + "\\n" + report)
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


class ImportOrder(unittest.TestCase):
    def import_each_alone(self, package: str) -> None:
        done = subprocess.run([sys.executable, "-c", CHILD, *modules_under(package)], cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT)},
                              capture_output=True, text=True, timeout=600)
        self.assertEqual(done.returncode, 0, "modules that fail to import first in a fresh interpreter:\n" + done.stdout + done.stderr)

    @unittest.skipIf(on_postgres(), "imports need no database, so the SQLite run covers them")
    def test_every_darkroom_module_imports_alone(self) -> None:
        self.import_each_alone("darkroom")

    @unittest.skipIf(on_postgres(), "imports need no database, so the SQLite run covers them")
    def test_every_test_module_imports_alone(self) -> None:
        self.import_each_alone("tests")


if __name__ == "__main__":
    unittest.main()

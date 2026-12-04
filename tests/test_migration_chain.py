import re
import unittest
from pathlib import Path

VERSIONS = Path(__file__).resolve().parents[1] / "darkroom" / "storage" / "migrations" / "versions"


def stated(text, name):
    found = re.search(rf'^{name} = (?:"(\d+)"|None)$', text, re.MULTILINE)
    return found.group(1) if found else "missing"


class MigrationChainTests(unittest.TestCase):
    def test_every_migration_has_its_own_number_and_follows_the_one_before_it(self):
        files = sorted(path for path in VERSIONS.glob("*.py") if path.name != "__init__.py")
        numbers = [path.name.split("_")[0] for path in files]
        self.assertEqual(numbers, sorted(set(numbers)))
        for earlier, path in zip([None, *numbers], files, strict=False):
            text = path.read_text()
            self.assertEqual((path.name, stated(text, "revision"), stated(text, "down_revision")), (path.name, path.name.split("_")[0], earlier))

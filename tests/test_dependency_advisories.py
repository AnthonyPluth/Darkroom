import importlib.metadata
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IGNORED = re.compile(r"--ignore-vuln[ =](\S+)")
PACKAGES = ("darkroom", "darkroom_browser", "darkroom_init")
ON_TOP_OF_PILLOW = ("imagehash", "pillow-heif")


def ignored_advisories():
    return IGNORED.findall((ROOT / ".github/workflows/ci.yml").read_text())


class DependencyAdvisoriesTests(unittest.TestCase):
    def test_every_advisory_pip_audit_ignores_is_listed_in_security_md(self):
        security = (ROOT / "SECURITY.md").read_text()
        for advisory in ignored_advisories():
            with self.subTest(advisory=advisory):
                self.assertIn(f"- {advisory} ", security)

    def test_nothing_uses_imagemath_while_its_advisory_is_ignored(self):
        if "CVE-2026-137940" not in ignored_advisories():
            return
        sources = [path for package in PACKAGES for path in (ROOT / package).rglob("*.py")]
        for name in ON_TOP_OF_PILLOW:
            installed = [Path(str(file.locate())) for file in importlib.metadata.files(name) or [] if file.suffix == ".py"]
            self.assertTrue(installed, name)
            sources += installed
        self.assertEqual([str(path) for path in sources if "ImageMath" in path.read_text()], [])

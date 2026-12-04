import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import user_feature_map as ufm


class UserFeatureMapTests(unittest.TestCase):
    def test_the_committed_map_is_what_the_generator_writes_from_the_pages_and_flows(self):
        text, problems = ufm.generate()
        self.assertEqual(problems, [])
        self.assertEqual(ufm.check(ufm.OUT.read_text(), text), [])
        for page in ("sign-in", "status", "people"):
            self.assertIn(f"(`{page}`)", text)
        self.assertIn("#### `open-people`", text)

    def test_a_stale_or_missing_map_is_named(self):
        self.assertIn("missing", ufm.check(None, "x")[0])
        self.assertIn("isn't what", ufm.check("old", "new")[0])
        self.assertEqual(ufm.check("same", "same"), [])

    def test_a_gotcha_under_an_unknown_heading_or_a_loose_line_is_a_problem(self):
        _, problems = ufm.gotchas("## nope\n- a\n## people\nloose\n- b\n## people\n", {"people"})
        self.assertEqual(len(problems), 3)

    def test_routes_and_labels_are_read_from_the_sources(self):
        self.assertEqual(ufm.routes('export const ROUTES = { "sign-in": "/", people: "/people" };'), {"sign-in": "/", "people": "/people"})
        self.assertEqual(ufm.nav_labels('{ path: "/people", label: "People" },'), {"/people": "People"})
        nav = 'export const PAGES = [\n  { path: "/manage", label: "Setup" },\n];\nexport const SETUP_PAGES = [\n  { path: "/people", label: "People and devices", intro: X },\n];'
        self.assertEqual(ufm.nav_labels(nav), {"/manage": "Setup"})
        self.assertEqual(ufm.nav_labels(nav, "SETUP_PAGES"), {"/people": "People and devices"})
        self.assertEqual(ufm.nav_labels('{ path: "/people", label: "People" },', "SETUP_PAGES"), {})

    def test_a_setup_page_is_reached_through_setup(self):
        text, _ = ufm.generate()
        self.assertIn("## People and devices (`people`)", text)
        self.assertIn("the navigation's Setup (`/manage`), then People and devices, at `/people`", text)
        self.assertIn("## Setup (`manage`)", text)
        self.assertIn("the navigation's Setup, at `/manage`", text)

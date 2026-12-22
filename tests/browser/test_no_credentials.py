import ast
import re
import unittest
from pathlib import Path

from darkroom_browser import live, selectors

ROOT = Path(__file__).resolve().parent.parent.parent
WORKER = ROOT / "darkroom_browser"
CREDENTIAL_WORDS = re.compile(r"(?i)passw(or)?d|passwd|\botp\b|one[- ]time[- ](code|password)|verification[- ]code|\b2fa\b|two[- ]factor|totp|authenticator|security[- ]key|backup[- ]code|\bpin\b|recovery")
TYPIST = WORKER / "saved_answer.py"
LIVE = WORKER / "live.py"
NAMING_ONLY = {"launch.py": 1, "monitoring.py": 1, "pages/takeout.py": 4}
POLICY_FILES = [path for path in sorted(WORKER.rglob("*.py")) if path not in (TYPIST, LIVE)]
OTHER_CREDENTIAL = re.compile(r"(?i)\botp\b|one[- ]time[- ](code|password)|verification[- ]code|\b2fa\b|two[- ]factor|totp|authenticator|security[- ]key|backup[- ]code|\bpin\b|recovery|identifierId|type\s*=\s*['\"]?(tel|email)")
PROMISE = ("The browser worker never types a 2FA code, and types a Google password only when a household member saved it for that account, "
           "only into Google's own password prompt for that same account, and once per prompt")
CREDENTIAL_SELECTOR = re.compile(r"(?i)type\s*=\s*['\"]?(password|tel)|name\s*=\s*['\"]?(password|passwd|pin|otp|code|totp)|identifierId|type\s*=\s*['\"]?email")


class NoCredentialsPolicyTests(unittest.TestCase):
    def test_selectors_and_jobs_mention_no_credential_fields(self):
        self.assertTrue({"selectors.py", "session.py", "stagger.py", "context.py", "client.py", "runner.py"} <= {path.name for path in POLICY_FILES})
        for path in POLICY_FILES:
            name = path.relative_to(WORKER).as_posix()
            with self.subTest(file=name):
                found = [number for number, line in enumerate(path.read_text().splitlines(), 1) if CREDENTIAL_WORDS.search(line)]
                self.assertEqual(len(found), NAMING_ONLY.get(name, 0), f"{name}:{found} names a credential: only saved_answer.py and live.py handle one (AGENTS.md, promise 4)")

    def test_the_two_files_that_handle_a_saved_password_know_no_other_credential(self):
        for path in (TYPIST, LIVE):
            for number, line in enumerate(path.read_text().splitlines(), 1):
                with self.subTest(file=path.name, line=number):
                    self.assertIsNone(OTHER_CREDENTIAL.search(line), "codes, PINs, addresses and recovery answers are always the person's to type")

    def test_the_only_credential_field_reached_is_googles_password_field(self):
        written = {node.value for node in ast.walk(ast.parse(LIVE.read_text())) if isinstance(node, ast.Constant) and isinstance(node.value, str) and "input" in node.value}
        self.assertEqual(written, {live.PASSWORD_FIELD, live.ANY_PASSWORD_FIELD, live.PASSWORD_FIELD_SHOWN_OR_NOT, live.TYPED_BY_HAND})
        self.assertEqual(live.PASSWORD_FIELD, 'input[type="password"][name="Passwd"]')
        self.assertEqual(live.PASSWORD_FIELD_SHOWN_OR_NOT, 'input[name="Passwd"]')

    def test_only_two_places_in_live_type_and_only_one_module_asks_for_the_password(self):
        typing = {}
        for node in ast.walk(ast.parse(LIVE.read_text())):
            if isinstance(node, ast.FunctionDef):
                calls = [each.func.attr for each in ast.walk(node) if isinstance(each, ast.Call) and isinstance(each.func, ast.Attribute)]
                used = sorted(set(calls) & {"fill", "press", "type", "press_sequentially", "insert_text", "set_input_files"})
                if used:
                    typing[node.name] = used
        self.assertEqual(typing, {"type_text": ["fill"], "answer_prompt": ["fill", "press"], "take_back": ["fill"]})
        callers = set()
        for path in WORKER.rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("answer_prompt", "take_back"):
                    callers.add(path.name)
        self.assertEqual(callers, {"saved_answer.py"})

    def test_every_selector_is_a_named_constant_without_credential_fields(self):
        module = ast.parse((WORKER / "selectors.py").read_text())
        names = []
        for node in module.body:
            if isinstance(node, ast.Assign):
                names += [target.id for target in node.targets if isinstance(target, ast.Name)]
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                names.append(node.target.id)
            else:
                self.assertIsInstance(node, ast.ImportFrom | ast.Import, "selectors.py holds named constants only")
        self.assertTrue(names)
        for name in names:
            self.assertTrue(name.isupper(), f"{name} should be a NAMED_CONSTANT")
            value = getattr(selectors, name)
            if isinstance(value, str):
                self.assertIsNone(CREDENTIAL_SELECTOR.search(value), f"{name} points at a credential field")

    def test_typeable_selectors_are_none_of_the_credential_fields(self):
        self.assertIsInstance(selectors.TYPEABLE, frozenset)
        for selector in selectors.TYPEABLE:
            self.assertIsNone(CREDENTIAL_SELECTOR.search(selector), f"{selector} is typeable but looks like a credential field")
            self.assertIsNone(CREDENTIAL_WORDS.search(selector))

    def test_type_text_refuses_any_selector_outside_the_allowlist(self):
        class Page:
            def fill(self, selector, text, timeout):
                raise AssertionError("type_text reached the page for a selector that is not allowlisted")

        browser = live.Live(Page())
        for selector in ("input[type=password]", "#identifierId", "input[name=totpPin]", "input", "body"):
            with self.subTest(selector=selector):
                with self.assertRaises(live.NotTypeable):
                    browser.type_text(selector, "anything")

    def test_type_text_is_only_called_through_live(self):
        for path in WORKER.rglob("*.py"):
            if path.name == "live.py":
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("fill", "type", "press_sequentially", "keyboard"):
                    self.fail(f"{path.relative_to(ROOT)} drives typing itself; only live.type_text may, with an allowlisted selector")

    def test_only_live_imports_playwright(self):
        importers = []
        for path in WORKER.rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
                if any(name.split(".")[0] == "playwright" for name in names):
                    importers.append(path.relative_to(ROOT).as_posix())
        self.assertEqual(importers, ["darkroom_browser/live.py"])

    def test_agents_md_promise_points_here(self):
        text = (ROOT / "AGENTS.md").read_text()
        self.assertIn(PROMISE, text)
        self.assertIn("tests/browser/test_no_credentials.py", text)


if __name__ == "__main__":
    unittest.main()

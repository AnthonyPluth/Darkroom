import ast
import functools
import hashlib
import tempfile
import unittest
from pathlib import Path

from darkroom.providers import immich
from tests.fakes.immich import FakeAsset, FakeImmich, FakePerson

ROOT = Path(immich.__file__).resolve().parents[2]
PROVIDER = Path(immich.__file__).resolve()
ONLY = {PROVIDER, ROOT / "darkroom" / "domain" / "managed_enrich.py"}
WATCHED = {"EnrichReader", "update_asset", "enriching", "description_to_fill", "NotMissing", "NotPermitted", "UPDATING_PERMISSIONS", "may_update",
           "ENRICH_BODY_FIELDS", "enrichment_body", "require_missing", "require_date_missing", "taken_to_fill", "degrees_to_fill"}
FILE_OR_DELETE_CALLS = {"unlink", "remove", "rmtree", "rename", "replace", "write_bytes", "write_text", "mkdir", "move", "copy", "copyfile",
                        "upload", "bulk_check", "delete", "trash", "rescan_library", "open", "chmod", "symlink", "link", "makedirs"}
OWNER = "11111111-1111-4111-8111-111111111111"
ASSET = "33333333-3333-4333-8333-333333333333"
KEY = "invariants-person-key"


def sources():
    for base in ("darkroom", "darkroom_browser"):
        yield from (ROOT / base).rglob("*.py")
    yield ROOT / "run.py"


@functools.cache
def parsed(path: Path) -> ast.Module:
    return ast.parse(path.read_text())


def tree_hash(root: Path) -> str:
    digest = hashlib.sha1(usedforsecurity=False)
    for path in sorted(root.rglob("*")):
        digest.update(str(path.relative_to(root)).encode())
        if path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()


class EnrichInvariants(unittest.TestCase):
    def test_only_the_provider_and_the_enrichment_module_name_the_update_path(self):
        for path in sources():
            if path in ONLY:
                continue
            named = set()
            for node in ast.walk(parsed(path)):
                names = {node.id} if isinstance(node, ast.Name) else {node.attr} if isinstance(node, ast.Attribute) else {k.arg for k in node.keywords} if isinstance(node, ast.Call) else set()
                if isinstance(node, ast.alias):
                    names = {node.name.split(".")[-1]}
                named |= names
            with self.subTest(path=str(path.relative_to(ROOT))):
                self.assertEqual(named & WATCHED, set())

    def test_nothing_outside_the_provider_asks_for_the_fill_access(self):
        for path in sources():
            if path == PROVIDER:
                continue
            given = set()
            for node in ast.walk(parsed(path)):
                if isinstance(node, ast.Call):
                    given |= {ast.unparse(keyword.value) for keyword in node.keywords if keyword.arg == "access" and isinstance(node.func, ast.Name | ast.Attribute)
                              and getattr(node.func, "id", getattr(node.func, "attr", "")) == "ManagedReader"}
            with self.subTest(path=str(path.relative_to(ROOT))):
                self.assertNotIn("'fill'", given)

    def test_only_the_enrich_reader_calls_update_asset_inside_the_provider(self):
        tree = ast.parse(PROVIDER.read_text())
        callers = {}
        for cls in (node for node in tree.body if isinstance(node, ast.ClassDef)):
            for node in ast.walk(cls):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "update_asset":
                    callers.setdefault(cls.name, 0)
                    callers[cls.name] += 1
        for node in tree.body:
            if isinstance(node, ast.FunctionDef):
                self.assertEqual([n for n in ast.walk(node) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "update_asset"], [])
        self.assertEqual(callers, {"EnrichReader": 1})

    def test_the_provider_has_no_delete_or_patch_verb_and_one_put(self):
        tree = ast.parse(PROVIDER.read_text())
        trash = [node for node in tree.body if isinstance(node, ast.Assign) and [t.id for t in node.targets if isinstance(t, ast.Name)] == ["TRASH_ROUTE"]]
        self.assertEqual([ast.literal_eval(node.value) for node in trash], [("DELETE", "/api/assets")])
        inside = {id(part) for node in trash for part in ast.walk(node)}
        strings = [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in inside]
        self.assertEqual([s for s in strings if s.strip().upper() in ("DELETE", "PATCH", "HEAD", "OPTIONS")], [])
        self.assertEqual(strings.count("PUT"), 3)
        self.assertEqual(sorted(s for s in strings if s.startswith("/api/") and ("trash" in s or ("api-keys" in s and not s.endswith("/me")) or "shared" in s or "jobs" in s)), [])

    def test_enrichment_uses_one_changing_route_besides_the_import_routes(self):
        for method, _ in immich.IMPORT_ROUTES | immich.READ_ROUTES:
            self.assertNotEqual(method, "PUT")
        self.assertEqual(immich.ENRICH_BODY_FIELDS, {"description", "latitude", "longitude", "dateTimeOriginal"})

    def test_the_enrich_reader_calls_nothing_that_deletes_uploads_or_writes_a_file(self):
        tree = ast.parse(PROVIDER.read_text())
        enrich = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "EnrichReader")
        called = {node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "") for node in ast.walk(enrich) if isinstance(node, ast.Call)}
        self.assertEqual(called & FILE_OR_DELETE_CALLS, set())
        self.assertLessEqual(called, {"check_access", "update_asset", "_read_custody", "enrichment_body", "require_missing", "instant_shown", "is_canonical_id", "get", "isinstance",
                                      "strip", "ManagedReader", "sending", "NotMissing", "ImmichFailed", "NotPermitted", "__setattr__", "NotCustody", "field", "dataclass", "guard", "call", "all", "isdisjoint"})

    def test_a_fill_requests_only_reads_and_one_put_and_leaves_every_folder_untouched(self):
        person = FakePerson("jo", OWNER, "lib-jo", KEY)
        with FakeImmich([person], "admin-invariants") as fake, tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            for name in ("originals/immich/jo/a.jpg", "google-only/jo/b.jpg", "inbox/c.json"):
                (data / name).parent.mkdir(parents=True, exist_ok=True)
                (data / name).write_bytes(name.encode())
            before = tree_hash(data)
            fake.state.permissions = tuple(sorted(immich.MANAGED_FILL_PERMISSIONS))
            fake.add_asset(FakeAsset(ASSET, OWNER, b"bytes", exif={"description": None}))
            reader = immich.EnrichReader(immich.Client(fake.url, "admin-invariants", timeout=3), KEY, OWNER)
            reader.fill(ASSET, {"description": "generated text"}, lambda: None)
            with self.assertRaises(immich.NotMissing):
                reader.fill(ASSET, {"description": "generated text"}, lambda: None)
            self.assertEqual(tree_hash(data), before)
            self.assertEqual([p for p in data.rglob("*.xmp")], [])
            self.assertEqual({(m, p) for m, p in fake.requests() if m != "GET"}, {("PUT", f"/api/assets/{ASSET}")})
            self.assertEqual([m for m, _ in fake.requests()].count("PUT"), 1)
            self.assertEqual([asset.id for asset in fake.state.assets], [ASSET])
            self.assertFalse(any(a.trashed for a in fake.state.assets))


if __name__ == "__main__":
    unittest.main()

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ANY = {"unlink", "rmdir", "rename", "rmtree", "removedirs", "renames"}
MODULE = {"remove", "replace", "move"}
KNOWN = {
    ("darkroom/domain/ingest/place.py", "copy_exactly", "unlink"), ("darkroom/domain/ingest/place.py", "copy_into", "unlink"),
    ("darkroom/domain/transfer_engine.py", "clear_spool", "rmtree"), ("darkroom/domain/transfer_engine.py", "spooled", "unlink"),
    ("darkroom/server/handler.py", "clear_stale_socket", "unlink"), ("darkroom/storage/kept_log.py", "append", "replace"), ("darkroom/storage/browser_copy.py", "copy_browser_state", "rename"),
    ("darkroom/storage/paths.py", "clear_catalogue_scratch", "rmdir"), ("darkroom/storage/paths.py", "clear_catalogue_scratch", "unlink"),
    ("darkroom/storage/paths.py", "clear_placing", "unlink"), ("darkroom/storage/paths.py", "copy_entry", "unlink"),
    ("darkroom/storage/paths.py", "copy_exclusive", "unlink"), ("darkroom/storage/paths.py", "drop_claim", "unlink"),
    ("darkroom/storage/paths.py", "drop_claimed", "unlink"), ("darkroom/storage/paths.py", "drop_held_links", "unlink"),
    ("darkroom/storage/paths.py", "drop_new_sidecar", "unlink"), ("darkroom/storage/paths.py", "drop_own_copy", "unlink"),
    ("darkroom/storage/paths.py", "drop_staged_twin", "unlink"), ("darkroom/storage/paths.py", "drop_stray_copy", "unlink"),
    ("darkroom/storage/paths.py", "ensure_person_tree", "rmdir"), ("darkroom/storage/paths.py", "finish", "unlink"),
    ("darkroom/storage/paths.py", "holding", "unlink"), ("darkroom/storage/paths.py", "mark_placing", "replace"),
    ("darkroom/storage/paths.py", "mark_placing", "unlink"), ("darkroom/storage/paths.py", "move_without_replacing", "unlink"),
    ("darkroom/storage/paths.py", "place_pixel_copy", "unlink"), ("darkroom/storage/paths.py", "placement_folder", "rmdir"),
    ("darkroom/storage/paths.py", "private_folder", "rmdir"), ("darkroom/storage/paths.py", "put_sidecar_back", "unlink"),
    ("darkroom/storage/paths.py", "remove_checked", "unlink"), ("darkroom/storage/paths.py", "remove_inbox_file", "unlink"),
    ("darkroom/storage/paths.py", "remove_inbox_tree", "rmtree"), ("darkroom/storage/paths.py", "remove_made", "rmdir"),
    ("darkroom/storage/paths.py", "remove_pixel_copy", "rmdir"), ("darkroom/storage/paths.py", "remove_pixel_copy", "unlink"),
    ("darkroom/storage/paths.py", "rename_no_replace", "unlink"), ("darkroom/storage/paths.py", "replace_claim", "rename"),
    ("darkroom/storage/paths.py", "restore", "unlink"), ("darkroom/storage/paths.py", "restore_sidecar", "replace"),
    ("darkroom/storage/paths.py", "retire_account", "rmtree"), ("darkroom/storage/paths.py", "retire_account_downloads", "rmtree"),
    ("darkroom/storage/paths.py", "set_library_copy_aside", "rename"), ("darkroom/storage/paths.py", "set_sidecar_aside", "rename"),
    ("darkroom/storage/paths.py", "set_sidecar_aside", "unlink"), ("darkroom/storage/paths.py", "staged_pixel_copy", "unlink"),
    ("darkroom/storage/paths.py", "sweep_dropping", "unlink"), ("darkroom/storage/paths.py", "sweep_old_marker", "unlink"),
    ("darkroom/storage/paths.py", "sweep_placing", "unlink"), ("darkroom/storage/paths.py", "sweep_scratch", "rmdir"),
    ("darkroom/storage/paths.py", "sweep_scratch", "unlink"), ("darkroom/storage/paths.py", "sweep_staging", "unlink"),
    ("darkroom/storage/paths.py", "take_back", "unlink"), ("darkroom/storage/paths.py", "unlink_claimed", "unlink"),
    ("darkroom/storage/paths.py", "write_inbox_once", "unlink"), ("darkroom/storage/paths.py", "write_once", "unlink"),
    ("darkroom/storage/paths.py", "write_sidecar", "replace"), ("darkroom/storage/paths.py", "write_sidecar", "unlink"),
    ("darkroom/storage/secret_key.py", "write_in_place", "unlink"), ("darkroom/storage/secret_key.py", "write_new_key", "unlink"),
    ("darkroom/storage/share.py", "remove_own", "unlink"), ("darkroom/storage/thumb_cache.py", "remove_cache_file", "unlink"),
    ("darkroom/storage/thumb_cache.py", "write_in", "rename"),
}
LIBRARY_UNLINKERS = {"drop_claimed", "drop_losing_sidecar", "drop_third_copy"}


class Sites(ast.NodeVisitor):
    def __init__(self, name):
        self.name, self.stack, self.found, self.callers = name, [], set(), {}

    def visit_FunctionDef(self, node):
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Call(self, node):
        func, where = node.func, ".".join(self.stack) or "<module>"
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        receiver = func.value.id if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) else ""
        if name in ANY or (name in MODULE and receiver in {"os", "shutil"}):
            self.found.add((self.name, where, name))
        self.callers.setdefault(name, set()).add(where)
        self.generic_visit(node)


def scan(path):
    sites = Sites(str(path.relative_to(ROOT)))
    sites.visit(ast.parse(path.read_text()))
    return sites


class EveryDeleteSiteIsKnown(unittest.TestCase):
    def test_no_new_place_unlinks_renames_or_removes_a_file(self):
        found = set().union(*(scan(path).found for path in sorted((ROOT / "darkroom").rglob("*.py"))))
        self.assertEqual(found - KNOWN, set(), "a new delete site: only the losing-copy remover and the third-copy remover (a copy Immich is proven to hold) in darkroom/storage/paths.py may delete a photo (AGENTS.md, promise 2)")
        self.assertEqual(KNOWN - found, set(), "a delete site went away: take it off the list")

    def test_a_library_file_is_unlinked_only_by_the_two_removers(self):
        sites = scan(ROOT / "darkroom" / "storage" / "paths.py")
        self.assertEqual(sites.callers["unlink_claimed"] - {"drop_losing_sidecar"}, LIBRARY_UNLINKERS - {"drop_losing_sidecar"})
        self.assertEqual(sites.callers["drop_losing_sidecar"], {"drop_losing_copy", "drop_third_copy"})

    def test_the_third_copy_remover_is_reached_only_from_its_module(self):
        for path in [*sorted((ROOT / "darkroom").rglob("*.py")), ROOT / "run.py"]:
            if path.name == "paths.py" and path.parent.name == "storage":
                continue
            calls = scan(path).callers
            for name in ("claim_third_copy", "drop_third_copy", "restore_third_copy"):
                with self.subTest(path=path.name, name=name):
                    self.assertTrue(name not in calls or path == ROOT / "darkroom" / "domain" / "third_copies.py")

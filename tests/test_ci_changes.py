import ast
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

from tools import ci_changes

ROOT = Path(__file__).resolve().parent.parent
DOCKER = (ROOT / ".github/workflows/docker.yml").read_text()
CI = (ROOT / ".github/workflows/ci.yml").read_text()
AGENT_REVIEW = (ROOT / ".github/workflows/agent-review.yml").read_text()

EVERYTHING = {"image": True, "code": True, "docs_only": False}


def pull_request(*paths):
    return ci_changes.decide("pull_request", list(paths))


def module_file(name):
    path = ROOT.joinpath(*name.split("."))
    for found in (path / "__init__.py", path.with_suffix(".py")):
        if found.is_file():
            return found
    return None


def darkroom_imports(path):
    package = path.relative_to(ROOT).with_suffix("").parts[:-1]
    names = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = ".".join([*package[:len(package) - node.level + 1], *([node.module] if node.module else [])]) if node.level else node.module or ""
            names |= {base, *(f"{base}.{alias.name}" for alias in node.names)}
    return {name for name in names if name.split(".")[0] == "darkroom"}


def import_closure(*roots):
    seen, todo = set(), list(roots)
    while todo:
        path = todo.pop()
        if path in seen:
            continue
        seen.add(path)
        for name in darkroom_imports(path):
            parts = name.split(".")
            todo += [found for end in range(1, len(parts) + 1) if (found := module_file(".".join(parts[:end]))) and found not in seen]
    return {path.relative_to(ROOT).as_posix() for path in seen}


def job(workflow, name):
    start = workflow.index(f"\n  {name}:\n")
    following = re.search(r"\n  [a-z-]+:\n", workflow[start + 1:])
    return workflow[start:start + 1 + following.start()] if following else workflow[start:]


class DecideTests(unittest.TestCase):

    def test_docs_only_skips_the_image_and_the_test_suites_and_runs_the_docs_tests(self):
        self.assertEqual(pull_request("docs/runbook.md", "docs/deploy/one-container.md", "README.md", "AGENTS.md"),
                         {"image": False, "code": False, "docs_only": True})

    def test_any_darkroom_module_runs_the_image_and_the_tests(self):
        for path in ("darkroom/domain/dedupe.py", "darkroom/domain/events.py", "darkroom/domain/alerts.py", "darkroom/domain/ingest/run.py",
                     "darkroom/domain/holds.py", "darkroom/domain/near_duplicates.py", "darkroom/providers/immich.py", "darkroom/providers/exiftool.py",
                     "darkroom/storage/migrations/versions/0073_transfer_cameras.py"):
            with self.subTest(path):
                self.assertEqual(pull_request(path), EVERYTHING)

    def test_the_syncthing_transport_pixel_and_browser_job_code_runs_the_image(self):
        for path in ("darkroom/domain/transport.py", "darkroom/domain/transport_status.py", "darkroom/providers/syncthing.py", "darkroom/domain/pixels.py",
                     "darkroom/domain/pixel_folder.py", "darkroom/domain/share_bind.py", "darkroom/domain/syncthing_version.py", "darkroom/domain/browser_jobs.py",
                     "darkroom/domain/transfer_engine.py", "darkroom/domain/accounts.py", "darkroom/server/jobs.py", "darkroom/server/api/browser_internal.py",
                     "darkroom/storage/models.py", "darkroom/config.py", "run.py"):
            with self.subTest(path):
                self.assertEqual(pull_request(path), EVERYTHING)

    def test_the_worker_the_init_and_the_image_checks_run_the_image(self):
        for path in ("darkroom_browser/live.py", "darkroom_browser/pages/takeout.py", "darkroom_init/supervisor.py", "tests/browser/syncthing_peer.sh",
                     "tests/browser/one_container.py", "tests/browser/test_takeout_data.py", "tests/__init__.py"):
            with self.subTest(path):
                self.assertEqual(pull_request(path), EVERYTHING)

    def test_the_dockerfile_and_what_it_installs_run_the_image(self):
        for path in ("Dockerfile", ".dockerignore", "pyproject.toml", "poetry.lock", "deploy/single/requirements.txt", "deploy/browser/smoke.sh",
                     "deploy/browser/seccomp.json", "frontend/package-lock.json", "frontend/package.json", "frontend/.npmrc"):
            with self.subTest(path):
                self.assertEqual(pull_request(path), EVERYTHING)

    def test_the_web_app_alone_runs_the_tests_and_skips_the_image(self):
        self.assertEqual(pull_request("frontend/src/routes/Status.svelte", "frontend/src/lib/api.ts"), {"image": False, "code": True, "docs_only": False})

    def test_a_workflow_or_this_script_runs_everything(self):
        for path in (".github/workflows/docker.yml", ".github/workflows/ci.yml", ".github/actions/setup-python-poetry/action.yml", ".github/dependabot.yml",
                     "tools/ci_changes.py"):
            with self.subTest(path):
                self.assertEqual(pull_request("docs/runbook.md", path), EVERYTHING)

    def test_a_mix_runs_what_each_path_needs(self):
        self.assertEqual(pull_request("docs/runbook.md", "darkroom/domain/dedupe.py"), EVERYTHING)
        self.assertEqual(pull_request("docs/runbook.md", "frontend/src/lib/api.ts"), {"image": False, "code": True, "docs_only": False})
        self.assertEqual(pull_request("docs/runbook.md", "darkroom_browser/live.py"), EVERYTHING)
        self.assertEqual(pull_request("frontend/src/lib/api.ts", "darkroom/domain/transport.py"), EVERYTHING)

    def test_generated_docs_and_the_signed_off_tokens_are_not_documentation(self):
        for path in ("docs/openapi.json", "docs/feature-map.json", "docs/screenshots/status-phone.png", "docs/design/web/00-tokens.dc.html"):
            with self.subTest(path):
                self.assertEqual(pull_request("docs/runbook.md", path), {"image": False, "code": True, "docs_only": False})

    def test_markdown_inside_code_or_agent_directories_is_not_documentation(self):
        for path in ("frontend/verify/flows/README.md", ".claude/skills/verify-darkroom/references/cli.md", "darkroom_browser/README.md", "tests/README.md"):
            with self.subTest(path):
                self.assertFalse(pull_request(path)["docs_only"])

    def test_a_push_a_manual_run_or_a_schedule_runs_everything(self):
        for event in ("push", "workflow_dispatch", "schedule", ""):
            with self.subTest(event):
                self.assertEqual(ci_changes.decide(event, []), EVERYTHING)
                self.assertEqual(ci_changes.decide(event, ["docs/runbook.md"]), EVERYTHING)

    def test_no_list_or_a_list_too_long_to_read_runs_everything(self):
        self.assertEqual(pull_request(), EVERYTHING)
        self.assertEqual(pull_request(*[f"docs/page-{n}.md" for n in range(3000)]), EVERYTHING)
        self.assertEqual(pull_request(*[f"docs/page-{n}.md" for n in range(2999)]), {"image": False, "code": False, "docs_only": True})

    def test_a_renamed_files_old_path_counts(self):
        self.assertEqual(pull_request("docs/old-transport.md", "darkroom/domain/transport.py"), EVERYTHING)


class OutputsTests(unittest.TestCase):

    def run_main(self, *argv):
        out = StringIO()
        with redirect_stdout(out):
            code = ci_changes.main(list(argv))
        return code, out.getvalue()

    def test_writes_each_output_as_true_or_false(self):
        with tempfile.TemporaryDirectory() as folder:
            changed = Path(folder) / "changed"
            changed.write_text("docs/runbook.md\n\nREADME.md\n")
            with mock.patch.dict("os.environ", {"EVENT": "pull_request"}):
                self.assertEqual(self.run_main("outputs", str(changed)), (0, "image=false\ncode=false\ndocs_only=true\n"))
            changed.write_text("")
            with mock.patch.dict("os.environ", {"EVENT": "push"}):
                self.assertEqual(self.run_main("outputs", str(changed)), (0, "image=true\ncode=true\ndocs_only=false\n"))

    def test_lists_the_docs_tests_and_refuses_anything_else(self):
        code, printed = self.run_main("docs-tests")
        self.assertEqual((code, printed.split()), (0, ci_changes.docs_tests()))
        with redirect_stdout(StringIO()), mock.patch("sys.stderr", StringIO()):
            self.assertEqual(ci_changes.main(["what"]), 2)


class DocsTestsTests(unittest.TestCase):

    def test_every_test_module_that_reads_documentation_is_listed(self):
        found = ci_changes.docs_tests()
        for module in ("tests.test_docs_alert_channel", "tests.browser.test_image", "tests.browser.test_no_credentials", "tests.test_merge_gate_caller",
                       "tests.test_syncthing_version"):
            with self.subTest(module):
                self.assertIn(module, found)
        self.assertNotIn("tests.test_dedupe", found)

    def test_a_module_is_listed_when_it_names_docs_or_a_markdown_file(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "tests/browser").mkdir(parents=True)
            (root / "tests/test_reads_docs.py").write_text('PAGE = ROOT / "docs" / "runbook"\n')
            (root / "tests/browser/test_reads_guide.py").write_text('GUIDE = "AGENTS.md"\n')
            (root / "tests/test_plain.py").write_text("X = 1\n")
            (root / "tests/helper.py").write_text('PAGE = "docs/x.md"\n')
            self.assertEqual(ci_changes.docs_tests(root), ["tests.browser.test_reads_guide", "tests.test_reads_docs"])


class WorkflowTests(unittest.TestCase):

    def test_single_runs_only_when_the_change_can_affect_it_and_build_always_runs(self):
        self.assertIn("    needs: changes\n    if: needs.changes.outputs.image == 'true'\n", job(DOCKER, "single"))
        self.assertNotIn("needs:", job(DOCKER, "build"))
        self.assertNotIn("\n    if:", job(DOCKER, "build"))

    def test_single_runs_its_checks_side_by_side_with_every_check_in_exactly_the_legs_it_names(self):
        single = job(DOCKER, "single")
        self.assertIn("    strategy:\n      fail-fast: false\n      matrix:\n", single)
        legs = re.search(r"\n        leg: \[([a-z, -]+)\]\n", single).group(1).split(", ")
        self.assertEqual(len(legs), len(set(legs)))
        steps = single[single.index("    steps:\n"):].split("\n      - ")[1:]
        self.assertTrue(steps[2].startswith("name: Build the image for the one container's checks\n"))
        self.assertNotIn("\n        if:", "".join(steps[:3]))
        named = []
        for step in steps[3:]:
            with self.subTest(step[:60]):
                condition = re.search(r"\n        if: (.+)\n", step).group(1)
                chosen = re.findall(r"matrix\.leg == '([a-z-]+)'", condition)
                self.assertEqual(condition, " || ".join(f"matrix.leg == '{leg}'" for leg in chosen))
                self.assertLessEqual(set(chosen), set(legs))
                named += chosen
        self.assertEqual(set(named), set(legs))

    def test_build_writes_the_image_cache_on_runs_that_may_publish_and_publish_reads_it(self):
        build, publish = job(DOCKER, "build"), job(DOCKER, "publish")
        self.assertIn("          cache-from: type=gha\n", build)
        self.assertIn("          cache-to: ${{ github.event_name != 'pull_request' && 'type=gha,mode=max' || '' }}\n", build)
        self.assertIn("          cache-from: type=gha\n", publish)
        self.assertNotIn("cache-to:", publish)
        self.assertNotIn("cache-to:", job(DOCKER, "single"))
        self.assertIn("    needs: [build, single]\n", publish)
        args = "          build-args: |\n            DARKROOM_VERSION=${{ %s.version }}\n            DARKROOM_COMMIT=${{ github.sha }}\n"
        self.assertIn(args % "steps.next.outputs", build)
        self.assertIn(args % "needs.build.outputs", publish)

    def test_the_test_suites_run_unless_the_change_is_only_documentation(self):
        for name in ("python", "python-postgres", "web"):
            with self.subTest(name):
                self.assertIn("    needs: changes\n    if: needs.changes.outputs.code == 'true'\n", job(CI, name))
        self.assertIn("    needs: [changes, python]\n    if: needs.changes.outputs.code == 'true'\n", job(CI, "python-coverage"))
        self.assertIn("    needs: changes\n    if: needs.changes.outputs.docs_only == 'true'\n", job(CI, "python-docs"))
        self.assertIn("python3 -I tools/ci_changes.py docs-tests", job(CI, "python-docs"))
        for name in ("generated", "fleet-checks", "semgrep-rules"):
            with self.subTest(name):
                self.assertNotIn("needs:", job(CI, name))
                self.assertNotIn("\n    if:", job(CI, name))

    def test_both_changes_jobs_run_the_bases_script_after_checking_for_a_change_to_it_or_github(self):
        for workflow in (DOCKER, CI):
            changes = job(workflow, "changes")
            with self.subTest(changes[:40]):
                self.assertEqual(changes.count("actions/checkout@"), 1)
                self.assertIn("          ref: ${{ github.event.pull_request.base.sha || github.sha }}\n          path: base\n", changes)
                self.assertIn("python3 -I base/tools/ci_changes.py outputs", changes)
                self.assertNotRegex(changes, r"python3 -I tools/ci_changes\.py")
                check = changes.index("grep -E '^(\\.github/|tools/ci_changes\\.py$)' \"$changed\" > /dev/null")
                self.assertIn("|| [ ! -f base/tools/ci_changes.py ] ||", changes[changes.rindex("\n", 0, check):check])
                self.assertLess(check, changes.index("printf 'image=true\\ncode=true\\ndocs_only=false\\n'"))
                self.assertLess(changes.index("printf 'image=true"), changes.index("python3 -I base/tools/ci_changes.py"))

    def test_any_event_but_a_pull_request_runs_everything_before_the_script_is_called(self):
        for workflow in (DOCKER, CI):
            changes = job(workflow, "changes")
            with self.subTest(changes[:40]):
                line = next(line for line in changes.splitlines() if "printf 'image=true" in line or line.strip().startswith("if [ \"$EVENT\" != pull_request ]"))
                self.assertTrue(line.strip().startswith('if [ "$EVENT" != pull_request ] || '), line)
                self.assertLess(changes.index('if [ "$EVENT" != pull_request ] || '), changes.index("printf 'image=true\\ncode=true\\ndocs_only=false\\n'"))
                self.assertLess(changes.index("printf 'image=true"), changes.index("python3 -I base/tools/ci_changes.py"))
                self.assertEqual(changes.count("python3 -I base/tools/ci_changes.py"), 1)

    def test_the_script_and_its_test_get_the_second_review(self):
        paths = AGENT_REVIEW[AGENT_REVIEW.index("      second-review-paths: |\n"):].split("\n    secrets:")[0]
        for path in ("tools/ci_changes.py", "tests/test_ci_changes.py", "tools/ci_shard.py", "tests/test_ci_shard.py"):
            with self.subTest(path):
                self.assertIn(f"        {path}", paths.splitlines())

    def test_both_changes_jobs_read_the_pull_requests_files_the_same_way(self):
        steps = [job(workflow, "changes") for workflow in (DOCKER, CI)]
        for step in steps:
            self.assertIn("pull-requests: read", step)
            self.assertIn("persist-credentials: false", step)
            self.assertIn('gh api --paginate "repos/$REPO/pulls/$PR/files?per_page=100"', step)
            self.assertNotIn("${{ github.event.pull_request.number }}\" ", step)
        self.assertEqual(steps[0][steps[0].index("    steps:"):], steps[1][steps[1].index("    steps:"):])

    def test_every_path_singles_steps_name_runs_the_image(self):
        named = set(re.findall(r"(?:tests/browser|deploy/[a-z]+)/[\w.]+", job(DOCKER, "single")))
        self.assertIn("tests/browser/syncthing_peer.sh", named)
        self.assertIn("deploy/browser/seccomp.json", named)
        for path in sorted(named):
            with self.subTest(path):
                self.assertTrue(pull_request(path)["image"])
        for module in re.findall(r"tests\.browser\.(\w+)", job(DOCKER, "single")):
            with self.subTest(module):
                self.assertTrue(pull_request(f"tests/browser/{module}.py")["image"])

    def test_every_path_the_dockerfile_copies_runs_the_image_or_is_built_on_every_pull_request(self):
        built_by_build_on_every_pull_request = {"frontend", "darkroom"}
        dockerfile = (ROOT / "Dockerfile").read_text()
        sources = [source for line in re.findall(r"^COPY (?!--from)(.+)$", dockerfile, re.M) for source in line.split()[:-1]]
        self.assertIn("darkroom_browser", sources)
        for source in sources:
            with self.subTest(source):
                self.assertTrue(source in built_by_build_on_every_pull_request or pull_request(source)["image"] or pull_request(f"{source}/x.py")["image"])
        self.assertTrue(pull_request("Dockerfile")["image"])

    def test_every_darkroom_module_the_image_checks_load_runs_the_image(self):
        roots = [ROOT / "run.py", *sorted((ROOT / "tests/browser").glob("*.py"))]
        reached = sorted(path for path in import_closure(*roots) if path.startswith("darkroom/"))
        for module in ("darkroom/server/jobs.py", "darkroom/domain/transport.py", "darkroom/domain/pixels.py", "darkroom/domain/events.py",
                       "darkroom/domain/dedupe.py", "darkroom/domain/alerts.py", "darkroom/providers/immich.py", "darkroom/providers/exiftool.py"):
            self.assertIn(module, reached)
        for path in reached:
            with self.subTest(path):
                self.assertTrue(pull_request(path)["image"], f"{path} is loaded by the image's checks but doesn't run them")

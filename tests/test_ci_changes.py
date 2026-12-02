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

EVERYTHING = {"image": True, "code": True, "docs_only": False}


def pull_request(*paths):
    return ci_changes.decide("pull_request", list(paths))


def job(workflow, name):
    start = workflow.index(f"\n  {name}:\n")
    following = re.search(r"\n  [a-z-]+:\n", workflow[start + 1:])
    return workflow[start:start + 1 + following.start()] if following else workflow[start:]


class DecideTests(unittest.TestCase):

    def test_docs_only_skips_the_image_and_the_test_suites_and_runs_the_docs_tests(self):
        self.assertEqual(pull_request("docs/runbook.md", "docs/deploy/one-container.md", "README.md", "AGENTS.md"),
                         {"image": False, "code": False, "docs_only": True})

    def test_a_domain_module_the_image_checks_do_not_call_runs_the_tests_and_skips_the_image(self):
        for path in ("darkroom/domain/dedupe.py", "darkroom/domain/ingest/run.py", "darkroom/domain/holds.py", "darkroom/providers/immich.py"):
            with self.subTest(path):
                self.assertEqual(pull_request(path), {"image": False, "code": True, "docs_only": False})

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
        self.assertEqual(pull_request("docs/runbook.md", "darkroom/domain/dedupe.py"), {"image": False, "code": True, "docs_only": False})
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
        self.assertIn("python3 -I tools/ci_changes.py outputs", job(DOCKER, "changes"))

    def test_the_test_suites_run_unless_the_change_is_only_documentation(self):
        for name in ("python", "python-postgres", "web"):
            with self.subTest(name):
                self.assertIn("    needs: changes\n    if: needs.changes.outputs.code == 'true'\n", job(CI, name))
        self.assertIn("    needs: changes\n    if: needs.changes.outputs.docs_only == 'true'\n", job(CI, "python-docs"))
        self.assertIn("python3 -I tools/ci_changes.py docs-tests", job(CI, "python-docs"))
        for name in ("generated", "fleet-checks", "semgrep-rules"):
            with self.subTest(name):
                self.assertNotIn("needs:", job(CI, name))
                self.assertNotIn("\n    if:", job(CI, name))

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

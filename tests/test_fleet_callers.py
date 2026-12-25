import json
import re
import unittest
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github/workflows"
FLEETS_TRIGGER_LABELS = ["security", "safety-critical"]


def job_of(name):
    workflow = (WORKFLOWS / name).read_text()
    return workflow[workflow.index("\njobs:\n") :]


def key_of(job, key, following):
    return job[job.index(f"\n    {key}:") : job.index(f"\n    {following}:")]


class AgentReviewCallerTests(unittest.TestCase):
    def setUp(self):
        self.job = job_of("agent-review.yml")

    def test_a_label_starts_a_review_only_when_it_is_one_of_fleets_trigger_labels(self):
        condition = key_of(self.job, "if", "concurrency")
        listed = [json.loads(found) for found in re.findall(r"contains\(fromJSON\('(\[[^']+\])'\), github\.event\.label\.name\)", condition)]
        self.assertEqual(listed, [FLEETS_TRIGGER_LABELS])
        self.assertNotIn("second-review-labels:", self.job)

    def test_removing_keep_draft_starts_the_gate_and_only_the_owner_starts_a_review_by_removing_a_label(self):
        condition = key_of(self.job, "if", "concurrency")
        self.assertIn("(github.event.action == 'unlabeled' && github.event.label.name == 'keep-draft')", condition)
        self.assertIn("(github.event.action == 'labeled' || github.event.sender.login == github.repository_owner)", condition)

    def test_a_label_run_shares_no_group_with_a_push_and_is_never_cancelled(self):
        concurrency = key_of(self.job, "concurrency", "permissions")
        self.assertIn("agent-review-pr-${{ github.event.pull_request.number }}-", concurrency)
        self.assertIn("contains(fromJSON('[\"labeled\", \"unlabeled\"]'), github.event.action) && 'label' || 'push'", concurrency)
        self.assertIn("cancel-in-progress: ${{ !contains(fromJSON('[\"labeled\", \"unlabeled\"]'), github.event.action) }}", concurrency)


class FleetSyncCallerTests(unittest.TestCase):
    def test_the_app_key_and_the_codex_token_are_passed_by_name(self):
        job = job_of("fleet-sync.yml")
        self.assertNotIn("secrets: inherit", job)
        passed = re.findall(r"^      ([A-Z_]+): \$\{\{ secrets\.([A-Z_]+) \}\}", job[job.index("\n    secrets:\n") :], re.M)
        self.assertEqual(passed, [(name, name) for name in ("FLEET_BOT_PRIVATE_KEY", "CODEX_TRIGGER_TOKEN")])


if __name__ == "__main__":
    unittest.main()

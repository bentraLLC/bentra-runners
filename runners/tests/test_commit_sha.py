import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

from test_worker_workflow_path import _build_job, _run  # noqa: E402
from worker import WorkflowRunner  # noqa: E402

SHA = "0123456789abcdef0123456789abcdef01234567"
WORKFLOW = {"steps": [{"name": "Init", "run": "echo hi"}]}


class HeadCommitShaTests(unittest.TestCase):
    def test_reads_head_of_a_real_checkout(self):
        with tempfile.TemporaryDirectory() as repo_dir:
            git = ["git", "-C", repo_dir, "-c", "user.name=t", "-c", "user.email=t@t"]
            subprocess.run(["git", "init", "-q", repo_dir], check=True)
            subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
            expected = subprocess.run(
                [*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
            ).stdout.strip()
            self.assertEqual(WorkflowRunner.head_commit_sha(repo_dir), expected)

    def test_non_repo_returns_empty(self):
        with tempfile.TemporaryDirectory() as not_a_repo:
            self.assertEqual(WorkflowRunner.head_commit_sha(not_a_repo), "")


class CompletionCarriesCommitShaTests(unittest.TestCase):
    def test_vcs_job_reports_cloned_sha(self):
        with patch.object(WorkflowRunner, "head_commit_sha", return_value=SHA):
            runner = _run(_build_job(), WORKFLOW)
        self.assertEqual(runner.post_completion.call_args.args[1]["commit_sha"], SHA)

    def test_local_source_job_reports_no_sha(self):
        job = _build_job(top_level_extra={"source": {"files": [], "version_number": 1}})
        with patch.object(WorkflowRunner, "head_commit_sha", return_value=SHA) as head:
            runner = _run(job, WORKFLOW)
        head.assert_not_called()
        self.assertEqual(runner.post_completion.call_args.args[1].get("commit_sha", ""), "")

    def test_post_completion_payload_includes_commit_sha(self):
        runner = WorkflowRunner()
        runner._session = MagicMock()
        runner._session.post.return_value.status_code = 200
        runner.post_completion("job-1", {
            "run_id": "run-1", "status": "success", "steps": [], "error": "",
            "started_at": "a", "completed_at": "b", "commit_sha": SHA,
        })
        payload = runner._session.post.call_args.kwargs["json"]
        self.assertEqual(payload["commit_sha"], SHA)


class CloneRefTests(unittest.TestCase):
    def _cloned_ref(self, repo_extra):
        with patch.object(WorkflowRunner, "head_commit_sha", return_value=SHA):
            runner = _run(_build_job(repo_extra=repo_extra), WORKFLOW)
        return runner.clone_repository.call_args.args[1]

    def test_branch_mode_clones_branch(self):
        self.assertEqual(self._cloned_ref({"tracking_mode": "branch", "tag": "v1"}), "main")

    def test_tag_mode_clones_tag(self):
        self.assertEqual(self._cloned_ref({"tracking_mode": "tag", "tag": "v1.2.0"}), "v1.2.0")

    def test_tag_mode_without_tag_falls_back_to_branch(self):
        self.assertEqual(self._cloned_ref({"tracking_mode": "tag", "tag": ""}), "main")


if __name__ == "__main__":
    unittest.main()

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

from worker import WorkflowRunner


class WorkerVCSAuthTests(unittest.TestCase):
    def _build_job(self, auth_type, vcs_connector_override=..., vcs_type="github", repo_url=None):
        vcs_connector = (
            {
                "id": "connector-1",
                "vcs_type": vcs_type,
                "auth_type": auth_type,
                "owner": "example-org",
                "client_id": None,
            }
            if vcs_connector_override is ...
            else vcs_connector_override
        )
        return {
            "job_id": "job-1",
            "organization_id": "org-1",
            "run_id": "run-1",
            "execution_id": "exec-1",
            "workflow_id": "wf-1",
            "workflow_slug": "my-workflow",
            "workflow_type": "generic",
            "runner_pool_id": None,
            "queued_at": "2026-01-01T00:00:00Z",
            "repo": {
                "url": repo_url or "https://github.com/example/repo.git",
                "branch": "main",
                "working_directory": "",
                "workflow_file_path": ".bento/workflow/workflow.yml",
            },
            "vcs_connector": vcs_connector,
            "openbao": {"mount_point": "bento", "variable_collection_ids": [], "variables": []},
            "form_data": {},
        }

    def _make_mock_executor(self, step_result=None):
        mock_executor = MagicMock()
        mock_executor.timeout = 1800
        mock_executor.setup_workflow_tools.return_value = {"errors": []}
        mock_executor.install_dependencies.return_value = []
        if step_result:
            mock_executor.execute_step.return_value = step_result
        return mock_executor

    def _run_process_job_for_auth_type(self, auth_type):
        runner = WorkflowRunner()
        runner.post_completion = MagicMock()
        runner.vcs_credentials_client.fetch_token = MagicMock(return_value="token-123")
        runner.clone_repository = MagicMock(return_value=True)
        runner.load_workflow = MagicMock(
            return_value={"steps": [{"name": "Init", "run": "echo hello"}]}
        )

        fake_step_result = {
            "name": "Init",
            "status": "success",
            "started_at": "2026-01-01T00:00:00",
            "completed_at": "2026-01-01T00:00:01",
            "exit_code": 0,
            "stdout": "",
            "stderr": "",
            "tool_versions": {},
        }

        job = self._build_job(auth_type)
        with (
            patch("worker.LOG_STREAMING_ENABLED", False),
            patch("worker.WorkflowExecutor") as mock_executor_class,
            patch.object(runner.secrets_client, "fetch_run_secrets", return_value={}),
        ):
            mock_executor_class.return_value = self._make_mock_executor(fake_step_result)
            runner.process_job(job)

        runner.clone_repository.assert_called_once()
        clone_call = runner.clone_repository.call_args
        self.assertEqual(clone_call.args[2], "token-123")
        self.assertEqual(runner.post_completion.call_count, 1)

    def test_process_job_pat_clones_with_fetched_token(self):
        self._run_process_job_for_auth_type("pat")

    def test_process_job_github_app_clones_with_fetched_token(self):
        self._run_process_job_for_auth_type("github_app")

    def test_process_job_threads_vcs_type_from_connector(self):
        runner = WorkflowRunner()
        runner.post_completion = MagicMock()
        runner.vcs_credentials_client.fetch_token = MagicMock(return_value="token-123")
        runner.clone_repository = MagicMock(return_value=True)
        runner.load_workflow = MagicMock(
            return_value={"steps": [{"name": "Init", "run": "echo hello"}]}
        )

        fake_step_result = {
            "name": "Init",
            "status": "success",
            "started_at": "2026-01-01T00:00:00",
            "completed_at": "2026-01-01T00:00:01",
            "exit_code": 0,
            "stdout": "",
            "stderr": "",
            "tool_versions": {},
        }

        job = self._build_job("pat", vcs_type="gitlab", repo_url="https://gitlab.com/example/repo.git")
        with (
            patch("worker.LOG_STREAMING_ENABLED", False),
            patch("worker.WorkflowExecutor") as mock_executor_class,
            patch.object(runner.secrets_client, "fetch_run_secrets", return_value={}),
        ):
            mock_executor_class.return_value = self._make_mock_executor(fake_step_result)
            runner.process_job(job)

        runner.clone_repository.assert_called_once()
        clone_call = runner.clone_repository.call_args
        self.assertEqual(clone_call.kwargs.get("vcs_type"), "gitlab")

    def test_vcs_credentials_fetch_failure_captured_in_result(self):
        runner = WorkflowRunner()
        runner.post_completion = MagicMock()
        runner.vcs_credentials_client.fetch_token = MagicMock(
            side_effect=RuntimeError("VCS connector not found: connector-1")
        )
        runner.clone_repository = MagicMock()

        job = self._build_job("pat")
        with patch("worker.LOG_STREAMING_ENABLED", False):
            runner.process_job(job)

        self.assertEqual(runner.clone_repository.call_count, 0)
        posted_result = runner.post_completion.call_args.args[1]
        self.assertIn("Failed to fetch VCS credentials", posted_result["error"])
        self.assertIn("connector-1", posted_result["error"])

    @patch("worker.Repo.clone_from")
    def test_clone_injects_github_credentials_by_default(self, mock_clone_from):
        token = "ghp-secret-token"
        runner = WorkflowRunner()
        with tempfile.TemporaryDirectory(prefix="runner-test-") as target_dir:
            success = runner.clone_repository(
                repo_url="https://github.com/example/repo.git",
                branch="main",
                token=token,
                target_dir=target_dir,
            )

        self.assertTrue(success)
        cloned_url = mock_clone_from.call_args.args[0]
        self.assertEqual(cloned_url, f"https://x-access-token:{token}@github.com/example/repo.git")

    @patch("worker.Repo.clone_from")
    def test_clone_injects_gitlab_oauth2_credentials(self, mock_clone_from):
        token = "glpat-secret-token"
        runner = WorkflowRunner()
        with tempfile.TemporaryDirectory(prefix="runner-test-") as target_dir:
            success = runner.clone_repository(
                repo_url="https://gitlab.com/example/repo.git",
                branch="main",
                token=token,
                target_dir=target_dir,
                vcs_type="gitlab",
            )

        self.assertTrue(success)
        cloned_url = mock_clone_from.call_args.args[0]
        self.assertEqual(cloned_url, f"https://oauth2:{token}@gitlab.com/example/repo.git")

    @patch("worker.Repo.clone_from")
    def test_clone_skips_injection_for_unregistered_vcs_type(self, mock_clone_from):
        token = "some-token"
        runner = WorkflowRunner()
        with tempfile.TemporaryDirectory(prefix="runner-test-") as target_dir:
            success = runner.clone_repository(
                repo_url="https://bitbucket.org/example/repo.git",
                branch="main",
                token=token,
                target_dir=target_dir,
                vcs_type="bitbucket",
            )

        self.assertTrue(success)
        cloned_url = mock_clone_from.call_args.args[0]
        self.assertEqual(cloned_url, "https://bitbucket.org/example/repo.git")

    @patch("worker.Repo.clone_from")
    def test_clone_rejects_unsafe_branch_or_url(self, mock_clone_from):
        runner = WorkflowRunner()
        cases = [
            ("https://github.com/example/repo.git", "--upload-pack=touch /tmp/pwned"),
            ("https://github.com/example/repo.git", "main\n--template=/tmp"),
            ("https://github.com/example/repo.git", "main branch"),
            ("https://github.com/example/repo.git", ""),
            ("ext::sh -c touch% /tmp/pwned", "main"),
            ("file:///etc", "main"),
            ("--upload-pack=touch /tmp/pwned", "main"),
            ("https://$HOME@github.com/example/repo.git", "main"),
        ]
        for repo_url, branch in cases:
            with self.subTest(repo_url=repo_url, branch=branch):
                execution_logger = MagicMock()
                with tempfile.TemporaryDirectory(prefix="runner-test-") as target_dir:
                    success = runner.clone_repository(
                        repo_url=repo_url,
                        branch=branch,
                        token="token-123",
                        target_dir=target_dir,
                        execution_logger=execution_logger,
                    )

                self.assertFalse(success)
                self.assertEqual(execution_logger.audit.call_args.args[0], "git_clone_rejected")
        mock_clone_from.assert_not_called()

    @patch("worker.Repo.clone_from")
    def test_clone_accepts_tag_and_nested_branch_names(self, mock_clone_from):
        runner = WorkflowRunner()
        for branch in ("v1.2.3", "feature/new-thing", "release_2026.10"):
            with self.subTest(branch=branch):
                with tempfile.TemporaryDirectory(prefix="runner-test-") as target_dir:
                    self.assertTrue(runner.clone_repository(
                        repo_url="http://gitea.local:3000/example/repo.git",
                        branch=branch,
                        token=None,
                        target_dir=target_dir,
                    ))

    @patch("worker.Repo.clone_from")
    def test_clone_failure_audit_redacts_token(self, mock_clone_from):
        token = "super-secret-token"
        runner = WorkflowRunner()
        execution_logger = MagicMock()
        with tempfile.TemporaryDirectory(prefix="runner-test-") as target_dir:
            mock_clone_from.side_effect = RuntimeError(
                f"fatal: could not read from https://x-access-token:{token}@github.com/example/repo.git"
            )

            success = runner.clone_repository(
                repo_url="https://github.com/example/repo.git",
                branch="main",
                token=token,
                target_dir=target_dir,
                execution_logger=execution_logger,
            )

        self.assertFalse(success)
        self.assertTrue(execution_logger.audit.called)
        last_call = execution_logger.audit.call_args_list[-1]
        audit_kwargs = last_call.kwargs
        self.assertEqual(last_call.args[0], "git_clone_failed")
        self.assertIn("***", audit_kwargs.get("error", ""))
        self.assertNotIn(token, audit_kwargs.get("error", ""))

    def test_empty_steps_fails_with_clear_error(self):
        runner = WorkflowRunner()
        runner.post_completion = MagicMock()
        runner.vcs_credentials_client.fetch_token = MagicMock(return_value="token-123")
        runner.clone_repository = MagicMock(return_value=True)
        runner.load_workflow = MagicMock(return_value={"name": "No Steps", "steps": []})

        job = self._build_job("pat")
        with (
            patch("worker.LOG_STREAMING_ENABLED", False),
            patch("worker.WorkflowExecutor") as mock_executor_class,
            patch.object(runner.secrets_client, "fetch_run_secrets", return_value={}),
        ):
            mock_executor_class.return_value = self._make_mock_executor()
            runner.process_job(job)

        posted_result = runner.post_completion.call_args.args[1]
        self.assertEqual(posted_result["status"], "failed")
        self.assertIn("no executable steps", posted_result["error"])

    def test_steps_without_run_fail_with_clear_error(self):
        runner = WorkflowRunner()
        runner.post_completion = MagicMock()
        runner.vcs_credentials_client.fetch_token = MagicMock(return_value="token-123")
        runner.clone_repository = MagicMock(return_value=True)
        runner.load_workflow = MagicMock(
            return_value={"name": "No Executable Steps", "steps": [{"name": "Missing Run"}]}
        )

        job = self._build_job("pat")
        with (
            patch("worker.LOG_STREAMING_ENABLED", False),
            patch("worker.WorkflowExecutor") as mock_executor_class,
            patch.object(runner.secrets_client, "fetch_run_secrets", return_value={}),
        ):
            mock_executor_class.return_value = self._make_mock_executor()
            runner.process_job(job)

        posted_result = runner.post_completion.call_args.args[1]
        self.assertEqual(posted_result["status"], "failed")
        self.assertIn("no executable steps", posted_result["error"])

    def test_valid_run_step_still_succeeds(self):
        runner = WorkflowRunner()
        runner.post_completion = MagicMock()
        runner.vcs_credentials_client.fetch_token = MagicMock(return_value="token-123")
        runner.clone_repository = MagicMock(return_value=True)
        runner.load_workflow = MagicMock(
            return_value={"name": "Valid Workflow", "steps": [{"name": "Init", "run": "tofu init"}]}
        )

        fake_step_result = {
            "name": "Init",
            "status": "success",
            "started_at": "2026-01-01T00:00:00",
            "completed_at": "2026-01-01T00:00:01",
            "exit_code": 0,
            "stdout": "",
            "stderr": "",
            "tool_versions": {},
        }

        job = self._build_job("github_app")
        with (
            patch("worker.LOG_STREAMING_ENABLED", False),
            patch("worker.WorkflowExecutor") as mock_executor_class,
            patch.object(runner.secrets_client, "fetch_run_secrets", return_value={}),
        ):
            mock_executor_class.return_value = self._make_mock_executor(fake_step_result)
            runner.process_job(job)

        posted_result = runner.post_completion.call_args.args[1]
        self.assertEqual(posted_result["status"], "success")
        self.assertEqual(len(posted_result["steps"]), 1)

    def test_public_repo_skips_vcs_credentials_fetch(self):
        runner = WorkflowRunner()
        runner.post_completion = MagicMock()
        runner.vcs_credentials_client.fetch_token = MagicMock()
        runner.clone_repository = MagicMock(return_value=True)
        runner.load_workflow = MagicMock(
            return_value={"steps": [{"name": "Init", "run": "echo hello"}]}
        )

        fake_step_result = {
            "name": "Init",
            "status": "success",
            "started_at": "2026-01-01T00:00:00",
            "completed_at": "2026-01-01T00:00:01",
            "exit_code": 0,
            "stdout": "",
            "stderr": "",
            "tool_versions": {},
        }

        job = self._build_job(auth_type=None, vcs_connector_override=None)
        with (
            patch("worker.LOG_STREAMING_ENABLED", False),
            patch("worker.WorkflowExecutor") as mock_executor_class,
            patch.object(runner.secrets_client, "fetch_run_secrets", return_value={}),
        ):
            mock_executor_class.return_value = self._make_mock_executor(fake_step_result)
            runner.process_job(job)

        runner.vcs_credentials_client.fetch_token.assert_not_called()
        runner.clone_repository.assert_called_once()
        clone_call = runner.clone_repository.call_args
        self.assertIsNone(clone_call.args[2])
        self.assertEqual(clone_call.kwargs.get("vcs_type"), "github")

    def test_post_completion_includes_required_fields(self):
        runner = WorkflowRunner()
        runner.post_completion = MagicMock()
        runner.vcs_credentials_client.fetch_token = MagicMock(return_value="token-123")
        runner.clone_repository = MagicMock(return_value=True)
        runner.load_workflow = MagicMock(
            return_value={"steps": [{"name": "Deploy", "run": "tofu apply"}]}
        )

        fake_step_result = {
            "name": "Deploy",
            "status": "success",
            "started_at": "2026-01-01T00:00:00",
            "completed_at": "2026-01-01T00:00:05",
            "exit_code": 0,
            "stdout": "Apply complete!",
            "stderr": "",
            "tool_versions": {},
        }

        job = self._build_job("pat")
        with (
            patch("worker.LOG_STREAMING_ENABLED", False),
            patch("worker.WorkflowExecutor") as mock_executor_class,
            patch.object(runner.secrets_client, "fetch_run_secrets", return_value={}),
        ):
            mock_executor_class.return_value = self._make_mock_executor(fake_step_result)
            runner.process_job(job)

        posted_result = runner.post_completion.call_args.args[1]
        for field in ("run_id", "status", "steps", "error", "started_at", "completed_at"):
            self.assertIn(field, posted_result, msg=f"Missing required field: {field}")
        self.assertEqual(posted_result["run_id"], "run-1")
        self.assertEqual(posted_result["status"], "success")


if __name__ == "__main__":
    unittest.main()

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

from worker import WorkflowRunner


class WorkerVCSAuthTests(unittest.TestCase):
    def _build_message(self, auth_type):
        return {
            "execution_id": "exec-1",
            "workflow_id": "wf-1",
            "repo_url": "https://github.com/example/repo.git",
            "repo_branch": "main",
            "workflow_file_path": ".bento/WORKFLOW/workflow.yml",
            "vcs_connector": {
                "id": "connector-1",
                "vcs_type": "github",
                "auth_type": auth_type,
            },
            "workflow": {},
        }

    def _run_process_message_for_auth_type(self, auth_type):
        runner = WorkflowRunner()
        runner.publish_result = MagicMock()
        runner.publish_to_retry_queue = MagicMock()
        runner.publish_to_dlq = MagicMock()
        runner.vcs_credentials_client.fetch_token = MagicMock(return_value="token-123")
        runner.clone_repository = MagicMock(return_value=True)
        runner.load_workflow = MagicMock(return_value={"steps": []})

        channel = MagicMock()
        method = SimpleNamespace(delivery_tag="tag-1")

        payload = self._build_message(auth_type)
        with patch("worker.LOG_STREAMING_ENABLED", False):
            runner.process_message(channel, method, None, json.dumps(payload).encode())

        runner.clone_repository.assert_called_once()
        clone_call = runner.clone_repository.call_args
        self.assertEqual(clone_call.args[2], "token-123")
        self.assertEqual(runner.publish_result.call_count, 1)

    def test_process_message_pat_clones_with_fetched_token(self):
        self._run_process_message_for_auth_type("pat")

    def test_process_message_github_app_clones_with_fetched_token(self):
        self._run_process_message_for_auth_type("github_app")

    def test_unknown_auth_type_fails_with_clear_error(self):
        runner = WorkflowRunner()
        runner.publish_result = MagicMock()
        runner.publish_to_retry_queue = MagicMock()
        runner.publish_to_dlq = MagicMock()
        runner.clone_repository = MagicMock()
        runner.load_workflow = MagicMock(return_value={"steps": []})

        channel = MagicMock()
        method = SimpleNamespace(delivery_tag="tag-1")
        payload = self._build_message("oauth")

        with patch("worker.LOG_STREAMING_ENABLED", False):
            runner.process_message(channel, method, None, json.dumps(payload).encode())

        self.assertEqual(runner.clone_repository.call_count, 0)
        published_result = runner.publish_result.call_args.args[0]
        self.assertIn("Unsupported vcs_connector auth_type", published_result["error"])
        self.assertIn("auth_type=oauth", published_result["error"])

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
        runner.publish_result = MagicMock()
        runner.publish_to_retry_queue = MagicMock()
        runner.publish_to_dlq = MagicMock()
        runner.vcs_credentials_client.fetch_token = MagicMock(return_value="token-123")
        runner.clone_repository = MagicMock(return_value=True)
        runner.load_workflow = MagicMock(return_value={"name": "No Steps", "steps": []})

        channel = MagicMock()
        method = SimpleNamespace(delivery_tag="tag-1")
        payload = self._build_message("pat")

        with patch("worker.LOG_STREAMING_ENABLED", False), patch("worker.ensure_openbao_token_in_env", return_value=None):
            runner.process_message(channel, method, None, json.dumps(payload).encode())

        published_result = runner.publish_result.call_args.args[0]
        self.assertEqual(published_result["status"], "failed_permanently")
        self.assertIn("no executable steps", published_result["error"])

    def test_steps_without_run_fail_with_clear_error(self):
        runner = WorkflowRunner()
        runner.publish_result = MagicMock()
        runner.publish_to_retry_queue = MagicMock()
        runner.publish_to_dlq = MagicMock()
        runner.vcs_credentials_client.fetch_token = MagicMock(return_value="token-123")
        runner.clone_repository = MagicMock(return_value=True)
        runner.load_workflow = MagicMock(
            return_value={"name": "No Executable Steps", "steps": [{"name": "Missing Run"}]}
        )

        channel = MagicMock()
        method = SimpleNamespace(delivery_tag="tag-1")
        payload = self._build_message("pat")

        with patch("worker.LOG_STREAMING_ENABLED", False), patch("worker.ensure_openbao_token_in_env", return_value=None):
            runner.process_message(channel, method, None, json.dumps(payload).encode())

        published_result = runner.publish_result.call_args.args[0]
        self.assertEqual(published_result["status"], "failed_permanently")
        self.assertIn("no executable steps", published_result["error"])

    def test_valid_run_step_still_succeeds(self):
        runner = WorkflowRunner()
        runner.publish_result = MagicMock()
        runner.publish_to_retry_queue = MagicMock()
        runner.publish_to_dlq = MagicMock()
        runner.vcs_credentials_client.fetch_token = MagicMock(return_value="token-123")
        runner.clone_repository = MagicMock(return_value=True)
        runner.load_workflow = MagicMock(
            return_value={"name": "Valid Workflow", "steps": [{"name": "Init", "run": "tofu init"}]}
        )

        channel = MagicMock()
        method = SimpleNamespace(delivery_tag="tag-1")
        payload = self._build_message("github_app")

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

        with (
            patch("worker.LOG_STREAMING_ENABLED", False),
            patch("worker.ensure_openbao_token_in_env", return_value=None),
            patch("worker.WorkflowExecutor.execute_step", return_value=fake_step_result),
        ):
            runner.process_message(channel, method, None, json.dumps(payload).encode())

        published_result = runner.publish_result.call_args.args[0]
        self.assertEqual(published_result["status"], "success")
        self.assertEqual(len(published_result["steps"]), 1)


if __name__ == "__main__":
    unittest.main()

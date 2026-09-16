import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

from worker import DEFAULT_WORKFLOW_FILE_PATH, WorkflowRunner


def _build_job(repo_extra=None, top_level_extra=None):
    job = {
        "job_id": "job-1",
        "organization_id": "org-1",
        "deployment_id": "deploy-1",
        "execution_id": "exec-1",
        "workflow_id": "wf-1",
        "workflow_slug": "my-workflow",
        "workflow_type": "request",
        "runner_pool_id": None,
        "queued_at": "2026-01-01T00:00:00Z",
        "repo": {
            "url": "https://github.com/example/repo.git",
            "tracking_mode": "branch",
            "branch": "main",
            "tag": "",
            **(repo_extra or {}),
        },
        "vcs_connector": None,
        "source": None,
        "openbao": {"mount_point": "bento", "variable_collection_ids": [], "variables": []},
        "form_data": {},
        "runtime_variables": {},
        **(top_level_extra or {}),
    }
    return job


def _mock_executor():
    executor = MagicMock()
    executor.timeout = 1800
    executor.setup_workflow_tools.return_value = {"errors": []}
    executor.install_dependencies.return_value = []
    executor.execute_step.return_value = {
        "name": "Init",
        "status": "success",
        "started_at": "2026-01-01T00:00:00",
        "completed_at": "2026-01-01T00:00:01",
        "exit_code": 0,
        "stdout": "",
        "stderr": "",
        "tool_versions": {},
    }
    return executor


def _run(job, load_workflow_return, log_streaming=False, log_publisher_cls=None):
    runner = WorkflowRunner()
    runner.post_completion = MagicMock()
    runner.clone_repository = MagicMock(return_value=True)
    runner.load_workflow = MagicMock(return_value=load_workflow_return)

    patches = [
        patch("worker.LOG_STREAMING_ENABLED", log_streaming),
        patch("worker.WorkflowExecutor", return_value=_mock_executor()),
        patch("worker.ensure_openbao_token_in_env", return_value=None),
    ]
    if log_publisher_cls is not None:
        patches.append(patch("worker.LogPublisher", log_publisher_cls))
    with patches[0], patches[1], patches[2]:
        if log_publisher_cls is not None:
            with patches[3]:
                runner.process_job(job)
        else:
            runner.process_job(job)
    return runner


class WorkflowFilePathResolutionTests(unittest.TestCase):
    def test_default_path_is_lowercase_canonical(self):
        self.assertEqual(DEFAULT_WORKFLOW_FILE_PATH, ".bento/workflow/workflow.yml")

    def test_uses_repo_workflow_file_path_from_payload(self):
        job = _build_job(repo_extra={"workflow_file_path": "custom/dir/wf.yml"})
        runner = _run(job, {"steps": [{"name": "Init", "run": "echo hi"}]})

        runner.load_workflow.assert_called_once()
        self.assertEqual(runner.load_workflow.call_args.args[1], "custom/dir/wf.yml")

    def test_falls_back_to_legacy_top_level_key(self):
        job = _build_job(top_level_extra={"workflow_file_path": "legacy/wf.yml"})
        runner = _run(job, {"steps": [{"name": "Init", "run": "echo hi"}]})

        self.assertEqual(runner.load_workflow.call_args.args[1], "legacy/wf.yml")

    def test_falls_back_to_canonical_default_when_absent(self):
        job = _build_job()
        runner = _run(job, {"steps": [{"name": "Init", "run": "echo hi"}]})

        self.assertEqual(runner.load_workflow.call_args.args[1], DEFAULT_WORKFLOW_FILE_PATH)

    def test_empty_repo_path_falls_back_to_default(self):
        job = _build_job(repo_extra={"workflow_file_path": ""})
        runner = _run(job, {"steps": [{"name": "Init", "run": "echo hi"}]})

        self.assertEqual(runner.load_workflow.call_args.args[1], DEFAULT_WORKFLOW_FILE_PATH)

    def test_missing_workflow_error_names_the_path(self):
        job = _build_job(repo_extra={"workflow_file_path": "nope/wf.yml"})
        runner = _run(job, None)

        posted = runner.post_completion.call_args.args[1]
        self.assertEqual(posted["status"], "failed")
        self.assertIn("nope/wf.yml", posted["error"])


class SetupFailureLogPublishingTests(unittest.TestCase):
    def test_pre_step_failure_is_published_to_run_log(self):
        publisher = MagicMock()
        publisher_cls = MagicMock(return_value=publisher)

        job = _build_job(repo_extra={"workflow_file_path": "nope/wf.yml"})
        _run(job, None, log_streaming=True, log_publisher_cls=publisher_cls)

        publisher.publish_line.assert_called_once()
        step_name, stream, content = publisher.publish_line.call_args.args
        self.assertEqual(stream, "stderr")
        self.assertIn("nope/wf.yml", content)
        publisher.close.assert_called_once_with(status="failed")

    def test_successful_run_does_not_publish_setup_error(self):
        publisher = MagicMock()
        publisher_cls = MagicMock(return_value=publisher)

        job = _build_job()
        _run(
            job,
            {"steps": [{"name": "Init", "run": "echo hi"}]},
            log_streaming=True,
            log_publisher_cls=publisher_cls,
        )

        publisher.publish_line.assert_not_called()
        publisher.close.assert_called_once_with(status="success")


if __name__ == "__main__":
    unittest.main()

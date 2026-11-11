import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

import os
import tempfile

from worker import DEFAULT_WORKFLOW_FILE_PATH, WorkflowRunner, _run_directory


def _build_job(source_extra=None, top_level_extra=None):
    """A repository-workflow job: its version is a snapshot the runner downloads."""
    job = {
        "job_id": "job-1",
        "organization_id": "org-1",
        "run_id": "run-1",
        "execution_id": "exec-1",
        "workflow_id": "wf-1",
        "workflow_slug": "my-workflow",
        "workflow_type": "request",
        "runner_pool_id": None,
        "queued_at": "2026-01-01T00:00:00Z",
        "vcs_connector": None,
        "source": {
            "version_number": 3,
            "workflow_file_path": "workflow.yml",
            "commit_sha": "a" * 40,
            "snapshot": {"sha256": "b" * 64, "size": 100},
            **(source_extra or {}),
        },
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
    runner.snapshot_client.fetch = MagicMock(return_value=False)
    runner.load_workflow = MagicMock(return_value=load_workflow_return)

    patches = [
        patch("worker.LOG_STREAMING_ENABLED", log_streaming),
        patch("worker.WorkflowExecutor", return_value=_mock_executor()),
        patch.object(runner.secrets_client, "fetch_run_secrets", return_value={}),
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
        self.assertEqual(DEFAULT_WORKFLOW_FILE_PATH, "workflow.yml")

    def test_uses_the_versions_workflow_file_path(self):
        job = _build_job(source_extra={"workflow_file_path": "custom/dir/wf.yml"})
        runner = _run(job, {"steps": [{"name": "Init", "run": "echo hi"}]})

        runner.load_workflow.assert_called_once()
        self.assertEqual(runner.load_workflow.call_args.args[1], "custom/dir/wf.yml")
        runner.snapshot_client.fetch.assert_called_once()
        self.assertEqual(runner.snapshot_client.fetch.call_args.args[:3], ("job-1", "b" * 64, 100))

    def test_empty_path_falls_back_to_default(self):
        job = _build_job(source_extra={"workflow_file_path": ""})
        runner = _run(job, {"steps": [{"name": "Init", "run": "echo hi"}]})

        self.assertEqual(runner.load_workflow.call_args.args[1], DEFAULT_WORKFLOW_FILE_PATH)

    def test_missing_workflow_error_names_the_path(self):
        job = _build_job(source_extra={"workflow_file_path": "nope/wf.yml"})
        runner = _run(job, None)

        posted = runner.post_completion.call_args.args[1]
        self.assertEqual(posted["status"], "failed")
        self.assertIn("nope/wf.yml", posted["error"])

    def test_inline_files_skip_the_download(self):
        job = _build_job(top_level_extra={"source": {"files": [], "version_number": 1}})
        runner = _run(job, {"steps": [{"name": "Init", "run": "echo hi"}]})

        runner.snapshot_client.fetch.assert_not_called()
        self.assertEqual(runner.load_workflow.call_args.args[1], DEFAULT_WORKFLOW_FILE_PATH)

    def test_job_without_a_version_fails(self):
        runner = _run(_build_job(top_level_extra={"source": None}), None)

        posted = runner.post_completion.call_args.args[1]
        self.assertEqual(posted["status"], "failed")
        self.assertIn("no workflow version", posted["error"])


class WorkingDirectoryTests(unittest.TestCase):
    """Steps start in the version's working directory; the workflow file is still found
    from the workspace root."""

    def _run_in(self, working_directory, make=("inventory",)):
        job = _build_job(source_extra={
            "working_directory": working_directory,
            "workflow_file_path": "inventory/workflow.yml",
        })
        runner = WorkflowRunner()
        runner.post_completion = MagicMock()
        runner.load_workflow = MagicMock(
            return_value={"steps": [{"name": "Init", "run": "echo hi"}]}
        )

        def extract(job_id, sha256, size, workspace_dir):
            for folder in make:
                os.makedirs(os.path.join(workspace_dir, folder))

        runner.snapshot_client.fetch = MagicMock(side_effect=extract)
        with (
            patch("worker.LOG_STREAMING_ENABLED", False),
            patch("worker.WorkflowExecutor", return_value=_mock_executor()) as executor_cls,
            patch.object(runner.secrets_client, "fetch_run_secrets", return_value={}),
        ):
            runner.process_job(job)
        return runner, executor_cls

    def test_executor_runs_in_the_working_directory(self):
        runner, executor_cls = self._run_in("inventory")

        workspace = runner.load_workflow.call_args.args[0]
        self.assertEqual(runner.load_workflow.call_args.args[1], "inventory/workflow.yml")
        self.assertEqual(
            executor_cls.call_args.args[0], os.path.join(os.path.realpath(workspace), "inventory")
        )
        self.assertEqual(runner.post_completion.call_args.args[1]["status"], "success")

    def test_no_working_directory_runs_at_the_workspace_root(self):
        runner, executor_cls = self._run_in("")

        self.assertEqual(executor_cls.call_args.args[0], runner.load_workflow.call_args.args[0])

    def test_missing_working_directory_fails_the_job(self):
        runner, executor_cls = self._run_in("nowhere")

        posted = runner.post_completion.call_args.args[1]
        self.assertEqual(posted["status"], "failed")
        self.assertIn("working directory 'nowhere'", posted["error"])
        executor_cls.assert_not_called()

    def test_run_directory_stays_inside_the_workspace(self):
        with tempfile.TemporaryDirectory() as workspace:
            os.makedirs(os.path.join(workspace, "a", "b"))
            self.assertEqual(_run_directory(workspace, ""), workspace)
            self.assertEqual(_run_directory(workspace, None), workspace)
            self.assertEqual(
                _run_directory(workspace, "a/b"), os.path.join(os.path.realpath(workspace), "a", "b")
            )
            for escape in ("..", "../outside", "/etc", "a/../..", "a/missing"):
                self.assertIsNone(_run_directory(workspace, escape), escape)

    def test_steps_reach_sibling_folders_from_the_working_directory(self):
        from worker import WorkflowExecutor

        with tempfile.TemporaryDirectory() as workspace:
            os.makedirs(os.path.join(workspace, "inventory"))
            os.makedirs(os.path.join(workspace, "tools"))
            with open(os.path.join(workspace, "tools", "shared.txt"), "w") as fh:
                fh.write("shared-content\n")
            executor = WorkflowExecutor(
                _run_directory(workspace, "inventory"), {}, workflow_config={}
            )
            outcome = executor.execute_step(
                "Read", "basename \"$PWD\" && cat ../tools/shared.txt"
            )

        self.assertEqual(outcome["status"], "success", outcome)
        self.assertIn("inventory", outcome["stdout"])
        self.assertIn("shared-content", outcome["stdout"])


def _mock_publisher():
    publisher = MagicMock()
    publisher.publish_plan.return_value = (True, "")
    return publisher


class SetupFailureLogPublishingTests(unittest.TestCase):
    def test_pre_step_failure_is_published_to_run_log(self):
        publisher = _mock_publisher()
        publisher_cls = MagicMock(return_value=publisher)

        job = _build_job(source_extra={"workflow_file_path": "nope/wf.yml"})
        _run(job, None, log_streaming=True, log_publisher_cls=publisher_cls)

        publisher.publish_line.assert_called_once()
        step_name, stream, content = publisher.publish_line.call_args.args
        self.assertEqual(stream, "stderr")
        self.assertIn("nope/wf.yml", content)
        publisher.close.assert_called_once_with(status="failed")

    def test_secret_fetch_failure_fails_job_and_is_published(self):
        publisher = _mock_publisher()
        publisher_cls = MagicMock(return_value=publisher)

        runner = WorkflowRunner()
        runner.post_completion = MagicMock()
        runner.snapshot_client.fetch = MagicMock(return_value=False)
        runner.load_workflow = MagicMock(
            return_value={"steps": [{"name": "Init", "run": "echo hi"}]}
        )
        executor = _mock_executor()
        with (
            patch("worker.LOG_STREAMING_ENABLED", True),
            patch("worker.LogPublisher", publisher_cls),
            patch("worker.WorkflowExecutor", return_value=executor),
            patch.object(
                runner.secrets_client, "fetch_run_secrets",
                side_effect=RuntimeError("Run not authorized for secrets: job-1"),
            ),
        ):
            runner.process_job(_build_job())

        posted = runner.post_completion.call_args.args[1]
        self.assertEqual(posted["status"], "failed")
        self.assertIn("Secret fetch failed", posted["error"])
        # Secrets are part of "Set up job": nothing after setup may run.
        executor.install_dependencies.assert_not_called()
        executor.execute_step.assert_not_called()

        published = [c.args for c in publisher.publish_line.call_args_list]
        self.assertTrue(
            any(stream == "stderr" and "Secret fetch failed" in content
                for _step, stream, content in published),
            published,
        )

    def test_step_failure_reason_is_also_published(self):
        publisher = _mock_publisher()
        publisher_cls = MagicMock(return_value=publisher)

        runner = WorkflowRunner()
        runner.post_completion = MagicMock()
        runner.snapshot_client.fetch = MagicMock(return_value=False)
        runner.load_workflow = MagicMock(
            return_value={"steps": [{"name": "Boom", "run": "exit 1"}]}
        )
        executor = _mock_executor()
        executor.execute_step.return_value = {
            "name": "Boom", "status": "failed", "started_at": "", "completed_at": "",
            "exit_code": 1, "stdout": "", "stderr": "", "tool_versions": {},
        }
        with (
            patch("worker.LOG_STREAMING_ENABLED", True),
            patch("worker.LogPublisher", publisher_cls),
            patch("worker.WorkflowExecutor", return_value=executor),
            patch.object(runner.secrets_client, "fetch_run_secrets", return_value={}),
        ):
            runner.process_job(_build_job())

        published = [c.args for c in publisher.publish_line.call_args_list]
        self.assertIn(("Runner", "stderr", "Step 'Boom' failed"), published)


class StepEnvironmentScrubTests(unittest.TestCase):
    def test_runner_and_secret_store_credentials_never_reach_steps(self):
        from worker import child_env_base

        with patch.dict(
            "os.environ",
            {
                "BENTRA_RUNNER_TOKEN": "rnr_secret",
                "BENTRA_PREFETCHED_JOB": '{"attempt_token": "t"}',
                "BENTRA_API_URL": "http://bento:8000",
                "OPENBAO_TOKEN": "s.abc",
                "BAO_ADDR": "http://bao",
                "VAULT_TOKEN": "v",
                "PATH": "/usr/bin",
            },
            clear=True,
        ):
            env = child_env_base()

        self.assertEqual(env, {"BENTRA_API_URL": "http://bento:8000", "PATH": "/usr/bin"})

    def test_workflow_executor_step_env_uses_scrubbed_base(self):
        import tempfile

        from worker import WorkflowExecutor

        with tempfile.TemporaryDirectory() as tmp:
            executor = WorkflowExecutor(tmp, {"region": "us"}, workflow_config={})
            executor.openbao_secrets = {"DB_PASS": "s3cret"}
            with patch.dict("os.environ", {"BENTRA_RUNNER_TOKEN": "rnr_secret"}):
                env = executor._prepare_environment()

        self.assertNotIn("BENTRA_RUNNER_TOKEN", env)
        self.assertEqual(env["REGION"], "us")
        self.assertEqual(env["DB_PASS"], "s3cret")

    def test_successful_run_does_not_publish_setup_error(self):
        publisher = _mock_publisher()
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

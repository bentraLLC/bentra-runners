"""WorkflowRunner.process_job: setup step, plan/ack, local source, step loop semantics."""
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

from test_worker_workflow_path import _build_job, _mock_executor  # noqa: E402
import masking  # noqa: E402
from worker import WorkflowRunner  # noqa: E402


def _step_result(name, status="success", **extra):
    return {
        "name": name, "status": status, "started_at": "", "completed_at": "",
        "exit_code": 0 if status == "success" else 1, "stdout": "", "stderr": "",
        "checks": [], "continue_on_error": False, "tool_versions": {}, **extra,
    }


class ProcessJobHarness(unittest.TestCase):
    def setUp(self):
        self.publisher = MagicMock()
        self.publisher.publish_plan.return_value = (True, "")
        self.executor = _mock_executor()
        self.runner = WorkflowRunner()
        self.runner.post_completion = MagicMock()
        self.runner.clone_repository = MagicMock(return_value=True)
        self.workflow = {"steps": [{"name": "Init", "run": "echo hi"}]}
        self.runner.load_workflow = MagicMock(side_effect=lambda *_a: self.workflow)
        self.secrets = MagicMock(return_value={})

    def run_job(self, job=None):
        with (
            patch("worker.LOG_STREAMING_ENABLED", True),
            patch("worker.LogPublisher", MagicMock(return_value=self.publisher)),
            patch("worker.WorkflowExecutor", return_value=self.executor),
            patch.object(self.runner.secrets_client, "fetch_run_secrets", self.secrets),
        ):
            self.runner.process_job(job or _build_job())
        return self.runner.post_completion.call_args.args[1]

    def events(self, kind):
        return [c.args[0] for c in self.publisher.publish_event.call_args_list
                if c.args[0]["type"] == kind]


class SetupStepAndPlanTests(ProcessJobHarness):
    def test_setup_step_starts_before_clone_and_ends_after_secrets(self):
        order = []
        self.runner.clone_repository.side_effect = lambda *a, **k: order.append("clone") or True
        self.secrets.side_effect = lambda *a, **k: order.append("secrets") or {}
        self.publisher.publish_event.side_effect = (
            lambda p: order.append(f"{p['type']}:{p['index']}")
        )
        self.publisher.publish_plan.side_effect = lambda plan, **_kw: order.append("plan") or (True, "")
        self.executor.install_dependencies.side_effect = lambda **k: order.append("deps") or []

        self.run_job()

        self.assertEqual(order[:2], ["step_start:0", "clone"])
        self.assertEqual(order.index("plan"), 2)
        self.assertLess(order.index("secrets"), order.index("step_end:0"))
        self.assertLess(order.index("step_end:0"), order.index("deps"))

    def test_plan_contains_setup_and_workflow_steps(self):
        self.run_job()
        plan = self.publisher.publish_plan.call_args.args[0]
        self.assertEqual([(s["index"], s["name"], s["kind"]) for s in plan],
                         [(0, "Set up job", "setup"), (1, "Init", "workflow")])
        self.assertEqual(plan[1]["command"], "echo hi")

    def test_workflow_steps_get_index_and_kind(self):
        self.run_job()
        kwargs = self.executor.execute_step.call_args.kwargs
        self.assertEqual(kwargs["step_index"], 1)
        self.assertEqual(kwargs["step_kind"], "workflow")
        self.executor.install_dependencies.assert_called_once_with(first_index=1)

    def test_setup_end_is_success(self):
        self.run_job()
        (end,) = self.events("step_end")
        self.assertEqual((end["index"], end["status"]), (0, "success"))

    def test_rejected_plan_fails_job_before_any_step(self):
        self.publisher.publish_plan.return_value = (False, "dupe index")
        posted = self.run_job()

        self.assertEqual(posted["status"], "failed")
        self.assertIn("dupe index", posted["error"])
        self.executor.execute_step.assert_not_called()
        self.executor.setup_workflow_tools.assert_not_called()
        (end,) = self.events("step_end")
        self.assertEqual((end["index"], end["status"]), (0, "failed"))

    def test_clone_failure_ends_setup_step_failed_and_tags_error_line(self):
        self.runner.clone_repository.return_value = False
        posted = self.run_job()

        self.assertEqual(posted["status"], "failed")
        (end,) = self.events("step_end")
        self.assertEqual((end["index"], end["status"]), (0, "failed"))
        line = self.publisher.publish_line.call_args
        self.assertEqual(line.args[1], "stderr")
        self.assertEqual(line.kwargs["step_index"], 0)
        self.publisher.publish_plan.assert_not_called()

    def test_step_failure_error_line_is_tagged_with_that_step(self):
        self.executor.execute_step.return_value = _step_result("Init", "failed")
        posted = self.run_job()

        self.assertEqual(posted["status"], "failed")
        line = self.publisher.publish_line.call_args
        self.assertEqual(line.kwargs["step_index"], 1)
        self.assertEqual(self.events("step_end"), [{
            "type": "step_end", "index": 0, "status": "success",
            **{k: v for k, v in self.events("step_end")[0].items()
               if k not in ("type", "index", "status")},
        }])


class StepLoopTests(ProcessJobHarness):
    def test_continue_on_error_runs_next_step_but_run_is_failed(self):
        self.workflow = {"steps": [
            {"name": "Soft", "run": "exit 1", "continue_on_error": True},
            {"name": "After", "run": "echo"},
        ]}
        self.executor.execute_step.side_effect = [
            _step_result("Soft", "failed", continue_on_error=True),
            _step_result("After"),
        ]
        posted = self.run_job()

        self.assertEqual(self.executor.execute_step.call_count, 2)
        self.assertEqual(posted["status"], "failed")
        self.assertIn("Soft", posted["error"])

    def test_failed_step_without_flag_stops_run(self):
        self.workflow = {"steps": [{"name": "A", "run": "exit 1"}, {"name": "B", "run": "x"}]}
        self.executor.execute_step.return_value = _step_result("A", "failed")
        posted = self.run_job()

        self.assertEqual(self.executor.execute_step.call_count, 1)
        self.assertEqual(posted["status"], "failed")

    def test_step_without_run_is_reported_skipped(self):
        self.workflow = {"steps": [{"name": "NoRun"}, {"name": "B", "run": "x"}]}
        self.executor.execute_step.return_value = _step_result("B")
        self.run_job()

        skipped = [e for e in self.events("step_end") if e["status"] == "skipped"]
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["index"], 1)
        self.assertEqual(self.executor.execute_step.call_args.kwargs["step_index"], 2)

    def test_timeout_marks_run_timeout(self):
        self.executor.execute_step.return_value = _step_result("Init", "timeout")
        self.assertEqual(self.run_job()["status"], "timeout")


class LocalSourceTests(ProcessJobHarness):
    def _local_job(self, files):
        job = _build_job()
        job["repo"] = {"url": "", "branch": "", "tag": ""}
        job["source"] = {
            "workflow_file_path": ".bento/workflow/workflow.yml",
            "form_file_path": None,
            "version_number": 3,
            "files": files,
        }
        return job

    def test_files_are_written_and_clone_is_skipped(self):
        seen = {}

        def fake_load(workspace_dir, path):
            seen["content"] = Path(workspace_dir, path).read_text()
            seen["path"] = path
            return self.workflow

        self.runner.load_workflow = MagicMock(side_effect=fake_load)
        posted = self.run_job(self._local_job([
            {"path": ".bento/workflow/workflow.yml", "content": "steps: []\n"},
            {"path": "scripts/run.sh", "content": "echo"},
        ]))

        self.runner.clone_repository.assert_not_called()
        self.assertEqual(seen["path"], ".bento/workflow/workflow.yml")
        self.assertEqual(seen["content"], "steps: []\n")
        self.assertEqual(posted["status"], "success")

    def test_unsafe_paths_fail_the_job(self):
        for bad in ("../escape.txt", "/abs/path.txt"):
            with self.subTest(bad):
                self.runner.post_completion.reset_mock()
                posted = self.run_job(self._local_job([{"path": bad, "content": "x"}]))
                self.assertEqual(posted["status"], "failed")
                self.assertIn("unsafe", posted["error"].lower())
                self.runner.clone_repository.assert_not_called()


class InputsAndMaskingTests(ProcessJobHarness):
    def run_job_capturing_executor(self, job):
        with patch("worker.WorkflowExecutor", return_value=self.executor) as executor_cls, \
                patch("worker.LOG_STREAMING_ENABLED", True), \
                patch("worker.LogPublisher", MagicMock(return_value=self.publisher)), \
                patch.object(self.runner.secrets_client, "fetch_run_secrets", self.secrets):
            self.runner.process_job(job)
        return executor_cls.call_args.args[1]

    def test_job_runtime_variables_reach_the_executor(self):
        job = {**_build_job(), "form_data": {}, "runtime_variables": {"SHOULD_FAIL": "true"}}
        self.assertEqual(self.run_job_capturing_executor(job), {"SHOULD_FAIL": "true"})

    def test_form_data_wins_over_runtime_variables(self):
        job = {**_build_job(), "form_data": {"region": "eu"}, "runtime_variables": {"region": "us"}}
        self.assertEqual(self.run_job_capturing_executor(job), {"region": "eu"})

    def test_completion_masks_secret_values(self):
        self.runner.secrets_client.secret_values = ("sk-live-123",)
        self.executor.execute_step.return_value = _step_result(
            "Init", "failed", stdout="key=sk-live-123"
        )
        del self.runner.post_completion  # the real one, posting through the session
        sent = {}
        self.runner._session = MagicMock(post=MagicMock(
            side_effect=lambda url, json, timeout: sent.update(json) or MagicMock(status_code=200)
        ))
        self.run_job_capturing_executor(_build_job())
        self.assertEqual(sent["steps"][-1]["stdout"], "key=***")
        # The job's values stop being masked once it is done.
        self.assertEqual(masking.active(), ())

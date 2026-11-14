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
from snapshot_client import SnapshotError  # noqa: E402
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
        self.runner.snapshot_client.fetch = MagicMock(return_value=False)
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
    def test_setup_step_starts_before_snapshot_and_ends_after_secrets(self):
        order = []
        self.runner.snapshot_client.fetch.side_effect = lambda *a, **k: order.append("snapshot")
        self.secrets.side_effect = lambda *a, **k: order.append("secrets") or {}
        self.publisher.publish_event.side_effect = (
            lambda p: order.append(f"{p['type']}:{p['index']}")
        )
        self.publisher.publish_plan.side_effect = lambda plan, **_kw: order.append("plan") or (True, "")
        self.executor.install_dependencies.side_effect = lambda **k: order.append("deps") or []

        self.run_job()

        self.assertEqual(order[:2], ["step_start:0", "snapshot"])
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

    def test_snapshot_failure_ends_setup_step_failed_and_tags_error_line(self):
        self.runner.snapshot_client.fetch.side_effect = SnapshotError("checksum mismatch")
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


class ConditionalStepTests(ProcessJobHarness):
    def job(self, **form_data):
        return _build_job(top_level_extra={"form_data": form_data})

    def skipped(self):
        return [e for e in self.events("step_end") if e["status"] == "skipped"]

    def test_false_condition_skips_the_step_with_its_decision(self):
        self.workflow = {"steps": [
            {"name": "Prod only", "if": "inputs.environment == 'production'", "run": "x"},
            {"name": "Always", "run": "y"},
        ]}
        self.executor.execute_step.return_value = _step_result("Always")
        posted = self.run_job(self.job(environment="staging"))

        self.assertEqual(posted["status"], "success")
        self.assertEqual(self.executor.execute_step.call_count, 1)
        self.assertEqual(self.executor.execute_step.call_args.args[0], "Always")
        (end,) = self.skipped()
        self.assertEqual(end["index"], 1)
        self.assertEqual(end["decision"], {
            "expression": "inputs.environment == 'production'", "result": False,
            "values": {"inputs.environment": "staging"},
        })
        self.assertEqual([e for e in self.events("step_start") if e["index"] == 1], [])
        reported = next(step for step in posted["steps"] if step["name"] == "Prod only")
        self.assertEqual((reported["status"], reported["decision"]["result"]), ("skipped", False))

    def test_true_condition_runs_the_step_and_passes_the_decision(self):
        self.workflow = {"steps": [
            {"name": "Prod only", "if": "${{ inputs.environment == 'production' }}", "run": "x"},
        ]}
        self.executor.execute_step.return_value = _step_result("Prod only")
        posted = self.run_job(self.job(environment="production"))

        self.assertEqual(posted["status"], "success")
        decision = self.executor.execute_step.call_args.kwargs["decision"]
        self.assertEqual((decision["expression"], decision["result"]),
                         ("inputs.environment == 'production'", True))

    def test_step_without_condition_gets_no_decision_argument(self):
        self.run_job()
        self.assertNotIn("decision", self.executor.execute_step.call_args.kwargs)

    def test_every_step_skipped_is_a_successful_run(self):
        self.workflow = {"steps": [{"name": "Never", "if": "false", "run": "x"}]}
        posted = self.run_job()

        self.assertEqual(posted["status"], "success")
        self.executor.execute_step.assert_not_called()

    def test_condition_reads_an_earlier_steps_outputs_and_result(self):
        self.workflow = {"steps": [
            {"id": "lookup", "name": "Look up", "run": "x", "continue_on_error": True},
            {"name": "Update", "if": "steps.lookup.outputs.exists == true", "run": "u"},
            {"name": "Create", "if": "steps.lookup.outputs.exists != true", "run": "c"},
            {"name": "Soft failure seen",
             "if": "steps.lookup.outcome == 'failure' && steps.lookup.conclusion == 'success'",
             "run": "s"},
        ]}

        def execute(name, command, **kwargs):
            if name == "Look up":
                self.executor.step_outputs["lookup"] = {"exists": True}
                return _step_result(name, "failed", continue_on_error=True)
            return _step_result(name)

        self.executor.execute_step.side_effect = execute
        self.run_job()

        ran = [call.args[0] for call in self.executor.execute_step.call_args_list]
        self.assertEqual(ran, ["Look up", "Update", "Soft failure seen"])
        (end,) = self.skipped()
        self.assertEqual(end["decision"]["values"], {"steps.lookup.outputs.exists": True})

    def test_a_skipped_step_reads_as_skipped_with_null_outputs(self):
        self.workflow = {"steps": [
            {"id": "first", "name": "First", "if": "false", "run": "x"},
            {"name": "Second",
             "if": "steps.first.outcome == 'skipped' && steps.first.outputs.x == null",
             "run": "y"},
        ]}
        self.executor.execute_step.return_value = _step_result("Second")
        self.run_job()

        self.assertEqual(self.executor.execute_step.call_args.args[0], "Second")

    def test_condition_that_cannot_be_decided_fails_the_step_and_the_run(self):
        self.workflow = {"steps": [
            {"name": "Compare", "if": "inputs.environment > 3", "run": "x"},
            {"name": "After", "run": "y"},
        ]}
        posted = self.run_job(self.job(environment="production"))

        self.assertEqual(posted["status"], "failed")
        self.executor.execute_step.assert_not_called()
        end = next(e for e in self.events("step_end") if e["index"] == 1)
        self.assertEqual(end["status"], "failed")
        self.assertIn("numbers", end["decision"]["error"])
        line = self.publisher.publish_line.call_args_list[0]
        self.assertEqual((line.args[1], line.kwargs["step_index"]), ("stderr", 1))

    def test_condition_error_respects_continue_on_error(self):
        self.workflow = {"steps": [
            {"name": "Compare", "if": "inputs.missing", "run": "x", "continue_on_error": True},
            {"name": "After", "run": "y"},
        ]}
        self.executor.execute_step.return_value = _step_result("After")
        posted = self.run_job()

        self.assertEqual(posted["status"], "failed")
        self.assertEqual(self.executor.execute_step.call_count, 1)

    def test_invalid_condition_fails_setup_before_any_step(self):
        self.workflow = {"steps": [
            {"name": "A", "run": "x"},
            {"name": "B", "if": "inputs.environment = 'production'", "run": "y"},
        ]}
        posted = self.run_job()

        self.assertEqual(posted["status"], "failed")
        self.assertIn("step 2 (B): if:", posted["error"])
        self.executor.execute_step.assert_not_called()
        self.publisher.publish_plan.assert_not_called()

    def test_condition_must_read_an_earlier_step(self):
        self.workflow = {"steps": [
            {"name": "A", "if": "steps.later.outputs.x == 1", "run": "x"},
            {"id": "later", "name": "B", "run": "y"},
        ]}
        posted = self.run_job()

        self.assertIn("no earlier step has id: later", posted["error"])
        self.executor.execute_step.assert_not_called()

    def test_duplicate_step_ids_fail_setup(self):
        self.workflow = {"steps": [
            {"id": "same", "name": "A", "run": "x"}, {"id": "same", "name": "B", "run": "y"},
        ]}
        self.assertIn("more than one step", self.run_job()["error"])

    def test_secret_variables_and_password_fields_are_refused(self):
        self.runner.secrets_client.variables = {"API_KEY": "s3cr3t-value"}
        self.runner.secrets_client.secret_names = {"API_KEY"}
        self.workflow = {"steps": [{"name": "A", "if": "vars.API_KEY != null", "run": "x"}]}
        self.assertEqual(self.run_job()["status"], "failed")
        self.executor.execute_step.assert_not_called()

        job = _build_job(top_level_extra={"form_data": {"pw": "hunter2!"}, "secret_fields": ["pw"]})
        self.workflow = {"steps": [{"name": "A", "if": "inputs.pw != null", "run": "x"}]}
        self.assertEqual(self.run_job(job)["status"], "failed")
        self.executor.execute_step.assert_not_called()

    def test_decision_values_are_masked(self):
        self.runner.secrets_client.variables = {"REGION": "us-east-1"}
        self.secrets.side_effect = lambda *a, **k: masking.set_active(["us-east-1"]) or {}
        self.workflow = {"steps": [{"name": "A", "if": "vars.REGION == 'eu'", "run": "x"}]}
        self.run_job()

        (end,) = self.skipped()
        self.assertEqual(end["decision"]["values"], {"vars.REGION": "***"})


class LocalSourceTests(ProcessJobHarness):
    def _local_job(self, files):
        job = _build_job()
        job["source"] = {
            "workflow_file_path": "workflow.yml",
            "version_number": 3,
            "files": files,
        }
        return job

    def test_files_are_written_and_no_snapshot_is_fetched(self):
        seen = {}

        def fake_load(workspace_dir, path):
            seen["content"] = Path(workspace_dir, path).read_text()
            seen["path"] = path
            return self.workflow

        self.runner.load_workflow = MagicMock(side_effect=fake_load)
        posted = self.run_job(self._local_job([
            {"path": "workflow.yml", "content": "steps: []\n"},
            {"path": "scripts/run.sh", "content": "echo"},
        ]))

        self.runner.snapshot_client.fetch.assert_not_called()
        self.assertEqual(seen["path"], "workflow.yml")
        self.assertEqual(seen["content"], "steps: []\n")
        self.assertEqual(posted["status"], "success")

    def test_unsafe_paths_fail_the_job(self):
        for bad in ("../escape.txt", "/abs/path.txt"):
            with self.subTest(bad):
                self.runner.post_completion.reset_mock()
                posted = self.run_job(self._local_job([{"path": bad, "content": "x"}]))
                self.assertEqual(posted["status"], "failed")
                self.assertIn("unsafe", posted["error"].lower())
                self.runner.snapshot_client.fetch.assert_not_called()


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


GITHUB_CONNECTOR = {"id": "conn-1", "vcs_type": "github", "auth_type": "github_app", "owner": "acme"}


def _dispatch_step(**block):
    return {"name": "Deploy", "github_workflow_dispatch": {
        "repo": "acme/platform", "workflow": "deploy.yml", "ref": "main", **block}}


class GitHubDispatchStepTests(ProcessJobHarness):
    def setUp(self):
        super().setUp()
        self.runner.vcs_credentials_client.fetch_token = MagicMock(return_value="ghs_clone")
        self.dispatch_job = {**_build_job(), "vcs_connector": GITHUB_CONNECTOR}

    def test_dispatch_step_is_planned_and_routed(self):
        self.workflow = {"steps": [{"name": "Init", "run": "echo hi"}, _dispatch_step()]}
        with patch.object(self.runner, "_execute_dispatch_step",
                          return_value=_step_result("Deploy")) as execute_dispatch:
            result = self.run_job(self.dispatch_job)
        plan = self.publisher.publish_plan.call_args.args[0]
        self.assertEqual(plan[-1]["kind"], "github_dispatch")
        self.assertEqual(result["status"], "success")
        step, index, job, remaining, _publisher = execute_dispatch.call_args.args
        self.assertEqual(index, plan[-1]["index"])
        self.assertEqual(job["job_id"], "job-1")
        self.assertLessEqual(remaining, 1800)
        self.executor.execute_step.assert_called_once()

    def test_dispatch_only_workflow_counts_as_executable(self):
        self.workflow = {"steps": [_dispatch_step()]}
        with patch.object(self.runner, "_execute_dispatch_step", return_value=_step_result("Deploy")):
            self.assertEqual(self.run_job(self.dispatch_job)["status"], "success")

    def test_failed_dispatch_stops_the_run(self):
        self.workflow = {"steps": [_dispatch_step(), {"name": "Notify", "run": "echo"}]}
        with patch.object(self.runner, "_execute_dispatch_step", return_value=_step_result("Deploy", "failed")):
            result = self.run_job(self.dispatch_job)
        self.assertEqual(result["status"], "failed")
        self.executor.execute_step.assert_not_called()

    def test_password_field_in_named_inputs_fails_at_plan_time(self):
        self.workflow = {"steps": [_dispatch_step(inputs=["db_password"])]}
        job = {**self.dispatch_job, "form_data": {"db_password": "hunter22"}, "secret_fields": ["db_password"]}
        result = self.run_job(job)
        self.assertEqual(result["status"], "failed")
        self.assertIn("password fields are never sent", result["error"])
        self.publisher.publish_plan.assert_not_called()

    def test_workflow_without_connector_fails_at_plan_time(self):
        self.workflow = {"steps": [_dispatch_step()]}
        result = self.run_job(_build_job())
        self.assertIn("GitHub connector", result["error"])
        self.publisher.publish_plan.assert_not_called()

    def test_end_to_end_with_github_mocked(self):
        self.workflow = {"steps": [_dispatch_step(inputs="bentra.form_payload")]}
        job = {**self.dispatch_job, "form_data": {"region": "eu", "db_password": "hunter22"},
               "secret_fields": ["db_password"]}
        github = MagicMock()
        github.dispatch.return_value = MagicMock(run_id=42, html_url="https://github.com/acme/platform/actions/runs/42")
        github.get_run.return_value = {"status": "completed", "conclusion": "success"}
        with patch("worker.GitHubClient", return_value=github):
            result = self.run_job(job)
        self.assertEqual(result["status"], "success")
        repo, workflow, ref, inputs = github.dispatch.call_args.args
        self.assertEqual((repo, workflow, ref), ("acme/platform", "deploy.yml", "main"))
        self.assertIn('"region":"eu"', inputs["bentra_form_payload"])
        self.assertNotIn("hunter22", inputs["bentra_form_payload"])
        checks = [e["check"] for e in self.events("step_check")]
        self.assertEqual([c["status"] for c in checks], ["info", "passed"])
        self.assertEqual(self.events("step_start")[-1]["kind"], "github_dispatch")
        self.assertEqual(self.events("step_end")[-1]["status"], "success")


class PasswordMaskingTests(ProcessJobHarness):
    def test_password_field_values_are_masked(self):
        job = {**_build_job(), "form_data": {"db_password": "hunter22"}, "secret_fields": ["db_password"]}
        seen = []
        self.executor.execute_step.side_effect = lambda *a, **k: seen.append(masking.active()) or _step_result("Init")
        self.run_job(job)
        self.assertIn("hunter22", seen[0])


class AttemptTokenTests(ProcessJobHarness):
    """Every call about the job carries the claim's attempt token (Bentra audit H1)."""

    def test_token_is_sent_during_the_job_and_dropped_after(self):
        seen = {}
        self.secrets.side_effect = lambda *a, **k: seen.setdefault(
            "secrets", self.runner._session.headers.get("X-Attempt-Token")) and {}
        self.runner.post_completion.side_effect = lambda *a: seen.setdefault(
            "complete", self.runner._session.headers.get("X-Attempt-Token"))
        job = _build_job()
        job["attempt_token"] = "tok-123"
        with patch("worker.LogPublisher") as publisher_cls:
            publisher_cls.return_value = self.publisher
            with (
                patch("worker.LOG_STREAMING_ENABLED", True),
                patch("worker.WorkflowExecutor", return_value=self.executor),
                patch.object(self.runner.secrets_client, "fetch_run_secrets", self.secrets),
            ):
                self.runner.process_job(job)
        self.assertEqual(seen, {"secrets": "tok-123", "complete": "tok-123"})
        self.assertEqual(publisher_cls.call_args.kwargs["headers"]["X-Attempt-Token"], "tok-123")
        self.assertNotIn("X-Attempt-Token", self.runner._session.headers)


class FailureHandlerTests(ProcessJobHarness):
    def run_steps(self, steps, results):
        """``results``: step name -> status for the steps that fail; the rest succeed."""
        self.workflow = {"steps": steps}
        self.executor.execute_step.side_effect = lambda name, command, **kwargs: _step_result(
            name, results.get(name, "success"),
            continue_on_error=bool(kwargs["step_config"].get("continue_on_error")))
        posted = self.run_job()
        return posted, [call.args[0] for call in self.executor.execute_step.call_args_list]

    STEPS = [
        {"name": "Lock", "run": "l"},
        {"id": "apply", "name": "Apply", "run": "a"},
        {"name": "Verify", "run": "v"},
        {"name": "Only in prod", "if": "inputs.environment == 'production'", "run": "p"},
        {"name": "After a success", "if": "steps.apply.outcome == 'success'", "run": "s"},
        {"name": "Roll back", "if": "steps.apply.outcome == 'failure'", "run": "r"},
        {"name": "Notify", "if": "failure()", "run": "n"},
        {"name": "Release lock", "if": "always()", "run": "u"},
    ]

    def test_after_a_failure_only_failure_handlers_run(self):
        posted, ran = self.run_steps(self.STEPS, {"Apply": "failed"})

        self.assertEqual(ran, ["Lock", "Apply", "Roll back", "Notify", "Release lock"])
        self.assertEqual(posted["status"], "failed")
        self.assertIn("Apply", posted["error"])
        self.assertEqual(posted["failed_step_index"], 2)

    def test_without_a_failure_handlers_are_skipped_and_always_runs(self):
        posted, ran = self.run_steps(self.STEPS, {})

        self.assertEqual(ran, ["Lock", "Apply", "Verify", "After a success", "Release lock"])
        self.assertEqual(posted["status"], "success")
        skipped = {e["index"]: e["decision"] for e in self.events("step_end")
                   if e["status"] == "skipped"}
        self.assertEqual(skipped[7]["values"], {"failure()": False})

    def test_failure_decision_names_the_step_that_failed(self):
        self.run_steps(self.STEPS, {"Apply": "failed"})

        decisions = {call.args[0]: call.kwargs.get("decision")
                     for call in self.executor.execute_step.call_args_list}
        self.assertEqual(decisions["Notify"]["values"],
                         {"failure()": True, "failed step": "Apply"})
        self.assertEqual(decisions["Roll back"]["values"], {"steps.apply.outcome": "failure"})

    def test_steps_not_reached_get_no_events(self):
        self.run_steps(self.STEPS, {"Apply": "failed"})

        reported = {e["index"] for e in self.events("step_end")}
        self.assertNotIn(3, reported)  # Verify
        self.assertNotIn(4, reported)  # Only in prod: its condition isn't about a failure

    def test_a_failing_handler_does_not_stop_the_other_handlers(self):
        posted, ran = self.run_steps(self.STEPS, {"Apply": "failed", "Roll back": "failed"})

        self.assertEqual(ran[-2:], ["Notify", "Release lock"])
        self.assertIn("Apply", posted["error"])  # the first failure is the one reported

    def test_continue_on_error_is_not_a_failure_for_handlers(self):
        steps = [
            {"id": "lint", "name": "Lint", "run": "l", "continue_on_error": True},
            {"name": "Next", "run": "n"},
            {"name": "Notify", "if": "failure()", "run": "x"},
            {"name": "Lint failed", "if": "steps.lint.outcome == 'failure'", "run": "y"},
        ]
        posted, ran = self.run_steps(steps, {"Lint": "failed"})

        self.assertEqual(ran, ["Lint", "Next", "Lint failed"])
        self.assertEqual(posted["status"], "failed")

    def test_a_timeout_ends_the_run_at_once(self):
        posted, ran = self.run_steps(self.STEPS, {"Apply": "timeout"})

        self.assertEqual(ran, ["Lock", "Apply"])
        self.assertEqual(posted["status"], "timeout")

    def test_a_skipped_step_reads_as_skipped_after_a_failure(self):
        steps = [
            {"name": "Break", "run": "b"},
            {"id": "deploy", "name": "Deploy", "run": "d"},
            {"name": "Report", "if": "always() && steps.deploy.outcome == 'skipped'", "run": "r"},
        ]
        _posted, ran = self.run_steps(steps, {"Break": "failed"})

        self.assertEqual(ran, ["Break", "Report"])


class ApprovalStepTests(ProcessJobHarness):
    STEPS = [
        {"id": "plan", "name": "Plan", "run": "p"},
        {"name": "Apply", "approval": {"message": "Apply ${{ steps.plan.outputs.changes }} changes?"},
         "if": "steps.plan.outputs.changes > 0", "run": "a"},
        {"name": "Report", "if": "steps.plan.outcome == 'success'", "run": "r"},
    ]

    def run_steps(self, job=None, steps=None, results=None):
        self.workflow = {"steps": steps or self.STEPS}
        results = results or {}

        def execute(name, command, **kwargs):
            if name == "Plan":
                self.executor.step_outputs["plan"] = {"changes": 3}
            return _step_result(name, results.get(name, "success"))

        self.executor.execute_step.side_effect = execute
        posted = self.run_job(job)
        return posted, [call.args[0] for call in self.executor.execute_step.call_args_list]

    def resumed_job(self, **extra):
        return _build_job(top_level_extra={"resume": {
            "step_index": 2, "approved_by": "Dana",
            "steps": [{"index": 1, "status": "success", "outputs": {"changes": 3},
                       "continue_on_error": False}],
            **extra,
        }})

    def test_the_run_pauses_at_an_approval_step(self):
        posted, ran = self.run_steps()

        self.assertEqual(ran, ["Plan"])
        self.assertEqual(posted["status"], "paused")
        self.assertEqual(posted["paused"], {
            "step_index": 2, "step_name": "Apply", "message": "Apply 3 changes?"})
        self.assertEqual(posted["error"], "")
        self.assertEqual(self.publisher.close.call_args.kwargs["status"], "paused")
        self.assertTrue(self.runner.last_job_success)
        self.assertNotIn(2, {e["index"] for e in self.events("step_end")})

    def test_a_resumed_job_continues_at_the_approved_step(self):
        posted, ran = self.run_steps(self.resumed_job())

        self.assertEqual(ran, ["Apply", "Report"])
        self.assertEqual(posted["status"], "success")
        self.assertNotIn("paused", posted)
        decision = self.executor.execute_step.call_args_list[0].kwargs["decision"]
        self.assertEqual(decision["values"], {"steps.plan.outputs.changes": 3})
        self.assertNotIn(1, {e["index"] for e in self.events("step_end")})

    def test_a_false_condition_skips_the_step_without_asking(self):
        steps = [{"name": "Apply", "approval": True, "if": "false", "run": "a"},
                 {"name": "After", "run": "b"}]
        posted, ran = self.run_steps(steps=steps)

        self.assertEqual((posted["status"], ran), ("success", ["After"]))

    def test_approval_true_has_no_message(self):
        posted, _ran = self.run_steps(steps=[{"name": "Apply", "approval": True, "run": "a"}])
        self.assertEqual(posted["paused"]["message"], "")

    def test_approval_false_is_an_ordinary_step(self):
        posted, ran = self.run_steps(steps=[{"name": "Apply", "approval": False, "run": "a"}])
        self.assertEqual((posted["status"], ran), ("success", ["Apply"]))

    def test_no_approval_is_asked_after_a_failure(self):
        steps = [{"name": "Break", "run": "b"},
                 {"name": "Apply", "approval": True, "if": "always()", "run": "a"}]
        posted, ran = self.run_steps(steps=steps, results={"Break": "failed"})

        self.assertEqual((posted["status"], ran), ("failed", ["Break", "Apply"]))

    def test_a_second_approval_step_pauses_the_resumed_job(self):
        steps = [*self.STEPS[:2], {"name": "Promote", "approval": True, "run": "x"}]
        posted, ran = self.run_steps(self.resumed_job(), steps=steps)

        self.assertEqual(ran, ["Apply"])
        self.assertEqual(posted["paused"]["step_index"], 3)

    def test_a_message_that_cannot_be_filled_in_fails_the_run(self):
        steps = [{"name": "Apply", "approval": {"message": "${{ steps.nope.outputs.x }}"},
                  "run": "a"}]
        posted, ran = self.run_steps(steps=steps)

        self.assertEqual((posted["status"], ran), ("failed", []))
        self.assertIn("approval.message", posted["error"])

    def test_a_soft_failure_before_the_pause_still_fails_the_resumed_run(self):
        job = self.resumed_job(steps=[
            {"index": 1, "status": "failed", "outputs": {"changes": 3}, "continue_on_error": True}])
        steps = [{**self.STEPS[0], "continue_on_error": True}, self.STEPS[1],
                 {"name": "Report", "if": "steps.plan.outcome == 'failure'", "run": "r"}]
        posted, ran = self.run_steps(job, steps=steps)

        self.assertEqual(ran, ["Apply", "Report"])
        self.assertEqual(posted["status"], "failed")

    def test_bad_approval_fails_setup(self):
        for bad in ("yes", {"reviewers": ["a"]}, {"message": 5}):
            with self.subTest(bad=bad):
                posted, ran = self.run_steps(
                    steps=[{"name": "Apply", "approval": bad, "run": "a"}])
                self.assertEqual((posted["status"], ran), ("failed", []))
                self.assertIn("approval", posted["error"])


class ConditionalWorkflowEndToEndTests(unittest.TestCase):
    """A real workflow.yml through process_job with real bash steps; only the HTTP edges
    (log publisher, secrets, completion) are replaced."""

    WORKFLOW = """
name: Provision bucket
steps:
  - id: lookup
    name: Look up
    run: |
      echo "exists=true" >> "$BENTRA_OUTPUT_FILE"
      echo "count=3" >> "$BENTRA_OUTPUT_FILE"
  - name: Update
    if: steps.lookup.outputs.exists == true && steps.lookup.outputs.count > 2
    run: |
      test "$(jq -r .lookup.count "$BENTRA_STEP_OUTPUTS")" = 3 || python3 -c \\
        "import json,os,sys; sys.exit(json.load(open(os.environ['BENTRA_STEP_OUTPUTS']))['lookup']['count'] != 3)"
      echo updated
  - name: Create
    if: steps.lookup.outputs.exists != true
    run: echo created
  - name: Production only
    if: ${{ inputs.environment == 'production' }}
    run: echo production
  - id: breaks
    name: Breaks in canary
    if: inputs.environment == 'canary'
    run: exit 7
  - name: Never after a failure
    run: echo unreachable
  - name: Roll back
    if: steps.breaks.outcome == 'failure'
    run: echo rolled back
  - name: Clean up
    if: always()
    run: echo cleaned
"""

    def run_job(self, environment):
        publisher = MagicMock()
        publisher.publish_plan.return_value = (True, "")
        runner = WorkflowRunner()
        runner.post_completion = MagicMock()
        job = _build_job(top_level_extra={"form_data": {"environment": environment}})
        job["source"] = {"version_number": 1, "working_directory": "",
                         "workflow_file_path": "workflow.yml",
                         "files": [{"path": "workflow.yml", "content": self.WORKFLOW}]}
        with (
            patch("worker.LOG_STREAMING_ENABLED", True),
            patch("worker.LogPublisher", MagicMock(return_value=publisher)),
            patch.object(runner.secrets_client, "fetch_run_secrets", MagicMock(return_value={})),
        ):
            runner.process_job(job)
        ends = {event["index"]: event for event in
                (call.args[0] for call in publisher.publish_event.call_args_list)
                if event["type"] == "step_end"}
        return runner.post_completion.call_args.args[1], ends

    def test_outputs_drive_which_steps_run(self):
        posted, ends = self.run_job("staging")

        self.assertEqual(posted["status"], "success", posted.get("error"))
        self.assertEqual([ends[i]["status"] for i in (1, 2, 3, 4)],
                         ["success", "success", "skipped", "skipped"])
        self.assertEqual(ends[1]["outputs"], {"exists": True, "count": 3})
        self.assertEqual(ends[2]["decision"]["values"], {
            "steps.lookup.outputs.exists": True, "steps.lookup.outputs.count": 3})
        self.assertIs(ends[2]["decision"]["result"], True)
        self.assertEqual(ends[3]["decision"]["result"], False)
        self.assertEqual(ends[4]["decision"], {
            "expression": "inputs.environment == 'production'", "result": False,
            "values": {"inputs.environment": "staging"}})

    def test_an_input_turns_a_step_on(self):
        posted, ends = self.run_job("production")

        self.assertEqual(posted["status"], "success", posted.get("error"))
        self.assertEqual(ends[4]["status"], "success")
        self.assertIs(ends[4]["decision"]["result"], True)

    def test_a_real_failure_runs_only_the_handlers(self):
        posted, ends = self.run_job("canary")

        self.assertEqual(posted["status"], "failed")
        self.assertIn("Breaks in canary", posted["error"])
        self.assertEqual((ends[5]["status"], ends[5]["exit_code"]), ("failed", 7))
        self.assertNotIn(6, ends)  # Never after a failure: no events, Bentra marks it skipped
        self.assertEqual(ends[7]["status"], "success")
        self.assertEqual(ends[7]["decision"]["values"], {"steps.breaks.outcome": "failure"})
        self.assertEqual(ends[8]["status"], "success")

    def test_cleanup_runs_on_the_clean_path_too(self):
        posted, ends = self.run_job("staging")

        self.assertEqual(posted["status"], "success", posted.get("error"))
        self.assertEqual([ends[i]["status"] for i in (5, 6, 7, 8)],
                         ["skipped", "success", "skipped", "success"])


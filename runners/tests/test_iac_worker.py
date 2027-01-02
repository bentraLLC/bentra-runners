"""WorkflowRunner with infrastructure steps: the step plan, dispatch, Stack operation steps,
the approval pause and the resumed attempt."""
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

from iac_fakes import http_stack  # noqa: E402
from test_process_job_steps import ProcessJobHarness  # noqa: E402
from test_worker_workflow_path import _build_job  # noqa: E402
import masking  # noqa: E402
import worker  # noqa: E402
from secrets_client import SecretsClient  # noqa: E402
from step_plan import build_step_plan  # noqa: E402

APPLY_OPERATION = [
    {"id": "plan", "name": "Plan", "infrastructure": "plan"},
    {"id": "apply", "name": "Apply", "if": "steps.plan.outputs.has_changes == 'true'",
     "approval": {"message": "Apply ${{ steps.plan.outputs.add }} to add?"},
     "infrastructure": "apply"},
]
PLAN_OUTPUTS = {"has_changes": "true", "add": 2, "change": 0, "destroy": 0, "replace": 0,
                "plan_id": "plan-1"}


def _iac_result(step, index, outputs=None, status="success"):
    return {"name": step.get("name"), "index": index, "status": status,
            "exit_code": 0 if status == "success" else -1, "started_at": "", "completed_at": "",
            "stdout": "", "stderr": "", "checks": [], "outputs": outputs or {},
            "continue_on_error": False, "tool_versions": {"opentofu": "1.8.5"}}


class InfrastructureHarness(ProcessJobHarness):
    def setUp(self):
        super().setUp()
        self.iac = MagicMock()
        self.outputs_by_step = {"plan": PLAN_OUTPUTS, "apply": {"endpoint": "https://e.test"}}
        self.status_by_step = {}

        def execute(step, index, ceiling, publish_line):
            outputs = self.outputs_by_step.get(step.get("id"), {})
            status = self.status_by_step.get(step.get("id"), "success")
            if status == "success" and step.get("id"):
                self.built.kwargs["outputs"][step["id"]] = outputs
            publish_line("stdout", "engine output")
            return _iac_result(step, index, outputs if status == "success" else {}, status)

        self.iac.execute.side_effect = execute
        self.factory = MagicMock(return_value=self.iac)

    @property
    def built(self):
        return self.factory.call_args

    def run_job(self, job=None):
        with patch("worker.InfrastructureSteps", self.factory):
            return super().run_job(job)

    def job(self, steps=APPLY_OPERATION, stack=None, **extra):
        block = http_stack(operation="apply", **(stack or {}))
        return _build_job(top_level_extra={"stack": block, "steps": steps,
                                           "attempt_token": "attempt-token-1", **extra})

    def executed(self):
        return [call.args[0].get("id") for call in self.iac.execute.call_args_list]


class StepPlanTests(InfrastructureHarness):
    def test_infrastructure_steps_are_planned_as_workflow_steps_with_a_describing_command(self):
        plan = build_step_plan({"steps": [
            {"name": "Plan", "infrastructure": {"operation": "plan", "destroy": True}},
            {"infrastructure": "apply", "continue_on_error": False}]})
        self.assertEqual([(s["index"], s["name"], s["kind"], s["command"]) for s in plan], [
            (0, "Set up job", "setup", ""),
            (1, "Plan", "workflow", "infrastructure: plan (destroy)"),
            (2, "Unnamed step", "workflow", "infrastructure: apply")])

    def test_a_stack_operation_runs_the_jobs_steps_not_workflow_yml(self):
        posted = self.run_job(self.job(steps=[{"id": "plan", "name": "Plan",
                                               "infrastructure": "plan"}]))
        self.runner.load_workflow.assert_not_called()
        self.assertEqual(posted["status"], "success")
        plan = self.publisher.publish_plan.call_args.args[0]
        self.assertEqual([(s["name"], s["command"]) for s in plan[1:]],
                         [("Plan", "infrastructure: plan")])
        self.executor.execute_step.assert_not_called()

    def test_a_request_run_uses_workflow_yml_with_infrastructure_steps(self):
        self.workflow = {"steps": [{"name": "Lint", "run": "echo lint"},
                                   {"id": "plan", "name": "Plan", "infrastructure": "plan"}]}
        job = _build_job(top_level_extra={"stack": http_stack(), "steps": None})
        posted = self.run_job(job)
        self.assertEqual(posted["status"], "success")
        self.assertEqual(self.executor.execute_step.call_count, 1)
        self.assertEqual(self.executed(), ["plan"])
        self.assertEqual(self.iac.execute.call_args.args[1], 2)  # its index in the run


class DispatchTests(InfrastructureHarness):
    def test_the_step_is_built_with_the_jobs_stack_and_reports_events_and_outputs(self):
        self.secrets.side_effect = lambda *_a: setattr(
            self.runner.secrets_client, "stack_variables", [{"key": "a", "value": "b"}]) or {}
        posted = self.run_job(self.job(steps=[APPLY_OPERATION[0]]))
        built = self.built.kwargs
        self.assertEqual(built["job"]["stack"]["engine"], "opentofu")
        self.assertEqual((built["first_index"], built["steps"]), (1, [APPLY_OPERATION[0]]))
        self.assertEqual(built["stack_variables"], [{"key": "a", "value": "b"}])
        self.assertIs(built["environment"], self.executor._prepare_environment)
        start = [e for e in self.events("step_start") if e["index"] == 1][0]
        self.assertEqual((start["name"], start["kind"]), ("Plan", "workflow"))
        end = [e for e in self.events("step_end") if e["index"] == 1][0]
        self.assertEqual((end["status"], end["outputs"], end["tool_versions"]),
                         ("success", PLAN_OUTPUTS, {"opentofu": "1.8.5"}))
        self.assertEqual(posted["steps"][-1]["outputs"], PLAN_OUTPUTS)
        line = self.publisher.publish_line.call_args
        self.assertEqual((line.args, line.kwargs), (("Plan", "stdout", "engine output"),
                                                    {"step_index": 1}))
        self.iac.close.assert_called_once()

    def test_a_failed_infrastructure_step_fails_the_run(self):
        self.status_by_step["plan"] = "failed"
        posted = self.run_job(self.job())
        self.assertEqual((posted["status"], posted["error"]), ("failed", "Step 'Plan' failed"))
        self.assertEqual(self.executed(), ["plan"])

    def test_a_timed_out_infrastructure_step_ends_the_run(self):
        self.status_by_step["plan"] = "timeout"
        self.assertEqual(self.run_job(self.job())["status"], "timeout")

    def test_infrastructure_steps_without_a_stack_fail_at_setup(self):
        job = _build_job(top_level_extra={"steps": [APPLY_OPERATION[0]]})
        posted = self.run_job(job)
        self.assertEqual(posted["status"], "failed")
        self.assertIn("infrastructure steps need a Stack", posted["error"])
        self.factory.assert_not_called()
        self.publisher.publish_plan.assert_not_called()

    def test_a_malformed_step_or_unsupported_engine_fails_at_setup(self):
        posted = self.run_job(self.job(steps=[{"infrastructure": "apply"}]))
        self.assertIn("apply needs an earlier plan step", posted["error"])
        posted = self.run_job(self.job(stack={"engine": "terraform", "engine_version": "1.9.1"}))
        self.assertIn("up to 1.5.7", posted["error"])


class ApprovalTests(InfrastructureHarness):
    def test_an_apply_with_approval_pauses_after_the_plan(self):
        posted = self.run_job(self.job())
        self.assertEqual(posted["status"], "paused")
        self.assertEqual(posted["paused"], {"step_index": 2, "step_name": "Apply",
                                            "message": "Apply 2 to add?"})
        self.assertEqual(self.executed(), ["plan"])
        self.publisher.close.assert_called_once_with(status="paused")
        self.iac.close.assert_called_once()

    def test_the_resumed_attempt_runs_the_apply_with_the_plan_from_the_job(self):
        plans = {"plan": {"id": "plan-1", "sha256": "a" * 64, "size": 10}}
        job = self.job(stack={"plans": plans}, resume={
            "step_index": 2, "approved_by": "someone",
            "steps": [{"index": 1, "status": "success", "outputs": PLAN_OUTPUTS,
                       "continue_on_error": False}]})
        posted = self.run_job(job)
        self.assertEqual(posted["status"], "success")
        self.assertEqual(self.executed(), ["apply"])
        self.assertEqual(self.iac.execute.call_args.args[1], 2)
        self.assertEqual(self.built.kwargs["job"]["stack"]["plans"], plans)
        end = [e for e in self.events("step_end") if e["index"] == 2][0]
        self.assertEqual(end["outputs"], {"endpoint": "https://e.test"})
        self.assertTrue(end["decision"]["result"])

    def test_no_changes_skips_the_apply_without_asking_anyone(self):
        self.outputs_by_step["plan"] = {**PLAN_OUTPUTS, "has_changes": "false"}
        posted = self.run_job(self.job())
        self.assertEqual(posted["status"], "success")
        self.assertEqual(self.executed(), ["plan"])
        self.assertEqual(posted["steps"][-1]["status"], "skipped")

    def test_auto_apply_runs_the_apply_in_the_same_attempt(self):
        steps = [APPLY_OPERATION[0], {k: v for k, v in APPLY_OPERATION[1].items()
                                      if k != "approval"}]
        posted = self.run_job(self.job(steps=steps))
        self.assertEqual(posted["status"], "success")
        self.assertEqual(self.executed(), ["plan", "apply"])


def test_the_plan_key_never_reaches_a_step_or_engine_environment(monkeypatch):
    monkeypatch.setenv("RUNNER_PLAN_KEY", "c2VjcmV0")
    monkeypatch.setenv("ORDINARY", "kept")
    env = worker.child_env_base()
    assert "RUNNER_PLAN_KEY" not in env and env["ORDINARY"] == "kept"


def test_operation_steps_are_only_a_non_empty_list():
    assert worker._operation_steps({"steps": [{"infrastructure": "plan"}]}) == [
        {"infrastructure": "plan"}]
    for job in ({}, {"steps": None}, {"steps": []}, {"steps": "plan"}):
        assert worker._operation_steps(job) is None


def test_the_secrets_call_keeps_stack_variables_apart_and_masks_their_secrets():
    session = MagicMock()
    response = MagicMock(status_code=200, headers={"content-type": "application/json"})
    response.json.return_value = {"ok": True, "variables": [
        {"key": "REGION", "value": "eu", "is_secret": False}], "stack_variables": [
        {"key": "db_password", "value": "stack-secret-1", "is_secret": True,
         "category": "terraform", "hcl": False},
        {"key": "location", "value": "westeurope", "is_secret": False, "category": "terraform"}]}
    session.get.return_value = response
    client = SecretsClient("https://bentra.example.com", session)
    env = client.fetch_run_secrets("job-1")
    assert env == {"REGION": "eu"}  # stack variables are not script-step variables
    assert [entry["key"] for entry in client.stack_variables] == ["db_password", "location"]
    assert masking.mask("x stack-secret-1 westeurope", client.secret_values) == "x *** westeurope"
    response.json.return_value = {"ok": True, "variables": []}
    client.fetch_run_secrets("job-1")
    assert client.stack_variables == []

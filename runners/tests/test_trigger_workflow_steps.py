"""process_job with trigger_workflow steps (async, wait/pause, resume) and GitHub dispatch auth."""
import unittest
from unittest.mock import MagicMock, patch

from test_process_job_steps import ProcessJobHarness, _step_result
from test_worker_workflow_path import _build_job
from workflow_trigger_client import TriggerRejected

WORKFLOW = "1b4e28ba-2fa1-11d2-883f-0016d3cca427"
CHILD = {"kind": "run", "run_id": "r-9", "request_id": None, "url": "https://bentra/runs/r-9",
         "status": "queued", "workflow": {"id": WORKFLOW, "name": "Maintain group datasets"}}


def _trigger(**block):
    return {"id": "datasets", "name": "Update datasets",
            "trigger_workflow": {"workflow": WORKFLOW, **block}}


class TriggerStepTests(ProcessJobHarness):
    def setUp(self):
        super().setUp()
        self.trigger = MagicMock(return_value=CHILD)
        self.runner.workflow_trigger_client.trigger = self.trigger

    def run_steps(self, steps, job=None):
        self.workflow = {"steps": steps}
        return self.run_job(job)

    def step_of(self, posted, index):
        return next(step for step in posted["steps"] if step.get("index") == index)

    def test_the_step_is_planned(self):
        self.run_steps([{"name": "Init", "run": "echo"}, _trigger(wait=True)])
        plan = self.publisher.publish_plan.call_args.args[0]
        self.assertEqual(plan[-1]["kind"], "trigger_workflow")
        self.assertEqual(plan[-1]["command"], f"trigger workflow {WORKFLOW} (wait)")

    def test_an_invalid_step_fails_before_the_plan(self):
        posted = self.run_steps([_trigger(wait="soon")])
        self.assertEqual(posted["status"], "failed")
        self.assertIn("wait", posted["error"])
        self.publisher.publish_plan.assert_not_called()
        self.trigger.assert_not_called()

    def test_async_trigger_succeeds_with_outputs_and_a_check(self):
        steps = [{"name": "Init", "run": "echo"},
                 _trigger(inputs={"group_name": "${{ inputs.group }}", "count": 2}, auto_approve=True),
                 {"name": "Use", "run": "echo ${{ steps.datasets.outputs.run_id }}"}]
        posted = self.run_steps(steps, _build_job(top_level_extra={"form_data": {"group": "eng"}}))

        self.assertEqual(posted["status"], "success")
        job_id, body = self.trigger.call_args.args
        self.assertEqual(job_id, "job-1")
        self.assertEqual(body, {"step_index": 2, "step_position": 1, "workflow": WORKFLOW,
                                "inputs": {"group_name": "eng", "count": 2}, "wait": False,
                                "auto_approve": True})
        step = self.step_of(posted, 2)
        self.assertEqual(step["outputs"], {"run_id": "r-9", "request_id": "", "url": "https://bentra/runs/r-9",
                                           "status": "queued", "conclusion": ""})
        self.assertEqual(self.runner._outputs["datasets"]["run_id"], "r-9")
        check = self.events("step_check")[-1]
        self.assertEqual((check["index"], check["check"]["name"], check["check"]["message"]),
                         (2, "Bentra workflow", "Triggered Maintain group datasets"))
        self.assertEqual(self.events("step_start")[-1]["kind"], "trigger_workflow")
        end = [e for e in self.events("step_end") if e["index"] == 2][0]
        self.assertEqual((end["status"], end["outputs"]["run_id"]), ("success", "r-9"))
        self.assertEqual(self.executor.execute_step.call_count, 2)

    def test_step_position_counts_only_mapping_steps(self):
        self.run_steps(["not a step", {"name": "Init", "run": "echo"}, _trigger()])
        self.assertEqual(self.trigger.call_args.args[1]["step_position"], 1)

    def test_a_rejection_fails_the_step(self):
        self.trigger.side_effect = TriggerRejected("You can't trigger that workflow", "not_authorized")
        posted = self.run_steps([_trigger(), {"name": "After", "run": "echo"}])
        self.assertEqual(posted["status"], "failed")
        self.assertEqual(self.step_of(posted, 1)["stderr"], "You can't trigger that workflow")
        self.executor.execute_step.assert_not_called()

    def test_continue_on_error_keeps_going(self):
        self.trigger.side_effect = TriggerRejected("No", "cycle")
        posted = self.run_steps([{**_trigger(), "continue_on_error": True}, {"name": "After", "run": "echo"}])
        self.assertEqual(posted["status"], "failed")
        self.executor.execute_step.assert_called_once()

    def test_a_false_condition_and_the_failed_path_skip_it(self):
        self.run_steps([{**_trigger(), "if": "false"}])
        self.trigger.assert_not_called()
        self.executor.execute_step.return_value = _step_result("Init", "failed")
        posted = self.run_steps([{"name": "Init", "run": "x"}, _trigger()])
        self.trigger.assert_not_called()
        self.assertEqual(posted["status"], "failed")

    def test_a_secret_variable_never_leaves(self):
        self.secrets.return_value = {"DB_PASS": "s3cr3t-value"}
        self.runner.secrets_client.secret_names = {"DB_PASS"}
        self.runner.secrets_client.variables = {"DB_PASS": "s3cr3t-value"}
        self.executor.variables = {"DB_PASS": "s3cr3t-value"}
        posted = self.run_steps([_trigger(inputs={"pw": "${{ vars.DB_PASS }}"})])
        self.assertEqual(posted["status"], "failed")
        self.assertIn("trigger_workflow.inputs.pw: secret values can't be passed", posted["steps"][-1]["stderr"])
        self.trigger.assert_not_called()

    def test_a_password_field_never_leaves(self):
        job = _build_job(top_level_extra={"form_data": {"pw": "hunter22"}, "secret_fields": ["pw"]})
        posted = self.run_steps([_trigger(inputs={"pw": "${{ inputs.pw }}"})], job)
        self.assertEqual(posted["status"], "failed")
        self.trigger.assert_not_called()

    def test_waiting_pauses_the_run_like_an_approval(self):
        posted = self.run_steps([{"name": "Init", "run": "echo"}, _trigger(wait=True, timeout_minutes=30),
                                 {"name": "After", "run": "echo"}])
        self.assertEqual(posted["status"], "paused")
        self.assertEqual(posted["paused"], {"kind": "child_run", "step_index": 2, "step_name": "Update datasets",
                                            "child": CHILD, "timeout_minutes": 30})
        self.assertTrue(self.trigger.call_args.args[1]["wait"])
        self.assertEqual(self.executor.execute_step.call_count, 1)
        self.assertEqual(self.events("step_check")[-1]["check"]["status"], "info")
        self.assertNotIn(2, {e["index"] for e in self.events("step_end")})
        self.assertEqual(self.publisher.close.call_args.kwargs["status"], "paused")


class ChildRunResumeTests(ProcessJobHarness):
    STEPS = [
        {"id": "init", "name": "Init", "run": "echo"},
        _trigger(wait=True),
        {"name": "Report", "if": "steps.datasets.outcome == 'success'",
         "run": "echo ${{ steps.datasets.outputs.conclusion }}"},
    ]

    def setUp(self):
        super().setUp()
        self.trigger = MagicMock(return_value=CHILD)
        self.runner.workflow_trigger_client.trigger = self.trigger

    def resume(self, conclusion="success", steps=None, **block):
        self.workflow = {"steps": steps or [self.STEPS[0], _trigger(wait=True, **block), self.STEPS[2]]}
        job = _build_job(top_level_extra={"resume": {
            "kind": "child_run", "step_index": 2,
            "steps": [{"index": 1, "status": "success", "outputs": {"x": 1}, "continue_on_error": False}],
            "child": {"run_id": "r-9", "request_id": None, "url": "https://bentra/runs/r-9",
                      "status": "completed", "conclusion": conclusion},
        }})
        return self.run_job(job)

    def test_a_successful_child_completes_the_step_without_triggering_again(self):
        posted = self.resume()
        self.trigger.assert_not_called()
        self.assertEqual(posted["status"], "success")
        self.assertNotIn("paused", posted)
        step = next(s for s in posted["steps"] if s["index"] == 2)
        self.assertEqual(step["status"], "success")
        self.assertEqual(step["outputs"], {"run_id": "r-9", "request_id": "", "url": "https://bentra/runs/r-9",
                                           "status": "completed", "conclusion": "success"})
        self.assertEqual(self.events("step_start")[-1]["index"], 2)
        self.assertIn(2, [e["index"] for e in self.events("step_check")])
        end = [e for e in self.events("step_end") if e["index"] == 2][0]
        self.assertEqual(end["outputs"]["conclusion"], "success")
        self.assertEqual([c.args[0] for c in self.executor.execute_step.call_args_list], ["Report"])

    def test_a_failed_child_fails_the_step(self):
        posted = self.resume("failed")
        self.assertEqual(posted["status"], "failed")
        step = next(s for s in posted["steps"] if s["index"] == 2)
        self.assertEqual(step["stderr"], "Child run https://bentra/runs/r-9 finished failed")
        self.executor.execute_step.assert_not_called()

    def test_fail_on_child_failure_false_passes(self):
        posted = self.resume("cancelled", fail_on_child_failure=False)
        self.assertEqual(posted["status"], "success")
        self.trigger.assert_not_called()

    def test_a_condition_is_not_asked_again_on_resume(self):
        posted = self.resume(steps=[self.STEPS[0], {**_trigger(wait=True), "if": "false"}])
        self.assertEqual(posted["status"], "success")
        self.assertEqual(next(s for s in posted["steps"] if s["index"] == 2)["status"], "success")

    def test_resume_at_a_step_that_is_not_a_trigger_fails(self):
        posted = self.resume(steps=[self.STEPS[0], {"name": "Apply", "run": "a"}])
        self.assertEqual(posted["status"], "failed")
        self.executor.execute_step.assert_not_called()

    def test_an_approval_resume_is_unchanged_and_a_later_wait_pauses_again(self):
        self.workflow = {"steps": [{"name": "Apply", "approval": True, "run": "a"}, _trigger(wait=True)]}
        job = _build_job(top_level_extra={"resume": {"step_index": 1, "steps": []}})
        posted = self.run_job(job)
        self.assertEqual([c.args[0] for c in self.executor.execute_step.call_args_list], ["Apply"])
        self.assertEqual(posted["paused"]["kind"], "child_run")
        self.assertEqual(posted["paused"]["step_index"], 2)

    def test_a_resume_without_kind_is_an_approval_resume(self):
        """Bentra's approval resume carries no kind: the runner continues at the approved step
        and triggers the later child for real, never completing it from a child it doesn't
        have. (A trigger step can't itself have approval:, refused at plan time.)"""
        self.workflow = {"steps": [{"name": "Apply", "approval": True, "run": "a"}, _trigger()]}
        job = _build_job(top_level_extra={"resume": {
            "step_index": 1, "approved_by": "Dana", "steps": []}})
        posted = self.run_job(job)
        self.assertEqual(posted["status"], "success")
        self.assertEqual([c.args[0] for c in self.executor.execute_step.call_args_list], ["Apply"])
        self.trigger.assert_called_once()
        self.assertEqual(self.trigger.call_args.args[1]["step_index"], 2)
        step = next(s for s in posted["steps"] if s.get("index") == 2)
        self.assertEqual(step["outputs"]["status"], "queued")

    def test_a_hard_failure_before_the_pause_still_stops_the_normal_path(self):
        self.workflow = {"steps": [{"id": "init", "name": "Init", "run": "x"},
                                   {**_trigger(wait=True), "if": "failure()"},
                                   {"name": "After", "run": "y"}]}
        job = _build_job(top_level_extra={"resume": {
            "kind": "child_run", "step_index": 2,
            "steps": [{"index": 1, "status": "failed", "continue_on_error": False}],
            "child": {"run_id": "r-9", "url": "u", "status": "completed", "conclusion": "success"}}})
        posted = self.run_job(job)
        self.assertEqual(posted["status"], "failed")
        self.executor.execute_step.assert_not_called()


def _dispatch_step():
    return {"name": "Deploy", "github_workflow_dispatch": {
        "repo": "acme/platform", "workflow": "deploy.yml", "ref": "main", "wait": False}}


class DispatchAuthTests(ProcessJobHarness):
    def setUp(self):
        super().setUp()
        self.runner.vcs_credentials_client.fetch_token = MagicMock(return_value="ghs_connector")
        self.github = MagicMock()
        self.github.dispatch.return_value = MagicMock(run_id=None, html_url=None)
        self.workflow = {"steps": [_dispatch_step()]}

    def run_with(self, variables, job=None):
        self.secrets.return_value = variables
        with patch("worker.GitHubClient", return_value=self.github) as client_cls:
            posted = self.run_job(job or _build_job())
        return posted, client_cls

    def logged(self):
        return [c.args[2] for c in self.publisher.publish_line.call_args_list]

    def test_a_token_variable_needs_no_connector(self):
        posted, client_cls = self.run_with({"GITHUB_TOKEN": "ghp_explicit"})
        self.assertEqual(posted["status"], "success")
        tokens = client_cls.call_args.args[0]
        self.assertEqual(tokens.get(), "ghp_explicit")
        self.assertEqual(client_cls.call_args.kwargs["api_url"], "https://api.github.com")
        self.runner.vcs_credentials_client.fetch_token.assert_not_called()
        self.assertIn("GitHub auth: workflow variables (token)", self.logged())

    def test_explicit_credentials_never_fall_back_to_the_connector(self):
        job = {**_build_job(), "vcs_connector": {"id": "conn-1"}}
        posted, _ = self.run_with({"GITHUB_APP_ID": "1"}, job)
        self.assertEqual(posted["status"], "failed")
        self.assertIn("GITHUB_APP_INSTALLATION_ID", posted["error"])
        self.github.dispatch.assert_not_called()
        self.runner.vcs_credentials_client.fetch_token.assert_not_called()

    def test_the_connector_is_used_without_variables(self):
        job = {**_build_job(), "vcs_connector": {"id": "conn-1"}}
        posted, client_cls = self.run_with({}, job)
        self.assertEqual(posted["status"], "success")
        self.assertEqual(client_cls.call_args.args[0].get(), "ghs_connector")
        self.assertIn("GitHub auth: workflow's connector", self.logged())

    def test_neither_fails_setup_with_a_clear_error(self):
        posted, _ = self.run_with({})
        self.assertEqual(posted["status"], "failed")
        self.assertIn("GitHub connector", posted["error"])
        self.assertIn("GITHUB_TOKEN", posted["error"])
        self.publisher.publish_plan.assert_called_once()
        self.github.dispatch.assert_not_called()


if __name__ == "__main__":
    unittest.main()

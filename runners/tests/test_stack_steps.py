"""The ``stack`` step: render its templated values, ask Bentra to create the stack, pause until
its first run ends, then finish with the stack's outputs."""
import unittest
from unittest.mock import MagicMock

import stack_step
from test_process_job_steps import ProcessJobHarness
from test_worker_workflow_path import _build_job
from workflow_trigger_client import TriggerRejected, WorkflowTriggerClient

STACK = {"id": "s-1", "name": "net-prod", "status": "in_progress",
         "url": "https://bentra/orgs/o/workspaces/w/stacks/s-1/", "outputs": {}}
CHILD = {"run_id": "r-7", "request_id": None, "url": "https://bentra/runs/r-7",
         "status": "queued", "conclusion": None, "stack": STACK}


def _stack(**block):
    return {"id": "network", "name": "Create the network",
            "stack": {"name": "net-${{ inputs.env }}", "engine": "opentofu", **block}}


class RenderTests(unittest.TestCase):
    CONTEXT = {"steps": {"ids": {"vnet": "v-1", "count": 3}},
               "inputs": {"env": "prod", "cidr": "10.0.0.0/16"}}

    def test_only_templated_values_are_sent(self):
        block = {"name": "net-${{ inputs.env }}", "description": "Fixed text",
                 "tags": ["team:core", "env:${{ inputs.env }}"],
                 "variables": {"cidr": "${{ inputs.cidr }}", "region": "west",
                               "count": "${{ steps.ids.outputs.count }}",
                               "label": "v=${{ steps.ids.outputs.vnet }}"}}
        self.assertEqual(stack_step.render_values(block, self.CONTEXT), {
            "name": "net-prod",
            "tags": ["team:core", "env:prod"],
            "variables": {"cidr": "10.0.0.0/16", "count": 3, "label": "v=v-1"},
        })

    def test_nothing_templated_sends_nothing(self):
        self.assertEqual(stack_step.render_values({"name": "net", "tags": ["a"]}, self.CONTEXT), {})

    def test_a_missing_value_names_the_field(self):
        with self.assertRaisesRegex(stack_step.StackStepError, r"stack\.variables\.cidr: .*no value"):
            stack_step.render_values({"variables": {"cidr": "${{ inputs.nope }}"}}, self.CONTEXT)

    def test_vars_are_never_read(self):
        with self.assertRaisesRegex(stack_step.StackStepError, "stack.name"):
            stack_step.render_values({"name": "${{ vars.TOKEN }}"},
                                     {**self.CONTEXT, "vars": {"TOKEN": "x"}})

    def test_a_whole_number_name_becomes_text(self):
        values = stack_step.render_values({"name": "${{ steps.ids.outputs.count }}"}, self.CONTEXT)
        self.assertEqual(values, {"name": "3"})

    def test_shape_problems(self):
        self.assertIn("mapping", stack_step.parse_config({"stack": "x"})[1])
        self.assertIn("can't also have run", stack_step.parse_config({"stack": {}, "run": "x"})[1])
        self.assertIn("timeout_minutes", stack_step.parse_config({"stack": {"timeout_minutes": 0}})[1])
        self.assertEqual(stack_step.parse_config({"stack": {"timeout_minutes": 30}})[1], "")

    def test_outputs_and_outcome(self):
        child = {**CHILD, "conclusion": "success",
                 "stack": {**STACK, "status": "applied", "outputs": {"vnet_id": "abc"}}}
        status, error, outputs = stack_step.finished(child)
        self.assertEqual((status, error), ("success", ""))
        self.assertEqual(outputs, {"run_id": "r-7", "url": "https://bentra/runs/r-7",
                                   "conclusion": "success",
                                   "stack": {"id": "s-1", "name": "net-prod", "status": "applied",
                                             "url": STACK["url"], "outputs": {"vnet_id": "abc"}}})
        status, error, _ = stack_step.finished({**CHILD, "conclusion": "failed"})
        self.assertEqual(status, "failed")
        self.assertIn("finished failed", error)


class StackStepRunTests(ProcessJobHarness):
    def setUp(self):
        super().setUp()
        self.create = MagicMock(return_value=CHILD)
        self.runner.workflow_trigger_client.create_stack = self.create

    def run_steps(self, steps, job=None):
        self.workflow = {"steps": steps}
        return self.run_job(job)

    def test_the_step_is_planned(self):
        self.run_steps([{"name": "Init", "run": "echo"}, _stack()],
                       _build_job(top_level_extra={"form_data": {"env": "prod"}}))
        plan = self.publisher.publish_plan.call_args.args[0]
        self.assertEqual((plan[-1]["kind"], plan[-1]["command"]),
                         ("stack", "create stack net-${{ inputs.env }}"))

    def test_an_invalid_step_fails_before_the_plan(self):
        posted = self.run_steps([_stack(timeout_minutes="soon")])
        self.assertEqual(posted["status"], "failed")
        self.assertIn("timeout_minutes", posted["error"])
        self.publisher.publish_plan.assert_not_called()
        self.create.assert_not_called()

    def test_it_creates_the_stack_and_pauses(self):
        job = _build_job(top_level_extra={"form_data": {"env": "prod"}})
        posted = self.run_steps([{"name": "Init", "run": "echo"}, _stack(timeout_minutes=90),
                                 {"name": "After", "run": "echo"}], job)
        job_id, body = self.create.call_args.args
        self.assertEqual(job_id, "job-1")
        self.assertEqual(body, {"step_index": 2, "step_position": 1, "values": {"name": "net-prod"}})
        self.assertEqual(posted["status"], "paused")
        self.assertEqual(posted["paused"], {"kind": "child_run", "step_index": 2,
                                            "step_name": "Create the network", "child": CHILD,
                                            "timeout_minutes": 90})
        self.assertEqual(self.executor.execute_step.call_count, 1)
        self.assertEqual(self.events("step_start")[-1]["kind"], "stack")
        check = self.events("step_check")[-1]["check"]
        self.assertEqual((check["name"], check["message"]), ("Bentra stack", "Created stack net-prod"))

    def test_a_missing_input_fails_the_step_without_calling_bentra(self):
        posted = self.run_steps([_stack()])
        self.assertEqual(posted["status"], "failed")
        self.assertIn("stack.name", posted["steps"][-1]["stderr"])
        self.create.assert_not_called()

    def test_a_rejection_fails_the_step(self):
        self.create.side_effect = TriggerRejected("A stack named net-prod already exists", "name_taken")
        posted = self.run_steps([_stack(), {"name": "After", "run": "echo"}],
                                _build_job(top_level_extra={"form_data": {"env": "prod"}}))
        self.assertEqual(posted["status"], "failed")
        self.assertEqual(posted["steps"][-1]["stderr"], "A stack named net-prod already exists")
        self.executor.execute_step.assert_not_called()


class StackStepResumeTests(ProcessJobHarness):
    def setUp(self):
        super().setUp()
        self.create = MagicMock(return_value=CHILD)
        self.runner.workflow_trigger_client.create_stack = self.create
        self.workflow = {"steps": [
            {"id": "init", "name": "Init", "run": "echo"},
            _stack(),
            {"name": "Report", "run": "echo ${{ steps.network.outputs.stack.id }}"},
        ]}

    def resume(self, conclusion):
        child = {**CHILD, "status": "success", "conclusion": conclusion,
                 "stack": {**STACK, "status": "applied", "outputs": {"vnet_id": "abc"}}}
        return self.run_job(_build_job(top_level_extra={"resume": {
            "kind": "child_run", "step_index": 2,
            "steps": [{"index": 1, "status": "success", "continue_on_error": False}],
            "child": child}}))

    def test_success_records_the_stack_and_continues(self):
        posted = self.resume("success")
        self.create.assert_not_called()
        self.assertEqual(posted["status"], "success")
        step = next(s for s in posted["steps"] if s["index"] == 2)
        self.assertEqual(step["outputs"]["stack"]["outputs"], {"vnet_id": "abc"})
        self.assertEqual(self.runner._outputs["network"]["stack"]["id"], "s-1")
        self.assertEqual([c.args[0] for c in self.executor.execute_step.call_args_list], ["Report"])

    def test_a_failed_first_run_fails_the_step(self):
        posted = self.resume("failed")
        self.assertEqual(posted["status"], "failed")
        self.assertIn("finished failed", next(s for s in posted["steps"] if s["index"] == 2)["stderr"])
        self.executor.execute_step.assert_not_called()


def _response(status, body=None):
    resp = MagicMock(status_code=status)
    resp.json.return_value = body if body is not None else {}
    return resp


class CreateStackClientTests(unittest.TestCase):
    BODY = {"step_index": 2, "step_position": 1, "values": {}}

    def setUp(self):
        self.session = MagicMock()
        self.client = WorkflowTriggerClient("https://bentra.example/", self.session)

    def test_accepted_returns_the_child(self):
        self.session.post.return_value = _response(201, {"outcome": "accepted", "created": True,
                                                         "child": CHILD})
        self.assertEqual(self.client.create_stack("job-1", self.BODY), CHILD)
        self.assertEqual(self.session.post.call_args.args[0],
                         "https://bentra.example/api/v1/runner/runs/job-1/stacks/")

    def test_a_rejection_keeps_its_code(self):
        self.session.post.return_value = _response(409, {"outcome": "rejected", "code": "name_taken",
                                                         "error": "Taken"})
        with self.assertRaises(TriggerRejected) as caught:
            self.client.create_stack("job-1", self.BODY)
        self.assertEqual((str(caught.exception), caught.exception.code), ("Taken", "name_taken"))
        self.assertEqual(self.session.post.call_count, 1)

    def test_an_answer_without_a_stack_is_not_understood(self):
        self.session.post.return_value = _response(200, {"outcome": "accepted",
                                                         "child": {"run_id": "r"}})
        with self.assertRaises(RuntimeError):
            self.client.create_stack("job-1", self.BODY)


if __name__ == "__main__":
    unittest.main()

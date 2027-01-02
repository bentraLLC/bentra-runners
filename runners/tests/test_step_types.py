"""``type: bentra.stack.create`` runs as ``stack:``."""
import unittest
from unittest.mock import MagicMock

import step_types
from runtime_credential import CredentialClient
from step_plan import build_step_plan
from test_process_job_steps import ProcessJobHarness
from test_stack_steps import CHILD
from test_worker_workflow_path import _build_job

BLOCK = {"name": "net-${{ inputs.env }}", "engine": "opentofu"}
TYPED = {"id": "network", "name": "Network", "type": "bentra.stack.create", "with": BLOCK}
NATIVE = {"id": "network", "name": "Network", "stack": BLOCK}


class RewriteTests(unittest.TestCase):
    def test_it_becomes_the_step(self):
        steps, problem = step_types.rewrite([{"run": "echo"}, TYPED])
        self.assertEqual((steps, problem), ([{"run": "echo"}, NATIVE], ""))
        self.assertIn("type", TYPED)  # the file's own step is left alone
        self.assertEqual(build_step_plan({"steps": steps})[2]["kind"], "stack")

    def test_problems(self):
        for step, expected in (({"type": "bentra.other"}, "unknown type 'bentra.other'"),
                               ({"type": ["x"]}, "unknown type"),
                               ({"type": "bentra.stack.create"}, "needs with"),
                               ({**TYPED, "stack": {}}, "only one of")):
            self.assertIn(expected, step_types.rewrite([step])[1])


class JobTests(ProcessJobHarness):
    def setUp(self):
        super().setUp()
        self.create = MagicMock(return_value=CHILD)
        self.runner.workflow_trigger_client.create_stack = self.create

    def test_the_same_request_plan_and_pause(self):
        seen = []
        for step in (NATIVE, TYPED):
            self.workflow = {"steps": [step]}
            posted = self.run_job(_build_job(top_level_extra={"form_data": {"env": "prod"}}))
            seen.append((self.create.call_args, posted["status"], posted["paused"],
                         self.publisher.publish_plan.call_args.args[0]))
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(seen[0][1], "paused")

    def test_an_unknown_type_fails_the_run(self):
        """Never skipped."""
        self.workflow = {"steps": [{"name": "X", "type": "bentra.stack.make", "with": {}}]}
        posted = self.run_job()
        self.assertEqual(posted["status"], "failed")
        self.assertIn("unknown type 'bentra.stack.make'", posted["error"])
        self.executor.execute_step.assert_not_called()

    def test_only_a_workflows_steps_get_a_credential(self):
        self.executor.credentials = None
        self.run_job()
        self.assertIsInstance(self.executor.credentials, CredentialClient)
        self.executor.credentials = None
        self.run_job(_build_job(top_level_extra={"stack": {"id": "s", "operation": "plan"}}))
        self.assertIsNone(self.executor.credentials)


if __name__ == "__main__":
    unittest.main()

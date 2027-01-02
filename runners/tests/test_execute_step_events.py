"""WorkflowExecutor.execute_step: strict shell, step events, checks, continue_on_error."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

from worker import STEP_SHELL, WorkflowExecutor  # noqa: E402


class ExecuteStepBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.publisher = MagicMock()
        self.executor = WorkflowExecutor(
            self.tmp.name, {}, log_publisher=self.publisher, execution_id="e", workflow_id="w"
        )

    def tearDown(self):
        self.tmp.cleanup()

    def events(self, kind):
        return [
            c.args[0] for c in self.publisher.publish_event.call_args_list if c.args[0]["type"] == kind
        ]


class StrictShellTests(ExecuteStepBase):
    def test_shell_is_strict(self):
        self.assertEqual(STEP_SHELL, ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c"])

    def test_mid_script_failure_fails_step_without_set_e(self):
        result = self.executor.execute_step("s", "false\necho after", step_index=1)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["exit_code"], 1)
        self.assertNotIn("after", result["stdout"])

    def test_pipefail(self):
        result = self.executor.execute_step("s", "false | cat", step_index=1)
        self.assertEqual(result["status"], "failed")

    def test_success(self):
        result = self.executor.execute_step("s", "echo ok", step_index=1)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["exit_code"], 0)


class StepEventTests(ExecuteStepBase):
    def test_start_and_end_events_are_published(self):
        self.executor.execute_step("Plan", "echo hi", step_index=3, step_kind="workflow")

        (start,) = self.events("step_start")
        (end,) = self.events("step_end")
        self.assertEqual(
            {k: start[k] for k in ("index", "name", "kind")},
            {"index": 3, "name": "Plan", "kind": "workflow"},
        )
        self.assertIn("started_at", start)
        self.assertEqual(end["index"], 3)
        self.assertEqual(end["status"], "success")
        self.assertEqual(end["exit_code"], 0)
        self.assertIn("completed_at", end)
        self.assertIn("tool_versions", end)

    def test_lines_carry_step_index(self):
        self.executor.execute_step("Plan", "echo hi; echo err 1>&2", step_index=2)

        calls = {c.args[1]: c for c in self.publisher.publish_line.call_args_list}
        self.assertEqual(calls["stdout"].args[2], "hi")
        self.assertEqual(calls["stdout"].kwargs["step_index"], 2)
        self.assertEqual(calls["stderr"].kwargs["step_index"], 2)

    def test_failed_step_end_has_exit_code(self):
        self.executor.execute_step("Plan", "exit 3", step_index=1)
        (end,) = self.events("step_end")
        self.assertEqual((end["status"], end["exit_code"]), ("failed", 3))

    def test_timeout_publishes_timeout_end(self):
        self.executor.execute_step("Slow", "sleep 5", step_index=1, step_timeout=0.2)
        (end,) = self.events("step_end")
        self.assertEqual(end["status"], "timeout")

    def test_no_publisher_is_fine(self):
        executor = WorkflowExecutor(self.tmp.name, {})
        self.assertEqual(executor.execute_step("s", "true", step_index=1)["status"], "success")


class CheckTests(ExecuteStepBase):
    def test_check_line_emits_event_and_is_still_logged(self):
        cmd = "echo '::bentra-check status=passed,name=Health,url=https://x::all good'"
        result = self.executor.execute_step("Verify", cmd, step_index=4)

        (event,) = self.events("step_check")
        self.assertEqual(event["index"], 4)
        self.assertEqual(event["check"]["name"], "Health")
        self.assertEqual(event["check"]["status"], "passed")
        self.assertEqual(event["check"]["details"], {"url": "https://x"})
        self.assertEqual(result["checks"], [event["check"]])
        self.assertEqual(result["status"], "success")
        self.publisher.publish_line.assert_called()

    def test_failed_check_fails_step_on_exit_zero(self):
        cmd = "echo '::bentra-check status=failed,name=Smoke::nope'; echo still-runs"
        result = self.executor.execute_step("Verify", cmd, step_index=4)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["failed_by_check"], "Smoke")
        self.assertIn("still-runs", result["stdout"])
        (end,) = self.events("step_end")
        self.assertEqual(end["status"], "failed")

    def test_warning_check_does_not_fail_step(self):
        cmd = "echo '::bentra-check status=warning,name=Slow::eh'"
        self.assertEqual(self.executor.execute_step("V", cmd, step_index=1)["status"], "success")

    def test_check_on_stderr_is_ignored(self):
        cmd = "echo '::bentra-check status=failed,name=X::m' 1>&2"
        self.assertEqual(self.executor.execute_step("V", cmd, step_index=1)["status"], "success")


class ContinueOnErrorTests(ExecuteStepBase):
    def test_flag_is_recorded_on_result(self):
        result = self.executor.execute_step(
            "s", "exit 1", step_index=1, step_config={"continue_on_error": True}
        )
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["continue_on_error"])

    def test_defaults_false(self):
        self.assertFalse(self.executor.execute_step("s", "true", step_index=1)["continue_on_error"])


class StepOutputTests(ExecuteStepBase):
    def setUp(self):
        super().setUp()
        self.executor.step_outputs = {}

    def test_name_value_lines_become_typed_outputs(self):
        result = self.executor.execute_step(
            "Look up", 'echo "exists=true" >> "$BENTRA_OUTPUT_FILE"\n'
                       'echo "name=bucket-a" >> "$BENTRA_OUTPUT_FILE"',
            step_config={"id": "lookup"}, step_index=1)

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["outputs"], {"exists": True, "name": "bucket-a"})
        self.assertEqual(self.executor.step_outputs, {"lookup": {"exists": True, "name": "bucket-a"}})
        (end,) = self.events("step_end")
        self.assertEqual(end["outputs"], {"exists": True, "name": "bucket-a"})

    def test_json_object_becomes_outputs(self):
        result = self.executor.execute_step(
            "Plan", """echo '{"count": 2, "vpc": {"id": "vpc-1"}}' > "$BENTRA_OUTPUT_FILE" """,
            step_config={"id": "plan"}, step_index=1)

        self.assertEqual(result["outputs"], {"count": 2, "vpc": {"id": "vpc-1"}})

    def test_outputs_without_an_id_are_reported_but_not_referable(self):
        result = self.executor.execute_step(
            "s", 'echo "a=1" >> "$BENTRA_OUTPUT_FILE"', step_index=1)

        self.assertEqual(result["outputs"], {"a": 1})
        self.assertEqual(self.executor.step_outputs, {})

    def test_no_output_file_content_means_no_outputs_key(self):
        result = self.executor.execute_step("s", "echo hi", step_index=1)

        self.assertNotIn("outputs", result)
        self.assertNotIn("outputs", self.events("step_end")[0])

    def test_unreadable_output_file_fails_the_step(self):
        result = self.executor.execute_step(
            "s", 'echo "not an output" >> "$BENTRA_OUTPUT_FILE"', step_index=1)

        self.assertEqual(result["status"], "failed")
        self.assertIn("name=value", result["stderr"])

    def test_outputs_of_a_failed_step_are_kept(self):
        result = self.executor.execute_step(
            "s", 'echo "code=404" >> "$BENTRA_OUTPUT_FILE"; exit 3',
            step_config={"id": "call"}, step_index=1)

        self.assertEqual((result["status"], result["exit_code"]), ("failed", 3))
        self.assertEqual(self.executor.step_outputs, {"call": {"code": 404}})

    def test_secret_values_in_outputs_are_masked_in_the_report(self):
        import masking
        masking.set_active(["s3cr3t-value"])
        self.addCleanup(masking.clear_active)
        result = self.executor.execute_step(
            "s", 'echo "token=s3cr3t-value" >> "$BENTRA_OUTPUT_FILE"',
            step_config={"id": "t"}, step_index=1)

        self.assertEqual(result["outputs"], {"token": "***"})
        self.assertEqual(self.executor.step_outputs["t"], {"token": "s3cr3t-value"})

    def test_decision_is_sent_with_step_end(self):
        decision = {"expression": "true", "result": True, "values": {}}
        result = self.executor.execute_step("s", "echo hi", step_index=1, decision=decision)

        self.assertEqual(result["decision"], decision)
        self.assertEqual(self.events("step_end")[0]["decision"], decision)

    def test_output_file_is_removed_after_the_step(self):
        result = self.executor.execute_step("s", 'echo "$BENTRA_OUTPUT_FILE"', step_index=1)

        self.assertFalse(Path(result["stdout"].strip()).exists())


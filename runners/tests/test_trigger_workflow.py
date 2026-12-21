"""trigger_workflow: plan-time validation, plan text, input resolution and step results."""
import unittest

import trigger_workflow as tw

WORKFLOW = "1b4e28ba-2fa1-11d2-883f-0016d3cca427"


def _step(**block):
    return {"name": "Datasets", tw.STEP_KEY: {"workflow": WORKFLOW, **block}}


def _config(**block):
    config, error = tw.parse_config(_step(**block))
    assert error == "", error
    return config


class ValidateStepsTests(unittest.TestCase):
    def test_a_minimal_step_is_valid_with_defaults(self):
        self.assertEqual(tw.validate_steps([_step()]), "")
        config = _config()
        self.assertEqual(config.workflow, WORKFLOW)
        self.assertEqual(dict(config.inputs), {})
        self.assertFalse(config.wait)
        self.assertEqual(config.timeout_minutes, 60)
        self.assertTrue(config.fail_on_child_failure)
        self.assertFalse(config.auto_approve)

    def test_every_option_is_read(self):
        config = _config(inputs={"group_name": "x", "count": 2, "ratio": 0.5, "flag": True},
                         wait=True, timeout_minutes=1440, fail_on_child_failure=False,
                         auto_approve=True)
        self.assertEqual(dict(config.inputs), {"group_name": "x", "count": 2, "ratio": 0.5, "flag": True})
        self.assertEqual((config.wait, config.timeout_minutes, config.fail_on_child_failure,
                          config.auto_approve), (True, 1440, False, True))

    def test_steps_without_the_key_are_ignored(self):
        self.assertEqual(tw.validate_steps([{"run": "echo"}, {"approval": True}]), "")

    def test_bad_blocks_are_refused(self):
        cases = {
            "must be a mapping": {"name": "D", tw.STEP_KEY: "x"},
            "workflow": _step(workflow="not-a-uuid"),
            "workflow ": {"name": "D", tw.STEP_KEY: {}},
            "unknown": _step(repo="acme/x"),
            "inputs must be a mapping": _step(inputs=["a"]),
            "input name": _step(inputs={"1bad": "x"}),
            "input name ": _step(inputs={"has-dash": "x"}),
            "text, a number or true/false": _step(inputs={"a": None}),
            "text, a number or true/false ": _step(inputs={"a": [1]}),
            "text, a number or true/false  ": _step(inputs={"a": {"b": 1}}),
            "at most 50": _step(inputs={f"k{i}": i for i in range(51)}),
            "wait": _step(wait="yes"),
            "timeout_minutes": _step(timeout_minutes=0),
            "timeout_minutes ": _step(timeout_minutes=1441),
            "timeout_minutes  ": _step(timeout_minutes=True),
            "timeout_minutes   ": _step(timeout_minutes=1.5),
            "fail_on_child_failure": _step(fail_on_child_failure="no"),
            "auto_approve": _step(auto_approve=1),
        }
        for expected, step in cases.items():
            with self.subTest(expected=expected):
                error = tw.validate_steps([{"run": "echo"}, step])
                self.assertIn("step 2 (", error)
                self.assertIn(expected.strip(), error)

    def test_other_step_kinds_cannot_be_combined(self):
        for other in ("run", "module", "github_workflow_dispatch", "infrastructure", "approval"):
            with self.subTest(other=other):
                error = tw.validate_steps([{**_step(), other: "x"}])
                self.assertIn(other, error)

    def test_fifty_inputs_is_the_limit(self):
        self.assertEqual(tw.validate_steps([_step(inputs={f"k{i}": i for i in range(50)})]), "")


class DescribeTests(unittest.TestCase):
    def test_plan_command(self):
        self.assertEqual(tw.describe(_step()), f"trigger workflow {WORKFLOW}")
        self.assertEqual(tw.describe(_step(wait=True)), f"trigger workflow {WORKFLOW} (wait)")

    def test_tolerates_a_bad_block(self):
        self.assertEqual(tw.describe({tw.STEP_KEY: "x"}), "trigger workflow ?")


class ResolveInputsTests(unittest.TestCase):
    CONTEXT = {
        "inputs": {"group": "data-eng", "password": "hunter22-long"},
        "vars": {"REGION": "eu-west-1", "DB_PASS": "s3cr3t-value", "COUNT": 3},
        "steps": {"plan": {"changes": 4}},
    }

    def resolve(self, inputs, secret_vars=("DB_PASS",), secret_inputs=("password",), secret_values=()):
        return tw.resolve_inputs(_config(inputs=inputs), self.CONTEXT, set(secret_vars),
                                 set(secret_inputs), secret_values)

    def test_expressions_are_filled_in_and_types_kept(self):
        resolved = self.resolve({
            "group_name": "${{ inputs.group }}", "region": "r-${{ vars.region }}",
            "count": "${{ vars.COUNT }}", "changes": "${{ steps.plan.outputs.changes }}",
            "flag": True, "literal": 7,
        })
        self.assertEqual(resolved, {"group_name": "data-eng", "region": "r-eu-west-1", "count": 3,
                                    "changes": 4, "flag": True, "literal": 7})

    def test_a_secret_variable_is_refused_without_its_value(self):
        for expression in ("${{ vars.DB_PASS }}", "x-${{ vars.db_pass }}"):
            with self.subTest(expression=expression):
                with self.assertRaises(tw.TriggerError) as caught:
                    self.resolve({"pw": expression})
                message = str(caught.exception)
                self.assertEqual(message, "trigger_workflow.inputs.pw: secret values can't be passed "
                                          "to another workflow")
                self.assertNotIn("s3cr3t", message)

    def test_a_password_field_is_refused(self):
        with self.assertRaises(tw.TriggerError) as caught:
            self.resolve({"pw": "${{ inputs.password }}"})
        self.assertIn("secret values can't be passed", str(caught.exception))
        self.assertNotIn("hunter22", str(caught.exception))

    def test_a_value_equal_to_a_known_secret_is_refused(self):
        with self.assertRaises(tw.TriggerError) as caught:
            self.resolve({"copied": "${{ steps.plan.outputs.changes }}"}, secret_values=("4",))
        self.assertIn("secret values can't be passed", str(caught.exception))
        with self.assertRaises(tw.TriggerError):
            self.resolve({"literal": "s3cr3t-value"}, secret_values=("s3cr3t-value",))

    def test_a_known_secret_inside_a_longer_value_is_refused(self):
        with self.assertRaises(tw.TriggerError):
            self.resolve({"embedded": "prefix-s3cr3t-value"}, secret_values=("s3cr3t-value",))
        self.assertEqual(self.resolve({"n": "14"}, secret_values=("4",)), {"n": "14"})

    def test_github_credential_variables_count_as_secrets(self):
        with self.assertRaises(tw.TriggerError):
            self.resolve({"t": "k-${{ vars.GITHUB_TOKEN }}"})

    def test_a_missing_reference_fails(self):
        with self.assertRaises(tw.TriggerError) as caught:
            self.resolve({"x": "${{ inputs.nope }}"})
        self.assertIn("trigger_workflow.inputs.x:", str(caught.exception))
        self.assertIn("no value", str(caught.exception))

    def test_a_value_that_resolves_to_an_object_fails(self):
        context = {**self.CONTEXT, "vars": {"TAGS": {"a": 1}}}
        with self.assertRaises(tw.TriggerError) as caught:
            tw.resolve_inputs(_config(inputs={"tags": "${{ vars.TAGS }}"}), context, set(), set())
        self.assertIn("trigger_workflow.inputs.tags", str(caught.exception))

    def test_inputs_are_not_mutated(self):
        config = _config(inputs={"g": "${{ inputs.group }}"})
        self.resolve({"g": "${{ inputs.group }}"})
        tw.resolve_inputs(config, self.CONTEXT, set(), set())
        self.assertEqual(dict(config.inputs), {"g": "${{ inputs.group }}"})


CHILD = {"kind": "run", "run_id": "r-1", "request_id": None, "url": "https://b/runs/r-1",
         "status": "queued", "workflow": {"id": WORKFLOW, "name": "Maintain group datasets"}}


class ResultTests(unittest.TestCase):
    def test_accepted_outputs_replace_none_with_empty_text(self):
        self.assertEqual(tw.accepted_outputs(CHILD), {
            "run_id": "r-1", "request_id": "", "url": "https://b/runs/r-1", "status": "queued",
            "conclusion": ""})

    def test_trigger_check(self):
        check = tw.trigger_check(CHILD)
        self.assertEqual(check, {
            "name": "Bentra workflow", "status": "info", "message": "Triggered Maintain group datasets",
            "details": {"provider": "bentra", "kind": "run", "run_id": "r-1", "request_id": None,
                        "url": "https://b/runs/r-1", "workflow_id": WORKFLOW,
                        "workflow_name": "Maintain group datasets"}})

    def test_finished_child(self):
        done = {"run_id": "r-1", "request_id": None, "url": "https://b/runs/r-1",
                "status": "completed", "conclusion": "success"}
        status, error, outputs = tw.finished(_config(wait=True), done)
        self.assertEqual((status, error), ("success", ""))
        self.assertEqual(outputs["conclusion"], "success")
        self.assertEqual(outputs["request_id"], "")

        failed = {**done, "conclusion": "timeout"}
        status, error, _ = tw.finished(_config(wait=True), failed)
        self.assertEqual((status, error), ("failed", "Child run https://b/runs/r-1 finished timeout"))

        status, error, _ = tw.finished(_config(wait=True, fail_on_child_failure=False), failed)
        self.assertEqual((status, error), ("success", ""))

    def test_finished_check(self):
        done = {"run_id": "r-1", "url": "u", "status": "completed", "conclusion": "rejected"}
        self.assertEqual(tw.finished_check(done, "failed")["status"], "failed")
        self.assertEqual(tw.finished_check(done, "success")["status"], "warning")
        self.assertEqual(tw.finished_check({**done, "conclusion": "success"}, "success")["status"], "passed")

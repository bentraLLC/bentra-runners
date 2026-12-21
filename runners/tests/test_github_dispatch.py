"""github_workflow_dispatch: step validation, plan entry and GitHub inputs."""
import json
import unittest

import github_dispatch as gd
from step_plan import KIND_GITHUB_DISPATCH, build_step_plan


def _step(**block):
    return {"name": "Deploy", gd.STEP_KEY: {"repo": "acme/platform", "workflow": "deploy.yml", "ref": "main", **block}}


class ParseConfigTests(unittest.TestCase):
    def test_minimal_step(self):
        config, error = gd.parse_config(_step())
        self.assertIsNone(error)
        self.assertEqual((config.repo, config.workflow, config.ref), ("acme/platform", "deploy.yml", "main"))
        self.assertTrue(config.wait)
        self.assertFalse(config.payload)
        self.assertEqual(config.fields, ())

    def test_inputs_shapes(self):
        self.assertTrue(gd.parse_config(_step(inputs="bentra.form_payload"))[0].payload)
        self.assertEqual(gd.parse_config(_step(inputs=["env", "region"]))[0].fields, ("env", "region"))

    def test_numeric_workflow_id(self):
        self.assertEqual(gd.parse_config(_step(workflow=12345))[0].workflow, "12345")

    def test_rejections(self):
        cases = {
            "both": ({"name": "x", "run": "echo", gd.STEP_KEY: {}}, "not both"),
            "not a mapping": ({"name": "x", gd.STEP_KEY: "acme/platform"}, "must be a mapping"),
            "unknown key": (_step(token="ghp_x"), "unknown"),
            "repo": (_step(repo="https://github.com/acme/platform"), "owner/name"),
            "repo traversal": (_step(repo="acme/../x/y"), "owner/name"),
            "workflow path": (_step(workflow=".github/workflows/deploy.yml"), "workflow"),
            "ref": (_step(ref=""), "ref"),
            "wait": (_step(wait="yes"), "wait"),
            "timeout": (_step(timeout_minutes=0), "timeout_minutes"),
            "timeout bool": (_step(timeout_minutes=True), "timeout_minutes"),
            "inputs word": (_step(inputs="payload"), "bentra.form_payload"),
            "inputs mapping": (_step(inputs={"environment": "$ENVIRONMENT"}), "bentra.form_payload"),
            "inputs empty": (_step(inputs=[]), "empty"),
            "inputs dupes": (_step(inputs=["a", "a"]), "more than once"),
            "inputs too many": (_step(inputs=[f"f{i}" for i in range(26)]), "at most 25"),
        }
        for label, (step, fragment) in cases.items():
            with self.subTest(label):
                config, error = gd.parse_config(step)
                self.assertIsNone(config)
                self.assertIn(fragment, error)


class ValidateStepsTests(unittest.TestCase):
    def test_password_field_in_named_inputs(self):
        error = gd.validate_steps([_step(inputs=["db_password"])], {"db_password": "x"}, ["db_password"])
        self.assertIn("password fields are never sent", error)

    def test_object_field_in_named_inputs(self):
        error = gd.validate_steps([_step(inputs=["labels"])], {"labels": {"team": "a"}}, [])
        self.assertIn("bentra.form_payload", error)

    def test_credentials_are_checked_after_the_plan(self):
        # Workflow variables can hold them (github_auth.setup_problem), known only after setup.
        self.assertIsNone(gd.validate_steps([_step()], {}, []))

    def test_run_steps_are_ignored(self):
        self.assertIsNone(gd.validate_steps([{"run": "echo"}], {}, []))

    def test_unsubmitted_field_is_allowed(self):
        self.assertIsNone(gd.validate_steps([_step(inputs=["hidden_field"])], {}, []))


class BuildInputsTests(unittest.TestCase):
    CONTEXT = {"run_id": "r1", "attempt_id": "a1", "workflow": "deploy"}
    FORM = {
        "environment": "prod", "replicas": 3, "monitoring": True, "zones": ["a", "b"],
        "tags": {"owner": "platform"}, "db_password": "hunter22", "note": None,
        "quote": 'say "hi"\nnext line $HOME',
    }

    def test_form_payload_is_typed_json_without_passwords(self):
        config = gd.parse_config(_step(inputs="bentra.form_payload"))[0]
        inputs = gd.build_inputs(config, self.FORM, ["db_password"], self.CONTEXT)
        self.assertEqual(list(inputs), ["bentra_form_payload"])
        payload = json.loads(inputs["bentra_form_payload"])
        self.assertEqual(payload["schema"], 1)
        self.assertEqual(payload["bentra"], self.CONTEXT)
        self.assertEqual(payload["form"]["replicas"], 3)
        self.assertIs(payload["form"]["monitoring"], True)
        self.assertEqual(payload["form"]["tags"], {"owner": "platform"})
        self.assertEqual(payload["form"]["quote"], 'say "hi"\nnext line $HOME')
        self.assertNotIn("db_password", payload["form"])
        self.assertNotIn("hunter22", inputs["bentra_form_payload"])

    def test_named_inputs_use_env_formatting(self):
        config = gd.parse_config(_step(inputs=["environment", "replicas", "monitoring", "zones", "note", "quote"]))[0]
        inputs = gd.build_inputs(config, self.FORM, [], self.CONTEXT)
        self.assertEqual(inputs, {
            "environment": "prod", "replicas": "3", "monitoring": "true", "zones": "a,b",
            "quote": 'say "hi"\nnext line $HOME',
        })

    def test_no_inputs(self):
        config = gd.parse_config(_step())[0]
        self.assertEqual(gd.build_inputs(config, self.FORM, [], self.CONTEXT), {})

    def test_oversized_inputs_raise(self):
        config = gd.parse_config(_step(inputs="bentra.form_payload"))[0]
        with self.assertRaises(ValueError):
            gd.build_inputs(config, {"blob": "x" * 70000}, [], self.CONTEXT)


class StepPlanTests(unittest.TestCase):
    def test_dispatch_step_planned_with_its_own_kind(self):
        workflow = {"steps": [{"name": "Check", "run": "true"}, _step(continue_on_error=True)]}
        workflow["steps"][1]["continue_on_error"] = True
        plan = build_step_plan(workflow)
        self.assertEqual(plan[2]["kind"], KIND_GITHUB_DISPATCH)
        self.assertEqual(plan[2]["command"], "github: acme/platform deploy.yml@main")
        self.assertTrue(plan[2]["continue_on_error"])
        self.assertEqual(plan[1]["kind"], "workflow")

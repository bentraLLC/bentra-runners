import sys
import tempfile
import unittest
from pathlib import Path

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

from step_plan import SETUP_STEP_NAME, build_step_plan  # noqa: E402


class BuildStepPlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_setup_step_first_then_workflow_steps(self):
        workflow = {"steps": [{"name": "Plan", "run": "terraform plan"}, {"name": "Apply", "run": "x"}]}
        plan = build_step_plan(workflow, self.workspace)

        self.assertEqual(plan[0]["index"], 0)
        self.assertEqual(plan[0]["name"], SETUP_STEP_NAME)
        self.assertEqual(plan[0]["kind"], "setup")
        self.assertEqual([s["name"] for s in plan[1:]], ["Plan", "Apply"])
        self.assertEqual([s["index"] for s in plan], [0, 1, 2])
        self.assertEqual(plan[1]["command"], "terraform plan")
        self.assertEqual(plan[1]["kind"], "workflow")

    def test_dependency_steps_inserted_when_manifests_exist(self):
        Path(self.workspace, "requirements.txt").write_text("requests\n")
        Path(self.workspace, "package.json").write_text("{}")
        plan = build_step_plan({"steps": [{"name": "Go", "run": "go"}]}, self.workspace)

        self.assertEqual(
            [(s["index"], s["name"], s["kind"]) for s in plan],
            [
                (0, SETUP_STEP_NAME, "setup"),
                (1, "Install Python dependencies", "dependency"),
                (2, "Install Node.js dependencies", "dependency"),
                (3, "Go", "workflow"),
            ],
        )

    def test_continue_on_error_and_missing_run_are_preserved(self):
        workflow = {"steps": [{"name": "Soft", "run": "x", "continue_on_error": True}, {"name": "NoRun"}]}
        plan = build_step_plan(workflow, self.workspace)

        self.assertTrue(plan[1]["continue_on_error"])
        self.assertFalse(plan[2]["continue_on_error"])
        self.assertEqual(plan[2]["command"], "")

    def test_unnamed_and_non_dict_steps(self):
        workflow = {"steps": [{"run": "x"}, "garbage"]}
        plan = build_step_plan(workflow, self.workspace)

        self.assertEqual(plan[1]["name"], "Unnamed step")
        self.assertEqual(len(plan), 2)

    def test_first_workflow_index_helper(self):
        Path(self.workspace, "requirements.txt").write_text("")
        plan = build_step_plan({"steps": [{"name": "A", "run": "a"}]}, self.workspace)
        self.assertEqual(plan[-1]["index"], 2)

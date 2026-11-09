import sys
import unittest
from pathlib import Path

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

from test_worker_workflow_path import _build_job, _run  # noqa: E402


class WorkflowStepValidationTests(unittest.TestCase):
    def posted(self, workflow):
        return _run(_build_job(), workflow).post_completion.call_args.args[1]

    def test_empty_steps_fail_with_a_clear_error(self):
        posted = self.posted({"name": "No Steps", "steps": []})
        self.assertEqual(posted["status"], "failed")
        self.assertIn("no executable steps", posted["error"])

    def test_steps_without_run_fail_with_a_clear_error(self):
        posted = self.posted({"steps": [{"name": "Missing Run"}]})
        self.assertEqual(posted["status"], "failed")
        self.assertIn("no executable steps", posted["error"])

    def test_completion_carries_the_required_fields(self):
        posted = self.posted({"steps": [{"name": "Init", "run": "tofu init"}]})
        for field in ("run_id", "status", "steps", "error", "started_at", "completed_at"):
            self.assertIn(field, posted, msg=f"Missing required field: {field}")
        self.assertEqual(posted["run_id"], "run-1")
        self.assertEqual(posted["status"], "success")
        self.assertEqual(len(posted["steps"]), 1)


if __name__ == "__main__":
    unittest.main()

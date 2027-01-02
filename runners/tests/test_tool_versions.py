"""Terraform / OpenTofu version selection: exact matches, and a step whose version can't be
selected fails instead of running with another one."""
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from worker import WorkflowExecutor, _version_listed  # noqa: E402


class VersionListedTests(unittest.TestCase):
    LISTING = "* 1.5.5 (set by /home/runner/.tfenv/version)\n  1.15.0\n  1.6.0 (unknown)\n"

    def test_exact_versions_only(self):
        for version in ("1.5.5", "1.15.0", "1.6.0"):
            self.assertTrue(_version_listed(self.LISTING, version))
        for version in ("1.5", "1.15", "5.5", "1.6.00", "latest"):
            self.assertFalse(_version_listed(self.LISTING, version), version)

    def test_numbers_and_empty_output(self):
        self.assertTrue(_version_listed("  1.7\n", 1.7))
        self.assertFalse(_version_listed("", "1.5.5"))


class StepToolVersionTests(unittest.TestCase):
    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.addCleanup(self.workspace.cleanup)
        self.executor = WorkflowExecutor(self.workspace.name, {})
        self.executor.tool_manager = MagicMock()
        self.executor.tool_manager.get_current_versions.return_value = {}

    def test_a_step_whose_version_cannot_be_selected_does_not_run(self):
        self.executor.tool_manager.set_terraform_version.return_value = False
        marker = os.path.join(self.workspace.name, "ran")
        result = self.executor.execute_step(
            "Plan", f"touch {marker}", step_config={"tools": {"terraform_version": "9.9.9"}},
            step_index=1)
        self.assertEqual(result["status"], "failed")
        self.assertIn("Could not switch to terraform 9.9.9", result["stderr"])
        self.assertFalse(os.path.exists(marker))

    def test_a_step_whose_versions_are_selected_runs(self):
        self.executor.tool_manager.set_terraform_version.return_value = True
        self.executor.tool_manager.set_opentofu_version.return_value = True
        result = self.executor.execute_step(
            "Plan", "true",
            step_config={"tools": {"terraform_version": "1.5.5", "opentofu_version": "1.7.0"}},
            step_index=1)
        self.assertEqual(result["status"], "success")
        self.executor.tool_manager.set_opentofu_version.assert_called_once_with("1.7.0")


if __name__ == "__main__":
    unittest.main()

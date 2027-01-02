"""DispatchRun: wait for the GitHub run and pass/fail on its conclusion."""
import unittest
from unittest.mock import MagicMock

import github_dispatch as gd
from github_client import AmbiguousDispatch, DispatchedRun, GitHubError, TransientError
from github_step import DispatchRun


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _config(**block):
    step = {"name": "Deploy", gd.STEP_KEY: {"repo": "acme/platform", "workflow": "deploy.yml", "ref": "main", **block}}
    return gd.parse_config(step)[0]


class DispatchRunTests(unittest.TestCase):
    def setUp(self):
        self.client = MagicMock()
        self.client.dispatch.return_value = DispatchedRun(42, "https://github.com/acme/platform/actions/runs/42")
        self.clock = FakeClock()
        self.lines, self.checks = [], []

    def execute(self, config=None, timeout=600):
        run = DispatchRun(
            self.client, config or _config(), {"environment": "prod"}, timeout_seconds=timeout,
            log=self.lines.append, publish_check=lambda *c: self.checks.append(c),
            clock=self.clock, sleep=self.clock.sleep,
        )
        return run.execute()

    def test_success_records_link_then_passes(self):
        self.client.get_run.side_effect = [{"status": "queued"}, {"status": "in_progress"},
                                           {"status": "completed", "conclusion": "success"}]
        self.assertEqual(self.execute(), ("success", None))
        statuses = [c[0] for c in self.checks]
        self.assertEqual(statuses, ["info", "passed"])
        self.assertEqual(self.checks[0][2]["url"], "https://github.com/acme/platform/actions/runs/42")
        self.assertEqual(self.checks[0][2]["run_id"], 42)
        self.assertIn("GitHub run is in_progress", self.lines)

    def test_any_other_conclusion_fails(self):
        for conclusion in ("failure", "cancelled", "skipped", "neutral", "startup_failure", None):
            with self.subTest(conclusion):
                self.checks.clear()
                self.client.get_run.side_effect = [{"status": "completed", "conclusion": conclusion}]
                status, error = self.execute()
                self.assertEqual(status, "failed")
                self.assertIn(str(conclusion or "unknown"), error)
                self.assertEqual(self.checks[-1][0], "failed")

    def test_timeout_cancels_github_run(self):
        self.client.get_run.return_value = {"status": "in_progress"}
        self.client.cancel.return_value = True
        status, error = self.execute(timeout=60)
        self.assertEqual(status, "timeout")
        self.client.cancel.assert_called_once_with("acme/platform", 42)
        self.assertEqual(self.checks[-1][2]["conclusion"], "timed_out")

    def test_transient_errors_are_tolerated(self):
        self.client.get_run.side_effect = [TransientError("503"), TransientError("503"),
                                           {"status": "completed", "conclusion": "success"}]
        self.assertEqual(self.execute(), ("success", None))

    def test_lost_contact_fails_after_window(self):
        self.client.get_run.side_effect = TransientError("down")
        status, error = self.execute(timeout=3600)
        self.assertEqual(status, "failed")
        self.assertIn("Lost contact", error)
        self.client.cancel.assert_not_called()

    def test_ambiguous_dispatch_fails_without_polling(self):
        self.client.dispatch.side_effect = AmbiguousDispatch("read timed out")
        status, error = self.execute()
        self.assertEqual(status, "failed")
        self.assertIn("not retried", error)
        self.client.get_run.assert_not_called()

    def test_definite_dispatch_error(self):
        self.client.dispatch.side_effect = GitHubError("needs Actions: write")
        self.assertEqual(self.execute(), ("failed", "needs Actions: write"))

    def test_wait_false_passes_after_dispatch(self):
        self.assertEqual(self.execute(_config(wait=False)), ("success", None))
        self.client.get_run.assert_not_called()
        self.assertEqual(self.checks[0][0], "info")

    def test_no_run_id_requires_wait_false(self):
        self.client.dispatch.return_value = DispatchedRun(None, None)
        status, error = self.execute()
        self.assertEqual(status, "failed")
        self.assertIn("wait: false", error)
        self.assertEqual(self.execute(_config(wait=False)), ("success", None))

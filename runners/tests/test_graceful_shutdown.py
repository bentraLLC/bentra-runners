"""SIGTERM/SIGINT: stop claiming jobs, finish the one in progress, exit cleanly."""
import signal
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import handoff
import worker
from worker import WorkflowRunner


def _resp(status, body=None):
    resp = MagicMock(status_code=status, ok=200 <= status < 300)
    resp.json.return_value = body or {}
    return resp


class GracefulShutdownTests(unittest.TestCase):
    def setUp(self):
        worker._stopping.clear()
        self.addCleanup(worker._stopping.clear)
        self.runner = WorkflowRunner()
        self.runner._session = MagicMock()
        self.runner.process_job = MagicMock()

    def test_stop_while_idle_exits_without_polling(self):
        worker._request_stop(signal.SIGTERM, None)
        with patch("worker._report_health"):
            self.runner.start_consuming()
        self.runner._session.get.assert_not_called()

    def test_job_claimed_during_the_stop_still_runs_then_the_loop_exits(self):
        def poll(*_a, **_k):
            worker._request_stop(signal.SIGTERM, None)  # SIGTERM arrives mid-poll
            return _resp(200, {"job_id": "job-1"})

        self.runner._session.get.side_effect = poll
        with patch("worker._report_health"):
            self.runner.start_consuming()
        self.runner.process_job.assert_called_once_with({"job_id": "job-1"})
        self.assertEqual(self.runner._session.get.call_count, 1)

    def test_empty_polls_continue_until_stopped(self):
        polls = [_resp(204), _resp(204)]

        def poll(*_a, **_k):
            if len(polls) == 1:
                worker._request_stop(signal.SIGINT, None)
            return polls.pop(0)

        self.runner._session.get.side_effect = poll
        with patch("worker._report_health"):
            self.runner.start_consuming()
        self.assertEqual(self.runner._session.get.call_count, 2)
        self.runner.process_job.assert_not_called()


class WindDownTests(unittest.TestCase):
    """What is left of the grace period decides when a job has to stop."""

    def _due(self, grace, since_stop):
        with patch("worker.TERMINATION_GRACE_SECONDS", grace), \
                patch("worker._stopped_at", None if since_stop is None else 1000.0), \
                patch("worker.time.monotonic", return_value=1000.0 + (since_stop or 0)):
            return worker._must_wind_down()

    def test_only_near_the_end_of_a_known_grace_period(self):
        self.assertFalse(self._due(7800, None))
        self.assertFalse(self._due(7800, 7400))
        self.assertTrue(self._due(7800, 7500))
        self.assertFalse(self._due(30, 14))
        self.assertTrue(self._due(30, 15))
        self.assertFalse(self._due(0, 100000))

    def test_the_supervisor_passes_it_on_to_the_jobs_process_once(self):
        with tempfile.TemporaryDirectory() as folder:
            child = Path(folder, "child.py")
            child.write_text(
                "import signal, sys, time\n"
                "signal.signal(signal.SIGTERM, lambda *_: sys.exit(7))\n"
                "sys.stdin.read()\n"
                "time.sleep(30)\n")
            with patch("handoff.SIGNAL_AFTER_SECONDS", 1.5):
                code = handoff.run_job_in_child({}, str(child), wind_down=lambda: True)
        self.assertEqual(code, 7)

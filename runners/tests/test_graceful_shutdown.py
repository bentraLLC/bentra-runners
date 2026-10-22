"""SIGTERM/SIGINT: stop claiming jobs, finish the one in progress, exit cleanly."""
import signal
import unittest
from unittest.mock import MagicMock, patch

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

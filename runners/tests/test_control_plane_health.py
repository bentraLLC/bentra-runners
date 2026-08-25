import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

import control_plane_health as cph
from control_plane_health import ConnectivityTracker, classify_failure


def _resp(status_code, text=""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    return resp


class ClassifyFailureTests(unittest.TestCase):
    def test_exception_is_transient(self):
        self.assertEqual(classify_failure(exc=ConnectionError("refused")), "transient")

    def test_400_is_fatal(self):
        self.assertEqual(classify_failure(resp=_resp(400)), "fatal")

    def test_401_403_404_are_fatal(self):
        for code in (401, 403, 404):
            self.assertEqual(classify_failure(resp=_resp(code)), "fatal")

    def test_409_429_are_transient(self):
        for code in (409, 429):
            self.assertEqual(classify_failure(resp=_resp(code)), "transient")

    def test_5xx_is_transient(self):
        self.assertEqual(classify_failure(resp=_resp(503)), "transient")


class ConnectivityTrackerStartupTests(unittest.TestCase):
    """Before any successful poll — tight budget, fails fast on anything."""

    def test_not_ready_before_first_success(self):
        tracker = ConnectivityTracker()
        self.assertFalse(tracker.is_ready())

    def test_should_not_exit_below_startup_limit(self):
        tracker = ConnectivityTracker()
        for _ in range(cph.STARTUP_FAILURE_LIMIT - 1):
            tracker.record_failure(exc=ConnectionError("refused"))
        self.assertFalse(tracker.should_exit())

    def test_exits_after_startup_limit_reached_via_network_errors(self):
        tracker = ConnectivityTracker()
        for _ in range(cph.STARTUP_FAILURE_LIMIT):
            tracker.record_failure(exc=ConnectionError("refused"))
        self.assertTrue(tracker.should_exit())
        self.assertIn("never reached control plane", tracker.exit_reason())

    def test_exits_after_startup_limit_reached_via_400s(self):
        tracker = ConnectivityTracker()
        for _ in range(cph.STARTUP_FAILURE_LIMIT):
            tracker.record_failure(resp=_resp(400, "instance_id is required"))
        self.assertTrue(tracker.should_exit())

    def test_mixed_fatal_and_transient_failures_both_count_toward_startup_limit(self):
        tracker = ConnectivityTracker()
        tracker.record_failure(exc=ConnectionError("refused"))
        tracker.record_failure(resp=_resp(400))
        self.assertFalse(tracker.should_exit())
        tracker.record_failure(resp=_resp(503))
        self.assertTrue(tracker.should_exit())

    def test_success_resets_startup_counter(self):
        tracker = ConnectivityTracker()
        tracker.record_failure(exc=ConnectionError("refused"))
        tracker.record_failure(exc=ConnectionError("refused"))
        tracker.record_success()
        tracker.record_failure(exc=ConnectionError("refused"))
        self.assertFalse(tracker.should_exit())
        self.assertTrue(tracker.is_ready())


class ConnectivityTrackerSteadyStateTests(unittest.TestCase):
    """After at least one successful poll — fatal fails fast, transient is patient."""

    def _tracker_with_success(self):
        tracker = ConnectivityTracker()
        tracker.record_success()
        return tracker

    def test_fatal_failures_exit_fast_even_after_success(self):
        tracker = self._tracker_with_success()
        for _ in range(cph.STEADY_STATE_FATAL_LIMIT - 1):
            tracker.record_failure(resp=_resp(400, "instance_id is required"))
        self.assertFalse(tracker.should_exit())
        tracker.record_failure(resp=_resp(400, "instance_id is required"))
        self.assertTrue(tracker.should_exit())
        reason = tracker.exit_reason()
        self.assertIn("rejected request", reason)
        self.assertIn("instance_id is required", reason)

    def test_single_transient_failure_does_not_exit(self):
        tracker = self._tracker_with_success()
        tracker.record_failure(resp=_resp(503))
        self.assertFalse(tracker.should_exit())

    def test_transient_streak_exceeding_budget_exits(self):
        tracker = self._tracker_with_success()
        with patch.object(cph.time, "monotonic", return_value=1000.0):
            tracker.record_failure(exc=TimeoutError("timed out"))
        with patch.object(
            cph.time, "monotonic",
            return_value=1000.0 + cph.STEADY_STATE_TRANSIENT_SECONDS,
        ):
            self.assertTrue(tracker.should_exit())
            self.assertIn("unreachable for", tracker.exit_reason())

    def test_transient_streak_within_budget_does_not_exit(self):
        tracker = self._tracker_with_success()
        with patch.object(cph.time, "monotonic", return_value=1000.0):
            tracker.record_failure(exc=TimeoutError("timed out"))
        with patch.object(cph.time, "monotonic", return_value=1000.0 + 60):
            self.assertFalse(tracker.should_exit())

    def test_not_ready_after_short_transient_streak(self):
        tracker = self._tracker_with_success()
        with patch.object(cph.time, "monotonic", return_value=1000.0):
            tracker.record_failure(exc=TimeoutError("timed out"))
        with patch.object(
            cph.time, "monotonic",
            return_value=1000.0 + cph.NOT_READY_TRANSIENT_SECONDS + 1,
        ):
            self.assertFalse(tracker.is_ready())

    def test_ready_immediately_after_a_single_transient_blip_within_window(self):
        tracker = self._tracker_with_success()
        with patch.object(cph.time, "monotonic", return_value=1000.0):
            tracker.record_failure(exc=TimeoutError("timed out"))
            self.assertTrue(tracker.is_ready())

    def test_fatal_failure_immediately_marks_not_ready(self):
        tracker = self._tracker_with_success()
        tracker.record_failure(resp=_resp(400))
        self.assertFalse(tracker.is_ready())

    def test_success_after_fatal_streak_resets_and_restores_ready(self):
        tracker = self._tracker_with_success()
        tracker.record_failure(resp=_resp(400))
        tracker.record_failure(resp=_resp(400))
        tracker.record_success()
        self.assertFalse(tracker.should_exit())
        self.assertTrue(tracker.is_ready())


if __name__ == "__main__":
    unittest.main()

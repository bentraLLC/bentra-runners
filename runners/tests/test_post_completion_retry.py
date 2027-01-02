import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import requests

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

from worker import COMPLETION_ATTEMPTS, WorkflowRunner  # noqa: E402

RESULT = {
    "run_id": "run-1", "status": "success", "steps": [], "error": "",
    "started_at": "a", "completed_at": "b",
}


def _resp(code):
    return MagicMock(status_code=code, text="")


class PostCompletionRetryTests(unittest.TestCase):
    def _post(self, *outcomes):
        runner = WorkflowRunner()
        runner._session = MagicMock()
        runner._session.post.side_effect = list(outcomes)
        sleeps = []
        runner.post_completion("job-1", RESULT, sleep=sleeps.append)
        return runner._session.post.call_count, sleeps

    def test_retries_5xx_and_network_errors_until_success(self):
        calls, sleeps = self._post(_resp(500), requests.ConnectionError("reset"), _resp(200))
        self.assertEqual((calls, sleeps), (3, [2, 4]))

    def test_a_state_that_was_not_saved_is_reported(self):
        runner = WorkflowRunner()
        runner._session = MagicMock()
        runner._session.post.return_value = _resp(200)
        for result, reported in ((RESULT, None), ({**RESULT, "state_unsaved": False}, None),
                                 ({**RESULT, "state_unsaved": True}, True)):
            runner.post_completion("job-1", result)
            body = runner._session.post.call_args.kwargs["json"]
            self.assertEqual(body.get("state_unsaved"), reported)

    def test_4xx_is_final(self):
        self.assertEqual(self._post(_resp(400)), (1, []))

    def test_gives_up_after_all_attempts(self):
        calls, sleeps = self._post(*[_resp(503)] * COMPLETION_ATTEMPTS)
        self.assertEqual(calls, COMPLETION_ATTEMPTS)
        self.assertEqual(len(sleeps), COMPLETION_ATTEMPTS - 1)
        self.assertGreater(sum(sleeps), 180)
        self.assertLessEqual(max(sleeps), 60)

    def test_waits_out_a_rate_limit(self):
        self.assertEqual(self._post(_resp(429), _resp(200)), (2, [2]))


if __name__ == "__main__":
    unittest.main()

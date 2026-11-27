import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

import log_publisher as lp  # noqa: E402


def _ok_response(body=None):
    resp = MagicMock()
    resp.status_code = 200
    resp.raise_for_status.return_value = None
    resp.json.return_value = body if body is not None else {"ok": True}
    return resp


def _make_publisher(post):
    with patch.object(lp.RunnerSession, "post", post):
        publisher = lp.LogPublisher("https://api", job_id="job-1", headers={}, attempt=1)
    # Stop the background flush thread; tests drain the queue explicitly.
    publisher._stop_event.set()
    publisher._flush_thread.join(timeout=2)
    return publisher


class LogPublisherOrderingTests(unittest.TestCase):
    def test_events_and_lines_are_posted_in_order(self):
        post = MagicMock(return_value=_ok_response())
        publisher = _make_publisher(post)
        post.reset_mock()

        publisher.publish_event({"type": "step_start", "index": 1, "name": "A", "kind": "workflow"})
        publisher.publish_line("A", "stdout", "one", step_index=1)
        publisher.publish_line("A", "stderr", "two", step_index=1)
        publisher.publish_event({"type": "step_end", "index": 1, "status": "success"})
        publisher.publish_line("B", "stdout", "three", step_index=2)

        with patch.object(lp.RunnerSession, "post", post):
            publisher._flush_batch()

        bodies = [call.kwargs["json"] for call in post.call_args_list]
        self.assertEqual([b["type"] for b in bodies], ["step_start", "log_batch", "step_end", "log_batch"])
        self.assertEqual([line["content"] for line in bodies[1]["lines"]], ["one", "two"])
        self.assertEqual(bodies[1]["lines"][0]["step_index"], 1)
        self.assertEqual(bodies[1]["lines"][0]["seq"], 0)
        self.assertEqual(bodies[3]["lines"][0]["seq"], 2)

    def test_line_without_step_index_omits_key(self):
        post = MagicMock(return_value=_ok_response())
        publisher = _make_publisher(post)
        post.reset_mock()
        publisher.publish_line("Runner", "stderr", "boom")
        with patch.object(lp.RunnerSession, "post", post):
            publisher._flush_batch()
        line = post.call_args.kwargs["json"]["lines"][0]
        self.assertNotIn("step_index", line)

    def test_failed_publisher_is_a_noop(self):
        post = MagicMock(side_effect=lp.requests.ConnectionError("down"))
        with patch.object(lp.RunnerSession, "post", post):
            publisher = lp.LogPublisher("https://api", job_id="job-1", headers={})
        publisher.publish_event({"type": "step_start"})
        publisher.publish_line("A", "stdout", "x")
        self.assertTrue(publisher.failed)


class PublishPlanTests(unittest.TestCase):
    def _plan(self):
        return [{"index": 0, "name": "Set up job", "kind": "setup", "command": "",
                 "continue_on_error": False}]

    def test_proceed_true(self):
        post = MagicMock(return_value=_ok_response({"ok": True, "proceed": True}))
        publisher = _make_publisher(post)
        with patch.object(lp.RunnerSession, "post", post):
            ok, reason = publisher.publish_plan(self._plan())
        self.assertTrue(ok)
        self.assertEqual(reason, "")
        self.assertEqual(post.call_args.kwargs["json"]["type"], "steps_planned")
        self.assertEqual(post.call_args.kwargs["json"]["steps"], self._plan())

    def test_rejected_plan_returns_reason(self):
        resp = MagicMock()
        resp.status_code = 400
        resp.raise_for_status.side_effect = lp.requests.HTTPError("400")
        resp.json.return_value = {"ok": False, "proceed": False, "reason": "dupe index"}
        publisher = _make_publisher(MagicMock(return_value=_ok_response()))
        with patch.object(lp.RunnerSession, "post", MagicMock(return_value=resp)):
            ok, reason = publisher.publish_plan(self._plan())
        self.assertFalse(ok)
        self.assertEqual(reason, "dupe index")

    def test_network_error_does_not_proceed(self):
        post = MagicMock(return_value=_ok_response())
        publisher = _make_publisher(post)
        with patch.object(lp.RunnerSession, "post", MagicMock(side_effect=lp.requests.ConnectionError("x"))):
            ok, reason = publisher.publish_plan(self._plan())
        self.assertFalse(ok)
        self.assertIn("x", reason)

    def test_plan_flushes_pending_lines_first(self):
        post = MagicMock(return_value=_ok_response({"proceed": True}))
        publisher = _make_publisher(post)
        post.reset_mock()
        publisher.publish_line("Set up job", "stdout", "cloning", step_index=0)
        with patch.object(lp.RunnerSession, "post", post):
            publisher.publish_plan(self._plan())
        types = [c.kwargs["json"]["type"] for c in post.call_args_list]
        self.assertEqual(types, ["log_batch", "steps_planned"])

    def test_failed_publisher_cannot_proceed(self):
        post = MagicMock(side_effect=lp.requests.ConnectionError("down"))
        with patch.object(lp.RunnerSession, "post", post):
            publisher = lp.LogPublisher("https://api", job_id="job-1", headers={})
        ok, reason = publisher.publish_plan(self._plan())
        self.assertFalse(ok)
        self.assertIn("stream", reason)


class CheckMaskingTests(unittest.TestCase):
    def tearDown(self):
        import masking
        masking.clear_active()

    def test_step_check_message_and_details_are_masked(self):
        import masking
        publisher = _make_publisher(MagicMock(return_value=_ok_response()))
        masking.set_active(["sk-live-123"])
        publisher.publish_event({"type": "step_check", "index": 1, "check": {
            "name": "Leak", "status": "info", "message": "key sk-live-123",
            "details": {"url": "https://x/sk-live-123", "n": 3},
        }})
        check = publisher._queue.get_nowait()["payload"]["check"]
        self.assertEqual(check["message"], "key ***")
        self.assertEqual(check["details"], {"url": "https://x/***", "n": 3})

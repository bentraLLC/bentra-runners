"""WorkflowTriggerClient: POST …/workflow-triggers/, retries only what can't create a second child."""
import unittest
from unittest.mock import MagicMock

import requests

from workflow_trigger_client import TriggerRejected, WorkflowTriggerClient

BODY = {"step_index": 3, "step_position": 1, "workflow": "wf", "inputs": {}, "wait": False,
        "auto_approve": False}
CHILD = {"kind": "run", "run_id": "r-1", "request_id": None, "url": "https://b/runs/r-1",
         "status": "queued", "workflow": {"id": "wf", "name": "Child"}}


def _response(status, body=None):
    resp = MagicMock(status_code=status)
    resp.headers = {"content-type": "application/json"}
    resp.json.return_value = body if body is not None else {}
    return resp


class WorkflowTriggerClientTests(unittest.TestCase):
    def setUp(self):
        self.session = MagicMock()
        self.client = WorkflowTriggerClient("https://bentra.example/", self.session)

    def test_accepted_returns_the_child(self):
        for status in (200, 201):
            with self.subTest(status=status):
                self.session.post.reset_mock()
                self.session.post.return_value = _response(
                    status, {"outcome": "accepted", "created": status == 201, "child": CHILD})
                self.assertEqual(self.client.trigger("job-1", BODY), CHILD)
                url = self.session.post.call_args.args[0]
                self.assertEqual(url, "https://bentra.example/api/v1/runner/runs/job-1/workflow-triggers/")
                self.assertEqual(self.session.post.call_args.kwargs["json"], BODY)

    def test_rejections_are_never_retried(self):
        for status in (400, 403, 404, 409, 422):
            with self.subTest(status=status):
                self.session.post.reset_mock()
                self.session.post.return_value = _response(
                    status, {"outcome": "rejected", "code": "not_authorized", "error": "No access"})
                with self.assertRaises(TriggerRejected) as caught:
                    self.client.trigger("job-1", BODY)
                self.assertEqual(str(caught.exception), "No access")
                self.assertEqual(caught.exception.code, "not_authorized")
                self.assertEqual(self.session.post.call_count, 1)

    def test_a_rejection_without_a_body_still_explains(self):
        resp = _response(403)
        resp.json.side_effect = ValueError
        self.session.post.return_value = resp
        with self.assertRaises(TriggerRejected) as caught:
            self.client.trigger("job-1", BODY)
        self.assertIn("HTTP 403", str(caught.exception))

    def test_server_errors_and_timeouts_are_retried_three_times(self):
        self.session.post.side_effect = [
            _response(502), requests.exceptions.ReadTimeout("slow"), requests.exceptions.ConnectionError("x"),
            _response(201, {"outcome": "accepted", "child": CHILD}),
        ]
        self.assertEqual(self.client.trigger("job-1", BODY), CHILD)
        self.assertEqual(self.session.post.call_count, 4)

    def test_gives_up_after_three_retries(self):
        self.session.post.return_value = _response(503)
        with self.assertRaises(RuntimeError) as caught:
            self.client.trigger("job-1", BODY)
        self.assertIn("HTTP 503", str(caught.exception))
        self.assertEqual(self.session.post.call_count, 4)

        self.session.post.reset_mock()
        self.session.post.side_effect = requests.exceptions.ConnectionError("down")
        with self.assertRaises(RuntimeError):
            self.client.trigger("job-1", BODY)
        self.assertEqual(self.session.post.call_count, 4)

    def test_a_malformed_acceptance_fails(self):
        for body in ({"outcome": "accepted"}, {"outcome": "accepted", "child": {"kind": "other"}},
                     {"outcome": "rejected", "child": CHILD}):
            with self.subTest(body=body):
                self.session.post.return_value = _response(201, body)
                with self.assertRaises(RuntimeError):
                    self.client.trigger("job-1", BODY)

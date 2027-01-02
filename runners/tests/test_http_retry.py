import unittest
from unittest.mock import MagicMock

import pytest
import requests

import http_retry
from http_retry import send_with_retry


def _resp(code):
    resp = MagicMock()
    resp.status_code = code
    return resp


class SendWithRetryTests(unittest.TestCase):
    @pytest.fixture(autouse=True)
    def _sleeps(self, monkeypatch):
        self.sleeps = []
        monkeypatch.setattr(http_retry, "_sleep", self.sleeps.append)

    def test_retries_5xx_then_returns_the_success(self):
        send = MagicMock(side_effect=[_resp(503), _resp(500), _resp(200)])
        self.assertEqual(send_with_retry(send).status_code, 200)
        self.assertEqual(self.sleeps, [1, 2])

    def test_4xx_is_returned_at_once(self):
        send = MagicMock(return_value=_resp(404))
        self.assertEqual(send_with_retry(send).status_code, 404)
        self.assertEqual(send.call_count, 1)

    def test_connection_errors_retry_then_reraise(self):
        send = MagicMock(side_effect=requests.ConnectionError("down"))
        with self.assertRaises(requests.ConnectionError):
            send_with_retry(send, attempts=3)
        self.assertEqual(send.call_count, 3)

    def test_last_5xx_is_returned_when_attempts_run_out(self):
        send = MagicMock(return_value=_resp(502))
        self.assertEqual(send_with_retry(send, attempts=2).status_code, 502)
        self.assertEqual(self.sleeps, [1])

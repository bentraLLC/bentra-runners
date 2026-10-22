import unittest
from unittest.mock import MagicMock, patch

from log_publisher import LogPublisher
from masking import mask, mask_steps, mask_values
from secrets_client import SecretsClient


class MaskingTests(unittest.TestCase):
    def test_values_skip_short_ones_and_split_multiline(self):
        values = mask_values(["on", "line-one\nline-two"])
        self.assertEqual(values[0], "line-one\nline-two")  # longest first
        self.assertEqual(set(values), {"line-one\nline-two", "line-one", "line-two"})

    def test_mask_text_and_steps(self):
        values = mask_values(["sk-live-123"])
        self.assertEqual(mask("token sk-live-123 ok", values), "token *** ok")
        steps = mask_steps([{"name": "a", "stdout": "sk-live-123", "exit_code": 0}], values)
        self.assertEqual(steps, [{"name": "a", "stdout": "***", "exit_code": 0}])

    def test_secrets_client_records_only_secret_values(self):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"ok": True, "variables": [
            {"key": "api_key", "value": "sk-live-123", "is_secret": True},
            {"key": "region", "value": "us-east-1", "is_secret": False},
        ]}
        client = SecretsClient("https://bentra.test", MagicMock(get=MagicMock(return_value=resp)))
        env = client.fetch_run_secrets("job-1")
        self.assertEqual(env, {"API_KEY": "sk-live-123", "REGION": "us-east-1"})
        self.assertEqual(client.secret_values, ("sk-live-123",))

    def test_log_publisher_masks_lines(self):
        with patch("log_publisher.requests.post") as post, \
                patch("log_publisher.threading.Thread"):
            post.return_value = MagicMock(status_code=200)
            publisher = LogPublisher("https://bentra.test", "job-1", headers={})
            publisher.masks = mask_values(["sk-live-123"])
            publisher.publish_line("Deploy", "stdout", "using sk-live-123")
            item = publisher._queue.get_nowait()
        self.assertEqual(item["line"]["content"], "using ***")

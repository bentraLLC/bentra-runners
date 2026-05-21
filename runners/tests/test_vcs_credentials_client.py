import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

from vcs_credentials_client import VCSCredentialsClient


class _FakeChannel:
    def __init__(self, response_payload):
        self._response_payload = response_payload
        self._on_message_callback = None
        self._published_correlation_id = None

    def queue_declare(self, queue, exclusive=False, auto_delete=False, durable=False, arguments=None):
        if queue == "":
            return SimpleNamespace(method=SimpleNamespace(queue="reply-queue"))
        return SimpleNamespace(method=SimpleNamespace(queue=queue))

    def basic_consume(self, queue, on_message_callback, auto_ack=True):
        self._on_message_callback = on_message_callback

    def basic_publish(self, exchange, routing_key, body, properties):
        self._published_correlation_id = properties.correlation_id

    def emit_reply(self):
        if self._on_message_callback is None:
            return
        props = SimpleNamespace(correlation_id=self._published_correlation_id)
        body = json.dumps(self._response_payload).encode()
        self._on_message_callback(None, None, props, body)


class _FakeConnection:
    def __init__(self, response_payload):
        self._channel = _FakeChannel(response_payload)

    def channel(self):
        return self._channel

    def process_data_events(self, time_limit=0.2):
        self._channel.emit_reply()

    def close(self):
        return None


class VCSCredentialsClientTests(unittest.TestCase):
    def test_unknown_auth_type_fails_fast(self):
        client = VCSCredentialsClient(connection_params=None, request_queue="queue")
        with self.assertRaises(ValueError) as ctx:
            client.fetch_token({"id": "123", "vcs_type": "github", "auth_type": "oauth"})
        self.assertIn("Unsupported vcs_connector auth_type", str(ctx.exception))
        self.assertIn("pat", str(ctx.exception))
        self.assertIn("github_app", str(ctx.exception))

    @patch("vcs_credentials_client.pika.BlockingConnection")
    def test_missing_token_in_response_raises_clear_error(self, mock_conn):
        fake_connection = _FakeConnection({"ok": True})
        mock_conn.return_value = fake_connection
        client = VCSCredentialsClient(connection_params=None, request_queue="queue")

        with self.assertRaises(RuntimeError) as ctx:
            client.fetch_token({"id": "123", "vcs_type": "github", "auth_type": "github_app"})

        error_message = str(ctx.exception)
        self.assertIn("missing token string", error_message)
        self.assertIn("auth_type=github_app", error_message)


if __name__ == "__main__":
    unittest.main()

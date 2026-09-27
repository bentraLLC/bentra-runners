import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

from vcs_credentials_client import VCSCredentialsClient


class VCSCredentialsClientTests(unittest.TestCase):
    def _make_client(self):
        session = MagicMock()
        return VCSCredentialsClient(api_url="https://api.example.com", session=session), session

    def _make_ok_response(self, payload):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = payload
        resp.raise_for_status.return_value = None
        resp.headers = {"content-type": "application/json"}
        return resp

    def test_connector_not_found_raises_clear_error(self):
        client, session = self._make_client()
        resp = MagicMock()
        resp.status_code = 404
        session.get.return_value = resp
        with self.assertRaises(RuntimeError) as ctx:
            client.fetch_token("connector-abc")
        self.assertIn("not found", str(ctx.exception))
        self.assertIn("connector-abc", str(ctx.exception))

    def test_missing_token_in_response_raises_clear_error(self):
        client, session = self._make_client()
        session.get.return_value = self._make_ok_response({"ok": True})
        with self.assertRaises(RuntimeError) as ctx:
            client.fetch_token("connector-abc")
        self.assertIn("missing token string", str(ctx.exception))

    def test_fetch_token_returns_token_on_success(self):
        client, session = self._make_client()
        session.get.return_value = self._make_ok_response(
            {"ok": True, "token": "ghp_abc123", "auth_type": "pat"}
        )
        token = client.fetch_token("connector-abc")
        self.assertEqual(token, "ghp_abc123")

    def test_scopes_request_to_held_job_with_run_kind_by_default(self):
        client, session = self._make_client()
        session.get.return_value = self._make_ok_response(
            {"ok": True, "token": "ghp_abc123", "auth_type": "pat"}
        )
        client.fetch_token("connector-abc", job_id="job-1")
        self.assertEqual(session.get.call_args.kwargs["params"], {"job_id": "job-1", "kind": "run"})

    def test_upstream_failure_raises_clear_error(self):
        client, session = self._make_client()
        resp = MagicMock()
        resp.status_code = 502
        resp.json.return_value = {"error": "upstream failed"}
        resp.headers = {"content-type": "application/json"}
        session.get.return_value = resp
        with self.assertRaises(RuntimeError) as ctx:
            client.fetch_token("connector-abc")
        self.assertIn("upstream", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()

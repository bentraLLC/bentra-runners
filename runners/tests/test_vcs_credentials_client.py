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

    def test_scopes_request_to_held_job(self):
        client, session = self._make_client()
        session.get.return_value = self._make_ok_response(
            {"ok": True, "token": "ghp_abc123", "auth_type": "pat"}
        )
        client.fetch_token("connector-abc", job_id="job-1")
        self.assertEqual(session.get.call_args.kwargs["params"], {"job_id": "job-1"})

    def test_repo_is_passed_for_scoped_tokens(self):
        client, session = self._make_client()
        session.get.return_value = self._make_ok_response({"ok": True, "token": "ghs_scoped"})
        client.fetch_token("connector-abc", job_id="job-1", repo="acme/platform")
        self.assertEqual(session.get.call_args.kwargs["params"], {"job_id": "job-1", "repo": "acme/platform"})

    def test_refused_repo_surfaces_bentra_error(self):
        client, session = self._make_client()
        resp = MagicMock()
        resp.status_code = 403
        resp.json.return_value = {"ok": False, "error": "Repository evil/x is not owned by the connector's owner (acme)"}
        resp.headers = {"content-type": "application/json"}
        session.get.return_value = resp
        with self.assertRaisesRegex(RuntimeError, "not owned"):
            client.fetch_token("connector-abc", job_id="job-1", repo="evil/x")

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

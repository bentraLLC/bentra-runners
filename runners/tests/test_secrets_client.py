import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

from secrets_client import SecretsClient


def _response(status_code, payload=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload if payload is not None else {}
    resp.headers = {"content-type": "application/json"}
    resp.raise_for_status.return_value = None
    return resp


class SecretsClientTests(unittest.TestCase):
    def _make_client(self):
        session = MagicMock()
        return SecretsClient(api_url="https://api.example.com/", session=session), session

    def test_deployment_url_and_uppercased_env_mapping(self):
        client, session = self._make_client()
        session.get.return_value = _response(200, {
            "ok": True,
            "run_id": "run-1",
            "variables": [
                {"key": "db_pass", "value": "s3cret", "is_secret": True, "treat_as_json": False},
                {"key": "REGION", "value": "us-east-1", "is_secret": False, "treat_as_json": False},
            ],
        })

        env = client.fetch_run_secrets("run-1")

        session.get.assert_called_once_with(
            "https://api.example.com/api/v1/runner/runs/run-1/secrets/", timeout=15
        )
        self.assertEqual(env, {"DB_PASS": "s3cret", "REGION": "us-east-1"})

    def test_process_kind_uses_process_url(self):
        client, session = self._make_client()
        session.get.return_value = _response(200, {"ok": True, "variables": []})

        self.assertEqual(client.fetch_run_secrets("run-9", kind="process"), {})
        session.get.assert_called_once_with(
            "https://api.example.com/api/v1/runner/processes/runs/run-9/secrets/", timeout=15
        )

    def test_404_raises_not_authorized(self):
        client, session = self._make_client()
        session.get.return_value = _response(404, {"ok": False, "error": "Run not found"})
        with self.assertRaises(RuntimeError) as ctx:
            client.fetch_run_secrets("run-1")
        self.assertIn("not authorized", str(ctx.exception))
        self.assertIn("run-1", str(ctx.exception))

    def test_502_surfaces_upstream_error(self):
        client, session = self._make_client()
        session.get.return_value = _response(
            502, {"ok": False, "error": "Failed to read secret 'DB_PASS': down"}
        )
        with self.assertRaises(RuntimeError) as ctx:
            client.fetch_run_secrets("run-1")
        self.assertIn("DB_PASS", str(ctx.exception))

    def test_non_ok_body_raises(self):
        client, session = self._make_client()
        session.get.return_value = _response(200, {"ok": False, "error": "nope"})
        with self.assertRaises(RuntimeError) as ctx:
            client.fetch_run_secrets("run-1")
        self.assertIn("nope", str(ctx.exception))

    def test_missing_variables_list_raises(self):
        client, session = self._make_client()
        session.get.return_value = _response(200, {"ok": True})
        with self.assertRaises(RuntimeError):
            client.fetch_run_secrets("run-1")

    def test_malformed_variable_entry_raises(self):
        client, session = self._make_client()
        session.get.return_value = _response(
            200, {"ok": True, "variables": [{"value": "no-key"}]}
        )
        with self.assertRaises(RuntimeError):
            client.fetch_run_secrets("run-1")

    def test_connection_error_raises_runtime_error(self):
        import requests

        client, session = self._make_client()
        session.get.side_effect = requests.exceptions.ConnectionError("boom")
        with self.assertRaises(RuntimeError) as ctx:
            client.fetch_run_secrets("run-1")
        self.assertIn("boom", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()

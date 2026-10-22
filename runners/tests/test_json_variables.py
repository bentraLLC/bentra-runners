import json
import os
import stat
import tempfile
import unittest
from unittest.mock import MagicMock

from secrets_client import SecretsClient
from worker import WorkflowExecutor


def _client(variables):
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"ok": True, "variables": variables}
    return SecretsClient("https://bentra.test", MagicMock(get=MagicMock(return_value=resp)))


class JsonVariableTests(unittest.TestCase):
    def test_json_variables_are_parsed_and_compact_in_env(self):
        client = _client([
            {"key": "regions", "value": '[\n  "us-east-1",\n  "eu-west-1"\n]',
             "treat_as_json": True},
            {"key": "limits", "value": '{"cpu": 2, "debug": true}', "treat_as_json": True},
            {"key": "name", "value": "plain text"},
        ])
        env = client.fetch_run_secrets("job-1")
        self.assertEqual(env["REGIONS"], '["us-east-1","eu-west-1"]')
        self.assertEqual(env["NAME"], "plain text")
        self.assertEqual(client.variables, {
            "REGIONS": ["us-east-1", "eu-west-1"],
            "LIMITS": {"cpu": 2, "debug": True},
            "NAME": "plain text",
        })

    def test_invalid_json_fails_the_fetch(self):
        client = _client([{"key": "bad", "value": "{nope", "treat_as_json": True}])
        with self.assertRaisesRegex(RuntimeError, "BAD is marked JSON"):
            client.fetch_run_secrets("job-1")

    def test_secret_json_is_masked_in_both_spellings(self):
        client = _client([{"key": "creds", "value": '{"token": "abcd1234"}',
                           "treat_as_json": True, "is_secret": True}])
        client.fetch_run_secrets("job-1")
        self.assertIn('{"token": "abcd1234"}', client.secret_values)
        self.assertIn('{"token":"abcd1234"}', client.secret_values)

    def test_executor_writes_owner_only_variables_file(self):
        with tempfile.TemporaryDirectory() as workspace:
            executor = WorkflowExecutor(workspace, {})
            executor.variables = {"REGIONS": ["us-east-1"], "NAME": "x"}
            env = executor._prepare_environment()
            executor._write_bento_files(env)
            path = os.path.join(workspace, "bento_variables.json")
            self.assertEqual(env["BENTRA_VARIABLES"], path)
            with open(path) as f:
                self.assertEqual(json.load(f), {"REGIONS": ["us-east-1"], "NAME": "x"})
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

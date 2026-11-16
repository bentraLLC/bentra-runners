"""Form answers and runtime variables become step env vars only under safe names (audit C1),
and bento.env is safe to source (audit M14)."""
import os
import stat
import subprocess
import tempfile
import unittest

from input_env import input_env_name
from worker import WorkflowExecutor


class InputEnvNameTests(unittest.TestCase):
    def test_plain_ids_are_uppercased(self):
        self.assertEqual(input_env_name("region"), "REGION")
        self.assertEqual(input_env_name("change_ticket_2"), "CHANGE_TICKET_2")
        self.assertEqual(input_env_name("aws_region"), "AWS_REGION")

    def test_ordinary_ids_that_share_a_tool_prefix_are_allowed(self):
        for key in ("env", "user", "lang", "term", "python_version", "node_count", "git_branch",
                    "kubernetes_version", "vault_name", "tf_var_region", "aws_default_region"):
            with self.subTest(key=key):
                self.assertEqual(input_env_name(key), key.upper())

    def test_dangerous_names_are_refused(self):
        for key in ("bash_env", "BASH_FUNC_x%%", "path", "gconv_path", "goflags",
                    "git_config_global", "tf_cli_args_plan", "ansible_config", "kubeconfig",
                    "aws_endpoint_url_s3", "dotnet_startup_hooks", "openssl_conf", "ld_preload", "LD_LIBRARY_PATH",
                    "dyld_insert_libraries", "pythonpath", "pythonstartup", "node_options",
                    "pip_index_url", "npm_config_registry", "git_ssh_command", "https_proxy",
                    "no_proxy", "ifs", "home", "prompt_command", "ps4", "bento_execution_id",
                    "bentra_datasets", "perl5opt", "rubyopt", "java_tool_options",
                    "ssl_cert_file", "requests_ca_bundle", "curl_ca_bundle", "openbao_token",
                    "bentra_runner_token"):
            with self.subTest(key=key):
                self.assertIsNone(input_env_name(key))

    def test_invalid_identifiers_are_refused(self):
        for key in ("my-field", "1abc", "a b", "", "x=y", "a$(id)", "region\n"):
            with self.subTest(key=key):
                self.assertIsNone(input_env_name(key))


class PrepareEnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory()
        self.addCleanup(self.workspace.cleanup)

    def test_refused_inputs_are_not_exported(self):
        executor = WorkflowExecutor(self.workspace.name, {
            "region": "eu-west-1", "bash_env": "/tmp/evil", "path": "/tmp", "my-field": "x",
            "env": "prod",
        })
        env = executor._prepare_environment()
        self.assertEqual(env["REGION"], "eu-west-1")
        self.assertNotIn("BASH_ENV", env)
        # Only the user-level install directories are added in front of the runner's PATH.
        self.assertTrue(env["PATH"].endswith(os.environ["PATH"]))
        self.assertNotIn("/tmp", env["PATH"].split(":"))
        self.assertNotIn("MY-FIELD", env)
        self.assertEqual(env["ENV"], "prod")

    def test_bento_env_quotes_values_and_is_owner_only(self):
        payload = 'x"; $(touch pwned) `touch pwned2` \'q\'\nnext'
        executor = WorkflowExecutor(self.workspace.name, {
            "region": payload, "bash_env": "/tmp/evil",
        })
        env = executor._prepare_environment()
        executor._write_bento_files(env)
        path = os.path.join(self.workspace.name, "bento.env")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        inputs = os.path.join(self.workspace.name, "bento_inputs.json")
        self.assertEqual(stat.S_IMODE(os.stat(inputs).st_mode), 0o600)
        with open(path) as f:
            self.assertNotIn("BASH_ENV", f.read())

        out = subprocess.run(
            ["bash", "--noprofile", "--norc", "-c", 'source bento.env && printf %s "$REGION"'],
            cwd=self.workspace.name, capture_output=True, text=True, check=True,
        ).stdout
        self.assertEqual(out, payload)
        self.assertFalse(os.path.exists(os.path.join(self.workspace.name, "pwned")))
        self.assertFalse(os.path.exists(os.path.join(self.workspace.name, "pwned2")))


if __name__ == "__main__":
    unittest.main()

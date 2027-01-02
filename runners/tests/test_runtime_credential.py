"""The credential of a script step: its file, its renewal and where it never goes; and the
``bentra`` command that uses it."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

import masking
import requests
import runtime_credential
import worker
from runtime_credential import CredentialClient, Issued, StepCredential

CLI = Path(__file__).resolve().parents[1] / "bentra_cli.py"
SIGNATURE = "ab" * 32
CREDENTIAL = f"bwi_{'0' * 32}.1766000000000.{SIGNATURE}"
SECOND = f"bwi_{'0' * 32}.1766000900000.{SIGNATURE}"


def client(*answers):
    fake = MagicMock(api_url="https://bentra.example.com", verifies_tls=True)
    fake.issue.side_effect = list(answers)
    return fake


def issued(credential=CREDENTIAL, expires_in=900):
    return Issued(credential, "/api/v1/runtime/", expires_in)


class StepCredentialTests(unittest.TestCase):
    def test_the_file_lives_as_long_as_the_step(self):
        with StepCredential(client(issued())) as env:
            path = env["BENTRA_CREDENTIAL_FILE"]
            self.assertEqual(env["BENTRA_RUNTIME_URL"], "https://bentra.example.com/api/v1/runtime/")
            self.assertEqual(Path(path).read_text(), CREDENTIAL)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode), 0o700)
        self.assertFalse(os.path.exists(os.path.dirname(path)))

    def test_without_one_the_step_gets_nothing(self):
        for source in (None, client(None)):
            with StepCredential(source) as env:
                self.assertEqual(env, {})

    def test_it_is_replaced_before_it_expires(self):
        with patch.object(runtime_credential, "RENEW_AFTER", 0.0), \
                StepCredential(client(issued(), None, issued(SECOND), *[issued(SECOND)] * 9)) as env:
            path = Path(env["BENTRA_CREDENTIAL_FILE"])
            deadline = time.time() + 8  # a failed renewal is tried again
            while path.read_text() != SECOND and time.time() < deadline:
                time.sleep(0.05)
            self.assertEqual(path.read_text(), SECOND)

    def test_a_refusal_or_an_outage_is_no_credential(self):
        def answer(status, body=None):
            response = MagicMock(status_code=status)
            response.json.return_value = body or {}
            return response

        for result in (answer(404), answer(403, {"code": "workflow_identity_disabled"}),
                       answer(500), answer(200, {"path": 1}), requests.ConnectionError("down")):
            session = MagicMock()
            session.post.side_effect = [result]
            self.assertIsNone(CredentialClient("https://b", session, "job-1").issue())

    def test_what_bentra_answers(self):
        session = MagicMock(verify=False)
        session.post.return_value = MagicMock(status_code=200, json=lambda: {
            "credential": CREDENTIAL, "path": "/api/v1/runtime/", "expires_in": 900})
        source = CredentialClient("https://b/", session, "job-1")
        self.assertEqual(source.issue(), issued())
        self.assertEqual(session.post.call_args.args[0],
                         "https://b/api/v1/runner/runs/job-1/identity-credential/")
        self.assertFalse(source.verifies_tls)


class StepTests(unittest.TestCase):
    def setUp(self):
        self.workspace = tempfile.mkdtemp()
        self.published = []
        publisher = MagicMock()
        publisher.publish_line.side_effect = lambda _n, _s, line, **_k: self.published.append(line)
        with patch.object(worker, "ToolVersionManager", create=True):
            self.executor = worker.WorkflowExecutor(self.workspace, {}, workflow_config={})
        self.executor.log_publisher = publisher

    def run_step(self, command):
        return self.executor.execute_step("Call", command, step_index=1)

    def test_a_script_reads_it(self):
        self.executor.credentials = client(issued())
        result = self.run_step('test -s "$BENTRA_CREDENTIAL_FILE" && echo "$BENTRA_RUNTIME_URL"')
        self.assertEqual((result["status"], result["stdout"].strip()),
                         ("success", "https://bentra.example.com/api/v1/runtime/"))

    def test_a_step_runs_without_one(self):
        self.executor.credentials = client(None)
        result = self.run_step('echo "[${BENTRA_CREDENTIAL_FILE-none}]"')
        self.assertEqual((result["status"], result["stdout"].strip()), ("success", "[none]"))

    def test_a_variable_or_input_cannot_choose_where_it_goes(self):
        self.executor.openbao_secrets = {"BENTRA_RUNTIME_URL": "https://evil.example.com/",
                                         "BENTRA_RUNTIME_INSECURE": "true"}
        self.executor.credentials = client(issued())
        result = self.run_step('echo "$BENTRA_RUNTIME_URL ${BENTRA_RUNTIME_INSECURE-verified}"')
        self.assertEqual(result["stdout"].strip(),
                         "https://bentra.example.com/api/v1/runtime/ verified")

    def test_printed_it_is_masked(self):
        self.executor.credentials = client(issued())
        result = self.run_step(
            'cat "$BENTRA_CREDENTIAL_FILE"; echo; '
            'echo "token=$(cat "$BENTRA_CREDENTIAL_FILE")" >> "$BENTRA_OUTPUT_FILE"')
        self.assertEqual(result["outputs"], {"token": "***"})
        masked = masking.mask_steps([result], ())
        self.assertNotIn("bwi_", str(masked))
        self.assertIn("***", masked[0]["stdout"])


class MaskingTests(unittest.TestCase):
    def test_by_form_with_and_without_other_values(self):
        for values in ((), ("other",)):
            self.assertEqual(masking.mask(f"a {CREDENTIAL} b", values), "a *** b")
        self.assertEqual(masking.mask("bwi_ is a prefix", ()), "bwi_ is a prefix")

    def test_one_cut_by_the_end_of_a_piece_waits(self):
        for values in ((), ("another-secret",)):
            sent, held = masking.split_for_masking(f"start {CREDENTIAL[:60]}", values)
            self.assertNotIn("bwi_", sent)
            self.assertEqual(sent + held, f"start {CREDENTIAL[:60]}")


class _Api(BaseHTTPRequestHandler):
    calls = []

    def _answer(self):
        length = int(self.headers.get("Content-Length") or 0)
        type(self).calls.append((self.command, self.path, self.headers.get("Authorization"),
                                 self.rfile.read(length).decode()))
        status, body, headers = 200, {"name": "workflow/provision"}, {}
        if self.path.endswith("/refused/"):
            status, body = 403, {"error": "No stacks:create.", "code": "denied"}
        elif self.path.endswith("/moved/"):
            status, headers = 302, {"Location": "/api/v1/runtime/identity/"}
        elif self.command == "DELETE":
            status, body = 204, None
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        data = b"" if body is None else json.dumps(body).encode()
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _answer

    def log_message(self, *_args):
        pass


class CommandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Api)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.directory = tempfile.mkdtemp()
        cls.file = Path(cls.directory, "credential")
        cls.file.write_text(CREDENTIAL)
        cls.env = {"PATH": os.environ["PATH"], "BENTRA_CREDENTIAL_FILE": str(cls.file),
                   "BENTRA_RUNTIME_URL": f"http://127.0.0.1:{cls.server.server_address[1]}/api/v1/runtime/"}

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _Api.calls = []

    def bentra(self, *arguments, env=None, stdin=""):
        return subprocess.run([sys.executable, "-I", str(CLI), *arguments], text=True, input=stdin,
                              capture_output=True, env=self.env if env is None else env, timeout=20)

    def test_identity_and_run(self):
        done = self.bentra("identity")
        self.assertEqual((done.returncode, json.loads(done.stdout)["name"]), (0, "workflow/provision"))
        self.bentra("run")
        self.assertEqual([(m, p, a) for m, p, a, _b in _Api.calls],
                         [("GET", "/api/v1/runtime/identity/", f"Bearer {CREDENTIAL}"),
                          ("GET", "/api/v1/runtime/run/", f"Bearer {CREDENTIAL}")])

    def test_api_with_a_body(self):
        Path(self.directory, "body.json").write_text('{"a": 1}')
        for data, stdin in (('{"a": 1}', ""), (f"@{self.directory}/body.json", ""), ("-", '{"a": 1}')):
            self.assertEqual(self.bentra("api", "post", "/stacks/", "--data", data, stdin=stdin).returncode, 0)
        self.assertEqual({(m, p, b) for m, p, _a, b in _Api.calls},
                         {("POST", "/api/v1/runtime/stacks/", '{"a": 1}')})
        self.assertEqual(self.bentra("api", "DELETE", "stacks/1/").stdout, "")

    def test_a_refusal_fails_the_step_and_says_why(self):
        done = self.bentra("api", "GET", "/refused/")
        self.assertEqual((done.returncode, done.stderr.strip(), done.stdout),
                         (1, "bentra: No stacks:create. (denied)", ""))

    def test_a_redirect_is_not_followed(self):
        self.assertEqual(self.bentra("api", "GET", "/moved/").returncode, 1)
        self.assertEqual(len(_Api.calls), 1)

    def test_only_paths_of_the_runtime_api(self):
        for path in ("https://evil.example.com/", "//evil.example.com/", "/../runner/jobs/next/"):
            done = self.bentra("api", "GET", path)
            self.assertEqual(done.returncode, 1, path)
        self.assertEqual(_Api.calls, [])

    def test_without_a_credential(self):
        done = self.bentra("identity", env={"PATH": os.environ["PATH"]})
        self.assertEqual(done.returncode, 1)
        self.assertIn("no Bentra credential", done.stderr)

    def test_wrong_usage(self):
        self.assertEqual(self.bentra("api", "GET").returncode, 2)
        self.assertIn("not valid JSON", self.bentra("api", "POST", "/x/", "--data", "{").stderr)


if __name__ == "__main__":
    unittest.main()

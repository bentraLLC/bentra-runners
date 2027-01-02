"""iac/backend_auth.py, and what the engines themselves do with the sign-in.

The engine tests run ``init`` of real engines against servers on this machine: STS and S3
stand-ins for aws, and a proxy that records where the engine wants to go (and lets nothing
through) for azure and gcp. No cloud is contacted. They need engine binaries:
IAC_TEST_ENGINES=<directory of terraform-<version>/terraform and opentofu-<version>/tofu>,
as Bentra's fetch_iac_engines.py lays them out; without it they are skipped.
"""
import json
import os
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import pytest

import masking
from iac import backend_auth, identity
from iac.errors import IacError
from test_iac_identity import AWS, AZURE, GCP, Harness

RUNNER_AWS = {"cloud": "aws", "mode": "runner", "config": {}}
KEYS_FILE = "[default]\naws_access_key_id = AKIAFILE\naws_secret_access_key = hidden-value\n"


@pytest.fixture(autouse=True)
def clean_masks():
    masking.clear_active()
    yield
    masking.clear_active()


def stack(kind="s3", engine="terraform", *identities):
    return {"engine": engine, "backend": {"type": kind, "config": {}},
            "identities": list(identities)}


def prepared(block, env=None, runner_env=None):
    lines = []
    backend_auth.prepare(block, identity.read(block), env or {},
                         lambda stream, text: lines.append(text), runner_env or {})
    return "\n".join(lines)


# -- which sign-in ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind, entry", [("s3", AWS), ("azurerm", AZURE), ("gcs", GCP)])
def test_the_identity_of_the_backends_cloud_comes_first(kind, entry):
    said = prepared(stack(kind, "opentofu", entry), {"AWS_ACCESS_KEY_ID": "x"})
    assert said == (f"State backend ({kind}): signing in with the Stack's {entry['cloud']} "
                    "identity.")


def test_an_identity_of_another_cloud_is_not_the_backends():
    assert "the runner's own identity" in prepared(stack("s3", "opentofu", AZURE))


def test_variables_of_the_run_are_named_without_their_values():
    said = prepared(stack(), {"AWS_ACCESS_KEY_ID": "AKIAEXAMPLE", "AWS_SECRET_ACCESS_KEY": "s3cr"})
    assert "variables of the run (AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY)" in said
    assert "AKIAEXAMPLE" not in said and "s3cr" not in said


def test_the_runners_own_identity():
    pod = {"AWS_ROLE_ARN": "arn:pod", "AWS_WEB_IDENTITY_TOKEN_FILE": "/var/run/token"}
    assert "the runner's own identity" in prepared(stack(), pod, pod)
    assert "the runner's own identity" in prepared(stack("s3", "terraform", RUNNER_AWS))


def test_nothing_is_said_about_bentra_managed_state():
    assert prepared(stack("http")) == ""


# -- Terraform's shared credentials file -----------------------------------------------------


@pytest.mark.parametrize("where", ["home", "variable"])
def test_terraform_is_refused_when_the_runners_keys_would_win(tmp_path, where):
    path = tmp_path / ".aws" / "credentials"
    path.parent.mkdir()
    path.write_text(KEYS_FILE)
    env = ({"HOME": str(tmp_path)} if where == "home"
           else {"HOME": "/nowhere", "AWS_SHARED_CREDENTIALS_FILE": str(path)})
    with pytest.raises(IacError, match="before the Stack's aws identity") as refused:
        prepared(stack("s3", "terraform", AWS), env)
    assert "hidden-value" not in str(refused.value)
    prepared(stack("s3", "opentofu", AWS), env)       # reads the token first
    prepared(stack("s3", "terraform"), env)           # no identity: the file is a choice
    prepared(stack("azurerm", "terraform", AZURE), env)


@pytest.mark.parametrize("text", ["", "[other]\naws_access_key_id = x\n", "not an ini file"])
def test_a_file_without_default_keys_is_fine(tmp_path, text):
    path = tmp_path / "credentials"
    path.write_text(text)
    assert "aws identity" in prepared(stack("s3", "terraform", AWS),
                                      {"AWS_SHARED_CREDENTIALS_FILE": str(path)})


def test_a_step_says_it_before_the_engine_starts(tmp_path):
    h = Harness(tmp_path, [AWS])
    h.iac._stack = {**h.iac._stack, "engine": "terraform",
                    "backend": {"type": "s3", "config": {"bucket": "b"}},
                    "plan_encryption": "bentra"}
    assert h.run()["status"] == "success"
    assert "State backend (s3): signing in with the Stack's aws identity." in h.text()


# -- the engines -----------------------------------------------------------------------------

ROOT = os.environ.get("IAC_TEST_ENGINES", "")
ENGINES = sorted(str(path) for name in ("terraform", "tofu")
                 for path in Path(ROOT).glob(f"*/{name}")) if ROOT else []
real = pytest.mark.skipif(not ENGINES, reason="IAC_TEST_ENGINES names no engines")
each_engine = pytest.mark.parametrize("engine", ENGINES or ["none"],
                                      ids=lambda path: Path(path).parent.name)
STS_NS = "https://sts.amazonaws.com/doc/2011-06-15/"
CREDENTIALS = ("<Credentials><AccessKeyId>ASIAFROMTOKEN</AccessKeyId><SecretAccessKey>s"
               "</SecretAccessKey><SessionToken>t</SessionToken>"
               "<Expiration>2099-01-01T00:00:00Z</Expiration></Credentials>")
CALLER = "<Arn>arn:aws:sts::111122223333:assumed-role/deployer/s</Arn>"


class Cloud(BaseHTTPRequestHandler):
    """STS, an empty bucket, and a proxy that refuses every connection."""

    def log_message(self, *args):
        pass

    def _answer(self, code, body=""):
        self.send_response(code)
        self.send_header("Content-Type", "text/xml")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body.encode())

    def do_CONNECT(self):
        self.server.connects.append(self.path)
        self._answer(502)

    def do_POST(self):
        form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        action = form["Action"][0]
        if action == "AssumeRoleWithWebIdentity":
            self.server.exchanged.append((form["WebIdentityToken"][0], form["RoleArn"][0]))
            result = CREDENTIALS + f"<AssumedRoleUser>{CALLER}</AssumedRoleUser>"
        else:
            result = CALLER + "<UserId>A</UserId><Account>111122223333</Account>"
        self._answer(200, f'<{action}Response xmlns="{STS_NS}"><{action}Result>{result}'
                          f"</{action}Result></{action}Response>")

    def do_GET(self):
        self.server.signed.append(self.headers.get("Authorization", ""))
        if "/state/key" in self.path:
            return self._answer(404, "<Error><Code>NoSuchKey</Code></Error>")
        return self._answer(200, "<ListBucketResult><Name>b</Name></ListBucketResult>")

    do_HEAD = do_GET


@pytest.fixture
def cloud():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Cloud)
    server.connects, server.exchanged, server.signed = [], [], []
    server.url = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def init(engine, tmp_path, entry, kind, config, cloud, until):
    """``init`` with the sign-in the runner makes for ``entry``, until ``until()`` or its end."""
    root = tmp_path / "root"
    root.mkdir()
    (root / "main.tf.json").write_text(json.dumps({"terraform": {"backend": {kind: config}}}))
    sign_in = identity.CloudSignIn(identity.read({"identities": [entry]}),
                                   lambda path, audience: ("eyJ.token.sig",
                                                           "2099-01-01T00:00:00+00:00"),
                                   str(tmp_path), run_id="9f8e7d6c")
    env = sign_in.apply({
        "HOME": str(root), "PATH": os.environ["PATH"], "CHECKPOINT_DISABLE": "1",
        "HTTPS_PROXY": cloud.url, "NO_PROXY": "127.0.0.1", "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_STS_ENDPOINT": cloud.url, "AWS_S3_ENDPOINT": cloud.url,
        "AWS_ENDPOINT_URL_STS": cloud.url, "AWS_ENDPOINT_URL_S3": cloud.url})
    process = subprocess.Popen([engine, "init", "-input=false", "-no-color"], cwd=root, env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.monotonic() + 30
        while process.poll() is None and not until() and time.monotonic() < deadline:
            time.sleep(0.05)
        if process.poll() is None:
            process.kill()
        return process.returncode, process.communicate()[0]
    finally:
        sign_in.stop()


@real
@each_engine
def test_s3_exchanges_the_token_for_the_role(engine, tmp_path, cloud):
    code, output = init(engine, tmp_path, AWS, "s3", {
        "bucket": "b", "key": "state/key", "region": "eu-west-1", "force_path_style": True},
        cloud, lambda: False)
    assert code == 0, output
    assert set(cloud.exchanged) == {("eyJ.token.sig", AWS["config"]["role_arn"])}
    assert cloud.signed and all("ASIAFROMTOKEN" in header for header in cloud.signed)


@real
@each_engine
@pytest.mark.parametrize("entry, kind, config, host", [
    (GCP, "gcs", {"bucket": "b", "prefix": "state"}, "sts.googleapis.com:443"),
    (AZURE, "azurerm", {"storage_account_name": "acct", "container_name": "state",
                        "key": "state/key", "use_azuread_auth": True},
     "login.microsoftonline.com:443"),
], ids=["gcs", "azurerm"])
def test_the_token_goes_to_the_clouds_sign_in(engine, tmp_path, cloud, entry, kind, config, host):
    _, output = init(engine, tmp_path, entry, kind, config, cloud, lambda: cloud.connects)
    assert cloud.connects and cloud.connects[0] == host, output

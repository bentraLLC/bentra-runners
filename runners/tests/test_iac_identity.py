"""iac/identity.py: signing in to a cloud with Bentra-issued tokens, through a scripted engine
and an in-memory Bentra token endpoint."""
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import masking
from iac import identity
from iac.api import StackApi
from iac.errors import IacError
from iac.step import InfrastructureSteps
from iac_fakes import FakeApi, FakeEngine, http_stack

URL = "https://bentra.example.com"
TOKEN_PATH = "/api/v1/runner/runs/job-1/stack/identity-token/"
TENANT, CLIENT, SUBSCRIPTION = ("11111111-1111-1111-1111-111111111111",
                                "22222222-2222-2222-2222-222222222222",
                                "33333333-3333-3333-3333-333333333333")
PROVIDER = "projects/123/locations/global/workloadIdentityPools/bentra/providers/bentra"
AZURE = {"cloud": "azure", "mode": "bentra", "audience": "api://AzureADTokenExchange",
         "config": {"tenant_id": TENANT, "client_id": CLIENT, "subscription_id": SUBSCRIPTION},
         "token_path": TOKEN_PATH}
AWS = {"cloud": "aws", "mode": "bentra", "audience": "sts.amazonaws.com",
       "config": {"role_arn": "arn:aws:iam::111122223333:role/deployer", "region": "eu-west-1"},
       "token_path": TOKEN_PATH}
GCP = {"cloud": "gcp", "mode": "bentra", "audience": f"//iam.googleapis.com/{PROVIDER}",
       "config": {"workload_identity_provider": PROVIDER,
                  "service_account": "deployer@proj.iam.gserviceaccount.com"},
       "token_path": TOKEN_PATH}
OIDC = {"cloud": "oidc", "mode": "bentra", "audience": "vault", "config": {"env": "MY_TOKEN"},
        "token_path": TOKEN_PATH}
PLAN = [{"id": "plan", "name": "Plan", "infrastructure": "plan"}]


@pytest.fixture(autouse=True)
def clean_masks():
    masking.clear_active()
    yield
    masking.clear_active()


class Harness:
    def __init__(self, tmp_path, identities, steps=PLAN, run_env=None):
        self.infra = tmp_path / "workspace" / "infra"
        self.infra.mkdir(parents=True)
        (self.infra / "main.tf").write_text("# configuration")
        self.scratch = tmp_path / "scratch"
        self.scratch.mkdir()
        self.engine = FakeEngine(tmp_path / "engine-home")
        self.engine.set("show_plan.json", {"resource_changes": []})
        self.engine.set("state_pull.json", {"serial": 1, "lineage": "l"})
        self.api = FakeApi()
        self.lines = []
        self.steps = steps
        base = {**self.engine.env(), **(run_env or {})}
        self.iac = InfrastructureSteps(
            job={"job_id": "job-1", "run_id": "9f8e7d6c-1234-4321-abcd-000000000000",
                 "stack": http_stack(identities=identities)},
            steps=steps, first_index=1, run_dir=str(tmp_path / "workspace"), api=self.api,
            engines=self.engine, environment=lambda: dict(base), stack_variables=[],
            bentra_url=URL, scratch_root=str(self.scratch), grace=0.5)

    def run(self, position=0):
        return self.iac.execute(self.steps[position], position + 1, 600,
                                lambda stream, text: self.lines.append((stream, text)))

    def text(self):
        return "\n".join(text for _, text in self.lines)

    def call(self, command="plan"):
        return next(call for call in self.engine.calls() if call["args"][0] == command)

    def identity_dirs(self):
        return [path for path in self.scratch.rglob("identity_*")]


def test_azure_env_is_exact_and_the_token_file_private_and_removed(tmp_path):
    h = Harness(tmp_path, [AZURE])
    assert h.run()["status"] == "success"
    env = {k: v for k, v in h.call()["env"].items() if k.startswith("ARM_")}
    token_file = env["ARM_OIDC_TOKEN_FILE_PATH"]
    assert env == {"ARM_USE_OIDC": "true", "ARM_OIDC_TOKEN_FILE_PATH": token_file,
                   "ARM_CLIENT_ID": CLIENT, "ARM_TENANT_ID": TENANT,
                   "ARM_SUBSCRIPTION_ID": SUBSCRIPTION, "ARM_USE_AZUREAD": "true"}
    assert token_file.startswith(str(h.scratch))
    content, mode = h.call()["identity_files"]["ARM_OIDC_TOKEN_FILE_PATH"]
    assert content == "eyJ.fake-token-1.sig" and mode == "0o600"
    assert h.api.token_calls == [(TOKEN_PATH, "api://AzureADTokenExchange")]
    assert not Path(token_file).exists() and h.identity_dirs() == []
    assert "azure: signing in with a Bentra-issued token" in h.text()


def test_aws_env_is_exact(tmp_path):
    h = Harness(tmp_path, [AWS])
    h.run()
    env = {k: v for k, v in h.call()["env"].items() if k.startswith("AWS_")}
    assert env == {"AWS_ROLE_ARN": "arn:aws:iam::111122223333:role/deployer",
                   "AWS_WEB_IDENTITY_TOKEN_FILE": env["AWS_WEB_IDENTITY_TOKEN_FILE"],
                   "AWS_ROLE_SESSION_NAME": "bentra-9f8e7d6c", "AWS_REGION": "eu-west-1"}
    assert h.call()["identity_files"]["AWS_WEB_IDENTITY_TOKEN_FILE"][1] == "0o600"


def test_aws_session_name_from_config(tmp_path):
    h = Harness(tmp_path, [{**AWS, "config": {"role_arn": AWS["config"]["role_arn"],
                                             "session_name": "network-dev"}}])
    h.run()
    env = h.call()["env"]
    assert env["AWS_ROLE_SESSION_NAME"] == "network-dev" and "AWS_REGION" not in env


def test_gcp_writes_an_external_account_configuration(tmp_path):
    h = Harness(tmp_path, [GCP])
    h.run()
    env = {k: v for k, v in h.call()["env"].items() if k.startswith("GOOGLE_")}
    assert list(env) == ["GOOGLE_APPLICATION_CREDENTIALS"]
    content, mode = h.call()["identity_files"]["GOOGLE_APPLICATION_CREDENTIALS"]
    document = json.loads(content)
    token_file = document["credential_source"]["file"]
    assert document == {
        "type": "external_account",
        "audience": f"//iam.googleapis.com/{PROVIDER}",
        "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
        "token_url": "https://sts.googleapis.com/v1/token",
        "credential_source": {"file": token_file, "format": {"type": "text"}},
        "service_account_impersonation_url": (
            "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
            "deployer@proj.iam.gserviceaccount.com:generateAccessToken"),
    }
    assert mode == "0o600" and token_file.startswith(str(h.scratch))
    assert h.identity_dirs() == []


def test_gcp_without_a_service_account_does_not_impersonate():
    document = identity.gcp_credentials({"workload_identity_provider": PROVIDER}, "/t")
    assert "service_account_impersonation_url" not in document


def test_oidc_sets_the_file_and_the_named_env(tmp_path):
    h = Harness(tmp_path, [OIDC])
    h.run()
    env = h.call()["env"]
    assert env["MY_TOKEN"] == "eyJ.fake-token-1.sig"
    assert h.call()["identity_files"]["BENTRA_OIDC_TOKEN_FILE"][0] == "eyJ.fake-token-1.sig"


def test_no_identity_changes_nothing(tmp_path):
    h = Harness(tmp_path, [])
    h.run()
    env = h.call()["env"]
    assert not any(k.startswith(("ARM_", "AWS_", "GOOGLE_")) for k in env)
    assert "BENTRA_OIDC_TOKEN_FILE" not in env and h.api.token_calls == []


def test_mode_runner_fetches_nothing_and_says_so(tmp_path):
    h = Harness(tmp_path, [{"cloud": "aws", "mode": "runner", "audience": "",
                            "config": {"region": "eu-west-1"}}])
    assert h.run()["status"] == "success"
    assert h.api.token_calls == []
    assert not any(k.startswith("AWS_") for k in h.call()["env"])
    assert "aws: signing in with the runner's own identity." in h.text()


def test_validate_steps_fetch_no_token(tmp_path):
    h = Harness(tmp_path, [AZURE], steps=[{"name": "V", "infrastructure": "validate"}])
    assert h.run()["status"] == "success"
    assert h.api.token_calls == []


def test_a_failed_first_fetch_fails_the_step_with_the_code(tmp_path):
    h = Harness(tmp_path, [AZURE])
    h.api.refuse_token = ("Fetching the identity token: Bentra answered HTTP 403 "
                          "(audience_not_allowed).")
    result = h.run()
    assert result["status"] == "failed"
    assert ("Signing in to azure through the Stack's identity failed: Fetching the identity "
            "token: Bentra answered HTTP 403 (audience_not_allowed).") in result["stderr"]
    assert h.engine.calls() == [] and h.identity_dirs() == []


def test_tokens_are_masked(tmp_path):
    h = Harness(tmp_path, [OIDC])
    h.engine.set("plan_stdout", "leaked eyJ.fake-token-1.sig\n")
    result = h.run()
    assert "eyJ.fake-token-1.sig" not in result["stdout"]
    assert "leaked ***" in result["stdout"]


def test_identity_wins_over_run_variables_and_says_which(tmp_path):
    h = Harness(tmp_path, [AWS], run_env={"AWS_REGION": "us-east-1",
                                          "AWS_ACCESS_KEY_ID": "AKIAEXAMPLE",
                                          "AWS_SECRET_ACCESS_KEY": "stored-secret"})
    h.run()
    env = h.call()["env"]
    assert env["AWS_REGION"] == "eu-west-1"
    assert "AWS_ACCESS_KEY_ID" not in env and "AWS_SECRET_ACCESS_KEY" not in env
    assert ("aws: the Stack's identity takes precedence over variables of the run: replaced "
            "AWS_REGION; removed AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY.") in h.text()
    assert "stored-secret" not in h.text()


def test_the_refresher_rewrites_the_file_before_expiry(tmp_path):
    h = Harness(tmp_path, [AZURE])
    h.api.token_ttl = 0.6  # refreshed at 0.4 s
    h.engine.set("sleep_plan", "1.3")
    assert h.run()["status"] == "success"
    assert len(h.api.token_calls) >= 3
    # show -json ran after the refreshes and read the newer file
    later = h.call("show")["identity_files"]["ARM_OIDC_TOKEN_FILE_PATH"]
    assert later[0] != "eyJ.fake-token-1.sig" and later[1] == "0o600"
    calls = len(h.api.token_calls)
    time.sleep(0.8)
    assert len(h.api.token_calls) == calls  # stopped with the step
    assert not Path(h.call()["env"]["ARM_OIDC_TOKEN_FILE_PATH"]).exists()


def test_a_failed_refresh_is_logged_and_retried(tmp_path):
    lines = []
    results = iter([("tok-first-aaaa", _expires(0.3)), IacError("HTTP 503 (identity_unavailable)"),
                    ("tok-second-bbbb", _expires(600))])

    def fetch(path, audience):
        item = next(results)
        if isinstance(item, Exception):
            raise item
        return item

    sign_in = identity.CloudSignIn(identity.read({"identities": [AWS]}), fetch, str(tmp_path),
                                   on_line=lambda s, t: lines.append(t), retry_seconds=0.1)
    env = sign_in.apply({})
    token_file = Path(env["AWS_WEB_IDENTITY_TOKEN_FILE"])
    deadline = time.monotonic() + 3
    while token_file.read_text() != "tok-second-bbbb" and time.monotonic() < deadline:
        time.sleep(0.02)
    sign_in.stop()
    assert any("refreshing the identity token failed (HTTP 503 (identity_unavailable))" in line
               for line in lines)
    assert "tok-second-bbbb" in masking.active() and not token_file.exists()


def _expires(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


@pytest.mark.parametrize("entry, message", [
    ({"cloud": "ibm", "mode": "bentra"}, "'ibm'"),
    ({**AZURE, "config": {"tenant_id": TENANT}}, "no client_id"),
    ({**AWS, "token_path": "https://elsewhere.example.com/steal"}, "no usable token path"),
    ({**AWS, "token_path": "//elsewhere.example.com/x"}, "no usable token path"),
    ({**AWS, "token_path": TOKEN_PATH + "?audience=x"}, "no usable token path"),
    ({**OIDC, "config": {"env": "LD_PRELOAD"}}, "never exports"),
    ({**AWS, "mode": "both"}, "unknown mode"),
])
def test_unusable_identities_are_refused(entry, message):
    with pytest.raises(IacError, match=message):
        identity.read({"identities": [entry]})


def test_stack_api_fetches_the_token_on_the_bentra_url():
    session = MagicMock()
    response = MagicMock(status_code=200)
    response.json.return_value = {"token": "jwt", "expires_at": "2026-12-20T22:10:00+00:00"}
    session.get.return_value = response
    api = StackApi(URL + "/", session, "job-1")
    assert api.identity_token(TOKEN_PATH, "sts.amazonaws.com") == (
        "jwt", "2026-12-20T22:10:00+00:00")
    session.get.assert_called_once_with(f"{URL}{TOKEN_PATH}",
                                        params={"audience": "sts.amazonaws.com"}, timeout=30)


def test_stack_api_names_the_error_code():
    session = MagicMock()
    response = MagicMock(status_code=403)
    response.json.return_value = {"error": "audience_not_allowed"}
    session.get.return_value = response
    with pytest.raises(IacError, match=r"HTTP 403 \(audience_not_allowed\)"):
        StackApi(URL, session, "job-1").identity_token(TOKEN_PATH, "x")


def test_write_private_replaces_atomically(tmp_path):
    path = tmp_path / "token"
    path.write_text("old")
    os.chmod(path, 0o644)
    identity.write_private(path, "new")
    assert path.read_text() == "new" and oct(path.stat().st_mode & 0o777) == "0o600"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["token"]

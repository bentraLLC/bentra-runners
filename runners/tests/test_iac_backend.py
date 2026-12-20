"""iac/backend.py: the backend override file and the http backend's credentials."""
import json

import pytest

from iac import backend
from iac.errors import IacError
from iac_fakes import http_stack

URL = "https://bentra.example.com"


def test_http_settings_reach_the_engine_through_the_environment_only(tmp_path):
    stack = http_stack()
    path = backend.write_override(tmp_path, stack["backend"])
    # An empty block: a saved plan records it, and must not pin one attempt's state URL.
    assert json.loads(path.read_text()) == {"terraform": {"backend": {"http": {}}}}
    assert path.name == "backend_override.tf.json" and path.stat().st_mode & 0o777 == 0o600
    assert backend.engine_env(stack["backend"], URL + "/") == {
        "TF_HTTP_ADDRESS": f"{URL}/api/v1/runner/runs/job-1/stack/state/",
        "TF_HTTP_LOCK_ADDRESS": f"{URL}/api/v1/runner/runs/job-1/stack/state/lock/",
        "TF_HTTP_UNLOCK_ADDRESS": f"{URL}/api/v1/runner/runs/job-1/stack/state/lock/",
        "TF_HTTP_LOCK_METHOD": "POST", "TF_HTTP_UNLOCK_METHOD": "DELETE",
        "TF_HTTP_RETRY_MAX": "4", "TF_HTTP_USERNAME": "job-1",
        "TF_HTTP_PASSWORD": "state-password-abc"}


def test_a_full_url_is_kept_and_tls_off_is_passed_on():
    stack = http_stack()
    stack["backend"]["address"] = "http://localhost:8000/state/"
    assert backend.engine_env(stack["backend"], URL)["TF_HTTP_ADDRESS"] == (
        "http://localhost:8000/state/")
    assert backend.override_document(stack["backend"], tls_verify=False) == {
        "terraform": {"backend": {"http": {"skip_cert_verification": True}}}}


@pytest.mark.parametrize("kind", ["azurerm", "s3", "gcs"])
def test_a_customer_backend_is_written_verbatim_with_no_credentials(kind, tmp_path):
    config = {"bucket": "example-state", "key": "stacks/dev.tfstate", "use_oidc": True}
    block = {"type": kind, "config": config}
    path = backend.write_override(tmp_path, block)
    assert json.loads(path.read_text()) == {"terraform": {"backend": {kind: config}}}
    assert backend.engine_env(block, URL) == {}
    assert backend.is_bentra_managed({"backend": block}) is False


@pytest.mark.parametrize("block,message", [
    (None, "no state backend"),
    ({"type": "consul", "config": {}}, "does not support the 'consul'"),
    ({"type": "s3"}, "has no config"),
])
def test_a_backend_the_runner_cannot_use_is_refused(block, message):
    with pytest.raises(IacError, match=message):
        backend.override_document(block)


def test_http_without_an_address_or_credentials_is_refused():
    with pytest.raises(IacError, match="no unlock_address"):
        backend.engine_env({"type": "http", "address": "/a/", "lock_address": "/l/"}, URL)
    with pytest.raises(IacError, match="no credentials"):
        backend.engine_env({**http_stack()["backend"], "password": ""}, URL)


def test_remove_override_is_quiet_when_there_is_none(tmp_path):
    backend.write_override(tmp_path, http_stack()["backend"])
    backend.remove_override(tmp_path)
    backend.remove_override(tmp_path)
    assert list(tmp_path.iterdir()) == []
    assert backend.is_bentra_managed(http_stack()) and backend.backend_type({}) == ""

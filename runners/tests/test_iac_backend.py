"""iac/backend.py: the backend override file and the http backend's credentials."""
import json

import pytest

from iac import backend
from iac.errors import IacError
from iac_fakes import http_stack

URL = "https://bentra.example.com"


def test_http_addresses_become_absolute_on_the_bentra_url():
    document = backend.override_document(http_stack()["backend"], URL + "/")
    assert document == {"terraform": {"backend": {"http": {
        "address": f"{URL}/api/v1/runner/runs/job-1/stack/state/",
        "lock_address": f"{URL}/api/v1/runner/runs/job-1/stack/state/lock/",
        "unlock_address": f"{URL}/api/v1/runner/runs/job-1/stack/state/lock/",
        "lock_method": "POST", "unlock_method": "DELETE", "retry_max": 4,
    }}}}


def test_credentials_are_never_in_the_file_only_in_the_environment(tmp_path):
    stack = http_stack()
    path = backend.write_override(tmp_path, stack["backend"], URL)
    text = path.read_text()
    assert "state-password-abc" not in text and "username" not in text
    assert path.name == "backend_override.tf.json" and path.stat().st_mode & 0o777 == 0o600
    assert backend.credentials_env(stack["backend"]) == {
        "TF_HTTP_USERNAME": "job-1", "TF_HTTP_PASSWORD": "state-password-abc"}


def test_a_full_url_is_kept_and_tls_off_is_passed_on():
    stack = http_stack()
    stack["backend"]["address"] = "http://localhost:8000/state/"
    config = backend.override_document(stack["backend"], URL, tls_verify=False)["terraform"][
        "backend"]["http"]
    assert config["address"] == "http://localhost:8000/state/"
    assert config["skip_cert_verification"] is True


@pytest.mark.parametrize("kind", ["azurerm", "s3", "gcs"])
def test_a_customer_backend_is_written_verbatim_with_no_credentials(kind, tmp_path):
    config = {"bucket": "example-state", "key": "stacks/dev.tfstate", "use_oidc": True}
    block = {"type": kind, "config": config}
    path = backend.write_override(tmp_path, block, URL)
    assert json.loads(path.read_text()) == {"terraform": {"backend": {kind: config}}}
    assert backend.credentials_env(block) == {}
    assert backend.is_bentra_managed({"backend": block}) is False


@pytest.mark.parametrize("block,message", [
    (None, "no state backend"),
    ({"type": "consul", "config": {}}, "does not support the 'consul'"),
    ({"type": "s3"}, "has no config"),
    ({"type": "http", "address": "/a/", "lock_address": "/l/"}, "no unlock_address"),
])
def test_a_backend_the_runner_cannot_use_is_refused(block, message):
    with pytest.raises(IacError, match=message):
        backend.override_document(block, URL)


def test_http_without_credentials_is_refused():
    block = {**http_stack()["backend"], "password": ""}
    with pytest.raises(IacError, match="no credentials"):
        backend.credentials_env(block)


def test_remove_override_is_quiet_when_there_is_none(tmp_path):
    backend.write_override(tmp_path, http_stack()["backend"], URL)
    backend.remove_override(tmp_path)
    backend.remove_override(tmp_path)
    assert list(tmp_path.iterdir()) == []
    assert backend.is_bentra_managed(http_stack()) and backend.backend_type({}) == ""

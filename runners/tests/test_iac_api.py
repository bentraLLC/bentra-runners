"""iac/api.py: the four stack calls, against a stood-in session."""
from unittest.mock import MagicMock

import pytest
import requests

from iac.api import StackApi
from iac.errors import IacError

BASE = "https://bentra.example.com/api/v1/runner/runs/job-1/stack"


def _response(status, payload=None, content=b"", headers=None):
    response = MagicMock()
    response.status_code = status
    response.content = content
    response.headers = headers or {}
    if payload is None:
        response.json.side_effect = ValueError("no json")
    else:
        response.json.return_value = payload
    return response


@pytest.fixture
def session():
    return MagicMock()


@pytest.fixture
def api(session):
    return StackApi("https://bentra.example.com/", session, "job-1")


def test_upload_sends_the_bundle_with_its_checksum_and_summary(api, session):
    session.put.return_value = _response(201, {"id": "plan-9"})
    assert api.upload_plan("plan", b"BUNDLE", "abc123", "c3VtbWFyeQ==") == "plan-9"
    call = session.put.call_args
    assert call.args == (f"{BASE}/plans/",)
    assert call.kwargs["params"] == {"step": "plan"} and call.kwargs["data"] == b"BUNDLE"
    # The attempt token is the session's X-Attempt-Token header, as on every job call.
    assert call.kwargs["headers"] == {
        "Content-Type": "application/octet-stream",
        "X-Plan-Sha256": "abc123", "X-Plan-Summary": "c3VtbWFyeQ=="}


@pytest.mark.parametrize("response,message", [
    (_response(400, {"error": "invalid_plan"}), r"HTTP 400 \(invalid_plan\)"),
    (_response(409, {"error": "not_running", "message": "m"}), "no longer counts this attempt"),
    (_response(413, {"error": "too_large"}), r"HTTP 413 \(too_large\)"),
    (_response(413), "HTTP 413"),
    (_response(201, {"other": 1}), "no plan id"),
    (_response(201), "no plan id"),
])
def test_upload_failures_name_the_status_and_code(api, session, response, message):
    session.put.return_value = response
    with pytest.raises(IacError, match=message):
        api.upload_plan("plan", b"B", "s", "h")


def test_changes_and_inventory_post_json(api, session):
    session.post.return_value = _response(204)
    api.post_changes("plan-9", [{"address": "a.b"}])
    assert session.post.call_args.args == (f"{BASE}/plans/plan-9/changes/",)
    assert session.post.call_args.kwargs["json"] == {"resources": [{"address": "a.b"}]}
    api.post_inventory({"serial": 1})
    assert session.post.call_args.args == (f"{BASE}/inventory/",)
    session.post.return_value = _response(500, {"error": "boom"})
    with pytest.raises(IacError, match="Reporting the Stack's resources: Bentra answered HTTP 500"):
        api.post_inventory({})
    with pytest.raises(IacError, match="Reporting the plan's changes"):
        api.post_changes("plan-9", [])


def test_download_returns_the_bytes_and_the_stated_checksum(api, session):
    session.get.return_value = _response(200, content=b"BUNDLE", headers={"X-Plan-Sha256": "ABC"})
    assert api.download_plan("plan-9") == (b"BUNDLE", "abc")
    assert session.get.call_args.args == (f"{BASE}/plans/plan-9/",)


@pytest.mark.parametrize("code,message", [
    ("plan_not_approved", "has not been approved"), ("plan_stale", "stale"),
    ("plan_expired", "older than"), ("plan_discarded", "discarded"),
])
def test_a_refused_download_says_why(api, session, code, message):
    session.get.return_value = _response(403, {"error": code})
    with pytest.raises(IacError, match=message):
        api.download_plan("plan-9")


def test_other_download_failures(api, session):
    session.get.return_value = _response(403, {"error": "something_new"})
    with pytest.raises(IacError, match=r"HTTP 403 \(something_new\)"):
        api.download_plan("p")
    session.get.return_value = _response(403)
    with pytest.raises(IacError, match="HTTP 403"):
        api.download_plan("p")
    session.get.return_value = _response(404)
    with pytest.raises(IacError, match="no longer has this plan"):
        api.download_plan("p")
    session.get.return_value = _response(500, ["not", "a", "dict"])
    with pytest.raises(IacError, match="HTTP 500"):
        api.download_plan("p")


def test_a_network_failure_never_shows_the_exception_text(api, session):
    session.get.side_effect = requests.ConnectionError("https://x/?token=attempt-token-xyz")
    with pytest.raises(IacError) as failed:
        api.download_plan("p")
    assert str(failed.value) == "Downloading the plan: Bentra could not be reached (ConnectionError)."


def test_no_call_adds_an_authorization_header(api, session):
    session.post.return_value = _response(204)
    session.get.return_value = _response(200, content=b"B")
    api.post_inventory({})
    api.post_changes("p", [])
    api.download_plan("p")
    for call in (*session.post.call_args_list, *session.get.call_args_list):
        assert "headers" not in call.kwargs

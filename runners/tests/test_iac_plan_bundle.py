"""iac/plan_bundle.py: the bundle, its encryption and the summary."""
import base64
import io
import json
import os
import tarfile

import pytest

from iac import plan_bundle
from iac.errors import IacError

KEY = base64.b64encode(bytes(range(32))).decode()
RUNNER = {"plan_encryption": "runner"}


def _plan_dir(tmp_path, lock=True):
    (tmp_path / "plan.tfplan").write_bytes(b"PLAN-BYTES")
    if lock:
        (tmp_path / ".terraform.lock.hcl").write_text("# lock")
    (tmp_path / "main.tf").write_text("resource {}")
    return tmp_path


def _names(data):
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as bundle:
        return sorted(bundle.getnames())


def test_the_bundle_holds_the_plan_and_the_lock_file_only(tmp_path):
    data = plan_bundle.build(_plan_dir(tmp_path))
    assert _names(data) == [".terraform.lock.hcl", "plan.tfplan"]
    (tmp_path / "bare").mkdir()
    assert _names(plan_bundle.build(_plan_dir(tmp_path / "bare", lock=False))) == ["plan.tfplan"]


def test_build_needs_a_plan_file_and_respects_the_size_limit(tmp_path, monkeypatch):
    with pytest.raises(IacError, match="no plan file"):
        plan_bundle.build(tmp_path)
    monkeypatch.setattr(plan_bundle, "MAX_BUNDLE_BYTES", 8)
    with pytest.raises(IacError, match="larger than"):
        plan_bundle.build(_plan_dir(tmp_path))


def test_restore_writes_both_files_owner_only(tmp_path):
    data = plan_bundle.build(_plan_dir(tmp_path))
    target = tmp_path / "apply"
    target.mkdir()
    (target / ".terraform.lock.hcl").write_text("# the repository's own")
    plan_bundle.restore(data, target)
    assert (target / "plan.tfplan").read_bytes() == b"PLAN-BYTES"
    assert (target / ".terraform.lock.hcl").read_text() == "# lock"
    assert (target / "plan.tfplan").stat().st_mode & 0o777 == 0o600


def _tar(members):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
        for info, data in members:
            bundle.addfile(info, io.BytesIO(data) if data is not None else None)
    return buffer.getvalue()


def _file(name, data=b"x"):
    info = tarfile.TarInfo(name)
    info.size = len(data)
    return info, data


def test_restore_refuses_anything_but_the_two_files(tmp_path):
    link = tarfile.TarInfo("plan.tfplan")
    link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
    for data in (_tar([_file("plan.tfplan"), _file("../evil")]),
                 _tar([_file("plan.tfplan"), _file("main.tf")]),
                 _tar([(link, None)])):
        with pytest.raises(IacError, match="does not expect"):
            plan_bundle.restore(data, tmp_path)
    assert not (tmp_path.parent / "evil").exists()
    with pytest.raises(IacError, match="no plan file"):
        plan_bundle.restore(_tar([_file(".terraform.lock.hcl")]), tmp_path)
    with pytest.raises(IacError, match="could not be read"):
        plan_bundle.restore(b"not a tarball", tmp_path)


def test_bentra_encryption_uploads_the_bundle_as_it_is():
    assert plan_bundle.seal(b"bundle", {"plan_encryption": "bentra"}, {}) == b"bundle"
    assert plan_bundle.seal(b"bundle", {}, {}) == b"bundle"
    assert plan_bundle.unseal(b"bundle", {}, {}) == b"bundle"
    plan_bundle.check_ready({}, {})


def test_runner_encryption_is_aes_256_gcm_with_the_nonce_in_front():
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    environ = {"RUNNER_PLAN_KEY": KEY}
    sealed = plan_bundle.seal(b"bundle-bytes", RUNNER, environ)
    assert b"bundle-bytes" not in sealed and len(sealed) == 12 + len(b"bundle-bytes") + 16
    assert AESGCM(bytes(range(32))).decrypt(sealed[:12], sealed[12:], None) == b"bundle-bytes"
    assert plan_bundle.unseal(sealed, RUNNER, environ) == b"bundle-bytes"
    assert plan_bundle.seal(b"bundle-bytes", RUNNER, environ) != sealed  # a new nonce each time
    assert plan_bundle.sha256_hex(b"") == (
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")


@pytest.mark.parametrize("value,message", [
    (None, "set RUNNER_PLAN_KEY"), ("", "set RUNNER_PLAN_KEY"),
    ("not base64!!", "exactly 32 bytes"), (base64.b64encode(b"short").decode(), "exactly 32 bytes"),
])
def test_a_missing_or_wrong_key_fails_with_a_clear_message(value, message):
    environ = {} if value is None else {"RUNNER_PLAN_KEY": value}
    for call in (lambda: plan_bundle.check_ready(RUNNER, environ),
                 lambda: plan_bundle.seal(b"x", RUNNER, environ),
                 lambda: plan_bundle.unseal(b"x" * 40, RUNNER, environ)):
        with pytest.raises(IacError, match=message) as refused:
            call()
        assert not value or value not in str(refused.value)


def test_a_plan_from_another_key_or_a_changed_one_does_not_open():
    sealed = plan_bundle.seal(b"bundle", RUNNER, {"RUNNER_PLAN_KEY": KEY})
    other = {"RUNNER_PLAN_KEY": base64.b64encode(os.urandom(32)).decode()}
    with pytest.raises(IacError, match="can't be decrypted"):
        plan_bundle.unseal(sealed, RUNNER, other)
    with pytest.raises(IacError, match="can't be decrypted"):
        plan_bundle.unseal(sealed[:-1] + bytes([sealed[-1] ^ 1]), RUNNER, {"RUNNER_PLAN_KEY": KEY})
    with pytest.raises(IacError, match="not something this runner encrypted"):
        plan_bundle.unseal(b"short", RUNNER, {"RUNNER_PLAN_KEY": KEY})
    with pytest.raises(IacError, match="does not know plan encryption"):
        plan_bundle.seal(b"x", {"plan_encryption": "rot13"}, {})


def _change(address, actions, mode="managed"):
    kind, name = address.split(".")[-2:]
    return {"address": address, "mode": mode, "type": kind, "name": name,
            "change": {"actions": actions, "before": {"secret": "s3cr3t-before"},
                       "after": {"secret": "s3cr3t-after"}}}


PLAN = {
    "resource_changes": [
        _change("example_bucket.a", ["create"]),
        _change("example_bucket.b", ["update"]),
        _change("example_bucket.c", ["delete"]),
        _change("example_bucket.d", ["delete", "create"]),
        _change("module.net.example_subnet.e", ["create", "delete"]),
        _change("example_bucket.same", ["no-op"]),
        _change("data.example_zone.z", ["read"], mode="data"),
    ],
    "output_changes": {"name": {"actions": ["no-op"]}},
}


def test_summary_counts_and_lists_changes_without_values():
    summary = plan_bundle.summarize(PLAN)
    assert summary.counts() == {"add": 1, "change": 1, "destroy": 1, "replace": 2}
    assert summary.has_changes is True and summary.truncated is False
    assert [entry["address"] for entry in summary.changes] == [
        "example_bucket.a", "example_bucket.b", "example_bucket.c", "example_bucket.d",
        "module.net.example_subnet.e"]
    assert summary.changes[3] == {"address": "example_bucket.d", "type": "example_bucket",
                                  "name": "d", "actions": ["delete", "create"]}
    assert "s3cr3t" not in json.dumps(summary.changes)


def test_no_changes_and_output_only_changes():
    quiet = plan_bundle.summarize({"resource_changes": [_change("a.b", ["no-op"])]})
    assert quiet.has_changes is False and quiet.changes == () and quiet.counts()["add"] == 0
    assert plan_bundle.summarize({}).has_changes is False
    outputs = plan_bundle.summarize({"output_changes": {"x": {"actions": ["create"]}}})
    assert outputs.has_changes is True and outputs.changes == ()


def test_a_refresh_only_plan_reports_drift():
    plan = {"resource_changes": [_change("a.b", ["no-op"])],
            "resource_drift": [_change("a.b", ["update"])]}
    assert plan_bundle.summarize(plan).has_changes is False
    refresh = plan_bundle.summarize(plan, refresh_only=True)
    assert refresh.has_changes is True and refresh.counts()["change"] == 0
    assert refresh.changes == ({"address": "a.b", "type": "a", "name": "b", "actions": ["update"]},)


def test_the_changes_list_is_capped(monkeypatch):
    monkeypatch.setattr(plan_bundle, "MAX_CHANGES", 2)
    summary = plan_bundle.summarize(PLAN)
    assert len(summary.changes) == 2 and summary.truncated and summary.counts()["replace"] == 2


def test_a_plan_description_that_is_not_an_object_is_refused():
    with pytest.raises(IacError, match="could not be read"):
        plan_bundle.summarize(None)


def test_the_summary_header_is_base64_json():
    header = plan_bundle.summary_header(plan_bundle.summarize(PLAN), True, False, 7, "lineage-1")
    assert json.loads(base64.b64decode(header)) == {
        "add": 1, "change": 1, "destroy": 1, "replace": 2, "has_changes": True,
        "destroy_plan": True, "refresh_only": False, "base_serial": 7,
        "base_lineage": "lineage-1"}
    customer = plan_bundle.summary_header(plan_bundle.summarize({}), False, True, None, None)
    assert json.loads(base64.b64decode(customer))["base_serial"] is None

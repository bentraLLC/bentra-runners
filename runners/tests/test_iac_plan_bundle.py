"""iac/plan_bundle.py: the bundle, its encryption and the summary."""
import base64
import io
import json
import os
import tarfile
from pathlib import Path

import pytest

from iac import generated_config, plan_bundle, plan_diff
from iac.errors import IacError

KEY = base64.b64encode(bytes(range(32))).decode()
RUNNER = {"plan_encryption": "runner", "id": "stack-1"}
RUN = "run-1"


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
    assert plan_bundle.seal(b"bundle", {"plan_encryption": "bentra"}, RUN, {}) == b"bundle"
    assert plan_bundle.seal(b"bundle", {}, RUN, {}) == b"bundle"
    assert plan_bundle.unseal(b"bundle", {}, RUN, {}) == b"bundle"
    plan_bundle.check_ready({}, {})


def test_runner_encryption_is_aes_256_gcm_behind_a_marker_and_the_nonce():
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    environ = {"RUNNER_PLAN_KEY": KEY}
    sealed = plan_bundle.seal(b"bundle-bytes", RUNNER, RUN, environ)
    assert sealed[:8] == b"BNTPLAN1" and sealed[:2] != b"\x1f\x8b"
    assert b"bundle-bytes" not in sealed and len(sealed) == 8 + 12 + len(b"bundle-bytes") + 16
    assert AESGCM(bytes(range(32))).decrypt(
        sealed[8:20], sealed[20:], b'BNTPLAN1["stack-1", "run-1"]') == b"bundle-bytes"
    assert plan_bundle.unseal(sealed, RUNNER, RUN, environ) == b"bundle-bytes"
    assert plan_bundle.seal(b"bundle-bytes", RUNNER, RUN, environ) != sealed  # a new nonce
    assert plan_bundle.sha256_hex(b"") == (
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")


@pytest.mark.parametrize("value,message", [
    (None, "set RUNNER_PLAN_KEY"), ("", "set RUNNER_PLAN_KEY"),
    ("not base64!!", "exactly 32 bytes"), (base64.b64encode(b"short").decode(), "exactly 32 bytes"),
])
def test_a_missing_or_wrong_key_fails_with_a_clear_message(value, message):
    environ = {} if value is None else {"RUNNER_PLAN_KEY": value}
    for call in (lambda: plan_bundle.check_ready(RUNNER, environ),
                 lambda: plan_bundle.seal(b"x", RUNNER, RUN, environ),
                 lambda: plan_bundle.unseal(b"x" * 40, RUNNER, RUN, environ)):
        with pytest.raises(IacError, match=message) as refused:
            call()
        assert not value or value not in str(refused.value)


def test_a_plan_of_another_run_or_stack_does_not_open():
    environ = {"RUNNER_PLAN_KEY": KEY}
    sealed = plan_bundle.seal(b"bundle", RUNNER, RUN, environ)
    for stack, run in ((RUNNER, "run-2"), ({**RUNNER, "id": "stack-2"}, RUN)):
        with pytest.raises(IacError, match="belongs to another run"):
            plan_bundle.unseal(sealed, stack, run, environ)


def test_a_plan_sealed_without_the_marker_does_not_open():
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    unbound = b"n" * 12 + AESGCM(bytes(range(32))).encrypt(b"n" * 12, b"bundle", None)
    with pytest.raises(IacError, match="not something this runner encrypted"):
        plan_bundle.unseal(unbound, RUNNER, RUN, {"RUNNER_PLAN_KEY": KEY})


def test_a_plan_from_another_key_or_a_changed_one_does_not_open():
    sealed = plan_bundle.seal(b"bundle", RUNNER, RUN, {"RUNNER_PLAN_KEY": KEY})
    other = {"RUNNER_PLAN_KEY": base64.b64encode(os.urandom(32)).decode()}
    with pytest.raises(IacError, match="can't be decrypted"):
        plan_bundle.unseal(sealed, RUNNER, RUN, other)
    with pytest.raises(IacError, match="can't be decrypted"):
        plan_bundle.unseal(sealed[:-1] + bytes([sealed[-1] ^ 1]), RUNNER, RUN, {"RUNNER_PLAN_KEY": KEY})
    with pytest.raises(IacError, match="not something this runner encrypted"):
        plan_bundle.unseal(b"short", RUNNER, RUN, {"RUNNER_PLAN_KEY": KEY})
    with pytest.raises(IacError, match="does not know plan encryption"):
        plan_bundle.seal(b"x", {"plan_encryption": "rot13"}, RUN, {})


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


def _import(address, actions, **importing):
    entry = _change(address, actions)
    entry["change"]["importing"] = importing
    return entry


def test_a_plan_that_only_imports_has_changes():
    summary = plan_bundle.summarize({"resource_changes": [
        _import("example_bucket.a", ["no-op"], id="import-id"), _import("a.b", ["no-op"]),
        _change("example_bucket.same", ["no-op"])]})
    assert summary.has_changes is True
    assert summary.counts() == {"add": 0, "change": 0, "destroy": 0, "replace": 0}
    assert summary.changes == (
        {"address": "example_bucket.a", "type": "example_bucket", "name": "a",
         "actions": ["no-op"], "importing": True},
        {"address": "a.b", "type": "a", "name": "b", "actions": ["no-op"], "importing": True})
    assert "import-id" not in json.dumps(summary.changes)


def test_an_import_that_also_changes_counts_as_its_change():
    summary = plan_bundle.summarize({"resource_changes": [
        _import("a.b", ["update"], id="1"), _change("a.c", ["create"])]})
    assert (summary.counts()["change"], summary.counts()["add"]) == (1, 1)
    assert [entry.get("importing") for entry in summary.changes] == [True, None]


@pytest.mark.parametrize("name", ["import-only-terraform-1.5.json", "import-only-opentofu-1.8.json"])
def test_the_engines_import_only_plans(name):
    plan = json.loads((Path(__file__).parent / "plan_json" / name).read_text())
    summary = plan_bundle.summarize(plan)
    assert summary.has_changes is True
    assert [entry["address"] for entry in summary.changes] == [
        "terraform_data.configured", "terraform_data.generated"]
    assert all(entry["importing"] for entry in summary.changes)
    shown = plan_diff.build(plan)["resources"]
    assert [(entry["importing"], entry["attributes"]) for entry in shown] == [(True, [])] * 2
    assert "gen-id" not in json.dumps(shown) and "conf-id" not in json.dumps(shown)
    generated, = generated_config.build(plan)["resources"]
    assert (generated["address"], generated["import_id"]) == ("terraform_data.generated", "gen-id")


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
        "base_lineage": "lineage-1", "prior_state_empty": True}
    customer = plan_bundle.summary_header(plan_bundle.summarize({}), False, True, None, None)
    assert json.loads(base64.b64decode(customer))["base_serial"] is None


MANAGED, DATA = {"mode": "managed", "address": "a.b"}, {"mode": "data", "address": "data.a.b"}


@pytest.mark.parametrize("prior_state, empty", [
    (None, True), ({}, True), ({"values": None}, True), ({"values": {"outputs": {}}}, True),
    ({"values": {"root_module": {"resources": [DATA]}}}, True),
    ({"values": {"root_module": {"resources": [DATA, MANAGED]}}}, False),
    ({"values": {"root_module": {"child_modules": [
        {"child_modules": [{"resources": [MANAGED]}]}]}}}, False),
])
def test_whether_the_state_held_resources(prior_state, empty):
    assert plan_bundle.summarize({"prior_state": prior_state}).prior_state_empty is empty


@pytest.mark.parametrize("name", ["terraform-1.10.json", "opentofu-1.11.json"])
def test_the_engines_own_plans_say_the_state_held_resources(name):
    plan = json.loads((Path(__file__).parent / "plan_json" / name).read_text())
    assert plan_bundle.summarize(plan).prior_state_empty is False

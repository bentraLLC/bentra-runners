"""iac/step.py: validate, plan and apply against a scripted engine and an in-memory Bentra."""
import base64
import io
import json
import tarfile

import pytest

import masking
from iac import plan_bundle
from iac.errors import IacError
from iac.step import InfrastructureSteps
from iac_fakes import FakeApi, FakeEngine, http_stack

URL = "https://bentra.example.com"
PLAN_JSON = {"resource_changes": [
    {"address": "example_bucket.a", "type": "example_bucket", "name": "a",
     "change": {"actions": ["create"], "after": {"secret": "plan-value"}}},
    {"address": "example_bucket.b", "type": "example_bucket", "name": "b",
     "change": {"actions": ["delete", "create"]}},
]}
STATE_JSON = {"values": {
    "outputs": {"endpoint": {"sensitive": False, "type": "string", "value": "https://e.test"},
                "password": {"sensitive": True, "type": "string", "value": "out-secret-1"}},
    "root_module": {"resources": [{"address": "example_bucket.a", "mode": "managed",
                                   "type": "example_bucket", "name": "a",
                                   "provider_name": "p"}]}}}
VARIABLES = [
    {"key": "location", "value": "westeurope", "is_secret": False, "category": "terraform", "hcl": False},
    {"key": "zones", "value": '["1"]', "is_secret": False, "category": "terraform", "hcl": True},
    {"key": "db_password", "value": "tfvar-secret-9", "is_secret": True, "category": "terraform", "hcl": False},
    {"key": "STACK_TOKEN", "value": "env-secret-7", "is_secret": True, "category": "env", "hcl": False},
]
PLAN_AND_APPLY = [{"id": "plan", "name": "Plan", "infrastructure": "plan"},
                  {"id": "apply", "name": "Apply", "approval": True, "infrastructure": "apply"}]


@pytest.fixture(autouse=True)
def clean_masks():
    masking.clear_active()
    yield
    masking.clear_active()


class Harness:
    def __init__(self, tmp_path, stack=None, steps=None, variables=VARIABLES,
                 run_variables=()):
        self.root = tmp_path / "workspace"
        self.infra = self.root / "infra"
        self.infra.mkdir(parents=True, exist_ok=True)
        (self.infra / "main.tf").write_text("# configuration")
        (tmp_path / "scratch").mkdir(exist_ok=True)
        self.scratch = tmp_path / "scratch"
        self.engine = FakeEngine(tmp_path / "engine-home")
        self.engine.set("show_plan.json", PLAN_JSON)
        self.engine.set("show_state.json", STATE_JSON)
        self.engine.set("state_pull.json", {"serial": 7, "lineage": "lin-1"})
        self.engine.set("lock", "# providers")
        self.api = FakeApi()
        self.lines = []
        self.outputs = {}
        self.steps = steps or PLAN_AND_APPLY
        self.iac = InfrastructureSteps(
            job={"job_id": "job-1", "stack": stack or http_stack()}, steps=self.steps,
            first_index=1, run_dir=str(self.root), api=self.api, engines=self.engine,
            environment=self.engine.env, stack_variables=variables,
            run_variables=run_variables, bentra_url=URL,
            outputs=self.outputs, scratch_root=str(self.scratch), grace=0.5)

    def run(self, position, ceiling=600):
        return self.iac.execute(self.steps[position], position + 1, ceiling,
                                lambda stream, text: self.lines.append((stream, text)))

    def text(self, stream=None):
        return "\n".join(text for kind, text in self.lines if stream in (None, kind))

    def leftovers(self):
        return sorted(path.name for path in self.infra.iterdir())


@pytest.fixture
def harness(tmp_path):
    return Harness(tmp_path)


def test_validate_initialises_without_a_backend(tmp_path):
    h = Harness(tmp_path, steps=[{"name": "Validate", "infrastructure": "validate"}])
    result = h.run(0)
    assert (result["status"], result["exit_code"], result["outputs"]) == ("success", 0, {})
    assert h.engine.commands() == [["init", "-backend=false", "-input=false", "-no-color"],
                                   ["validate", "-no-color"]]
    call = h.engine.calls()[0]
    assert "backend_override.tf.json" not in call["files"]
    assert "TF_HTTP_PASSWORD" not in call["env"]
    assert call["cwd"].endswith("/workspace/infra")
    assert h.leftovers() == ["main.tf"]
    assert result["tool_versions"] == {"opentofu": "1.8.5"}
    assert "$ tofu validate -no-color" in result["stdout"]


def test_plan_runs_the_engine_uploads_the_bundle_and_reports_changes(harness):
    result = harness.run(0)
    assert result["status"] == "success"
    assert harness.engine.commands() == [
        ["init", "-input=false", "-no-color"],
        ["plan", "-input=false", "-no-color", "-lock-timeout=60s", "-out=plan.tfplan"],
        ["show", "-json", "plan.tfplan"],
        ["state", "pull"]]
    (step_id, body, digest, header), = harness.api.uploads
    assert step_id == "plan" and digest == plan_bundle.sha256_hex(body)
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as bundle:
        assert sorted(bundle.getnames()) == [".terraform.lock.hcl", "plan.tfplan"]
    assert json.loads(base64.b64decode(header)) == {
        "add": 1, "change": 0, "destroy": 0, "replace": 1, "has_changes": True,
        "destroy_plan": False, "refresh_only": False, "base_serial": 7, "base_lineage": "lin-1",
        "prior_state_empty": True}
    assert harness.api.changes["plan-1"] == [
        {"address": "example_bucket.a", "type": "example_bucket", "name": "a", "actions": ["create"]},
        {"address": "example_bucket.b", "type": "example_bucket", "name": "b",
         "actions": ["delete", "create"]}]
    assert result["outputs"] == {"has_changes": "true", "add": 1, "change": 0, "destroy": 0,
                                 "replace": 1, "plan_id": "plan-1"}
    assert harness.outputs == {"plan": result["outputs"]}
    assert "plan-value" not in json.dumps(harness.api.changes)
    diff, = harness.api.diffs["plan-1"]["resources"][:1]
    assert diff["address"] == "example_bucket.a"
    assert diff["attributes"][0]["after"] == "plan-value"  # not marked sensitive by the engine


def test_the_jobs_secrets_are_masked_in_the_attribute_changes(harness):
    masking.add_active(["plan-value"])
    try:
        harness.run(0)
    finally:
        masking.clear_active()
    attribute = harness.api.diffs["plan-1"]["resources"][0]["attributes"][0]
    assert attribute["after"] is None and attribute["after_sensitive"] is True
    assert "plan-value" not in json.dumps(harness.api.diffs)


def test_a_secret_in_an_address_is_masked_alike_in_both_lists(harness):
    harness.engine.set("show_plan.json", {"resource_changes": [
        {"address": 'module.m["key-secret-1"].example_bucket.a', "type": "example_bucket",
         "name": "a", "module_address": 'module.m["key-secret-1"]',
         "previous_address": 'example_bucket.a["key-secret-1"]',
         "change": {"actions": ["create"], "after": {}}}]})
    masking.add_active(["key-secret-1", "create"])
    harness.run(0)
    change, = harness.api.changes["plan-1"]
    row, = harness.api.diffs["plan-1"]["resources"]
    assert change["address"] == row["address"] == 'module.m["***"].example_bucket.a'
    assert change["actions"] == row["actions"] == ["create"]
    assert "key-secret-1" not in json.dumps([change, row])


def test_the_attribute_changes_never_fail_the_plan(harness):
    harness.api.fail_diff = True
    result = harness.run(0)
    assert result["status"] == "success"
    assert "without attribute details" in result["stderr"]
    assert "plan-value" not in result["stderr"] + result["stdout"]


def test_the_engine_environment_and_files(harness):
    harness.run(0)
    plan = harness.engine.calls()[1]
    env = plan["env"]
    assert env["TF_IN_AUTOMATION"] == "1" and env["TF_INPUT"] == "0"
    assert env["CHECKPOINT_DISABLE"] == "1"
    assert env["TF_PLUGIN_CACHE_DIR"].startswith(str(harness.scratch))
    assert (env["TF_HTTP_USERNAME"], env["TF_HTTP_PASSWORD"]) == ("job-1", "state-password-abc")
    assert env["TF_VAR_zones"] == '["1"]' and env["STACK_TOKEN"] == "env-secret-7"
    assert env["RUN_VARIABLE"] == "from-the-run"
    assert env["TF_HTTP_ADDRESS"] == f"{URL}/api/v1/runner/runs/job-1/stack/state/"
    assert env["TF_HTTP_LOCK_ADDRESS"] == env["TF_HTTP_UNLOCK_ADDRESS"] == (
        f"{URL}/api/v1/runner/runs/job-1/stack/state/lock/")
    assert (env["TF_HTTP_LOCK_METHOD"], env["TF_HTTP_UNLOCK_METHOD"]) == ("POST", "DELETE")
    assert json.loads(plan["files"]["backend_override.tf.json"]) == {
        "terraform": {"backend": {"http": {}}}}
    assert json.loads(plan["files"]["bentra.auto.tfvars.json"]) == {
        "location": "westeurope", "db_password": "tfvar-secret-9"}
    assert plan["tfvars_mode"] == "0o600"


def test_what_the_runner_wrote_is_removed_and_the_lock_file_stays(harness):
    harness.run(0)
    assert harness.leftovers() == [".terraform.lock.hcl", "main.tf"]


def test_secrets_the_engine_prints_are_masked_in_the_result(harness):
    harness.engine.set("plan_stdout", "password = tfvar-secret-9 token env-secret-7 "
                                      "state state-password-abc\n")
    result = harness.run(0)
    assert "password = *** token *** state ***" in result["stdout"]
    for secret in ("tfvar-secret-9", "env-secret-7", "state-password-abc"):
        assert secret not in json.dumps(result)


@pytest.mark.parametrize("options,flag,destroy,refresh", [
    ({"destroy": True}, "-destroy", True, False),
    ({"refresh_only": True}, "-refresh-only", False, True),
])
def test_destroy_and_refresh_only_plans(tmp_path, options, flag, destroy, refresh):
    h = Harness(tmp_path, steps=[{"id": "plan", "infrastructure": {"operation": "plan", **options}}])
    assert h.run(0)["status"] == "success"
    assert h.engine.commands()[1][-1] == flag
    summary = json.loads(base64.b64decode(h.api.uploads[0][3]))
    assert (summary["destroy_plan"], summary["refresh_only"]) == (destroy, refresh)


def test_a_plan_without_changes_says_false_and_an_unnamed_plan_is_filed_by_index(tmp_path):
    h = Harness(tmp_path, steps=[{"name": "Plan", "infrastructure": "plan"}])
    h.engine.set("show_plan.json", {"resource_changes": []})
    h.engine.set("state_pull.json", "")
    result = h.run(0)
    assert result["outputs"]["has_changes"] == "false"
    assert h.api.uploads[0][0] == "1" and h.outputs == {}
    assert json.loads(base64.b64decode(h.api.uploads[0][3]))["base_serial"] is None
    assert "no changes" in h.text("stdout")


def test_a_plan_that_only_imports_goes_on_to_the_apply(harness):
    harness.engine.set("show_plan.json", {"resource_changes": [
        {"address": "example_bucket.a", "type": "example_bucket", "name": "a",
         "change": {"actions": ["no-op"], "importing": {"id": "bucket-1"}}}]})
    result = harness.run(0)
    assert result["outputs"]["has_changes"] == "true"
    assert harness.api.changes["plan-1"] == [
        {"address": "example_bucket.a", "type": "example_bucket", "name": "a",
         "actions": ["no-op"], "importing": True}]
    assert harness.api.diffs["plan-1"]["resources"][0]["importing"] is True
    assert "no changes" not in harness.text("stdout")


def test_a_failed_plan_fails_the_step_and_uploads_nothing(harness):
    harness.engine.set("fail_plan", "1")
    result = harness.run(0)
    assert (result["status"], result["exit_code"]) == ("failed", -1)
    assert "tofu plan failed (exit code 1)" in result["stderr"]
    assert "Error: plan went wrong" in result["stderr"]
    assert harness.api.uploads == [] and harness.outputs == {}
    assert harness.leftovers() == ["main.tf"]


def test_runner_encryption_needs_the_key_before_the_engine_runs(tmp_path, monkeypatch):
    monkeypatch.delenv("RUNNER_PLAN_KEY", raising=False)
    h = Harness(tmp_path, stack=http_stack(plan_encryption="runner"))
    result = h.run(0)
    assert result["status"] == "failed" and "set RUNNER_PLAN_KEY" in result["stderr"]
    assert h.engine.calls() == [] and h.engine.resolved == []


def test_runner_encryption_uploads_ciphertext_and_apply_decrypts_it(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNNER_PLAN_KEY", base64.b64encode(b"k" * 32).decode())
    block = {"type": "s3", "config": {"bucket": "example-state", "key": "dev.tfstate"}}
    h = Harness(tmp_path, stack=http_stack(plan_encryption="runner", backend=block))
    assert h.run(0)["status"] == "success"
    step_id, body, digest, header = h.api.uploads[0]
    assert b"PLAN:" not in body and digest == plan_bundle.sha256_hex(body)
    summary = json.loads(base64.b64decode(header))
    assert summary["base_serial"] is None and summary["base_lineage"] is None
    assert ["state", "pull"] not in h.engine.commands()  # a customer backend: no state read
    plan_call = h.engine.calls()[1]
    assert json.loads(plan_call["files"]["backend_override.tf.json"]) == {
        "terraform": {"backend": {"s3": block["config"]}}}
    assert not [name for name in plan_call["env"] if name.startswith("TF_HTTP_")]
    assert "RUNNER_PLAN_KEY" not in plan_call["env"]
    assert h.api.diffs == {}  # Bentra never sees what a runner-encrypted plan holds

    assert h.run(1)["status"] == "success"
    assert (h.engine.home / "applied").read_text().startswith("PLAN:plan")
    assert h.api.inventories[0]["serial"] is None


def test_apply_in_the_same_attempt_downloads_its_own_plan_and_reports_the_inventory(harness):
    harness.run(0)
    (harness.infra / ".terraform.lock.hcl").unlink()
    result = harness.run(1)
    assert result["status"] == "success"
    assert harness.engine.commands()[4:] == [
        ["init", "-input=false", "-no-color"],
        ["apply", "-input=false", "-no-color", "-lock-timeout=60s", "plan.tfplan"],
        ["show", "-json"], ["state", "pull"]]
    assert (harness.engine.home / "applied").read_text().endswith("|# providers")
    assert harness.api.inventories == [{
        "serial": 7, "lineage": "lin-1",
        "resources": [{"address": "example_bucket.a", "mode": "managed", "type": "example_bucket",
                       "name": "a", "provider": "p", "module": "", "index": None}],
        "outputs": [{"name": "endpoint", "type": "string", "sensitive": False,
                     "value": "https://e.test"},
                    {"name": "password", "type": "string", "sensitive": True}]}]
    assert result["outputs"] == {"endpoint": "https://e.test"}
    assert harness.outputs["apply"] == {"endpoint": "https://e.test"}
    assert "out-secret-1" not in json.dumps(result) + json.dumps(harness.api.inventories)
    assert harness.leftovers() == [".terraform.lock.hcl", "main.tf"]
    assert len(harness.engine.resolved) == 1  # the engine is unpacked once per job


def _saved_plan(api):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
        for name, data in (("plan.tfplan", b"PLAN:earlier-attempt"), (".terraform.lock.hcl", b"# lock")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            bundle.addfile(info, io.BytesIO(data))
    body = buffer.getvalue()
    digest = plan_bundle.sha256_hex(body)
    api.bundles["plan-77"] = (body, digest)
    return {"plan": {"id": "plan-77", "sha256": digest, "size": len(body)}}


def test_a_resumed_attempt_applies_the_plan_from_the_job(tmp_path):
    api = FakeApi()
    h = Harness(tmp_path, stack=http_stack(plans=_saved_plan(api)))
    h.iac._api = h.api = api
    result = h.run(1)
    assert result["status"] == "success"
    assert (h.engine.home / "applied").read_text() == "PLAN:earlier-attempt|# lock"
    assert [command[0] for command in h.engine.commands()] == ["init", "apply", "show", "state"]


def test_a_plan_that_does_not_match_its_checksum_is_never_applied(tmp_path):
    api = FakeApi()
    plans = _saved_plan(api)
    for tamper in ("job", "header"):
        h = Harness(tmp_path, stack=http_stack(plans={"plan": {**plans["plan"]}}))
        body, digest = api.bundles["plan-77"]
        if tamper == "job":
            h.iac._earlier_plans["plan"]["sha256"] = "0" * 64
        h.iac._api = type("Api", (FakeApi,), {
            "download_plan": lambda self, plan_id: (body, digest if tamper == "job" else "f" * 64)})()
        result = h.run(1)
        assert result["status"] == "failed" and "does not match its checksum" in result["stderr"]
        assert h.engine.commands() == []


@pytest.mark.parametrize("reason", [
    "This plan has not been approved, so it can't be applied.",
    "The Stack's state changed after this plan was made, so the plan is stale. Run a new plan.",
])
def test_a_refused_download_fails_the_step_with_bentras_reason(tmp_path, reason):
    api = FakeApi()
    h = Harness(tmp_path, stack=http_stack(plans=_saved_plan(api)))
    api.refuse_download = reason
    h.iac._api = api
    result = h.run(1)
    assert result["status"] == "failed" and reason in result["stderr"]
    assert h.engine.commands() == [] and api.inventories == []


def test_apply_without_a_plan_fails_clearly(harness):
    result = harness.run(1)
    assert result["status"] == "failed" and "no saved plan" in result["stderr"]
    assert harness.engine.commands() == []


def test_a_failed_apply_still_reports_the_inventory(harness):
    harness.run(0)
    harness.engine.set("fail_apply", "1")
    result = harness.run(1)
    assert result["status"] == "failed" and "tofu apply failed (exit code 1)" in result["stderr"]
    assert len(harness.api.inventories) == 1 and "apply" not in harness.outputs
    assert harness.leftovers() == [".terraform.lock.hcl", "main.tf"]


def test_an_inventory_that_cannot_be_posted_does_not_fail_a_successful_apply(harness):
    harness.run(0)
    harness.api.fail_inventory = True
    result = harness.run(1)
    assert result["status"] == "success" and result["outputs"] == {"endpoint": "https://e.test"}
    assert "resource list in Bentra was not updated" in result["stderr"]


def test_a_step_that_runs_out_of_time_interrupts_the_engine_and_times_out(harness):
    harness.run(0)
    harness.engine.set("sleep_apply", "60")
    result = harness.run(1, ceiling=1.5)
    assert result["status"] == "timeout" and "interrupted" in result["stderr"]
    assert len(harness.api.inventories) == 1  # read after the interrupt, on its own allowance
    assert harness.leftovers() == [".terraform.lock.hcl", "main.tf"]


def test_the_stack_directory_must_be_inside_the_working_directory(tmp_path):
    for directory, message in (("../outside", "outside the workflow's working directory"),
                               ("missing", "is not in the workflow's files")):
        h = Harness(tmp_path, stack=http_stack(directory=directory))
        result = h.run(0)
        assert result["status"] == "failed" and message in result["stderr"]
        assert h.engine.calls() == []


def test_the_working_directory_itself_can_be_the_root(tmp_path):
    h = Harness(tmp_path, stack=http_stack(directory=""))
    assert h.run(0)["status"] == "success"
    assert h.engine.calls()[0]["cwd"].endswith("/workspace")


def test_an_engine_that_cannot_be_resolved_fails_the_step(harness):
    def refuse(*_args):
        raise IacError("Could not download tofu_1.8.5_linux_amd64.zip: HTTP 404.")

    harness.engine.resolve = refuse
    result = harness.run(0)
    assert result["status"] == "failed" and "HTTP 404" in result["stderr"]


def test_an_unexpected_error_fails_the_step_without_its_text(harness):
    def explode(*_args):
        raise RuntimeError("value=very-private")

    harness.engine.resolve = explode
    result = harness.run(0)
    assert result["status"] == "failed"
    assert "failed unexpectedly (RuntimeError)" in result["stderr"]
    assert "very-private" not in json.dumps(result)


def test_refused_variable_names_are_reported_and_bad_specs_fail(tmp_path):
    h = Harness(tmp_path, variables=[{"key": "LD_PRELOAD", "value": "/x.so", "category": "env"}],
                steps=[{"infrastructure": "plan"}, {"infrastructure": {"operation": "nope"}}])
    assert h.run(0)["status"] == "success"
    assert "not exported to the engine (reserved names): LD_PRELOAD" in h.text("stderr")
    assert "LD_PRELOAD" not in h.engine.calls()[0]["env"]
    assert "validate, plan or apply" in h.run(1)["stderr"]


def test_close_removes_the_jobs_scratch(harness):
    harness.run(0)
    assert list(harness.scratch.iterdir())
    harness.iac.close()
    harness.iac.close()
    assert list(harness.scratch.iterdir()) == []

"""Module steps on the runner: capabilities, expressions, the package cache, the action
contract (real processes) and the step glue."""
import hashlib
import io
import json
import os
import shutil
import stat
import sys
import tarfile
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

import capabilities  # noqa: E402
import masking  # noqa: E402
import module_contract  # noqa: E402
import module_auth  # noqa: E402
import module_expressions  # noqa: E402
import module_step  # noqa: E402
import step_plan  # noqa: E402
from module_manager import ModuleError, ModuleManager, PreparedModule  # noqa: E402

API = "https://bentra.example"
JOB = "11111111-1111-1111-1111-111111111111"

MANIFEST = """\
apiVersion: bentra/v1
kind: Module
metadata: {name: demo, description: Demo module.}
runtime: {language: bash}
defaults: {timeout_seconds: 30}
auth:
  required: false
  methods:
    - type: token
    - type: basic
    - type: custom
      name: warehouse_token
      fields:
        warehouse: {type: string, required: true}
        token: {type: string, secret: true, required: true}
actions:
  - name: grant
    description: Print what the auth file holds.
    entrypoint: actions/grant.sh
  - name: greet
    description: Say hello.
    entrypoint: actions/greet.sh
    inputs:
      type: object
      properties: {name: {type: string}}
      required: [name]
    outputs:
      type: object
      properties:
        greeting: {type: string}
        token: {type: string, x-bentra-secret: true}
      required: [greeting]
"""

# Prints every auth field (a careless module): masking decides what reaches the log.
GRANT = """\
sed -E 's/[{}"]//g; s/, /\\n/g' "$BENTRA_AUTH_FILE"; echo
printf '{"seen": "%s"}' "$(sed -E 's/.*"warehouse": *"([^"]*)".*/\\1/' "$BENTRA_AUTH_FILE")" > "$BENTRA_OUTPUT_FILE"
"""

# Bash only: the action's environment is an allowlist, so nothing else is sure to be usable.
GREET = """\
name=$(sed -E 's/.*"name": *"([^"]*)".*/\\1/' "$BENTRA_INPUT_FILE")
echo "greeting $name"
echo "warn" >&2
printf '{"greeting": "hello %s", "token": "issued-secret-value"}' "$name" > "$BENTRA_OUTPUT_FILE"
"""


def package(files: dict) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for path, text in sorted(files.items()):
            data = text.encode()
            info = tarfile.TarInfo(path)
            info.size, info.mode = len(data), 0o755 if path.endswith(".sh") else 0o644
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def lock_for(content: bytes, name="demo", version="1.0.0") -> dict:
    return {"id": "22222222-2222-2222-2222-222222222222", "name": name, "version": version,
            "sha256": hashlib.sha256(content).hexdigest(), "size": len(content)}


def response(status=200, body=b"", payload=None):
    resp = MagicMock(status_code=status)
    resp.json.return_value = payload if payload is not None else {}
    resp.iter_content.return_value = [body[i:i + 64] for i in range(0, len(body), 64)]
    resp.__enter__.return_value = resp
    return resp


class FakeBentra:
    """A session answering the module endpoints from one package."""

    def __init__(self, content: bytes, lock: dict):
        self.content, self.lock = content, lock
        self.info_status, self.info_error = 200, ""
        self.requests = []
        self.headers = {}

    def get(self, url, **kwargs):
        self.requests.append(url)
        if url.endswith("/archive/"):
            return response(body=self.content)
        if "/modules/" in url:
            if self.info_status != 200:
                return response(self.info_status, payload={"ok": False,
                                                            "error": self.info_error})
            return response(payload={"ok": True, "sha256": self.lock["sha256"],
                                     "size": self.lock["size"],
                                     "url": f"/api/v1/runner/runs/{JOB}/modules/x/archive/"})
        return response(404)


@pytest.fixture
def demo(tmp_path):
    content = package({"module.yaml": MANIFEST, "actions/greet.sh": GREET,
                       "actions/grant.sh": GRANT})
    lock = lock_for(content)
    bentra = FakeBentra(content, lock)
    manager = ModuleManager(API, bentra, cache_dir=str(tmp_path / "cache"))
    return bentra, manager, lock, tmp_path


@pytest.fixture(autouse=True)
def clean_masking():
    masking.clear_active()
    yield
    masking.clear_active()


# -- capabilities -------------------------------------------------------------------


def test_detects_platform_and_runtimes():
    found = capabilities.detect(refresh=True)
    assert found["module_contract"] == 1
    assert found["os"] in ("linux", "darwin", "windows")
    assert found["arch"] in ("amd64", "arm64")
    assert found["runtimes"]["python"] and found["runtimes"]["bash"]
    assert capabilities.executable_for("python", ">=3.9")
    assert capabilities.executable_for("python", ">=99") is None
    assert capabilities.executable_for("cobol") is None


@pytest.mark.parametrize("version,constraint,expected", [
    ("3.12.7", "3.12", True), ("3.12.7", "3.11", False), ("3.12.7", ">=3.11", True),
    ("3.10.1", ">=3.11", False), ("22.11.0", "22", True), ("22.11.0", ">=20", True),
    ("3.12.7", "3.12.7", True), ("3.12.7", "3.12.8", False), ("3.12.7", "~3.12", False),
])
def test_version_constraints(version, constraint, expected):
    assert capabilities.satisfies(version, constraint) is expected


# -- expressions --------------------------------------------------------------------

CONTEXT = {
    "steps": {"workspace": {"workspace_id": "ws-1", "meta": {"count": 3}}},
    "inputs": {"name": "demo", "replicas": 2},
    "vars": {"REGION": "eu-west-1"},
}


def test_expressions_keep_types_when_whole_and_stringify_when_embedded():
    resolved = module_expressions.resolve({
        "id": "${{ steps.workspace.outputs.workspace_id }}",
        "count": "${{ steps.workspace.outputs.meta.count }}",
        "replicas": "${{ inputs.replicas }}",
        "label": "${{ inputs.name }}-${{ vars.region }}-${{ inputs.replicas }}",
        "nested": [{"region": "${{ vars.REGION }}"}],
        "plain": "no expressions",
    }, CONTEXT)
    assert resolved == {
        "id": "ws-1", "count": 3, "replicas": 2, "label": "demo-eu-west-1-2",
        "nested": [{"region": "eu-west-1"}], "plain": "no expressions",
    }


@pytest.mark.parametrize("expression", [
    "${{ steps.missing.outputs.x }}", "${{ steps.workspace.outputs.nope }}",
    "${{ inputs.nope }}", "${{ secrets.TOKEN }}", "${{ inputs.name", "${{ env.HOME }}",
])
def test_unresolvable_expressions_fail(expression):
    with pytest.raises(module_expressions.ExpressionError):
        module_expressions.resolve({"value": expression}, CONTEXT)


@pytest.mark.parametrize("value", [
    "${{" * 87_000, "${{ a }} " + "${{ " * 65_000, "${{" + " " * 260_000,
    "${{ a } " * 32_000, "}}" * 130_000 + "${{",
])
def test_expressions_that_are_never_closed_are_refused_quickly(value):
    started = time.monotonic()
    with pytest.raises(module_expressions.ExpressionError, match="missing its closing") as refused:
        module_expressions.resolve(value, CONTEXT)
    assert time.monotonic() - started < 1
    assert len(str(refused.value)) < 400


def test_many_expressions_in_one_value_resolve_quickly():
    context = {"inputs": {"a": "x"}}
    started = time.monotonic()
    assert module_expressions.resolve(" ${{ inputs.a }}" * 16_000, context) == " x" * 16_000
    assert time.monotonic() - started < 1


# -- package manager ----------------------------------------------------------------


def test_downloads_verifies_and_extracts(demo):
    bentra, manager, lock, tmp_path = demo
    prepared = manager.prepare(JOB, lock, str(tmp_path / "job"))
    assert prepared.manifest["metadata"]["name"] == "demo"
    assert os.path.exists(os.path.join(prepared.package_dir, "actions/greet.sh"))
    assert prepared.command and prepared.command[0].endswith("bash")
    assert prepared.entrypoint(prepared.action("greet")).endswith("actions/greet.sh")


def test_cached_package_is_reused_but_bentra_is_still_asked(demo):
    bentra, manager, lock, tmp_path = demo
    manager.prepare(JOB, lock, str(tmp_path / "job1"))
    bentra.requests.clear()
    manager.prepare(JOB, lock, str(tmp_path / "job2"))
    assert [url.rsplit("/", 2)[-2] for url in bentra.requests] == [lock["id"]]


def test_revoked_version_stops_even_with_a_cached_package(demo):
    bentra, manager, lock, tmp_path = demo
    manager.prepare(JOB, lock, str(tmp_path / "job1"))
    bentra.info_status, bentra.info_error = 409, "demo 1.0.0 was revoked: leaked key."
    with pytest.raises(ModuleError, match="was revoked: leaked key"):
        manager.prepare(JOB, lock, str(tmp_path / "job2"))


def test_tampered_cache_is_downloaded_again(demo):
    bentra, manager, lock, tmp_path = demo
    manager.prepare(JOB, lock, str(tmp_path / "job1"))
    cached = tmp_path / "cache" / lock["sha256"] / "package.tar.gz"
    cached.write_bytes(b"tampered")
    bentra.requests.clear()
    manager.prepare(JOB, lock, str(tmp_path / "job2"))
    assert any(url.endswith("/archive/") for url in bentra.requests)
    assert hashlib.sha256(cached.read_bytes()).hexdigest() == lock["sha256"]


def test_wrong_bytes_are_refused(demo):
    bentra, manager, lock, tmp_path = demo
    bentra.content = bentra.content[:-1] + b"X"
    with pytest.raises(ModuleError, match="checksum"):
        manager.prepare(JOB, lock, str(tmp_path / "job"))
    assert not (tmp_path / "cache" / lock["sha256"] / "package.tar.gz").exists()


def test_digest_mismatch_with_bentra_is_refused(demo):
    bentra, manager, lock, tmp_path = demo
    with pytest.raises(ModuleError, match="digest"):
        manager.prepare(JOB, {**lock, "sha256": "0" * 64}, str(tmp_path / "job"))


def test_missing_runtime_names_what_is_needed_and_what_exists(tmp_path):
    manifest = MANIFEST.replace("{language: bash}", '{language: node, version: ">=99.0"}')
    content = package({"module.yaml": manifest, "actions/greet.sh": GREET})
    lock = lock_for(content)
    manager = ModuleManager(API, FakeBentra(content, lock), cache_dir=str(tmp_path / "c"))
    with pytest.raises(ModuleError) as caught:
        manager.prepare(JOB, lock, str(tmp_path / "job"))
    assert "needs node >=99.0" in str(caught.value)
    assert "This runner has python" in str(caught.value)


def test_binary_built_for_another_platform(tmp_path):
    manifest = MANIFEST.replace("{language: bash}",
                                "{language: binary, platforms: [plan9-mips]}")
    content = package({"module.yaml": manifest, "bin/plan9-mips/actions/greet.sh": "x"})
    lock = lock_for(content)
    manager = ModuleManager(API, FakeBentra(content, lock), cache_dir=str(tmp_path / "c"))
    with pytest.raises(ModuleError, match="built for plan9-mips"):
        manager.prepare(JOB, lock, str(tmp_path / "job"))


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed")
def test_python_dependencies_go_into_their_own_virtualenv(tmp_path):
    manifest = MANIFEST.replace(
        "{language: bash}", '{language: python, version: ">=3.9"}'
    ).replace("defaults:", "dependencies: {file: requirements.txt}\ndefaults:").replace(
        "actions/greet.sh", "actions/greet.py")
    script = ("import json, os, sys\n"
              "json.dump({'greeting': sys.prefix}, open(os.environ['BENTRA_OUTPUT_FILE'], 'w'))\n")
    content = package({"module.yaml": manifest, "actions/greet.py": script,
                       "requirements.txt": "# nothing to install\n"})
    lock = lock_for(content)
    bentra = FakeBentra(content, lock)
    manager = ModuleManager(API, bentra, cache_dir=str(tmp_path / "cache"))
    prepared = manager.prepare(JOB, lock, str(tmp_path / "job"))
    (root,) = (tmp_path / "cache" / "environments").glob("*/environment")
    env_dir = root / "venv"
    assert prepared.command == (str(env_dir / "bin" / "python"),)
    outcome = module_contract.run_action(
        prepared, prepared.action("greet"), {"name": "x"}, None, {}, 60, lambda *_: None)
    assert outcome.status == "success", outcome.error
    assert os.path.realpath(outcome.outputs["greeting"]) == os.path.realpath(env_dir)
    assert os.path.realpath(outcome.outputs["greeting"]) != os.path.realpath(sys.prefix)
    marker = root.parent / "metadata.json"
    stamp = marker.stat().st_mtime_ns
    manager.prepare(JOB, lock, str(tmp_path / "job2"))  # second job: no reinstall
    assert marker.stat().st_mtime_ns == stamp


# -- action contract ----------------------------------------------------------------


def prepared_module(tmp_path, script: str, manifest: str = MANIFEST) -> PreparedModule:
    import yaml

    package_dir = tmp_path / "pkg"
    (package_dir / "actions").mkdir(parents=True)
    (package_dir / "actions" / "greet.sh").write_text(script)
    return PreparedModule("demo", "1.0.0", "0" * 64, str(package_dir),
                          yaml.safe_load(manifest), ("bash",))


def run(module, inputs=None, auth=None, timeout=30, lines=None):
    collected = lines if lines is not None else []
    return module_contract.run_action(
        module, module.action("greet"), inputs or {"name": "ada"}, auth,
        {"run_id": "r1"}, timeout, lambda stream, text: collected.append((stream, text)))


def test_action_reads_inputs_and_writes_outputs(tmp_path):
    lines = []
    outcome = run(prepared_module(tmp_path, GREET), lines=lines)
    assert outcome.status == "success", outcome.error
    assert outcome.outputs == {"greeting": "hello ada", "token": "issued-secret-value"}
    assert ("stdout", "greeting ada") in lines and ("stderr", "warn") in lines


def test_environment_is_an_allowlist(tmp_path, monkeypatch):
    monkeypatch.setenv("BENTRA_RUNNER_TOKEN", "rnr_secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret")
    script = 'printf \'{"greeting": "%s"}\' "$(env | cut -d= -f1 | sort | tr "\\n" " ")" ' \
             '> "$BENTRA_OUTPUT_FILE"'
    outcome = run(prepared_module(tmp_path, script))
    assert outcome.status == "success", outcome.error
    names = set(outcome.outputs["greeting"].split())
    assert "BENTRA_RUNNER_TOKEN" not in names and "AWS_SECRET_ACCESS_KEY" not in names
    assert {"BENTRA_INPUT_FILE", "BENTRA_OUTPUT_FILE", "BENTRA_CONTEXT_FILE",
            "BENTRA_MODULE_DIR", "PATH", "HOME"} <= names
    assert "BENTRA_AUTH_FILE" not in names  # the step passed no auth


def test_auth_travels_only_in_a_private_file_that_is_removed(tmp_path):
    script = (
        # GNU stat first: on Linux `stat -f` succeeds and prints filesystem details.
        'stat -c %a "$BENTRA_AUTH_FILE" 2>/dev/null || stat -f %Lp "$BENTRA_AUTH_FILE"\n'
        'echo "path=$BENTRA_AUTH_FILE"\n'
        'env | grep -c auth-secret-value || true\n'
        'cat "$BENTRA_AUTH_FILE"; echo\n'
        'printf \'{"greeting": "ok"}\' > "$BENTRA_OUTPUT_FILE"\n'
    )
    lines = []
    outcome = run(prepared_module(tmp_path, script),
                  auth={"type": "token", "token": "auth-secret-value"}, lines=lines)
    assert outcome.status == "success", outcome.error
    printed = [text for _, text in lines]
    assert printed[0] == "600"
    assert printed[2] == "0"  # not in the environment
    assert json.loads(printed[3]) == {"type": "token", "token": "auth-secret-value"}
    path = printed[1].removeprefix("path=")
    assert not os.path.exists(path) and not os.path.exists(os.path.dirname(path))


def test_failure_reports_the_actions_own_error(tmp_path):
    script = ('printf \'{"error": {"code": "not_found", "message": "No such workspace"}}\' '
              '> "$BENTRA_OUTPUT_FILE"; exit 3')
    outcome = run(prepared_module(tmp_path, script))
    assert (outcome.status, outcome.exit_code) == ("failed", 3)
    assert outcome.error == "not_found: No such workspace"
    assert run(prepared_module(tmp_path / "b", "exit 2")).error == \
        "The action exited with code 2."


def test_outputs_must_be_a_valid_object(tmp_path):
    for script, expected in (
        ('echo "[1]" > "$BENTRA_OUTPUT_FILE"', "must hold a JSON object"),
        ('echo "{nope" > "$BENTRA_OUTPUT_FILE"', "not valid JSON"),
        ('echo "{}" > "$BENTRA_OUTPUT_FILE"', "'greeting' is a required property"),
        ('printf \'{"greeting": 5}\' > "$BENTRA_OUTPUT_FILE"', "Output greeting"),
    ):
        outcome = run(prepared_module(tmp_path / str(abs(hash(script))), script))
        assert outcome.status == "failed" and expected in outcome.error, outcome.error


def test_timeout_stops_the_whole_process_group(tmp_path):
    marker = tmp_path / "survived"
    script = f'(sleep 3; touch "{marker}") &\nsleep 30\n'
    started = time.time()
    outcome = run(prepared_module(tmp_path, script), timeout=1)
    assert outcome.status == "timeout"
    assert time.time() - started < 15
    time.sleep(3.5)
    assert not marker.exists()  # the background child was killed too


@pytest.mark.parametrize("ending", ["exit 0", "exit 1"])
def test_what_an_action_leaves_running_is_stopped(tmp_path, ending):
    marker = tmp_path / "survived"
    script = f'(sleep 2; touch "{marker}") >/dev/null 2>&1 &\n{ending}\n'
    outcome = run(prepared_module(tmp_path, script))
    assert outcome.exit_code == int(ending[-1])
    time.sleep(2.5)
    assert not marker.exists()


def test_input_validation():
    import yaml

    action = next(a for a in yaml.safe_load(MANIFEST)["actions"] if a["name"] == "greet")
    assert module_contract.validate_inputs(action, {"name": "ada"}) == ""
    assert "required" in module_contract.validate_inputs(action, {})
    assert "Input name" in module_contract.validate_inputs(action, {"name": 5})


# -- step glue ----------------------------------------------------------------------

STEP = {"id": "hello", "name": "Greet", "module": {
    "name": "demo", "version": "1.0.0", "action": "greet",
    "auth": {"type": "token", "token": "${{ vars.DEMO_TOKEN }}"},
    "inputs": {"name": "${{ inputs.who }}"}}}
VARIABLES = {"DEMO_TOKEN": "auth-secret-value"}


def test_plan_has_a_prepare_step_and_module_entries():
    plan = step_plan.build_step_plan(
        {"steps": [{"name": "Echo", "run": "echo hi"}, STEP]})
    assert [(s["name"], s["kind"]) for s in plan] == [
        ("Set up job", "setup"), ("Prepare modules", "dependency"),
        ("Echo", "workflow"), ("Greet", "module")]
    assert plan[3]["command"] == "demo@1.0.0 greet"
    assert plan[3]["module"] == {"name": "demo", "version": "1.0.0", "action": "greet"}
    assert step_plan.first_workflow_index(plan) == 2
    bash_only = step_plan.build_step_plan({"steps": [{"name": "Echo", "run": "echo"}]})
    assert [s["name"] for s in bash_only] == ["Set up job", "Echo"]


def test_steps_must_be_pinned_by_the_job():
    locks = [{"name": "demo", "version": "1.0.0"}]
    assert module_step.validate_steps([STEP], locks) == ""
    assert "not pinned" in module_step.validate_steps([STEP], [])
    assert "either module or run" in module_step.validate_steps([{**STEP, "run": "x"}], locks)
    broken = {"name": "x", "module": {"name": "demo", "version": "1.0.0"}}
    assert "module.action is required" in module_step.validate_steps([broken], locks)
    bad_auth = {**STEP, "module": {**STEP["module"], "auth": "token"}}
    assert "module.auth must be a mapping" in module_step.validate_steps([bad_auth], locks)


def test_timeout_precedence():
    action, manifest = {"timeout_seconds": 120}, {"defaults": {"timeout_seconds": 60}}
    assert module_step.step_timeout({"timeout_minutes": 1}, action, manifest, 300) == 60
    assert module_step.step_timeout({}, action, manifest, 300) == 120
    assert module_step.step_timeout({}, {}, manifest, 300) == 60
    assert module_step.step_timeout({}, {}, {}, 300) == 300
    assert module_step.step_timeout({"timeout_minutes": 60}, action, manifest, 300) == 300


def test_step_runs_masks_secrets_and_passes_outputs_on(demo):
    bentra, manager, lock, tmp_path = demo
    job = {"job_id": JOB, "run_id": "r1", "workflow_id": "w1", "modules": [lock]}
    steps = module_step.ModuleSteps(manager, job, str(tmp_path / "pkgs"))
    assert steps.prepare(lambda message: None) == ""
    lines = []
    result = steps.execute(STEP, 2, 60, {"who": "ada"}, VARIABLES,
                           lambda stream, text: lines.append((stream, text)))
    assert result["status"] == "success", result["stderr"]
    assert steps.outputs == {"hello": {"greeting": "hello ada",
                                       "token": "issued-secret-value"}}
    # The step's auth value and the output marked x-bentra-secret are now masked.
    assert masking.mask("auth-secret-value issued-secret-value", masking.active()) \
        == "*** ***"
    assert result["outputs"] == {"greeting": "hello ada", "token": "***"}
    assert not any("/connections/" in url for url in bentra.requests)  # nothing fetched

    follow_up = {"name": "Again", "module": {
        "name": "demo", "version": "1.0.0", "action": "greet",
        "inputs": {"name": "${{ steps.hello.outputs.greeting }}"}}}
    second = steps.execute(follow_up, 3, 60, {}, {}, lambda *_: None)
    assert second["outputs"]["greeting"] == "hello hello ada"


def test_step_failures_are_reported_not_raised(demo):
    bentra, manager, lock, tmp_path = demo
    job = {"job_id": JOB, "modules": [lock]}
    steps = module_step.ModuleSteps(manager, job, str(tmp_path / "pkgs"))
    steps.prepare(lambda message: None)
    missing_input = steps.execute(STEP, 2, 60, {}, VARIABLES, lambda *_: None)
    assert missing_input["status"] == "failed"
    assert "inputs.who" in missing_input["stderr"]
    no_auth = steps.execute(STEP, 2, 60, {"who": "ada"}, {}, lambda *_: None)
    assert no_auth["status"] == "failed"
    assert "auth: ${{ vars.DEMO_TOKEN }} has no value" in no_auth["stderr"]
    from_outputs = {**STEP, "module": {**STEP["module"], "auth": {
        "type": "token", "token": "${{ steps.hello.outputs.token }}"}}}
    assert "has no value" in steps.execute(from_outputs, 2, 60, {"who": "ada"}, {},
                                           lambda *_: None)["stderr"]
    unknown = {"name": "x", "module": {"name": "demo", "version": "1.0.0", "action": "nope"}}
    assert "has no action 'nope'" in steps.execute(unknown, 2, 60, {}, {},
                                                    lambda *_: None)["stderr"]


# -- auth masking -------------------------------------------------------------------

GRANT_STEP = {"id": "grant", "name": "Grant access", "module": {
    "name": "demo", "version": "1.0.0", "action": "grant",
    "auth": {"type": "warehouse_token", "warehouse": "wh-dev",
             "token": "${{ vars.WAREHOUSE_TOKEN }}"}}}
WAREHOUSE_SECRET = "warehouse-secret-value"


def test_secret_fields_follow_the_manifest():
    manifest = yaml.safe_load(MANIFEST)
    assert module_auth.secret_fields(manifest, "token") == {"token"}
    assert module_auth.secret_fields(manifest, "basic") == {"password"}
    assert module_auth.secret_fields(manifest, "warehouse_token") == {"token"}
    for builtin, expected in module_auth.BUILTIN_SECRET_FIELDS.items():
        declared = {"auth": {"methods": [{"type": builtin}]}}
        assert module_auth.secret_fields(declared, builtin) == expected
    # Not declared, or unreadable: None, and the step masks every value.
    assert module_auth.secret_fields(manifest, "api_key") is None
    assert module_auth.secret_fields({}, "token") is None
    assert module_auth.secret_fields({"auth": {"methods": "token"}}, "token") is None
    assert module_auth.secret_fields(
        {"auth": {"methods": [{"type": "custom", "name": "x", "fields": []}]}}, "x") is None
    assert module_auth.secret_fields(None, "token") is None


def test_only_secret_auth_fields_are_masked():
    manifest = yaml.safe_load(MANIFEST)
    basic = {"type": "basic", "username": "deploy-bot", "password": "${{ vars.PW }}"}
    module_step.resolve_auth(basic, {}, {"PW": "hunter2-secret"}, manifest)
    assert masking.active() == ("hunter2-secret",)
    assert masking.mask("deploy-bot hunter2-secret", masking.active()) == "deploy-bot ***"


def test_undeclared_auth_type_masks_every_value():
    module_step.resolve_auth({"type": "api_key", "key": "k-123456", "region": "eu-west"},
                             {}, {}, yaml.safe_load(MANIFEST))
    assert set(masking.active()) == {"k-123456", "eu-west"}


def test_auth_secret_masked_and_plain_values_kept_in_the_step(demo):
    bentra, manager, lock, tmp_path = demo
    steps = module_step.ModuleSteps(manager, {"job_id": JOB, "modules": [lock]},
                                    str(tmp_path / "pkgs"))
    assert steps.prepare(lambda message: None) == ""
    published = []
    result = steps.execute(GRANT_STEP, 2, 60, {}, {"WAREHOUSE_TOKEN": WAREHOUSE_SECRET},
                           lambda stream, text: published.append(
                               masking.mask(text, masking.active())))
    assert result["status"] == "success", result["stderr"]
    assert masking.active() == (WAREHOUSE_SECRET,)
    text = "\n".join(published)
    assert "warehouse: wh-dev" in text and "token: ***" in text
    assert WAREHOUSE_SECRET not in text
    assert result["outputs"] == {"seen": "wh-dev"}


def test_whole_job_masks_auth_secrets_in_every_later_step(harness):
    case, job, bentra = harness
    case.runner.secrets_client.variables = {**VARIABLES, "WAREHOUSE_TOKEN": WAREHOUSE_SECRET}
    case.workflow = {"steps": [GRANT_STEP, {"name": "Echo", "run": "echo"}]}
    echoed = {**case.executor.execute_step.return_value,
              "stdout": f"using {WAREHOUSE_SECRET} on wh-dev"}
    case.executor.execute_step.return_value = echoed
    # The real completion post (it masks); only the HTTP call is stubbed.
    from unittest.mock import MagicMock, patch

    from worker import WorkflowRunner

    case.runner.post_completion = MagicMock(side_effect=lambda job_id, result: (
        WorkflowRunner.post_completion(case.runner, job_id, result, sleep=lambda _s: None)))
    with patch.object(case.runner._session, "post") as post:
        post.return_value.status_code = 200
        assert case.run_job(job)["status"] == "success"
    posted = post.call_args.kwargs["json"]
    steps = {step["name"]: step for step in posted["steps"]}
    assert steps["Echo"]["stdout"] == "using *** on wh-dev"
    assert "warehouse: wh-dev" in steps["Grant access"]["stdout"]
    assert "token: ***" in steps["Grant access"]["stdout"]
    assert WAREHOUSE_SECRET not in json.dumps(posted)


def test_prepare_reports_why_a_module_cannot_run(demo):
    bentra, manager, lock, tmp_path = demo
    bentra.info_status, bentra.info_error = 409, "demo 1.0.0 was revoked."
    steps = module_step.ModuleSteps(manager, {"job_id": JOB, "modules": [lock]},
                                    str(tmp_path / "pkgs"))
    assert steps.prepare(lambda message: None) == "demo 1.0.0 was revoked."


def test_private_files_are_owner_only(tmp_path):
    path = tmp_path / "x.json"
    module_contract._write_private(str(path), {"a": 1})
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text()) == {"a": 1}


# -- worker integration -------------------------------------------------------------


@pytest.fixture
def harness(demo):
    from test_process_job_steps import ProcessJobHarness, _step_result
    from test_worker_workflow_path import _build_job

    bentra, manager, lock, tmp_path = demo
    case = ProcessJobHarness("run_job")
    case.setUp()
    case.runner._module_manager = manager
    case.runner.secrets_client.variables = dict(VARIABLES)
    case.executor.execute_step.return_value = _step_result("Echo")
    case.workflow = {"steps": [{"name": "Echo", "run": "echo hi"}, STEP]}
    job = {**_build_job(), "modules": [lock], "form_data": {"who": "ada"}}
    return case, job, bentra


def test_job_with_a_module_step_runs_end_to_end(harness):
    case, job, bentra = harness
    posted = case.run_job(job)
    assert posted["status"] == "success", posted["error"]
    plan = case.publisher.publish_plan.call_args.args[0]
    assert [(s["index"], s["name"], s["kind"]) for s in plan] == [
        (0, "Set up job", "setup"), (1, "Prepare modules", "dependency"),
        (2, "Echo", "workflow"), (3, "Greet", "module")]
    assert case.executor.execute_step.call_args.kwargs["step_index"] == 2
    ends = {event["index"]: event for event in case.events("step_end")}
    assert ends[1]["status"] == "success"
    assert ends[3]["status"] == "success"
    assert ends[3]["outputs"] == {"greeting": "hello ada", "token": "***"}
    starts = {event["index"]: event["kind"] for event in case.events("step_start")}
    assert starts[3] == "module"
    # Bash steps can read what module steps returned.
    assert case.executor.step_outputs == {
        "hello": {"greeting": "hello ada", "token": "issued-secret-value"}}
    assert [step["name"] for step in posted["steps"]] == ["Prepare modules", "Echo", "Greet"]
    assert case.runner._modules_dir and not os.path.exists(case.runner._modules_dir)


def test_revoked_module_fails_the_job_before_any_step(harness):
    case, job, bentra = harness
    bentra.info_status, bentra.info_error = 409, "demo 1.0.0 was revoked: leaked key."
    posted = case.run_job(job)
    assert posted["status"] == "failed"
    assert posted["error"] == "demo 1.0.0 was revoked: leaked key."
    assert posted["failed_step_index"] == 1
    case.executor.execute_step.assert_not_called()


def test_unpinned_module_step_is_rejected_at_plan_time(harness):
    case, job, _ = harness
    posted = case.run_job({**job, "modules": []})
    assert posted["status"] == "failed"
    assert "not pinned by this workflow version" in posted["error"]
    case.publisher.publish_plan.assert_not_called()


def test_failing_action_fails_the_run(harness):
    case, job, bentra = harness
    case.runner.secrets_client.variables = {}  # the step's auth variable is missing
    posted = case.run_job(job)
    assert posted["status"] == "failed"
    assert posted["failed_step_index"] == 3
    assert posted["error"] == "Step 'Greet' failed"

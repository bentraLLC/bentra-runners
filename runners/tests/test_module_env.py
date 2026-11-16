"""Module environments: built once with uv, fingerprinted, reused, and never holding the
credentials a build was given. Real uv and bash; no network (an empty requirements file
and an interpreter that is already installed)."""
import hashlib
import io
import json
import os
import shutil
import sys
import tarfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

import module_contract  # noqa: E402
import module_env  # noqa: E402
from module_env import BuildContext  # noqa: E402
from module_manager import ModuleError, ModuleManager  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed")

API = "https://bentra.example"
JOB = "11111111-1111-1111-1111-111111111111"
PYTHON = f"{sys.version_info.major}.{sys.version_info.minor}"

HEAD = """\
apiVersion: bentra/v1
kind: Module
version: 1.0.0
metadata: {name: demo, description: Demo module.}
"""
ACTIONS = """\
actions:
  - name: run
    description: Run.
    entrypoint: %s
"""
ACTION_PY = ("import json, os, shutil, sys\n"
             "json.dump({'prefix': sys.prefix, 'tool': shutil.which('demo-tool') or '',\n"
             "           'env': sorted(os.environ)},\n"
             "          open(os.environ['BENTRA_OUTPUT_FILE'], 'w'))\n")
# Counts its runs outside the environment and installs a tool into it.
SETUP = """\
echo run >> "$COUNTER"
printf '#!/bin/sh\\necho tool\\n' > "$BENTRA_ENV_DIR/bin/demo-tool"
chmod +x "$BENTRA_ENV_DIR/bin/demo-tool"
echo "setup ran with $(python --version)"
"""


def manifest(language="python", dependencies="{file: requirements.txt}", setup=SETUP,
             entrypoint="actions/run.py") -> str:
    version = f', version: "{PYTHON}"' if language == "python" else ""
    text = HEAD + f"runtime: {{language: {language}{version}}}\n"
    if dependencies:
        text += f"dependencies: {dependencies}\n"
    if setup:
        text += "setup: |\n" + "".join(f"  {line}\n" for line in setup.splitlines())
    return text + ACTIONS % entrypoint


def package(files: dict) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for path, text in sorted(files.items()):
            data = text.encode()
            info = tarfile.TarInfo(path)
            info.size, info.mode = len(data), 0o755 if path.endswith(".sh") else 0o644
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class Registry:
    """Bentra's module endpoints for any number of packages, by lock id."""

    def __init__(self):
        self.packages = {}
        self.headers = {}

    def add(self, files: dict, name="demo", version="1.0.0") -> dict:
        content = package(files)
        lock = {"id": hashlib.sha256(content).hexdigest()[:32], "name": name,
                "version": version, "sha256": hashlib.sha256(content).hexdigest(),
                "size": len(content)}
        self.packages[lock["id"]] = (content, lock)
        return lock

    def get(self, url, **kwargs):
        lock_id = url.rstrip("/").split("/modules/")[1].split("/")[0]
        content, lock = self.packages[lock_id]
        resp = MagicMock(status_code=200)
        resp.__enter__.return_value = resp
        if url.endswith("/archive/"):
            resp.iter_content.return_value = [content]
        else:
            resp.json.return_value = {
                "ok": True, "sha256": lock["sha256"], "size": lock["size"],
                "url": f"/api/v1/runner/runs/{JOB}/modules/{lock_id}/archive/"}
        return resp


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("UV_PYTHON_DOWNLOADS", "never")
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("COUNTER", str(tmp_path / "counter"))
    monkeypatch.setattr(module_env, "PASSTHROUGH_ENV", (*module_env.PASSTHROUGH_ENV, "COUNTER"))
    registry = Registry()
    manager = ModuleManager(API, registry, cache_dir=str(tmp_path / "cache"))
    return registry, manager, tmp_path


def files(**changes) -> dict:
    base = {"module.yaml": manifest(), "actions/run.py": ACTION_PY,
            "requirements.txt": "# nothing to install\n"}
    return {**base, **changes}


def prepare(manager, lock, tmp_path, job="job", log=None, build=None):
    return manager.prepare(JOB, lock, str(tmp_path / job), log=log or (lambda _m: None),
                           build=build)


def run(prepared):
    outcome = module_contract.run_action(
        prepared, prepared.action("run"), {}, None, {}, 60, lambda *_: None)
    assert outcome.status == "success", outcome.error
    return outcome.outputs


def setup_runs(tmp_path) -> int:
    counter = tmp_path / "counter"
    return len(counter.read_text().splitlines()) if counter.exists() else 0


def environments(tmp_path) -> list:
    return sorted((tmp_path / "cache" / "environments").glob("*/metadata.json"))


# -- lifecycle ----------------------------------------------------------------------

def test_first_use_builds_and_the_action_runs_in_it(setup):
    registry, manager, tmp_path = setup
    lines = []
    prepared = prepare(manager, registry.add(files()), tmp_path, log=lines.append)
    outputs = run(prepared)
    (metadata,) = environments(tmp_path)
    environment = metadata.parent / "environment"
    assert os.path.realpath(outputs["prefix"]) == os.path.realpath(environment / "venv")
    assert outputs["tool"] == str(environment / "bin" / "demo-tool")
    assert setup_runs(tmp_path) == 1
    assert any("building its environment" in line for line in lines)
    assert any(line.startswith("setup ran with Python") for line in lines)  # streamed


def test_setup_runs_once_and_later_jobs_reuse_the_environment(setup):
    registry, manager, tmp_path = setup
    lock = registry.add(files())
    prepare(manager, lock, tmp_path)
    (metadata,) = environments(tmp_path)
    stamp = metadata.stat().st_mtime_ns
    lines = []
    run(prepare(manager, lock, tmp_path, job="job2", log=lines.append))
    assert setup_runs(tmp_path) == 1
    assert metadata.stat().st_mtime_ns == stamp
    assert any("using its existing environment" in line for line in lines)


def test_each_version_has_its_own_environment(setup):
    registry, manager, tmp_path = setup
    one = prepare(manager, registry.add(files()), tmp_path)
    two = prepare(manager, registry.add(
        files(**{"requirements.txt": "# changed\n"}), version="1.1.0"), tmp_path, job="b")
    assert one.command != two.command
    assert len(environments(tmp_path)) == 2
    assert setup_runs(tmp_path) == 2


def test_a_new_cache_epoch_or_runner_version_rebuilds(setup, monkeypatch):
    registry, manager, tmp_path = setup
    lock = registry.add(files())
    prepare(manager, lock, tmp_path)
    monkeypatch.setenv("BENTRA_CACHE_EPOCH", "2")
    prepare(manager, lock, tmp_path, job="b")
    monkeypatch.setenv("RUNNER_VERSION", "9.9.9")
    prepare(manager, lock, tmp_path, job="c")
    assert setup_runs(tmp_path) == 3


def test_an_unfinished_environment_is_rebuilt(setup):
    registry, manager, tmp_path = setup
    lock = registry.add(files())
    prepare(manager, lock, tmp_path)
    (metadata,) = environments(tmp_path)
    metadata.write_text("{not json")
    run(prepare(manager, lock, tmp_path, job="b"))
    assert setup_runs(tmp_path) == 2
    assert json.loads(metadata.read_text())["key"] == metadata.parent.name


def test_a_failed_setup_fails_the_module_and_leaves_nothing(setup):
    registry, manager, tmp_path = setup
    broken = manifest(setup="echo about to fail\nexit 7\n")
    lines = []
    with pytest.raises(ModuleError, match=r"setup failed \(exit 7\)"):
        prepare(manager, registry.add(files(**{"module.yaml": broken})), tmp_path,
                log=lines.append)
    assert "about to fail" in lines
    assert environments(tmp_path) == []
    assert not list((tmp_path / "cache" / "environments").glob("*/environment"))


def test_a_failed_install_fails_the_module(setup):
    registry, manager, tmp_path = setup
    lock = registry.add(files(**{"requirements.txt": "no-such-package-for-bentra==1.0\n"}))
    with pytest.raises(ModuleError, match="installing dependencies failed"):
        prepare(manager, lock, tmp_path)
    assert environments(tmp_path) == []


def test_a_python_the_runner_does_not_have_is_left_to_uv(setup):
    registry, manager, tmp_path = setup
    wanted = manifest().replace(f'version: "{PYTHON}"', 'version: ">=99.0"')
    with pytest.raises(ModuleError, match="creating the Python environment failed"):
        prepare(manager, registry.add(files(**{"module.yaml": wanted})), tmp_path)


def test_bash_modules_get_setup_and_its_tools_on_path(setup):
    registry, manager, tmp_path = setup
    action = 'printf \'{"tool": "%s"}\' "$(demo-tool)" > "$BENTRA_OUTPUT_FILE"\n'
    lock = registry.add({
        "module.yaml": manifest("bash", dependencies="", entrypoint="actions/run.sh"),
        "actions/run.sh": action})
    assert run(prepare(manager, lock, tmp_path)) == {"tool": "tool"}


def test_a_module_that_installs_nothing_has_no_environment(setup):
    registry, manager, tmp_path = setup
    lock = registry.add({"module.yaml": manifest(dependencies="", setup=""),
                         "actions/run.py": ACTION_PY})
    prepared = prepare(manager, lock, tmp_path)
    assert prepared.path == ()
    assert not (tmp_path / "cache" / "environments").exists()


# -- variables and credentials ------------------------------------------------------

SEES = 'echo "index=${PACKAGE_INDEX:-unset} other=${OTHER_SECRET:-unset}"\n'


def test_only_declared_variables_reach_the_build_and_none_reach_the_action(setup):
    registry, manager, tmp_path = setup
    text = manifest(dependencies="{file: requirements.txt, env: [PACKAGE_INDEX, ABSENT]}",
                    setup=SEES)
    lines = []
    build = BuildContext(
        variables={"PACKAGE_INDEX": "https://packages.example/simple", "OTHER_SECRET": "nope"},
        secret_names=frozenset({"OTHER_SECRET"}), workflow_id="wf-1")
    prepared = prepare(manager, registry.add(files(**{"module.yaml": text})), tmp_path,
                       log=lines.append, build=build)
    assert "index=https://packages.example/simple other=unset" in lines
    assert any("not set on this workflow: ABSENT" in line for line in lines)
    assert "PACKAGE_INDEX" not in run(prepared)["env"]
    metadata = environments(tmp_path)[0].read_text()
    assert '"PACKAGE_INDEX"' in metadata and "packages.example" not in metadata


def test_an_environment_built_with_variables_belongs_to_one_workflow(setup):
    registry, manager, tmp_path = setup
    text = manifest(dependencies="{file: requirements.txt, env: [PACKAGE_INDEX]}")
    lock = registry.add(files(**{"module.yaml": text}))
    for job, workflow in (("a", "wf-1"), ("b", "wf-2"), ("c", "wf-1")):
        prepare(manager, lock, tmp_path, job=job, build=BuildContext(workflow_id=workflow))
    assert setup_runs(tmp_path) == 2
    shared = registry.add(files(), version="2.0.0")
    for job, workflow in (("d", "wf-1"), ("e", "wf-2")):
        prepare(manager, shared, tmp_path, job=job, build=BuildContext(workflow_id=workflow))
    assert setup_runs(tmp_path) == 3


@pytest.mark.parametrize("variables,secret_names,written", [
    ({"PACKAGE_TOKEN": "s3cr3t-token-value"}, {"PACKAGE_TOKEN"}, "$PACKAGE_TOKEN"),
    ({"PACKAGE_INDEX": "https://user:url-passw0rd@packages.example/simple"}, set(),
     "url-passw0rd"),
])
def test_a_credential_left_in_the_environment_is_refused(setup, variables, secret_names,
                                                         written):
    registry, manager, tmp_path = setup
    name = next(iter(variables))
    text = manifest(dependencies=f"{{file: requirements.txt, env: [{name}]}}",
                    setup=f'echo "token = {written}" > "$BENTRA_ENV_DIR/pip.conf"\n')
    build = BuildContext(variables=variables, secret_names=frozenset(secret_names),
                         workflow_id="wf-1")
    with pytest.raises(ModuleError) as caught:
        prepare(manager, registry.add(files(**{"module.yaml": text})), tmp_path, build=build)
    message = str(caught.value)
    assert "pip.conf" in message and "credential" in message
    assert all(value not in message for value in variables.values())
    assert environments(tmp_path) == []
    assert not list((tmp_path / "cache" / "environments").glob("*/environment"))


def test_credentials_in_the_build_home_and_temp_are_discarded(setup):
    registry, manager, tmp_path = setup
    text = manifest(
        dependencies="{file: requirements.txt, env: [PACKAGE_TOKEN]}",
        setup='echo "$PACKAGE_TOKEN" > "$HOME/.netrc"\necho "$PACKAGE_TOKEN" > "$TMPDIR/t"\n'
              'echo "home=$HOME" \n')
    lines = []
    build = BuildContext(variables={"PACKAGE_TOKEN": "s3cr3t-token-value"},
                         secret_names=frozenset({"PACKAGE_TOKEN"}), workflow_id="wf-1")
    prepare(manager, registry.add(files(**{"module.yaml": text})), tmp_path,
            log=lines.append, build=build)
    home = next(line for line in lines if line.startswith("home=")).split("=", 1)[1]
    assert not os.path.exists(os.path.dirname(home))
    assert len(environments(tmp_path)) == 1


def test_the_build_does_not_inherit_the_runner_environment(setup, monkeypatch):
    registry, manager, tmp_path = setup
    monkeypatch.setenv("BENTRA_RUNNER_TOKEN", "rnr_secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret")
    text = manifest(setup='echo "token=${BENTRA_RUNNER_TOKEN:-unset} '
                          'aws=${AWS_SECRET_ACCESS_KEY:-unset}"\n')
    lines = []
    prepare(manager, registry.add(files(**{"module.yaml": text})), tmp_path, log=lines.append)
    assert "token=unset aws=unset" in lines


# -- review hardening ---------------------------------------------------------------

def test_reserved_names_are_never_passed_to_the_build(setup):
    registry, manager, tmp_path = setup
    text = manifest(dependencies="{file: requirements.txt, env: [HOME, BENTRA_X, PACKAGE_INDEX]}",
                    setup='echo "home=$HOME x=${BENTRA_X:-unset}"\n')
    lines = []
    build = BuildContext(variables={"HOME": "/evil", "BENTRA_X": "y", "PACKAGE_INDEX": "z"},
                         workflow_id="wf-1")
    prepare(manager, registry.add(files(**{"module.yaml": text})), tmp_path,
            log=lines.append, build=build)
    assert not any(line.startswith("home=/evil") for line in lines)
    assert any(line.endswith("x=unset") for line in lines)
    assert any("reserved names): HOME, BENTRA_X" in line for line in lines)


@pytest.mark.parametrize("written", [
    "$(python -c \"import base64,os;print(base64.b64encode(os.environ['PACKAGE_TOKEN'].encode()).decode())\")",
    "$(python -c \"import urllib.parse,os;print(urllib.parse.quote(os.environ['PACKAGE_TOKEN'],safe=''))\")",
])
def test_encoded_credentials_are_found_too(setup, written):
    registry, manager, tmp_path = setup
    text = manifest(dependencies="{file: requirements.txt, env: [PACKAGE_TOKEN]}",
                    setup=f'echo "{written}" > "$BENTRA_ENV_DIR/npmrc"\n')
    build = BuildContext(variables={"PACKAGE_TOKEN": "s3cr3t/token+value"},
                         secret_names=frozenset({"PACKAGE_TOKEN"}), workflow_id="wf-1")
    with pytest.raises(ModuleError, match="credential"):
        prepare(manager, registry.add(files(**{"module.yaml": text})), tmp_path, build=build)


def test_a_file_that_cannot_be_read_fails_the_check(setup):
    registry, manager, tmp_path = setup
    text = manifest(dependencies="{file: requirements.txt, env: [PACKAGE_TOKEN]}",
                    setup='echo x > "$BENTRA_ENV_DIR/locked"\nchmod 000 "$BENTRA_ENV_DIR/locked"\n')
    build = BuildContext(variables={"PACKAGE_TOKEN": "s3cr3t-token-value"},
                         secret_names=frozenset({"PACKAGE_TOKEN"}), workflow_id="wf-1")
    with pytest.raises(ModuleError, match="could not be checked"):
        prepare(manager, registry.add(files(**{"module.yaml": text})), tmp_path, build=build)


def test_processes_a_setup_leaves_behind_are_stopped(setup):
    registry, manager, tmp_path = setup
    late = tmp_path / "late"
    text = manifest(setup=f'(sleep 2; echo late > "{late}") &\n')
    prepare(manager, registry.add(files(**{"module.yaml": text})), tmp_path)
    import time
    time.sleep(3)
    assert not late.exists()


def test_a_dependency_file_outside_the_package_is_refused(setup):
    registry, manager, tmp_path = setup
    text = manifest(dependencies="{file: ../../outside.txt}")
    with pytest.raises(ModuleError, match="not a file in the module"):
        prepare(manager, registry.add(files(**{"module.yaml": text})), tmp_path)


def test_build_variables_need_a_workflow(setup):
    registry, manager, tmp_path = setup
    text = manifest(dependencies="{file: requirements.txt, env: [PACKAGE_INDEX]}")
    with pytest.raises(ModuleError, match="names no workflow"):
        prepare(manager, registry.add(files(**{"module.yaml": text})), tmp_path,
                build=BuildContext())


# -- the sealed cache ---------------------------------------------------------------

def seal_as_the_keeper_would(tmp_path) -> Path:
    """Move the one built environment into a sealed directory and wipe the job's copy."""
    import sealing

    (metadata,) = environments(tmp_path)
    key = metadata.parent.name
    sealed = tmp_path / "sealed" / "environments"
    sealed.mkdir(parents=True)
    sealing.copy_tree(metadata.parent, sealed / key, 10 ** 9)
    (sealed / key / "sealed.json").write_text(json.dumps({"key": key, "bytes": 1,
                                                          "sealed_at": 1}))
    shutil.rmtree(tmp_path / "cache")
    os.chmod(sealed, 0o555)  # as the executor sees it: readable, not writable
    return sealed / key


def test_a_sealed_directory_this_process_can_write_is_not_trusted(setup):
    registry, _manager, tmp_path = setup
    planted = tmp_path / "sealed" / "environments"
    planted.mkdir(parents=True)
    manager = ModuleManager(API, registry, cache_dir=str(tmp_path / "cache"),
                            sealed_dir=tmp_path / "sealed")
    assert manager._sealed is None
    assert ModuleManager(API, registry, cache_dir=str(tmp_path / "cache"))._sealed is None


def test_a_sealed_environment_is_used_in_place_of_a_build(setup):
    registry, _manager, tmp_path = setup
    lock = registry.add(files())
    before = _manager.plan(JOB, lock, str(tmp_path / "p0"), BuildContext())
    assert before["needs_environment"] and not before["sealed"]
    prepare(_manager, lock, tmp_path)
    sealed = seal_as_the_keeper_would(tmp_path)
    manager = ModuleManager(API, registry, cache_dir=str(tmp_path / "cache"),
                            sealed_dir=tmp_path / "sealed")
    assert manager.plan(JOB, lock, str(tmp_path / "p1"), BuildContext()) == {
        **before, "sealed": True}
    lines = []
    outputs = run(prepare(manager, lock, tmp_path, job="next", log=lines.append))
    assert setup_runs(tmp_path) == 1
    assert any("using its cached environment" in line for line in lines)
    local = tmp_path / "cache" / "environments" / sealed.name
    assert local.is_symlink() and os.path.realpath(local) == os.path.realpath(sealed)
    assert outputs["tool"] == str(local / "environment" / "bin" / "demo-tool")
    assert len(manager._in_use) == 1  # held against eviction while the job runs


def test_plan_runs_no_module_code(setup):
    registry, manager, tmp_path = setup
    plan = manager.plan(JOB, registry.add(files()), str(tmp_path / "p"), BuildContext())
    assert plan["label"] == "demo 1.0.0" and len(plan["key"]) == 64
    assert setup_runs(tmp_path) == 0
    nothing = registry.add({"module.yaml": manifest(dependencies="", setup=""),
                            "actions/run.py": ACTION_PY}, version="2.0.0")
    assert manager.plan(JOB, nothing, str(tmp_path / "q"), BuildContext()) == {
        "label": "demo 2.0.0", "key": "", "needs_environment": False, "sealed": False}

"""Run one module action: the language-agnostic contract between Bentra and module code
(module_contract 1).

The action is one process. It reads its inputs, auth and context from JSON files named in
its environment and writes a JSON object of outputs. Credentials only ever travel in the
auth file ($BENTRA_AUTH_FILE: {"type": ..., <fields>}, mode 0600, deleted when the process
exits), filled from the calling step's ``module.auth``: never in argv, the environment or
the inputs. The environment is an allowlist, not the runner's own.

This does not sandbox the action. It runs as the runner's user with the runner's network.
"""
import json
import logging
import os
import resource
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field

from jsonschema import Draft202012Validator

from proc import kill_group, kill_leftovers

logger = logging.getLogger(__name__)

MAX_OUTPUT_BYTES = 1_048_576
MAX_FILE_BYTES = int(os.environ.get("BENTRA_MODULE_MAX_FILE_BYTES", 2 * 1024 ** 3))
# The only variables an action inherits from the runner.
PASSTHROUGH_ENV = (
    "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
    "CURL_CA_BUNDLE",
    # Interpreters installed outside the system paths need it to find their own libraries.
    "LD_LIBRARY_PATH",
)


@dataclass
class ActionResult:
    status: str  # success | failed | timeout
    exit_code: int | None = None
    outputs: dict = field(default_factory=dict)
    error: str = ""


def run_action(module, action: dict, inputs: dict, auth: dict | None, context: dict,
               timeout: float, on_line, step_outputs: dict | None = None) -> ActionResult:
    """Execute ``action`` of a prepared module. ``on_line(stream, text)`` gets each line the
    action prints. Never raises for a failing action; the result says what happened."""
    scratch = tempfile.mkdtemp(prefix="bentra_action_")
    try:
        paths = _write_files(scratch, inputs, auth, context, step_outputs or {})
        env = _environment(module, scratch, paths)
        command = [*module.command, module.entrypoint(action)]
        exit_code, timed_out = _run(command, scratch, env, timeout, on_line)
        if timed_out:
            return ActionResult("timeout", -1, error=f"The action ran longer than "
                                                     f"{int(timeout)} seconds and was stopped.")
        return _result(exit_code, paths["output"], action.get("outputs"))
    except OSError as exc:
        return ActionResult("failed", -1, error=f"The action could not be started: {exc}")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def validate_inputs(action: dict, inputs: dict) -> str:
    """"" when ``inputs`` satisfy the action's schema, else the first problem."""
    return _schema_problem(action.get("inputs"), inputs, "Input")


def secret_output_values(action: dict, outputs: dict) -> list:
    """Values of outputs the action's schema marks ``x-bentra-secret``."""
    properties = (action.get("outputs") or {}).get("properties") or {}
    return [
        outputs[name] for name, spec in properties.items()
        if isinstance(spec, dict) and spec.get("x-bentra-secret") and outputs.get(name)
    ]


def _write_files(scratch, inputs, auth, context, step_outputs) -> dict:
    os.makedirs(os.path.join(scratch, "tmp"), mode=0o700)
    paths = {
        "input": os.path.join(scratch, "input.json"),
        "output": os.path.join(scratch, "output.json"),
        "context": os.path.join(scratch, "context.json"),
        "steps": os.path.join(scratch, "step_outputs.json"),
    }
    _write_private(paths["input"], inputs)
    _write_private(paths["context"], context)
    _write_private(paths["steps"], step_outputs)
    if auth is not None:
        paths["auth"] = os.path.join(scratch, "auth.json")
        _write_private(paths["auth"], auth)
    return paths


def _write_private(path: str, value) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(value, handle)


def _environment(module, scratch: str, paths: dict) -> dict:
    env = {name: os.environ[name] for name in PASSTHROUGH_ENV if name in os.environ}
    env.update(module.env)
    if module.path:
        env["PATH"] = ":".join([*module.path, env.get("PATH", "")])
    env.update({
        "HOME": scratch,
        "TMPDIR": os.path.join(scratch, "tmp"),
        "BENTRA_INPUT_FILE": paths["input"],
        "BENTRA_OUTPUT_FILE": paths["output"],
        "BENTRA_CONTEXT_FILE": paths["context"],
        "BENTRA_STEP_OUTPUTS": paths["steps"],
        "BENTRA_MODULE_DIR": module.package_dir,
        "BENTRA_TEMP_DIR": os.path.join(scratch, "tmp"),
    })
    if "auth" in paths:
        env["BENTRA_AUTH_FILE"] = paths["auth"]
    return env


def _limits() -> None:
    """In the child, before exec: no core dumps (they would hold credentials), bounded files."""
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    try:
        resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_FILE_BYTES, MAX_FILE_BYTES))
    except (ValueError, OSError):
        pass


def _run(command, cwd, env, timeout, on_line) -> tuple[int, bool]:
    process = subprocess.Popen(
        command, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        errors="replace", start_new_session=True, preexec_fn=_limits,
    )
    readers = [
        threading.Thread(target=_pump, args=(pipe, stream, on_line), daemon=True)
        for pipe, stream in ((process.stdout, "stdout"), (process.stderr, "stderr"))
    ]
    for reader in readers:
        reader.start()
    timed_out = False
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_group(process)
    kill_leftovers(process)  # they still have the module's inputs and auth
    for reader in readers:
        reader.join(timeout=5)
    return process.returncode, timed_out


def _pump(pipe, stream: str, on_line) -> None:
    try:
        for line in pipe:
            on_line(stream, line.rstrip("\n"))
    except ValueError:  # the pipe was closed under us (timeout)
        pass
    finally:
        pipe.close()


def _result(exit_code: int, output_path: str, schema) -> ActionResult:
    outputs, problem = _read_outputs(output_path)
    if exit_code != 0:
        reported = outputs.get("error") if isinstance(outputs.get("error"), dict) else {}
        message = str(reported.get("message") or "").strip()
        code = str(reported.get("code") or "").strip()
        detail = f"{code}: {message}" if code and message else message or code
        return ActionResult("failed", exit_code,
                            error=detail or f"The action exited with code {exit_code}.")
    if problem:
        return ActionResult("failed", exit_code, error=problem)
    problem = _schema_problem(schema, outputs, "Output")
    if problem:
        return ActionResult("failed", exit_code, error=problem)
    return ActionResult("success", exit_code, outputs=outputs)


def _read_outputs(path: str) -> tuple[dict, str]:
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return {}, ""
    if os.path.getsize(path) > MAX_OUTPUT_BYTES:
        return {}, f"The action wrote more than {MAX_OUTPUT_BYTES // 1024} KB of outputs."
    try:
        with open(path, encoding="utf-8") as handle:
            outputs = json.load(handle)
    except (ValueError, OSError) as exc:
        return {}, f"The action's output file is not valid JSON: {exc}"
    if not isinstance(outputs, dict):
        return {}, "The action's output file must hold a JSON object."
    return outputs, ""


def _schema_problem(schema, value: dict, label: str) -> str:
    if not isinstance(schema, dict) or not schema:
        return ""
    error = next(iter(Draft202012Validator(schema).iter_errors(value)), None)
    if error is None:
        return ""
    where = ".".join(str(part) for part in error.absolute_path)
    return f"{label} {where}: {error.message}" if where else f"{label}s: {error.message}"

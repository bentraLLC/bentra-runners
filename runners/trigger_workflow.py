"""A step that starts another Bentra workflow: ``trigger_workflow``.

    - id: datasets
      name: Update group datasets
      trigger_workflow:
        workflow: 1b4e28ba-2fa1-11d2-883f-0016d3cca427
        inputs: {group_name: "${{ inputs.group }}"}
        wait: true                   # pause this run until the child finishes
        timeout_minutes: 60
        fail_on_child_failure: true
        auto_approve: false          # a form workflow's request is approved at once

Bentra creates the child (a run, or a request for a form workflow) and decides whether this
workflow may trigger it. With ``wait`` the run pauses like an approval and a runner picks it
up again once the child is done (``resume.kind == "child_run"``). Secret variables and
password answers are never passed to a child.
"""
import re
import uuid
from dataclasses import dataclass, field
from types import MappingProxyType

import masking
import module_expressions

STEP_KEY = "trigger_workflow"
KIND = "trigger_workflow"
CHECK_NAME = "Bentra workflow"
CHILD_RUN = "child_run"
CONFLICTING_KEYS = ("run", "module", "github_workflow_dispatch", "infrastructure", "approval",
                    "stack")
ALLOWED_KEYS = {"workflow", "inputs", "wait", "timeout_minutes", "fail_on_child_failure", "auto_approve"}
INPUT_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
MAX_INPUTS = 50
DEFAULT_TIMEOUT_MINUTES = 60
MAX_TIMEOUT_MINUTES = 1440
OUTPUT_KEYS = ("run_id", "request_id", "url", "status", "conclusion")
SECRET_REFUSED = "secret values can't be passed to another workflow"
GITHUB_CREDENTIALS = {"GITHUB_TOKEN", "GITHUB_APP_ID", "GITHUB_APP_INSTALLATION_ID",
                      "GITHUB_APP_PRIVATE_KEY"}


class TriggerError(ValueError):
    """The step can't send its request; the message is safe to show."""


@dataclass(frozen=True)
class TriggerConfig:
    workflow: str
    inputs: MappingProxyType = field(default_factory=lambda: MappingProxyType({}))
    wait: bool = False
    timeout_minutes: int = DEFAULT_TIMEOUT_MINUTES
    fail_on_child_failure: bool = True
    auto_approve: bool = False


def is_trigger_step(step) -> bool:
    return isinstance(step, dict) and STEP_KEY in step


def describe(step: dict) -> str:
    """Plan command, tolerant of an invalid block."""
    block = step.get(STEP_KEY)
    if not isinstance(block, dict):
        return "trigger workflow ?"
    text = f"trigger workflow {block.get('workflow', '?')}"
    return f"{text} (wait)" if block.get("wait") is True else text


def _is_uuid(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def _is_whole(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _inputs_problem(inputs) -> str:
    if not isinstance(inputs, dict):
        return "trigger_workflow.inputs must be a mapping of input name to value"
    if len(inputs) > MAX_INPUTS:
        return f"trigger_workflow.inputs can have at most {MAX_INPUTS} entries"
    for key, value in inputs.items():
        if not isinstance(key, str) or not INPUT_NAME.match(key):
            return (f"trigger_workflow.inputs: '{key}' is not a valid input name "
                    "(letters, digits and _, not starting with a digit)")
        if isinstance(value, bool) or isinstance(value, (str, int, float)):
            continue
        return f"trigger_workflow.inputs.{key} must be text, a number or true/false"
    return ""


def _options_problem(block: dict) -> str:
    for key in ("wait", "fail_on_child_failure", "auto_approve"):
        if key in block and not isinstance(block[key], bool):
            return f"trigger_workflow.{key} must be true or false"
    timeout = block.get("timeout_minutes", DEFAULT_TIMEOUT_MINUTES)
    if not _is_whole(timeout) or not 1 <= timeout <= MAX_TIMEOUT_MINUTES:
        return f"trigger_workflow.timeout_minutes must be a whole number from 1 to {MAX_TIMEOUT_MINUTES}"
    return ""


def _block_problem(step: dict) -> str:
    combined = [key for key in CONFLICTING_KEYS if key in step]
    if combined:
        return f"a trigger_workflow step can't also have {combined[0]}"
    block = step[STEP_KEY]
    if not isinstance(block, dict):
        return "trigger_workflow must be a mapping"
    unknown = sorted(set(block) - ALLOWED_KEYS)
    if unknown:
        return f"unknown trigger_workflow key '{unknown[0]}'"
    if not _is_uuid(block.get("workflow")):
        return "trigger_workflow.workflow must be the id (UUID) of a Bentra workflow"
    return _inputs_problem(block.get("inputs", {})) or _options_problem(block)


def parse_config(step: dict) -> tuple[TriggerConfig | None, str]:
    """(config, "") for a valid step, else (None, the problem)."""
    problem = _block_problem(step)
    if problem:
        return None, problem
    block = step[STEP_KEY]
    return TriggerConfig(
        workflow=block["workflow"],
        inputs=MappingProxyType(dict(block.get("inputs") or {})),
        wait=block.get("wait", False),
        timeout_minutes=block.get("timeout_minutes", DEFAULT_TIMEOUT_MINUTES),
        fail_on_child_failure=block.get("fail_on_child_failure", True),
        auto_approve=block.get("auto_approve", False),
    ), ""


def validate_steps(steps) -> str:
    """"" when every trigger_workflow step is valid, else the first problem."""
    for number, step in enumerate(steps, start=1):
        if not is_trigger_step(step):
            continue
        _config, problem = parse_config(step)
        if problem:
            return f"step {number} ({step.get('name') or 'unnamed'}): {problem}"
    return ""


def _reads_a_secret(text: str, secret_vars, secret_inputs) -> bool:
    for expression in module_expressions.EXPRESSION.findall(text):
        parts = expression.strip().split(".")
        if len(parts) < 2:
            continue
        if parts[0] == "vars" and parts[1].upper() in secret_vars:
            return True
        if parts[0] == "inputs" and parts[1] in secret_inputs:
            return True
    return False


def _resolve_one(key: str, value, context: dict, secret_vars, secret_inputs, secret_values):
    where = f"trigger_workflow.inputs.{key}"
    if isinstance(value, str) and _reads_a_secret(value, secret_vars, secret_inputs):
        raise TriggerError(f"{where}: {SECRET_REFUSED}")
    try:
        resolved = module_expressions.resolve(value, context)
    except module_expressions.ExpressionError as exc:
        raise TriggerError(f"{where}: {exc}") from None
    if not isinstance(resolved, (str, int, float)):  # bool is an int
        raise TriggerError(f"{where} must resolve to text, a number or true/false")
    text = str(resolved)
    if any(secret == text or (len(secret) >= masking.MIN_SECRET_LENGTH and secret in text)
           for secret in secret_values if secret):
        raise TriggerError(f"{where}: {SECRET_REFUSED}")
    return resolved


def resolve_inputs(config: TriggerConfig, context: dict, secret_vars, secret_inputs,
                   secret_values=()) -> dict:
    """The child's inputs with ``${{ }}`` filled in. Raises TriggerError when one reads a
    secret variable or password field, equals a known secret value, or can't be resolved."""
    # GitHub credentials count as secrets even when the variable isn't marked secret.
    upper_secret_vars = {str(name).upper() for name in secret_vars or ()} | GITHUB_CREDENTIALS
    known = set(secret_values or ())
    return {
        key: _resolve_one(key, value, context, upper_secret_vars, set(secret_inputs or ()), known)
        for key, value in config.inputs.items()
    }


def request_body(config: TriggerConfig, inputs: dict, step_index: int, step_position: int) -> dict:
    return {
        "step_index": step_index,
        "step_position": step_position,
        "workflow": config.workflow,
        "inputs": inputs,
        "wait": config.wait,
        "auto_approve": config.auto_approve,
    }


def _outputs(child: dict) -> dict:
    return {key: "" if child.get(key) is None else child.get(key) for key in OUTPUT_KEYS}


def accepted_outputs(child: dict) -> dict:
    """Outputs of a step that triggered without waiting: the child isn't finished."""
    return {**_outputs(child), "conclusion": ""}


def _workflow(child: dict) -> dict:
    workflow = child.get("workflow")
    return workflow if isinstance(workflow, dict) else {}


def trigger_check(child: dict) -> dict:
    workflow = _workflow(child)
    name = workflow.get("name") or "workflow"
    return {
        "name": CHECK_NAME,
        "status": "info",
        "message": f"Triggered {name}",
        "details": {
            "provider": "bentra",
            "kind": child.get("kind"),
            "run_id": child.get("run_id"),
            "request_id": child.get("request_id"),
            "url": child.get("url"),
            "workflow_id": workflow.get("id"),
            "workflow_name": workflow.get("name"),
        },
    }


def paused(step_index: int, step_name: str, child: dict, config: TriggerConfig) -> dict:
    return {"kind": CHILD_RUN, "step_index": step_index, "step_name": step_name,
            "child": child, "timeout_minutes": config.timeout_minutes}


def finished(config: TriggerConfig, child: dict) -> tuple[str, str, dict]:
    """(status, error, outputs) of a waiting step once Bentra reports its child finished."""
    outputs = _outputs(child)
    conclusion = outputs["conclusion"]
    if conclusion == "success" or not config.fail_on_child_failure:
        return "success", "", outputs
    return "failed", f"Child run {outputs['url']} finished {conclusion or 'unknown'}", outputs


def finished_check(child: dict, status: str) -> dict:
    conclusion = child.get("conclusion") or "unknown"
    if conclusion == "success":
        check_status = "passed"
    else:
        check_status = "failed" if status == "failed" else "warning"
    name = _workflow(child).get("name") or "Child run"
    return {
        "name": CHECK_NAME,
        "status": check_status,
        "message": f"{name} finished {conclusion}",
        "details": {"provider": "bentra", "run_id": child.get("run_id"),
                    "request_id": child.get("request_id"), "url": child.get("url"),
                    "conclusion": conclusion},
    }

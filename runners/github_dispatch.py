"""`github_workflow_dispatch` steps: parse and validate the step, build the GitHub inputs.

    - name: Deploy
      github_workflow_dispatch:
        repo: acme/platform
        workflow: deploy.yml
        ref: main
        inputs: bentra.form_payload      # or [environment, region]
        wait: true
        timeout_minutes: 60

Everything here runs at plan time, so a bad step fails the run before any step executes.
Password form fields (the job's ``secret_fields``) never leave the runner.
"""
import json
import re
from dataclasses import dataclass

from form_values import env_value

STEP_KEY = "github_workflow_dispatch"
FORM_PAYLOAD = "bentra.form_payload"
FORM_PAYLOAD_INPUT = "bentra_form_payload"
PAYLOAD_SCHEMA = 1
MAX_INPUTS = 25  # GitHub's workflow_dispatch input limit
# Reported limit on the dispatch's total input size; not yet confirmed in GitHub's docs.
MAX_INPUTS_CHARS = 65535
MAX_TIMEOUT_MINUTES = 360

ALLOWED_KEYS = {"repo", "workflow", "ref", "inputs", "wait", "timeout_minutes"}
REPO_PATTERN = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")
WORKFLOW_FILE_PATTERN = re.compile(r"^[A-Za-z0-9._-]+\.ya?ml$")

INPUTS_SHAPES = f"`{FORM_PAYLOAD}` or a list of form field ids"


@dataclass(frozen=True)
class DispatchConfig:
    repo: str
    workflow: str
    ref: str
    payload: bool = False
    fields: tuple = ()
    wait: bool = True
    timeout_minutes: int | None = None


def is_dispatch_step(step) -> bool:
    return isinstance(step, dict) and STEP_KEY in step


def describe(step: dict) -> str:
    """Display command for the step plan, tolerant of an invalid block."""
    block = step.get(STEP_KEY)
    if not isinstance(block, dict):
        return "github:"
    return f"github: {block.get('repo', '?')} {block.get('workflow', '?')}@{block.get('ref', '?')}"


def parse_config(step: dict) -> tuple[DispatchConfig | None, str | None]:
    """Validate the step's shape (no form data needed). Returns (config, error)."""
    name = step.get("name") or "Unnamed step"
    if "run" in step:
        return None, f"Step '{name}': use either `run` or `{STEP_KEY}`, not both"
    block = step.get(STEP_KEY)
    if not isinstance(block, dict):
        return None, f"Step '{name}': `{STEP_KEY}` must be a mapping"
    unknown = sorted(set(block) - ALLOWED_KEYS)
    if unknown:
        return None, f"Step '{name}': unknown `{STEP_KEY}` key(s): {', '.join(unknown)}"

    repo, workflow, ref = block.get("repo"), block.get("workflow"), block.get("ref")
    if not isinstance(repo, str) or not REPO_PATTERN.match(repo):
        return None, f"Step '{name}': `repo` must be owner/name, e.g. acme/platform"
    if isinstance(workflow, int) and not isinstance(workflow, bool) and workflow > 0:
        workflow = str(workflow)
    if not isinstance(workflow, str) or not (WORKFLOW_FILE_PATTERN.match(workflow) or workflow.isdigit()):
        return None, f"Step '{name}': `workflow` must be a workflow file name (deploy.yml) or numeric id"
    if not isinstance(ref, str) or not ref.strip():
        return None, f"Step '{name}': `ref` is required (a branch or tag)"

    wait = block.get("wait", True)
    if not isinstance(wait, bool):
        return None, f"Step '{name}': `wait` must be true or false"
    timeout = block.get("timeout_minutes")
    if timeout is not None and (
        isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= MAX_TIMEOUT_MINUTES
    ):
        return None, f"Step '{name}': `timeout_minutes` must be a whole number from 1 to {MAX_TIMEOUT_MINUTES}"

    payload, fields, error = _parse_inputs(name, block.get("inputs"))
    if error:
        return None, error
    return DispatchConfig(repo, workflow, ref.strip(), payload, fields, wait, timeout), None


def _parse_inputs(name: str, inputs) -> tuple[bool, tuple, str | None]:
    if inputs is None:
        return False, (), None
    if inputs == FORM_PAYLOAD:
        return True, (), None
    if isinstance(inputs, list):
        if not inputs:
            return False, (), f"Step '{name}': `inputs` list is empty; omit `inputs` to send none"
        if not all(isinstance(field, str) and field for field in inputs):
            return False, (), f"Step '{name}': `inputs` list must contain form field ids"
        if len(set(inputs)) != len(inputs):
            return False, (), f"Step '{name}': `inputs` lists a field more than once"
        if len(inputs) > MAX_INPUTS:
            return False, (), f"Step '{name}': GitHub accepts at most {MAX_INPUTS} inputs; use `{FORM_PAYLOAD}`"
        return False, tuple(inputs), None
    return False, (), f"Step '{name}': `inputs` must be {INPUTS_SHAPES}"


def check_fields(name: str, config: DispatchConfig, form_data: dict, secret_fields) -> str | None:
    """Named inputs: refuse password fields and values that can't be a GitHub input."""
    secret = set(secret_fields or ())
    for field in config.fields:
        if field in secret:
            return f"Step '{name}': `{field}` is a password field; password fields are never sent to GitHub"
        if isinstance(form_data.get(field), dict):
            return f"Step '{name}': `{field}` is an object; send it with `inputs: {FORM_PAYLOAD}`"
    return None


def validate_steps(steps, form_data: dict, secret_fields, has_connector: bool) -> str | None:
    """Plan-time check of every dispatch step. Returns the first error, or None."""
    for step in steps:
        if not is_dispatch_step(step):
            continue
        name = step.get("name") or "Unnamed step"
        config, error = parse_config(step)
        if error:
            return error
        if not has_connector:
            return f"Step '{name}': `{STEP_KEY}` requires a workflow with a GitHub connector"
        error = check_fields(name, config, form_data, secret_fields)
        if error:
            return error
    return None


def build_inputs(config: DispatchConfig, form_data: dict, secret_fields, context: dict) -> dict:
    """The `inputs` object of the dispatch request. Raises ValueError when it's too large."""
    secret = set(secret_fields or ())
    if config.payload:
        payload = {
            "schema": PAYLOAD_SCHEMA,
            "bentra": context,
            "form": {k: v for k, v in form_data.items() if k not in secret},
        }
        inputs = {FORM_PAYLOAD_INPUT: json.dumps(payload, separators=(",", ":"))}
    else:
        inputs = {
            field: env_value(form_data[field])
            for field in config.fields
            if field not in secret and form_data.get(field) is not None
        }
    size = sum(len(k) + len(v) for k, v in inputs.items())
    if size > MAX_INPUTS_CHARS:
        raise ValueError(f"GitHub inputs are {size} characters; the limit is {MAX_INPUTS_CHARS}")
    return inputs

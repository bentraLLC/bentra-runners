"""A step that creates a stack and waits for its first run: ``stack``.

    - id: network
      name: Create the network
      stack:
        name: "net-${{ inputs.env }}"
        source: {connector: main, repository: https://git.example.com/org/infra, ref: main}
        engine: opentofu
        engine_version: "1.8.5"
        variables: {cidr: "${{ inputs.cidr }}"}
        initial_run: {operation: apply, auto_apply: true}

Bentra validates the block when the version is published and reads everything but the
templated values (name, description, tags, variables holding ``${{ }}``) from the pinned
version. The runner fills those in and sends them; Bentra creates the stack and queues its
first run, and this run pauses until that run ends (``resume.kind == "child_run"``).
"""
import module_expressions

STEP_KEY = "stack"
KIND = "stack"
CHECK_NAME = "Bentra stack"
CHILD_RUN = "child_run"
CONFLICTING_KEYS = ("run", "module", "github_workflow_dispatch", "trigger_workflow",
                    "infrastructure", "approval")
DEFAULT_TIMEOUT_MINUTES = 60
MAX_TIMEOUT_MINUTES = 1440
OUTPUT_KEYS = ("run_id", "url", "conclusion")


class StackStepError(ValueError):
    """The step can't send its request; the message is safe to show."""


def is_stack_step(step) -> bool:
    return isinstance(step, dict) and STEP_KEY in step


def describe(step: dict) -> str:
    """Plan command, tolerant of an invalid block."""
    block = step.get(STEP_KEY)
    name = block.get("name") if isinstance(block, dict) else None
    return f"create stack {name if isinstance(name, str) and name else '?'}"


def _is_whole(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def parse_config(step: dict) -> tuple[dict | None, str]:
    """(block, "") for a step the runner can send, else (None, the problem). Bentra checks
    the rest when the version is published."""
    combined = [key for key in CONFLICTING_KEYS if key in step]
    if combined:
        return None, f"a stack step can't also have {combined[0]}"
    block = step[STEP_KEY]
    if not isinstance(block, dict):
        return None, "stack must be a mapping"
    timeout = block.get("timeout_minutes", DEFAULT_TIMEOUT_MINUTES)
    if not _is_whole(timeout) or not 1 <= timeout <= MAX_TIMEOUT_MINUTES:
        return None, f"stack.timeout_minutes must be a whole number from 1 to {MAX_TIMEOUT_MINUTES}"
    return block, ""


def validate_steps(steps) -> str:
    """"" when every stack step can be sent, else the first problem."""
    for number, step in enumerate(steps, start=1):
        if not is_stack_step(step):
            continue
        _block, problem = parse_config(step)
        if problem:
            return f"step {number} ({step.get('name') or 'unnamed'}): {problem}"
    return ""


def timeout_minutes(block: dict) -> int:
    return block.get("timeout_minutes", DEFAULT_TIMEOUT_MINUTES)


def _templated(value) -> bool:
    return isinstance(value, str) and "${{" in value


def _resolve(where: str, value, context: dict):
    try:
        return module_expressions.resolve(value, context)
    except module_expressions.ExpressionError as exc:
        raise StackStepError(f"stack.{where}: {exc}") from None


def render_values(block: dict, context: dict) -> dict:
    """Every templated value of the block with ``${{ }}`` filled in from the earlier steps'
    outputs and the run's inputs (``vars`` never: Bentra refuses them at publish). Tags go
    by position, so the whole list is sent with its literal tags unchanged. Raises
    StackStepError when one can't be resolved."""
    context = {"steps": context.get("steps") or {}, "inputs": context.get("inputs") or {}}
    values = {}
    for key in ("name", "description"):
        if _templated(block.get(key)):
            values[key] = module_expressions.text(_resolve(key, block[key], context))
    tags = block.get("tags")
    if isinstance(tags, list) and any(_templated(tag) for tag in tags):
        values["tags"] = [module_expressions.text(_resolve(f"tags[{i}]", tag, context))
                          if _templated(tag) else tag for i, tag in enumerate(tags)]
    variables = block.get("variables")
    if isinstance(variables, dict):
        filled = {key: _resolve(f"variables.{key}", value, context)
                  for key, value in variables.items() if _templated(value)}
        if filled:
            values["variables"] = filled
    return values


def request_body(values: dict, step_index: int, step_position: int) -> dict:
    return {"step_index": step_index, "step_position": step_position, "values": values}


def _stack(child: dict) -> dict:
    stack = child.get("stack")
    return stack if isinstance(stack, dict) else {}


def created_check(child: dict) -> dict:
    stack = _stack(child)
    return {
        "name": CHECK_NAME,
        "status": "info",
        "message": f"Created stack {stack.get('name') or ''}".rstrip(),
        "details": {"provider": "bentra", "stack_id": stack.get("id"),
                    "stack_name": stack.get("name"), "stack_url": stack.get("url"),
                    "run_id": child.get("run_id"), "url": child.get("url")},
    }


def paused(step_index: int, step_name: str, child: dict, block: dict) -> dict:
    return {"kind": CHILD_RUN, "step_index": step_index, "step_name": step_name,
            "child": child, "timeout_minutes": timeout_minutes(block)}


def outputs(child: dict) -> dict:
    stack = _stack(child)
    values = {key: "" if child.get(key) is None else child.get(key) for key in OUTPUT_KEYS}
    values["stack"] = {
        "id": stack.get("id") or "", "name": stack.get("name") or "",
        "status": stack.get("status") or "", "url": stack.get("url") or "",
        "outputs": stack.get("outputs") if isinstance(stack.get("outputs"), dict) else {},
    }
    return values


def finished(child: dict) -> tuple[str, str, dict]:
    """(status, error, outputs) once Bentra reports the stack's first run finished."""
    values = outputs(child)
    conclusion = values["conclusion"]
    if conclusion == "success":
        return "success", "", values
    where = values["url"] or values["stack"]["url"]
    return "failed", f"The stack's first run {where} finished {conclusion or 'unknown'}", values


def finished_check(child: dict, status: str) -> dict:
    conclusion = child.get("conclusion") or "unknown"
    stack = _stack(child)
    return {
        "name": CHECK_NAME,
        "status": "passed" if status == "success" else "failed",
        "message": f"Stack {stack.get('name') or ''} first run finished {conclusion}".replace("  ", " "),
        "details": {"provider": "bentra", "stack_id": stack.get("id"), "run_id": child.get("run_id"),
                    "url": child.get("url"), "conclusion": conclusion},
    }

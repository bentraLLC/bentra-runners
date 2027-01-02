"""A step that waits for a person: ``approval: true`` or ``approval: {message: ...}``.

    - name: Apply
      approval:
        message: "Apply ${{ steps.plan.outputs.changes }} changes to production?"
      run: terraform apply tfplan

When the runner reaches such a step (and its ``if:`` is true) it stops: it reports the run
as paused at that step and lets go of it. Bentra shows "Needs approval". Once someone
approves, the run is queued again and the job a runner then claims carries ``resume``: the
steps already done (their results and outputs), and the step to continue at. The workspace
is new, so files written before the pause are gone; outputs carry over.
"""
import module_expressions

STEP_KEY = "approval"
ALLOWED_KEYS = {"message"}
MAX_MESSAGE_CHARS = 1000


def needs_approval(step: dict) -> bool:
    value = step.get(STEP_KEY)
    return value is True or isinstance(value, dict)


def validate_steps(steps) -> str:
    """"" when every ``approval`` is true/false or a mapping with a message, else the problem."""
    for number, step in enumerate(steps, start=1):
        if STEP_KEY not in step:
            continue
        value = step[STEP_KEY]
        where = f"step {number} ({step.get('name') or 'unnamed'})"
        if isinstance(value, bool):
            continue
        if not isinstance(value, dict):
            return f"{where}: approval must be true, or a mapping with a message"
        unknown = sorted(set(value) - ALLOWED_KEYS)
        if unknown:
            return f"{where}: unknown approval key '{unknown[0]}'"
        message = value.get("message", "")
        if not isinstance(message, str) or len(message) > MAX_MESSAGE_CHARS:
            return f"{where}: approval.message must be text of at most {MAX_MESSAGE_CHARS} characters"
    return ""


def message(step: dict, context: dict) -> str:
    """The question shown to approvers, with ``${{ }}`` filled in. Raises
    module_expressions.ExpressionError when a reference has no value."""
    value = step.get(STEP_KEY)
    text = value.get("message", "") if isinstance(value, dict) else ""
    return str(module_expressions.resolve(text, context)) if text else ""


def restore(resume: dict) -> dict:
    """index -> {status, outputs, continue_on_error} of the steps done before the pause."""
    steps = resume.get("steps") if isinstance(resume, dict) else None
    return {
        entry["index"]: entry
        for entry in steps or []
        if isinstance(entry, dict) and isinstance(entry.get("index"), int)
    }

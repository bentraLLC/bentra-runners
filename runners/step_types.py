"""Steps written ``type:`` and ``with:``: another way to write a built-in step. They become that
step before the runner looks at the file. Bentra has the same table (workflows/step_types.py)
and checks the file when the version is published."""

TYPE, WITH = "type", "with"
STEP_TYPES = {"bentra.stack.create": "stack"}


def _problem(step: dict) -> str:
    kind = STEP_TYPES.get(step[TYPE]) if isinstance(step[TYPE], str) else None
    if kind is None:
        return f"unknown type '{step[TYPE]}': this runner knows {', '.join(STEP_TYPES)}"
    if kind in step:
        return f"a step has only one of type, {kind}"
    return "" if WITH in step else "type needs with"


def rewrite(steps: list) -> tuple[list, str]:
    """(the steps in their own form, "") or (the steps as they were, the first problem)."""
    rewritten = []
    for number, step in enumerate(steps, start=1):
        if not isinstance(step, dict) or TYPE not in step:
            rewritten.append(step)
            continue
        problem = _problem(step)
        if problem:
            return steps, f"step {number} ({step.get('name') or 'unnamed'}): {problem}"
        kind = STEP_TYPES[step[TYPE]]
        rewritten.append({kind if key == WITH else key: value
                          for key, value in step.items() if key != TYPE})
    return rewritten, ""

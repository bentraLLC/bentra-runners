"""Resolve ``${{ … }}`` in a module step's inputs.

    steps.<id>.outputs.<key>[.<key>…]   an earlier module step's output
    inputs.<field>                      a form field or job trigger variable
    vars.<NAME>                         a workflow or collection variable

A value that is exactly one expression keeps its JSON type; inside a longer string the
value becomes text. Bentra checks the shape when the workflow version is cut; a reference
that has no value at run time fails the step.
"""
import json
from typing import Iterator

OPEN, CLOSE = "${{", "}}"
QUOTED_CHARS = 200  # of a value, in an error message
_MISSING = object()


class ExpressionError(ValueError):
    pass


def expressions(text: str) -> Iterator[tuple[int, int, str]]:
    """(start, end, what is inside) of every closed expression, in one pass: a regular
    expression goes over the rest of the text again for each one that is never closed."""
    end = 0
    while (start := text.find(OPEN, end)) != -1:
        close = text.find(CLOSE, start + len(OPEN))
        if close == -1:
            return
        end = close + len(CLOSE)
        yield start, end, text[start + len(OPEN):close].strip()


def resolve(value, context: dict):
    """``value`` with every expression replaced, through dicts and lists."""
    if isinstance(value, dict):
        return {key: resolve(item, context) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve(item, context) for item in value]
    if not isinstance(value, str) or OPEN not in value:
        return value
    found = list(expressions(value))
    if value.count(OPEN) != len(found):
        raise ExpressionError(
            f"An expression in '{value[:QUOTED_CHARS]}' is missing its closing }}}}.")
    first_start, first_end, inside = found[0]
    if len(found) == 1 and not (value[:first_start] + value[first_end:]).strip():
        return _lookup(inside, context)
    parts, position = [], 0
    for start, end, inside in found:
        parts += [value[position:start], _text(_lookup(inside, context))]
        position = end
    return "".join([*parts, value[position:]])


def _lookup(expression: str, context: dict):
    parts = expression.split(".")
    root = parts[0]
    if root == "steps" and len(parts) >= 4 and parts[2] == "outputs":
        value = _dig(context.get("steps", {}).get(parts[1], _MISSING), parts[3:])
    elif root == "inputs" and len(parts) == 2:
        value = _dig(context.get("inputs", {}), parts[1:])
    elif root == "vars" and len(parts) == 2:
        # Variables reach a run under their upper-case environment name.
        value = _dig(context.get("vars", {}), [parts[1].upper()])
    else:
        raise ExpressionError(
            f"${{{{ {expression} }}}} is not a supported expression. Use "
            "steps.<id>.outputs.<name>, inputs.<field> or vars.<NAME>."
        )
    if value is _MISSING:
        raise ExpressionError(f"${{{{ {expression} }}}} has no value in this run.")
    return value


def _dig(value, keys):
    for key in keys:
        if not isinstance(value, dict) or key not in value:
            return _MISSING
        value = value[key]
    return value


def text(value) -> str:
    """How a value reads inside a longer string."""
    return _text(value)


def _text(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, separators=(",", ":"))
    return str(value)

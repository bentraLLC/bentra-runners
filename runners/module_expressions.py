"""Resolve ``${{ … }}`` in a module step's inputs.

    steps.<id>.outputs.<key>[.<key>…]   an earlier module step's output
    inputs.<field>                      a form field or job trigger variable
    vars.<NAME>                         a workflow or collection variable

A value that is exactly one expression keeps its JSON type; inside a longer string the
value becomes text. Bentra checks the shape when the workflow version is cut; a reference
that has no value at run time fails the step.
"""
import json
import re

EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)
WHOLE = re.compile(r"^\s*\$\{\{(.*?)\}\}\s*$", re.DOTALL)
_MISSING = object()


class ExpressionError(ValueError):
    pass


def resolve(value, context: dict):
    """``value`` with every expression replaced, through dicts and lists."""
    if isinstance(value, dict):
        return {key: resolve(item, context) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve(item, context) for item in value]
    if not isinstance(value, str) or "${{" not in value:
        return value
    whole = WHOLE.match(value)
    if whole and "${{" not in whole.group(1):
        return _lookup(whole.group(1).strip(), context)
    if value.count("${{") != len(EXPRESSION.findall(value)):
        raise ExpressionError(f"An expression in '{value}' is missing its closing }}}}.")
    return EXPRESSION.sub(lambda match: _text(_lookup(match.group(1).strip(), context)), value)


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

"""What a bash step wrote to ``$BENTRA_OUTPUT_FILE``.

Either one JSON object (what module actions write):

    tofu output -json > "$BENTRA_OUTPUT_FILE"

or ``name=value`` lines, one output per line:

    echo "exists=true" >> "$BENTRA_OUTPUT_FILE"

A line's value keeps its type when it reads as JSON (``true``, ``404``, ``"text"``,
``[1, 2]``) and is text otherwise. Later steps read outputs as
``steps.<id>.outputs.<name>``, so the step needs an ``id``.
"""
import json
import os
import re

MAX_OUTPUT_BYTES = 1024 * 1024
NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")


def read(path) -> tuple[dict, str]:
    """(outputs, "") or ({}, the problem)."""
    if not path or not os.path.exists(path) or os.path.getsize(path) == 0:
        return {}, ""
    if os.path.getsize(path) > MAX_OUTPUT_BYTES:
        return {}, f"The step wrote more than {MAX_OUTPUT_BYTES // 1024} KB of outputs."
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError) as exc:
        return {}, f"The step's output file could not be read: {exc}"
    return parse(text)


def parse(text: str) -> tuple[dict, str]:
    if text.lstrip().startswith("{"):
        try:
            outputs = json.loads(text)
        except ValueError as exc:
            return {}, f"The step's output file is not valid JSON: {exc}"
        if not isinstance(outputs, dict):
            return {}, "The step's output file must hold a JSON object."
        return outputs, ""
    outputs = {}
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        name, separator, value = line.partition("=")
        name = name.strip()
        if not separator or not NAME.match(name):
            return {}, (f"Line {number} of the step's output file is not name=value "
                        "(names use letters, digits, _ and -).")
        outputs[name] = _typed(value.strip())
    return outputs, ""


def _typed(value: str):
    try:
        return json.loads(value)
    except ValueError:
        return value

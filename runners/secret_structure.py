"""The strings and numbers inside a secret that is a JSON or HCL structure. A plan, an output or
a log shows them one by one, so masking the whole text is not enough.

A map's keys are no secrets, and neither are true, false and null. Every scan here is linear:
the text is the organization's own, and may be large.
"""
import json
import re

# A list, a map, a quoted string or a function call. Any other text is one value.
_EXPRESSION = re.compile(r'\s*(?:[\[{"]|\w+\()')
# The closing quote is optional so an unclosed string is read once, not again from each quote.
_QUOTED = re.compile(r'"((?:[^"\\\n]|\\[^\n])*+)("?)')
_KEY_FOLLOWED = re.compile(r"[ \t]*+(?::|=(?!=))")
_LITERALS = frozenset({"true", "false", "null"})


def leaves(text: str) -> list[str]:
    if not _EXPRESSION.match(text):
        return []
    try:
        document = json.loads(text, parse_int=str, parse_constant=lambda _: None)
    except (ValueError, RecursionError):
        found = _hcl_strings(text)
    else:
        found = _json_leaves(document)
    return [leaf for leaf in found if leaf not in _LITERALS]


def _json_leaves(document) -> list[str]:
    found, waiting = [], [document]
    while waiting:
        value = waiting.pop()
        if isinstance(value, dict):
            waiting.extend(value.values())
        elif isinstance(value, list):
            waiting.extend(value)
        elif isinstance(value, (str, float)):  # whole numbers come as text
            found.append(str(value))
    return found


def _hcl_strings(text: str) -> list[str]:
    found, end = [], 0
    for match in _QUOTED.finditer(text):
        before, end = text[end:match.start()].rstrip(" \t\r"), match.end()
        is_key = ((not before or before.endswith(("{", ",", "\n")))
                  and _KEY_FOLLOWED.match(text, end))
        if match[1] and match[2] and not is_key:
            found.append(_unquoted(match[1]))
    return found


def _unquoted(raw: str) -> str:
    try:
        value = json.loads(f'"{raw}"')
    except ValueError:
        value = raw
    return value.replace("$${", "${").replace("%%{", "%{")

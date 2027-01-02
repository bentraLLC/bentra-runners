"""How a typed form value becomes a string: step env vars and named GitHub inputs share this."""
import json

_SCALARS = (str, int, float, bool)


def _json_text(value) -> str:
    return json.dumps(value, separators=(',', ':'))


def env_value(value) -> str:
    if isinstance(value, list):
        if all(isinstance(v, _SCALARS) for v in value):
            # Multi-select / checkboxes → comma-joined string
            return ','.join(env_value(v) for v in value)  # booleans as true/false
        return _json_text(value)  # a list of lists or objects: its JSON
    if isinstance(value, dict):
        return _json_text(value)  # an object (JSON input, tags field): its JSON
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if value is None:
        return ''
    return str(value)

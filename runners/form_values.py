"""How a typed form value becomes a string: step env vars and named GitHub inputs share this."""


def env_value(value) -> str:
    if isinstance(value, list):
        # Multi-select / checkboxes → comma-joined string
        return ','.join(str(v) for v in value)
    if isinstance(value, dict):
        # Legacy format (pre-normalization) → extract true keys
        return ','.join(k for k, v in value.items() if v is True)
    if isinstance(value, bool):
        return 'true' if value else 'false'
    return str(value)

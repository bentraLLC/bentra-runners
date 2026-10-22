"""Replace a run's secret values in what the runner sends to Bentra (log lines, the
completion's steps[] and error). Bentra masks again when it stores them."""

MASK = "***"
# Masking very short values ("1", "on") would shred unrelated output.
MIN_SECRET_LENGTH = 4


def mask_values(secrets) -> tuple:
    """Longest first, each line of a multi-line secret too (output arrives line by line)."""
    pieces = {
        piece
        for value in secrets
        for piece in (value, *value.splitlines())
        if len(piece) >= MIN_SECRET_LENGTH
    }
    return tuple(sorted(pieces, key=len, reverse=True))


def mask(text, values: tuple):
    if not values or not isinstance(text, str):
        return text
    for value in values:
        if value in text:
            text = text.replace(value, MASK)
    return text


def mask_steps(steps: list, values: tuple) -> list:
    if not values:
        return steps
    return [
        {**step, **{k: mask(step[k], values) for k in ("stdout", "stderr", "error") if k in step}}
        if isinstance(step, dict) else step
        for step in steps
    ]

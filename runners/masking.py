"""Replace a run's secret values in what the runner sends to Bentra (log lines, the
completion's steps[] and error) and in its own console log. Bentra masks again when it
stores them.

The values of the job being run are process-wide (`set_active` / `clear_active`): the
console filter and the log publisher read the same set. Swapping the whole tuple is atomic,
so the stdout/stderr reader threads need no lock.
"""
import logging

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


_active: tuple = ()


def set_active(values) -> None:
    global _active
    _active = mask_values(values)


def add_active(values) -> None:
    """Mask more values for the current job (e.g. a clone token fetched before secrets)."""
    set_active((*_active, *values))


def clear_active() -> None:
    global _active
    _active = ()


def active() -> tuple:
    return _active


def mask_value(value, values: tuple):
    """`mask` through dicts and lists (structured audit fields)."""
    if isinstance(value, str):
        return mask(value, values)
    if isinstance(value, dict):
        return {k: mask_value(v, values) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [mask_value(v, values) for v in value]
    return value


class MaskingFilter(logging.Filter):
    """Masks the active secret values in every record a handler emits, tracebacks included.
    Attach it to handlers, not loggers: logger filters skip records from child loggers."""

    def filter(self, record: logging.LogRecord) -> bool:
        values = _active
        if not values:
            return True
        record.msg = mask(record.getMessage(), values)
        record.args = ()
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = mask(record.exc_text, values)
        if record.stack_info:
            record.stack_info = mask(record.stack_info, values)
        return True


def install_console_masking() -> None:
    root = logging.getLogger()
    for handler in root.handlers:
        if not any(isinstance(f, MaskingFilter) for f in handler.filters):
            handler.addFilter(MaskingFilter())

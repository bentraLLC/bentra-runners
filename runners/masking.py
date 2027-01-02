"""Replace a run's secret values in what the runner sends to Bentra (log lines, the
completion's steps[] and error) and in its own console log. Bentra masks again when it
stores them.

The values of the job being run are process-wide (`set_active` / `clear_active`): the
console filter and the log publisher read the same set. Swapping the whole tuple is atomic,
so the stdout/stderr reader threads need no lock.
"""
import base64
import json
import logging
import re
from urllib.parse import quote

from secret_structure import leaves

MASK = "***"
# Masking very short values ("1", "on") would shred unrelated output.
MIN_SECRET_LENGTH = 4


def _secret_text(value) -> str:
    return json.dumps(value) if isinstance(value, (dict, list)) else str(value)


def _pieces(texts) -> tuple:
    """Longest first, each line of a multi-line text too (output arrives line by line)."""
    pieces = {piece for text in texts for piece in (text, *text.splitlines())
              if len(piece) >= MIN_SECRET_LENGTH}
    return tuple(sorted(pieces, key=len, reverse=True))


def mask_values(secrets) -> tuple:
    """What to look for: every secret, and the strings and numbers inside one that is a JSON
    or HCL structure (tests/masking_vectors.json, shared with Bentra)."""
    texts = [_secret_text(value) for value in secrets if value is not None]
    return _pieces([*texts, *(leaf for text in texts for leaf in leaves(text))])


# The credential script steps call Bentra with (runtime_credential.py), known by its form: a step
# may print one that has been replaced since.
CREDENTIAL_PREFIX = "bwi_"
_CREDENTIAL = re.compile(r"bwi_[0-9a-f]{32}\.[0-9]+(?:\.[0-9a-f]*)?")
_CREDENTIAL_LENGTH = 128  # a little over the longest


def mask(text, values: tuple):
    if not isinstance(text, str):
        return text
    if CREDENTIAL_PREFIX in text:
        text = _CREDENTIAL.sub(MASK, text)
    for value in values:
        if value in text:
            text = text.replace(value, MASK)
    return text


def split_for_masking(text: str, values: tuple) -> tuple:
    """(what can be sent now, what must wait for more text). For output that arrives in
    pieces with no line end between them: a secret cut in two by the end of a piece would
    be masked in neither half, so the end of ``text`` that could be the start of a secret
    is held back, and a whole secret is never split."""
    credential = text.rfind(CREDENTIAL_PREFIX, max(0, len(text) - _CREDENTIAL_LENGTH))
    if not values:
        return (text, "") if credential == -1 else (text[:credential], text[credential:])
    cut = max(0, len(text) - (len(values[0]) - 1))  # values are longest first
    if credential != -1:
        cut = min(cut, credential)
    moved = True
    while moved:
        moved = False
        for value in values:
            start = text.rfind(value, max(0, cut - len(value) + 1), cut + len(value) - 1)
            if start != -1 and start < cut < start + len(value):
                cut, moved = start, True
    return text[:cut], text[cut:]


def mask_steps(steps: list, values: tuple) -> list:
    return [
        {**step,
         **{k: mask(step[k], values) for k in ("stdout", "stderr", "error") if k in step},
         # Check messages and details carry whatever the step printed.
         **{k: mask_value(step[k], values) for k in ("checks",) if k in step}}
        if isinstance(step, dict) else step
        for step in steps
    ]


_active: tuple = ()
_whole: tuple = ()


def _merged(first: tuple, second: tuple) -> tuple:
    return tuple(sorted({*first, *second}, key=len, reverse=True))


def set_active(values) -> None:
    clear_active()
    add_active(values)


def add_active(values) -> None:
    """Mask more values for the current job (e.g. a clone token fetched before secrets)."""
    global _active, _whole
    values = [value for value in values if value is not None]
    _whole = _merged(_whole, _pieces(_secret_text(value) for value in values))
    _active = _merged(_active, mask_values(values))


def clear_active() -> None:
    global _active, _whole
    _active = _whole = ()


def active() -> tuple:
    return _active


def whole() -> tuple:
    """The secrets themselves, without what is inside a structure: a region in a secret JSON
    document is masked, but isn't a reason to refuse a value."""
    return _whole


def mask_value(value, values: tuple):
    """`mask` through dicts and lists. A number that is a secret becomes the mask too."""
    if isinstance(value, str):
        return mask(value, values)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return MASK if str(value) in values else value
    if isinstance(value, dict):
        return {k: mask_value(v, values) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [mask_value(v, values) for v in value]
    return value


def with_encoded(secrets: tuple) -> tuple:
    """The secrets, and how each reads inside a value built from it: a JSON string as the
    engine writes it (jsonencode escapes &, < and >), base64, URL encoding."""
    found = set(secrets)
    for secret in secrets:
        in_json = json.dumps(secret, ensure_ascii=False)[1:-1]
        escaped = (in_json.replace("&", "\\u0026").replace("<", "\\u003c")
                   .replace(">", "\\u003e"))
        found |= {in_json, escaped, base64.b64encode(secret.encode()).decode(),
                  quote(secret, safe="")}
    return tuple(sorted(found, key=len, reverse=True))


def mask_fields(entry: dict, names, values: tuple) -> dict:
    """``entry`` with only the fields ``names`` masked: the others are the runner's own words,
    such as a resource's type or a plan's actions."""
    return {key: mask_value(value, values) if key in names else value
            for key, value in entry.items()}


class MaskingFilter(logging.Filter):
    """Masks the active secret values in every record a handler emits, tracebacks included.
    Attach it to handlers, not loggers: logger filters skip records from child loggers."""

    def filter(self, record: logging.LogRecord) -> bool:
        values = _active
        if not values and CREDENTIAL_PREFIX not in record.getMessage():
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

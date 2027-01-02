"""Check-line protocol: a workflow step reports a check (annotation) to Bentra by
printing a line of the form

    ::bentra-check status=passed,name=Health check,url=https://x::The app is healthy.

Attributes are comma-separated ``key=value`` pairs; ``status`` is required and
must be one of ``passed``, ``failed``, ``warning`` or ``info``. Any other key
lands in ``details``. Escape a literal comma as ``%2C`` and ``::`` as ``%3A%3A``
inside a value. The text after the closing ``::`` is the message.
"""
from dataclasses import dataclass, field

CHECK_PREFIX = "::bentra-check "
CHECK_SEPARATOR = "::"
CHECK_STATUSES = frozenset({"passed", "failed", "warning", "info"})
DEFAULT_CHECK_NAME = "Check"

_UNESCAPES = (("%3A%3A", "::"), ("%2C", ","))


@dataclass(frozen=True)
class Check:
    name: str
    status: str
    message: str = ""
    details: dict = field(default_factory=dict)

    def to_payload(self) -> dict:
        return {
            "name": self.name,
            "status": self.status,
            "message": self.message,
            "details": dict(self.details),
        }


def parse_check_line(line: str) -> Check | None:
    """Return a ``Check`` if ``line`` is a well-formed check line, else ``None``."""
    stripped = line.lstrip()
    if not stripped.startswith(CHECK_PREFIX):
        return None
    body = stripped[len(CHECK_PREFIX):]
    attrs_text, sep, message = body.partition(CHECK_SEPARATOR)
    if not sep:
        return None
    attrs = _parse_attrs(attrs_text)
    status = attrs.pop("status", None)
    if status not in CHECK_STATUSES:
        return None
    name = attrs.pop("name", "") or DEFAULT_CHECK_NAME
    return Check(name=name, status=status, message=message.strip(), details=attrs)


def _parse_attrs(text: str) -> dict:
    attrs = {}
    for pair in text.split(","):
        key, eq, value = pair.partition("=")
        key = key.strip()
        if not eq or not key:
            continue
        attrs[key] = _unescape(value.strip())
    return attrs


def _unescape(value: str) -> str:
    for token, replacement in _UNESCAPES:
        value = value.replace(token, replacement)
    return value

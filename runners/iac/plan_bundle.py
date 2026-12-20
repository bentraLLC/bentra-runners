"""The saved plan Bentra keeps between a plan step and the apply that follows approval.

The bundle is a .tar.gz of ``plan.tfplan`` and, when the configuration has one,
``.terraform.lock.hcl`` (so the apply's init picks the same providers). A plan file holds
every value the plan read, secrets included: it is never logged, and for a Stack on a
customer backend (``plan_encryption: runner``) it leaves the runner only as AES-256-GCM
ciphertext under RUNNER_PLAN_KEY, with the 12-byte nonce in front.

The summary is counts and, per resource, address, type, name and actions. No values.
"""
import base64
import binascii
import hashlib
import io
import json
import os
import tarfile
from dataclasses import dataclass
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .errors import IacError

PLAN_FILE = "plan.tfplan"
LOCK_FILE = ".terraform.lock.hcl"
MEMBERS = (PLAN_FILE, LOCK_FILE)
MAX_BUNDLE_BYTES = 50 * 1024 * 1024
MAX_CHANGES = 5000
PLAN_KEY_ENV = "RUNNER_PLAN_KEY"
ENCRYPTION_BENTRA = "bentra"
ENCRYPTION_RUNNER = "runner"
NONCE_BYTES = 12
KEY_BYTES = 32
_QUIET_ACTIONS = (["no-op"], ["read"])


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build(directory) -> bytes:
    """The bundle of the plan in ``directory``."""
    root = Path(directory)
    if not (root / PLAN_FILE).is_file():
        raise IacError("The engine wrote no plan file.")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
        for name in MEMBERS:
            path = root / name
            if not path.is_file() or path.is_symlink():
                continue
            data = path.read_bytes()
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o600
            bundle.addfile(info, io.BytesIO(data))
    data = buffer.getvalue()
    if len(data) > MAX_BUNDLE_BYTES:
        raise IacError(
            f"The plan is larger than {MAX_BUNDLE_BYTES // (1024 * 1024)} MB and can't be "
            "kept for the apply.")
    return data


def restore(data: bytes, directory) -> None:
    """Write the bundle's plan (and lock file) into ``directory``. Only those two names, as
    regular files, are ever written."""
    root = Path(directory)
    found = set()
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as bundle:
            for member in bundle:
                if member.name not in MEMBERS or not member.isreg():
                    raise IacError("The saved plan holds a file this runner does not expect.")
                if member.size > 4 * MAX_BUNDLE_BYTES:
                    raise IacError("The saved plan is too large.")
                _write_private(root / member.name, bundle.extractfile(member).read())
                found.add(member.name)
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise IacError("The saved plan could not be read.") from exc
    if PLAN_FILE not in found:
        raise IacError("The saved plan holds no plan file.")


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def plan_key(environ=os.environ) -> bytes:
    """RUNNER_PLAN_KEY: base64 of 32 bytes. The message never shows the value."""
    raw = environ.get(PLAN_KEY_ENV, "").strip()
    if not raw:
        raise IacError(
            f"This Stack keeps its state in your own backend, so the runner encrypts saved "
            f"plans itself: set {PLAN_KEY_ENV} (base64 of 32 random bytes) on the runner "
            "pool.")
    try:
        key = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        key = b""
    if len(key) != KEY_BYTES:
        raise IacError(f"{PLAN_KEY_ENV} must be base64 of exactly {KEY_BYTES} bytes.")
    return key


def _mode(stack: dict) -> str:
    mode = stack.get("plan_encryption") or ENCRYPTION_BENTRA
    if mode not in (ENCRYPTION_BENTRA, ENCRYPTION_RUNNER):
        raise IacError(f"This runner does not know plan encryption '{mode}'.")
    return mode


def check_ready(stack: dict, environ=os.environ) -> None:
    """Raise IacError now when a plan made for this Stack could not be sealed later."""
    if _mode(stack) == ENCRYPTION_RUNNER:
        plan_key(environ)


def seal(bundle: bytes, stack: dict, environ=os.environ) -> bytes:
    """What is uploaded: the bundle, or its ciphertext when the runner encrypts."""
    if _mode(stack) == ENCRYPTION_BENTRA:
        return bundle
    nonce = os.urandom(NONCE_BYTES)
    return nonce + AESGCM(plan_key(environ)).encrypt(nonce, bundle, None)


def unseal(body: bytes, stack: dict, environ=os.environ) -> bytes:
    """The bundle from what was downloaded."""
    if _mode(stack) == ENCRYPTION_BENTRA:
        return body
    key = plan_key(environ)
    if len(body) <= NONCE_BYTES:
        raise IacError("The saved plan is not something this runner encrypted.")
    try:
        return AESGCM(key).decrypt(body[:NONCE_BYTES], body[NONCE_BYTES:], None)
    except InvalidTag as exc:
        raise IacError(
            f"The saved plan can't be decrypted with this runner's {PLAN_KEY_ENV}: it was "
            "encrypted with another key, or changed.") from exc


@dataclass(frozen=True)
class Summary:
    add: int
    change: int
    destroy: int
    replace: int
    has_changes: bool
    changes: tuple       # ({"address", "type", "name", "actions"}, ...)
    truncated: bool = False

    def counts(self) -> dict:
        return {"add": self.add, "change": self.change, "destroy": self.destroy,
                "replace": self.replace}


def _entries(plan: dict, key: str) -> list:
    """Resource entries of the plan JSON that change something."""
    return [entry for entry in plan.get(key) or []
            if isinstance(entry, dict) and _actions(entry)
            and _actions(entry) not in _QUIET_ACTIONS]


def _actions(entry: dict) -> list:
    actions = (entry.get("change") or {}).get("actions")
    return [str(action) for action in actions] if isinstance(actions, list) else []


def _counter(actions: list) -> str:
    if "create" in actions and "delete" in actions:
        return "replace"
    return {"create": "add", "update": "change", "delete": "destroy"}.get(
        actions[0] if len(actions) == 1 else "", "")


def summarize(plan, refresh_only: bool = False) -> Summary:
    """Counts and the changed resources from ``<engine> show -json plan.tfplan``. A
    refresh-only plan changes no resource: what it found different is its drift."""
    if not isinstance(plan, dict):
        raise IacError("The engine's description of the plan could not be read.")
    entries = _entries(plan, "resource_changes")
    counts = {"add": 0, "change": 0, "destroy": 0, "replace": 0}
    for entry in entries:
        name = _counter(_actions(entry))
        if name:
            counts[name] += 1
    if refresh_only:
        entries = entries + _entries(plan, "resource_drift")
    outputs_change = any(
        isinstance(change, dict) and change.get("actions") not in (None, *_QUIET_ACTIONS)
        for change in (plan.get("output_changes") or {}).values())
    changes = tuple(
        {"address": str(entry.get("address") or ""), "type": str(entry.get("type") or ""),
         "name": str(entry.get("name") or ""), "actions": _actions(entry)}
        for entry in entries[:MAX_CHANGES])
    return Summary(**counts, has_changes=bool(entries) or outputs_change, changes=changes,
                   truncated=len(entries) > MAX_CHANGES)


def summary_header(summary: Summary, destroy_plan: bool, refresh_only: bool,
                   base_serial, base_lineage) -> str:
    """X-Plan-Summary: base64 of the summary JSON."""
    document = {**summary.counts(), "has_changes": summary.has_changes,
                "destroy_plan": bool(destroy_plan), "refresh_only": bool(refresh_only),
                "base_serial": base_serial, "base_lineage": base_lineage}
    return base64.b64encode(json.dumps(document, separators=(",", ":")).encode()).decode()

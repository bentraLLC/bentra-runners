"""The saved plan Bentra keeps between a plan step and the apply that follows approval.

The bundle is a .tar.gz of ``plan.tfplan`` and, when the configuration has one,
``.terraform.lock.hcl`` (so the apply's init picks the same providers). A plan file holds
every value the plan read, secrets included: it is never logged, and for a Stack on a
customer backend (``plan_encryption: runner``) it leaves the runner only as AES-256-GCM
ciphertext under RUNNER_PLAN_KEY, bound to its Stack and run: a format marker, the 12-byte
nonce, the ciphertext.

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
SEALED_V1 = b"BNTPLAN1"  # in front of the nonce; never the start of a gzip file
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


def bentra_sees_plans(stack: dict) -> bool:
    """Whether Bentra may see what the plan holds: not when the runner encrypts plans."""
    return _mode(stack) == ENCRYPTION_BENTRA


def check_ready(stack: dict, environ=os.environ) -> None:
    """Raise IacError now when a plan made for this Stack could not be sealed later."""
    if _mode(stack) == ENCRYPTION_RUNNER:
        plan_key(environ)


def _bound_to(stack: dict, run_id: str) -> bytes:
    """What a sealed plan belongs to (the cipher's associated data). A run's plan and apply
    are attempts of one run, also when an approval comes between them."""
    return SEALED_V1 + json.dumps([str(stack.get("id") or ""), run_id]).encode()


def seal(bundle: bytes, stack: dict, run_id: str, environ=os.environ) -> bytes:
    """What is uploaded: the bundle, or its ciphertext when the runner encrypts."""
    if _mode(stack) == ENCRYPTION_BENTRA:
        return bundle
    nonce = os.urandom(NONCE_BYTES)
    return SEALED_V1 + nonce + AESGCM(plan_key(environ)).encrypt(
        nonce, bundle, _bound_to(stack, run_id))


def unseal(body: bytes, stack: dict, run_id: str, environ=os.environ) -> bytes:
    """The bundle from what was downloaded."""
    if _mode(stack) == ENCRYPTION_BENTRA:
        return body
    key = plan_key(environ)
    sealed = body[len(SEALED_V1):]
    if not body.startswith(SEALED_V1) or len(sealed) <= NONCE_BYTES:
        raise IacError("The saved plan is not something this runner encrypted.")
    try:
        return AESGCM(key).decrypt(sealed[:NONCE_BYTES], sealed[NONCE_BYTES:],
                                   _bound_to(stack, run_id))
    except InvalidTag as exc:
        raise IacError(
            f"The saved plan can't be decrypted with this runner's {PLAN_KEY_ENV}: it was "
            "encrypted with another key, belongs to another run, or changed.") from exc


@dataclass(frozen=True)
class Summary:
    add: int
    change: int
    destroy: int
    replace: int
    has_changes: bool
    changes: tuple       # ({"address", "type", "name", "actions"[, "importing"]}, ...)
    truncated: bool = False
    prior_state_empty: bool = False

    def counts(self) -> dict:
        return {"add": self.add, "change": self.change, "destroy": self.destroy,
                "replace": self.replace}


def _entries(plan: dict, key: str) -> list:
    """Resource entries of the plan JSON that change something. Taking a resource into the
    state does, whatever else happens to it: the engines apply a plan that only imports."""
    return [entry for entry in plan.get(key) or []
            if isinstance(entry, dict) and _actions(entry)
            and (is_import(entry) or _actions(entry) not in _QUIET_ACTIONS)]


def is_import(entry: dict) -> bool:
    """The engine leaves the id out of ``importing`` when it can't tell it."""
    return isinstance((entry.get("change") or {}).get("importing"), dict)


def _listed(entry: dict) -> dict:
    """What Bentra gets of a resource entry. Never the import id."""
    return {"address": str(entry.get("address") or ""), "type": str(entry.get("type") or ""),
            "name": str(entry.get("name") or ""), "actions": _actions(entry),
            **({"importing": True} if is_import(entry) else {})}


def _actions(entry: dict) -> list:
    actions = (entry.get("change") or {}).get("actions")
    return [str(action) for action in actions] if isinstance(actions, list) else []


def _counter(actions: list) -> str:
    if "create" in actions and "delete" in actions:
        return "replace"
    return {"create": "add", "update": "change", "delete": "destroy"}.get(
        actions[0] if len(actions) == 1 else "", "")


def plan_entries(plan: dict, refresh_only: bool = False) -> list:
    """The resource entries Bentra lists for a plan, in order: what it changes, and for a
    refresh-only plan also what drifted (plan_diff.py follows the same order)."""
    entries = _entries(plan, "resource_changes")
    return entries + _entries(plan, "resource_drift") if refresh_only else entries


def summarize(plan, refresh_only: bool = False) -> Summary:
    """Counts and the changed resources from ``<engine> show -json plan.tfplan``. A
    refresh-only plan changes no resource: what it found different is its drift."""
    if not isinstance(plan, dict):
        raise IacError("The engine's description of the plan could not be read.")
    counts = {"add": 0, "change": 0, "destroy": 0, "replace": 0}
    for entry in _entries(plan, "resource_changes"):
        name = _counter(_actions(entry))
        if name:
            counts[name] += 1
    entries = plan_entries(plan, refresh_only)
    outputs_change = any(
        isinstance(change, dict) and change.get("actions") not in (None, *_QUIET_ACTIONS)
        for change in (plan.get("output_changes") or {}).values())
    changes = tuple(_listed(entry) for entry in entries[:MAX_CHANGES])
    return Summary(**counts, has_changes=bool(entries) or outputs_change, changes=changes,
                   truncated=len(entries) > MAX_CHANGES,
                   prior_state_empty=not holds_resources(plan.get("prior_state")))


def holds_resources(state) -> bool:
    """Whether the state the plan was made against has a managed resource. The engine leaves
    ``prior_state`` out when there is none."""
    values = state.get("values") if isinstance(state, dict) else None
    modules = [values.get("root_module")] if isinstance(values, dict) else []
    while modules:
        module = modules.pop()
        if not isinstance(module, dict):
            continue
        if any(isinstance(entry, dict) and entry.get("mode") == "managed"
               for entry in module.get("resources") or []):
            return True
        modules.extend(module.get("child_modules") or [])
    return False


def summary_header(summary: Summary, destroy_plan: bool, refresh_only: bool,
                   base_serial, base_lineage) -> str:
    """X-Plan-Summary: base64 of the summary JSON."""
    document = {**summary.counts(), "has_changes": summary.has_changes,
                "destroy_plan": bool(destroy_plan), "refresh_only": bool(refresh_only),
                "base_serial": base_serial, "base_lineage": base_lineage,
                "prior_state_empty": summary.prior_state_empty}
    return base64.b64encode(json.dumps(document, separators=(",", ":")).encode()).decode()

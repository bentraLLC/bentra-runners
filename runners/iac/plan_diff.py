"""What each changed resource's attributes were and will be, for Bentra's plan review: a
Bentra-defined document built from ``<engine> show -json plan.tfplan`` (the dict the plan step
already reads; no second plan, no HCL parsing). Terraform and OpenTofu write the same JSON.

Masking happens here, before anything leaves the runner:
- a value the engine marks sensitive (``before_sensitive`` / ``after_sensitive``, a bool or a
  structure mirroring the value) is dropped, with ``*_sensitive: true``;
- so is a value holding one of the job's secrets (``secrets``, the log masker's values), which
  the engine doesn't mark when the variable isn't declared sensitive;
- so is a secret inside an address (a for_each key), as in the plan's change list: the rows
  of the two are matched by it;
- a value known only after apply (``after_unknown``) is dropped, with ``unknown: true``.

Paths are flattened: ``tags.Name``, ``ingress[0].from_port``. An attribute under one of the
change's ``replace_paths`` is marked ``forces_replacement``. Keys that older formats leave out
(``replace_paths``, ``action_reason``, ``importing``, the sensitivity masks) count as absent.

Sent with ``PUT plans/<id>/diff/``.
"""
import gzip
import json

import masking

from .plan_bundle import MAX_CHANGES, is_import, plan_entries

FORMAT = 1
MAX_VALUE_CHARS = 2048
MAX_ATTRIBUTES = 1000
MAX_DOCUMENT_BYTES = 8 * 1024 * 1024
ADDRESS_FIELDS = ("address", "previous_address", "module_address", "name")
ADDED, REMOVED, CHANGED, UNCHANGED = "added", "removed", "changed", "unchanged"


def _path(parts: tuple) -> str:
    text = ""
    for part in parts:
        if isinstance(part, int):
            text += f"[{part}]"
        else:
            text += f".{part}" if text else str(part)
    return text


def _flatten(value, parts: tuple = ()) -> dict:
    """{parts: leaf} for every scalar under ``value``."""
    if isinstance(value, dict) and value:
        out = {}
        for key, item in value.items():
            out.update(_flatten(item, parts + (str(key),)))
        return out
    if isinstance(value, list) and value:
        out = {}
        for index, item in enumerate(value):
            out.update(_flatten(item, parts + (index,)))
        return out
    if not parts or isinstance(value, (dict, list)):
        return {}  # an empty list or map says nothing a reviewer needs
    return {parts: value}


def _marked(mask, parts: tuple) -> bool:
    """Whether a sensitivity / unknown mask marks ``parts`` (or anything above it)."""
    node = mask
    for part in parts:
        if node is True:
            return True
        if isinstance(node, dict) and isinstance(part, str):
            node = node.get(part)
        elif isinstance(node, list) and isinstance(part, int) and part < len(node):
            node = node[part]
        else:
            return False
    return node is True


def _marked_leaves(mask, parts: tuple = ()) -> list:
    """Every path a mask marks with ``true``."""
    if mask is True:
        return [parts]
    if isinstance(mask, dict):
        return [p for key, item in mask.items() for p in _marked_leaves(item, parts + (str(key),))]
    if isinstance(mask, list):
        return [p for index, item in enumerate(mask) for p in _marked_leaves(item, parts + (index,))]
    return []


def _clip(value):
    """A leaf as sent: long strings are cut (the flag says so)."""
    if isinstance(value, str) and len(value) > MAX_VALUE_CHARS:
        return value[:MAX_VALUE_CHARS], True
    return value, False


def _replace_prefixes(change: dict) -> list:
    paths = change.get("replace_paths")
    if not isinstance(paths, list):
        return []
    return [tuple(str(p) if not isinstance(p, int) else p for p in path)
            for path in paths if isinstance(path, list)]


def _status(in_before: bool, in_after: bool, same: bool) -> str:
    if in_before and not in_after:
        return REMOVED
    if in_after and not in_before:
        return ADDED
    return UNCHANGED if same else CHANGED


def _holds_secret(value, secrets: tuple) -> bool:
    """A string with a secret anywhere in it, or a number that is one."""
    if isinstance(value, str):
        return any(secret in value for secret in secrets)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value) in secrets
    return False


def _attribute(parts, before, after, change, replace, secrets) -> dict | None:
    unknown = _marked(change.get("after_unknown"), parts)
    b_value, a_value = before.get(parts), after.get(parts)
    in_before = b_value is not None
    in_after = a_value is not None or unknown
    if not in_before and not in_after:
        return None
    # Both sides when either holds a secret: after a rotation the other is the previous one.
    secret = _holds_secret(b_value, secrets) or _holds_secret(a_value, secrets)
    b_sensitive = (_marked(change.get("before_sensitive"), parts)
                   or (secret and b_value is not None))
    a_sensitive = (_marked(change.get("after_sensitive"), parts)
                   or (secret and a_value is not None))
    status = _status(in_before, in_after, not unknown and b_value == a_value)
    shown_before, cut_before = (None, False) if b_sensitive else _clip(b_value)
    shown_after, cut_after = (None, False) if a_sensitive or unknown else _clip(a_value)
    return {
        "path": masking.mask(_path(parts), secrets), "status": status,
        "before": shown_before, "after": shown_after,
        "before_sensitive": b_sensitive and in_before,
        "after_sensitive": a_sensitive and in_after and not unknown,
        "unknown": unknown,
        "forces_replacement": any(parts[:len(prefix)] == prefix for prefix in replace),
        "truncated": cut_before or cut_after,
    }


def _capped(attributes: list) -> tuple[list, bool]:
    """At most MAX_ATTRIBUTES, keeping what differs before what doesn't, in path order."""
    if len(attributes) <= MAX_ATTRIBUTES:
        return attributes, False
    differs = [a for a in attributes if a["status"] != UNCHANGED][:MAX_ATTRIBUTES]
    room = MAX_ATTRIBUTES - len(differs)
    keep = {id(a) for a in differs} | {
        id(a) for a in [a for a in attributes if a["status"] == UNCHANGED][:room]}
    return [a for a in attributes if id(a) in keep], True


def _attributes(change: dict, secrets: tuple) -> tuple[list, bool]:
    before = _flatten(change.get("before"))
    after = _flatten(change.get("after"))
    # An object unknown as a whole is listed by its children (each marked unknown), not again
    # by itself.
    parents = {parts[:n] for parts in (*before, *after) for n in range(1, len(parts))}
    unknown = [p for p in _marked_leaves(change.get("after_unknown")) if p not in parents]
    order = list(dict.fromkeys([*before, *after, *unknown]))
    replace = _replace_prefixes(change)
    rows = [row for parts in order
            if (row := _attribute(parts, before, after, change, replace, secrets)) is not None]
    return _capped(rows)


def _text(value) -> str:
    return value if isinstance(value, str) else ""


def resource(entry: dict, secrets: tuple = ()) -> dict:
    change = entry.get("change") or {}
    actions = [str(a) for a in change.get("actions") or [] if isinstance(a, str)]
    # A resource that is only imported changes in nothing. Its attributes are what generated
    # configuration is made of, and its import id, which not every reader of the page may see.
    attributes, truncated = ([], False) if actions == ["no-op"] else _attributes(change, secrets)
    return {
        "address": _text(entry.get("address")),
        "previous_address": _text(entry.get("previous_address")),
        "module_address": _text(entry.get("module_address")),
        "mode": _text(entry.get("mode")),
        "type": _text(entry.get("type")),
        "name": _text(entry.get("name")),
        "provider_name": _text(entry.get("provider_name")),
        "actions": actions,
        "action_reason": _text(entry.get("action_reason")),
        "importing": is_import(entry),
        "attributes": attributes,
        "truncated": truncated,
    }


def build(plan: dict, refresh_only: bool = False, secrets: tuple = ()) -> dict:
    """The document for the plan's changed resources, in the order of its change list.
    ``secrets`` are the values to keep out of it (masking.active())."""
    secrets = masking.with_encoded(secrets)
    entries = plan_entries(plan, refresh_only)[:MAX_CHANGES]
    resources, size, truncated = [], 0, False
    for entry in entries:
        item = masking.mask_fields(resource(entry, secrets), ADDRESS_FIELDS, secrets)
        size += len(json.dumps(item, separators=(",", ":"), default=str))
        if size > MAX_DOCUMENT_BYTES:
            truncated = True
            break
        resources.append(item)
    return {"format": FORMAT, "engine_format": _text(plan.get("format_version")),
            "resources": resources, "truncated": truncated}


def encode(document: dict) -> bytes:
    """What is uploaded: gzip of the JSON."""
    raw = json.dumps(document, separators=(",", ":"), default=str).encode()
    return gzip.compress(raw, mtime=0)

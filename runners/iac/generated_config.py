"""The configuration ``plan -generate-config-out`` wrote for the import blocks that have none, for
the CLI that asked for it: a Bentra-defined document built from ``<engine> show -json``.

It is made of what the imported resources hold, so it may contain secrets. Bentra stores it
encrypted and hands it only to people who may operate the Stack; it is never logged here.

Sent with ``PUT plans/<id>/generated-config/``.
"""
import gzip
import json

from .errors import IacError

FORMAT = 1
MAX_DOCUMENT_BYTES = 8 * 1024 * 1024


def _entry(resource: dict) -> dict | None:
    change = resource.get("change") if isinstance(resource.get("change"), dict) else {}
    config = change.get("generated_config")
    if not isinstance(config, str) or not config:
        return None
    importing = change.get("importing") if isinstance(change.get("importing"), dict) else {}
    return {"address": str(resource.get("address") or ""),
            "import_id": str(importing.get("id") or ""), "config": config}


def build(shown: dict) -> dict:
    changes = shown.get("resource_changes") if isinstance(shown, dict) else None
    entries = [_entry(item) for item in changes or [] if isinstance(item, dict)]
    return {"format": FORMAT, "resources": [entry for entry in entries if entry]}


def encode(shown: dict) -> bytes:
    body = json.dumps(build(shown), separators=(",", ":")).encode()
    if len(body) > MAX_DOCUMENT_BYTES:
        raise IacError("The generated configuration is too large to send. Import fewer "
                       "resources at a time.")
    return gzip.compress(body, mtime=0)

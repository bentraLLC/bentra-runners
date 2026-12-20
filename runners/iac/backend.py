"""``backend_override.tf.json``: where the engine keeps the Stack's state.

Written into the Terraform root for one step and removed after it, so the customer's code
needs only an empty backend block of the right type (or none for Bentra-managed state).

    http                Bentra-managed state. The job's addresses are paths on the Bentra URL
                        the runner uses. The username and password go to the engine through
                        TF_HTTP_USERNAME / TF_HTTP_PASSWORD only, never into the file.
    azurerm, s3, gcs    The customer's own backend: ``config`` exactly as Bentra sent it. No
                        credentials are added: the engine finds them the way the provider
                        does (docs/cloud-authentication.md).
"""
import json
import os
from pathlib import Path
from urllib.parse import urljoin

from .errors import IacError

OVERRIDE_FILE = "backend_override.tf.json"
HTTP = "http"
CUSTOMER_BACKENDS = ("azurerm", "s3", "gcs")
HTTP_RETRY_MAX = 4  # Bentra docs/STATE_BACKEND.md
_HTTP_ADDRESSES = ("address", "lock_address", "unlock_address")
_HTTP_METHODS = ("lock_method", "unlock_method")


def backend_type(stack: dict) -> str:
    backend = stack.get("backend")
    return str(backend.get("type") or "") if isinstance(backend, dict) else ""


def is_bentra_managed(stack: dict) -> bool:
    return backend_type(stack) == HTTP


def override_document(backend, bentra_url: str, tls_verify: bool = True) -> dict:
    """The override file's content. Raises IacError for a backend block it can't use."""
    if not isinstance(backend, dict):
        raise IacError("The job has no state backend for this Stack.")
    kind = backend.get("type")
    if kind == HTTP:
        return {"terraform": {"backend": {HTTP: _http_config(backend, bentra_url, tls_verify)}}}
    if kind in CUSTOMER_BACKENDS:
        config = backend.get("config")
        if not isinstance(config, dict):
            raise IacError(f"The job's {kind} backend has no config.")
        return {"terraform": {"backend": {kind: config}}}
    raise IacError(f"This runner does not support the '{kind}' state backend.")


def _http_config(backend: dict, bentra_url: str, tls_verify: bool) -> dict:
    config = {}
    for key in _HTTP_ADDRESSES:
        address = backend.get(key)
        if not isinstance(address, str) or not address:
            raise IacError(f"The job's state backend has no {key}.")
        config[key] = absolute(address, bentra_url)
    for key in _HTTP_METHODS:
        if isinstance(backend.get(key), str) and backend[key]:
            config[key] = backend[key]
    config["retry_max"] = HTTP_RETRY_MAX
    if not tls_verify:  # BENTRA_TLS_VERIFY=false: local development only
        config["skip_cert_verification"] = True
    return config


def absolute(address: str, bentra_url: str) -> str:
    """A path on the Bentra URL made absolute; a full URL is kept."""
    if address.startswith(("http://", "https://")):
        return address
    return urljoin(bentra_url.rstrip("/") + "/", address.lstrip("/"))


def credentials_env(backend) -> dict:
    """The engine environment for the http backend's basic auth. Empty for any other."""
    if not isinstance(backend, dict) or backend.get("type") != HTTP:
        return {}
    username, password = backend.get("username"), backend.get("password")
    if not username or not password:
        raise IacError("The job's state backend has no credentials.")
    return {"TF_HTTP_USERNAME": str(username), "TF_HTTP_PASSWORD": str(password)}


def write_override(directory, backend, bentra_url: str, tls_verify: bool = True) -> Path:
    path = Path(directory) / OVERRIDE_FILE
    document = override_document(backend, bentra_url, tls_verify)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(document, handle, indent=2)
    return path


def remove_override(directory) -> None:
    Path(directory, OVERRIDE_FILE).unlink(missing_ok=True)

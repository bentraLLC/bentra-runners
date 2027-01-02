"""``backend_override.tf.json``: where the engine keeps the Stack's state.

Written into the Terraform root for one step and removed after it, so the customer's code
needs only an empty backend block of the right type (or none for Bentra-managed state).

    http                Bentra-managed state. The file holds an empty ``http`` block and
                        every setting reaches the engine through TF_HTTP_* environment
                        variables: the addresses (the job's paths made absolute on the Bentra
                        URL the runner uses), the lock methods, and the username and
                        password.
    azurerm, s3, gcs    The customer's own backend: ``config`` exactly as Bentra sent it. No
                        credentials are added: the engine finds them in its environment, as
                        the providers do (backend_auth.py, docs/cloud-authentication.md).

Why the http addresses are not in the file: a saved plan records the backend block it was
made with, and ``apply plan.tfplan`` uses that record, not the configuration on disk. The
state URLs belong to one attempt (``runs/<job>/stack/state/``), and an approved plan is
applied by a later attempt. Settings left out of the block are read from the environment
when the backend is configured, so the apply reaches its own attempt's URLs.
"""
import json
import os
from pathlib import Path
from urllib.parse import urljoin

from .errors import IacError

OVERRIDE_FILE = "backend_override.tf.json"
HTTP = "http"
CUSTOMER_BACKENDS = ("azurerm", "s3", "gcs")
# The engines wait 1, 2, 4, 8, 16 and 30 seconds: about a minute in all, well inside the two
# minutes an interrupted engine gets (process.INTERRUPT_GRACE_SECONDS). What still isn't saved
# then is saved by unsaved_state.py.
HTTP_RETRY_MAX = 6
# The job's backend key -> the engine's environment variable.
_HTTP_ADDRESSES = {"address": "TF_HTTP_ADDRESS", "lock_address": "TF_HTTP_LOCK_ADDRESS",
                   "unlock_address": "TF_HTTP_UNLOCK_ADDRESS"}
_HTTP_METHODS = {"lock_method": "TF_HTTP_LOCK_METHOD", "unlock_method": "TF_HTTP_UNLOCK_METHOD"}
PASSWORD_ENV = "TF_HTTP_PASSWORD"


def backend_type(stack: dict) -> str:
    backend = stack.get("backend")
    return str(backend.get("type") or "") if isinstance(backend, dict) else ""


def is_bentra_managed(stack: dict) -> bool:
    return backend_type(stack) == HTTP


def override_document(backend, tls_verify: bool = True) -> dict:
    """The override file's content. Raises IacError for a backend block it can't use."""
    if not isinstance(backend, dict):
        raise IacError("The job has no state backend for this Stack.")
    kind = backend.get("type")
    if kind == HTTP:
        # Nothing that differs between attempts. BENTRA_TLS_VERIFY=false is local development.
        return {"terraform": {"backend": {HTTP: (
            {} if tls_verify else {"skip_cert_verification": True})}}}
    if kind in CUSTOMER_BACKENDS:
        config = backend.get("config")
        if not isinstance(config, dict):
            raise IacError(f"The job's {kind} backend has no config.")
        return {"terraform": {"backend": {kind: config}}}
    raise IacError(f"This runner does not support the '{kind}' state backend.")


def engine_env(backend, bentra_url: str) -> dict:
    """The engine environment for the http backend: addresses, methods, retries and basic
    auth. Empty for any other backend."""
    if not isinstance(backend, dict) or backend.get("type") != HTTP:
        return {}
    env = {}
    for key, name in _HTTP_ADDRESSES.items():
        address = backend.get(key)
        if not isinstance(address, str) or not address:
            raise IacError(f"The job's state backend has no {key}.")
        env[name] = absolute(address, bentra_url)
    for key, name in _HTTP_METHODS.items():
        if isinstance(backend.get(key), str) and backend[key]:
            env[name] = backend[key]
    username, password = backend.get("username"), backend.get("password")
    if not username or not password:
        raise IacError("The job's state backend has no credentials.")
    env.update({"TF_HTTP_RETRY_MAX": str(HTTP_RETRY_MAX), "TF_HTTP_USERNAME": str(username),
                PASSWORD_ENV: str(password)})
    return env


def absolute(address: str, bentra_url: str) -> str:
    """A path on the Bentra URL made absolute; a full URL is kept."""
    if address.startswith(("http://", "https://")):
        return address
    return urljoin(bentra_url.rstrip("/") + "/", address.lstrip("/"))


def write_override(directory, backend, tls_verify: bool = True) -> Path:
    path = Path(directory) / OVERRIDE_FILE
    document = override_document(backend, tls_verify)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(document, handle, indent=2)
    return path


def remove_override(directory) -> None:
    Path(directory, OVERRIDE_FILE).unlink(missing_ok=True)

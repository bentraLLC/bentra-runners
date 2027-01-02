"""Signing in to a cloud without a stored secret: the job's ``stack.identities``.

    {"cloud": "azure" | "aws" | "gcp" | "oidc", "mode": "bentra" | "runner",
     "audience": "...", "config": {...}, "token_path": "/api/v1/runner/runs/<job>/..."}

mode bentra   Before a plan or apply step's engine runs, the runner asks Bentra for the run's
              token (``GET <token_path>?audience=<aud>``, attempt token), writes it to an
              owner-only file in the job's private directory and points the engine's cloud
              sign-in at it (``ENGINE_ENV`` below). Tokens live 10 minutes: a thread fetches a
              new one at two thirds of its lifetime and replaces the file atomically, for as
              long as the step runs. Every engine command is a new process and reads the
              current file. The files go when the step ends.
mode runner   Nothing is fetched: the cloud SDKs find the runner's own platform identity.

The variables set for an identity always win over the same names from the run's variables or
the Stack's env variables, and the credentials that would take precedence over it in the
cloud's own credential chain (``CONFLICTING``) are removed from the engine's environment. The
step log names both, never values. The token is masked for the rest of the job and is never
sent anywhere but the cloud's sign-in.
"""
import json
import logging
import os
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import masking
from input_env import variable_env_name

from .errors import IacError

logger = logging.getLogger(__name__)

AZURE, AWS, GCP, OIDC = "azure", "aws", "gcp", "oidc"
CLOUDS = (AZURE, AWS, GCP, OIDC)
BENTRA, RUNNER = "bentra", "runner"
REQUIRED = {AZURE: ("tenant_id", "client_id"), AWS: ("role_arn",),
            GCP: ("workload_identity_provider",), OIDC: ()}
REFRESH_FRACTION = 2 / 3
RETRY_SECONDS = 15.0
MIN_REFRESH_SECONDS = 0.05
GOOGLE_STS_URL = "https://sts.googleapis.com/v1/token"
GOOGLE_JWT_TYPE = "urn:ietf:params:oauth:token-type:jwt"
GOOGLE_IMPERSONATION_URL = ("https://iamcredentials.googleapis.com/v1/projects/-/"
                            "serviceAccounts/{}:generateAccessToken")
OIDC_FILE_ENV = "BENTRA_OIDC_TOKEN_FILE"
# Credentials the cloud's chain would use before the token: an identity removes them.
CONFLICTING = {
    AZURE: ("ARM_CLIENT_SECRET", "ARM_CLIENT_CERTIFICATE", "ARM_CLIENT_CERTIFICATE_PATH",
            "ARM_CLIENT_CERTIFICATE_PASSWORD", "ARM_CLIENT_ID_FILE_PATH",
            "ARM_CLIENT_SECRET_FILE_PATH", "ARM_OIDC_TOKEN", "ARM_ACCESS_KEY",
            "ARM_SAS_TOKEN", "ARM_USE_MSI", "ARM_USE_AKS_WORKLOAD_IDENTITY"),
    AWS: ("AWS_ACCESS_KEY_ID", "AWS_ACCESS_KEY", "AWS_SECRET_ACCESS_KEY", "AWS_SECRET_KEY",
          "AWS_SESSION_TOKEN", "AWS_PROFILE"),
    GCP: ("GOOGLE_CREDENTIALS", "GOOGLE_BACKEND_CREDENTIALS", "GOOGLE_CLOUD_KEYFILE_JSON",
          "GOOGLE_OAUTH_ACCESS_TOKEN"),
    OIDC: (),
}


@dataclass(frozen=True)
class Identity:
    cloud: str
    mode: str
    audience: str = ""
    config: dict = field(default_factory=dict)
    token_path: str = ""


def read(stack) -> tuple:
    """The job's identities. Raises IacError for one the runner can't use: signing in as
    something else than the Stack asked for is worse than not running."""
    entries = stack.get("identities") if isinstance(stack, dict) else None
    if entries is None:
        return ()
    if not isinstance(entries, list):
        raise IacError("The Stack's identities came in a form this runner can't read.")
    return tuple(_identity(entry) for entry in entries)


def _identity(entry) -> Identity:
    cloud = entry.get("cloud") if isinstance(entry, dict) else None
    if cloud not in CLOUDS:
        raise IacError(f"The Stack has an identity for '{cloud}', which this runner does not "
                       "support.")
    mode, config = entry.get("mode"), entry.get("config") or {}
    if mode not in (BENTRA, RUNNER) or not isinstance(config, dict):
        raise IacError(f"The Stack's {cloud} identity has an unknown mode or settings.")
    config = {str(key): str(value) for key, value in config.items() if value not in (None, "")}
    if mode == RUNNER:
        return Identity(cloud, mode, config=config)
    audience, token_path = entry.get("audience"), entry.get("token_path")
    missing = [key for key in REQUIRED[cloud] if not config.get(key)]
    if not isinstance(audience, str) or not audience:
        missing.append("audience")
    if missing:
        raise IacError(f"The Stack's {cloud} identity has no {', '.join(missing)}.")
    if not _is_bentra_path(token_path):
        raise IacError(f"The Stack's {cloud} identity has no usable token path.")
    if cloud == OIDC and config.get("env") and variable_env_name(config["env"]) is None:
        raise IacError(f"The Stack's oidc identity names env '{config['env']}', which the "
                       "runner never exports.")
    return Identity(cloud, mode, audience, config, token_path)


def _is_bentra_path(path) -> bool:
    """A path on the Bentra URL, so the attempt token goes nowhere else."""
    return (isinstance(path, str) and path.startswith("/") and not path.startswith("//")
            and not any(char in path for char in "?#\\") and "://" not in path)


def engine_env(identity: Identity, token_file: str, token: str, directory: str,
               run_id: str) -> dict:
    """The engine's environment for one Bentra-issued identity. Writes the GCP credential
    configuration into ``directory``."""
    config = identity.config
    if identity.cloud == AZURE:
        env = {"ARM_USE_OIDC": "true", "ARM_OIDC_TOKEN_FILE_PATH": token_file,
               "ARM_CLIENT_ID": config["client_id"], "ARM_TENANT_ID": config["tenant_id"],
               "ARM_USE_AZUREAD": "true"}
        if config.get("subscription_id"):
            env["ARM_SUBSCRIPTION_ID"] = config["subscription_id"]
        return env
    if identity.cloud == AWS:
        env = {"AWS_ROLE_ARN": config["role_arn"], "AWS_WEB_IDENTITY_TOKEN_FILE": token_file,
               "AWS_ROLE_SESSION_NAME": config.get("session_name") or session_name(run_id)}
        if config.get("region"):
            env["AWS_REGION"] = config["region"]
        return env
    if identity.cloud == GCP:
        path = Path(directory, "gcp-credentials.json")
        write_private(path, json.dumps(gcp_credentials(config, token_file), indent=2))
        return {"GOOGLE_APPLICATION_CREDENTIALS": str(path)}
    env = {OIDC_FILE_ENV: token_file}
    if config.get("env"):
        env[config["env"]] = token
    return env


def gcp_credentials(config: dict, token_file: str) -> dict:
    """Google's ``external_account`` credential configuration, reading the token from the
    file (https://google.aip.dev/auth/4117)."""
    document = {
        "type": "external_account",
        "audience": f"//iam.googleapis.com/{config['workload_identity_provider']}",
        "subject_token_type": GOOGLE_JWT_TYPE,
        "token_url": GOOGLE_STS_URL,
        "credential_source": {"file": token_file, "format": {"type": "text"}},
    }
    if config.get("service_account"):
        document["service_account_impersonation_url"] = GOOGLE_IMPERSONATION_URL.format(
            config["service_account"])
    return document


def session_name(run_id: str) -> str:
    short = "".join(char for char in str(run_id or "") if char.isalnum())[:8]
    return f"bentra-{short or 'run'}"


def write_private(path: Path, text: str) -> None:
    """Replace ``path`` atomically with an owner-only file: a reader sees the old file or the
    new one, never half of it."""
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def expires_in(expires_at: str) -> float:
    """Seconds until ``expires_at`` (ISO 8601). Raises IacError when it can't be read."""
    try:
        moment = datetime.fromisoformat(str(expires_at))
    except ValueError as exc:
        raise IacError("Bentra's identity token has no readable expiry.") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (moment - datetime.now(timezone.utc)).total_seconds()


@dataclass
class _Held:
    identity: Identity
    token_file: Path
    refresh_at: float = 0.0


class CloudSignIn:
    """One step's sign-in: the token files, the engine's environment and the refresher.

    ``fetch(token_path, audience)`` returns ``(token, expires_at)`` or raises IacError.
    """

    def __init__(self, identities, fetch: Callable, scratch: str, *, run_id: str = "",
                 on_line: Callable[[str, str], None] = lambda stream, text: None,
                 retry_seconds: float = RETRY_SECONDS):
        self._identities = tuple(identities)
        self._fetch = fetch
        self._scratch = scratch
        self._run_id = run_id
        self._on_line = on_line
        self._retry_seconds = retry_seconds
        self._directory: str | None = None
        self._held: list = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def apply(self, env: dict) -> dict:
        """A copy of ``env`` with every identity's sign-in, and the refresher started. Raises
        IacError (naming the cloud and Bentra's error) when a first token can't be had."""
        result = dict(env)
        for identity in self._identities:
            if identity.mode == RUNNER:
                self._on_line("stdout", f"{identity.cloud}: signing in with the runner's own "
                                        "identity.")
                continue
            additions = self._sign_in(identity)
            self._merge(result, identity.cloud, additions)
        if self._held:
            self._thread = threading.Thread(target=self._refresh_loop, daemon=True,
                                            name="iac-identity-refresh")
            self._thread.start()
        return result

    def stop(self) -> None:
        """Stop refreshing and remove the token and credential files."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=30)
            self._thread = None
        if self._directory:
            shutil.rmtree(self._directory, ignore_errors=True)
            self._directory = None
        self._held = []

    def _sign_in(self, identity: Identity) -> dict:
        directory = self._private_directory()
        held = _Held(identity, Path(directory, f"{identity.cloud}-token.jwt"))
        try:
            token = self._renew(held)
        except IacError as exc:
            raise IacError(f"Signing in to {identity.cloud} through the Stack's identity "
                           f"failed: {exc}") from exc
        self._held.append(held)
        self._on_line("stdout", f"{identity.cloud}: signing in with a Bentra-issued token "
                                f"(audience {identity.audience}).")
        return engine_env(identity, str(held.token_file), token, directory, self._run_id)

    def _merge(self, env: dict, cloud: str, additions: dict) -> None:
        replaced = sorted(name for name, value in additions.items()
                          if name in env and env[name] != value)
        removed = sorted(name for name in CONFLICTING[cloud] if name in env)
        for name in removed:
            del env[name]
        env.update(additions)
        if replaced or removed:
            parts = ([f"replaced {', '.join(replaced)}"] if replaced else []) + (
                [f"removed {', '.join(removed)}"] if removed else [])
            self._on_line("stderr", f"{cloud}: the Stack's identity takes precedence over "
                                    f"variables of the run: {'; '.join(parts)}.")

    def _renew(self, held: _Held) -> str:
        """Fetch a token, mask it, write it and schedule the next fetch. Returns the token."""
        token, expires_at = self._fetch(held.identity.token_path, held.identity.audience)
        if not isinstance(token, str) or not token:
            raise IacError("Bentra's answer has no token.")
        masking.add_active([token])
        lifetime = expires_in(expires_at)
        write_private(held.token_file, token)
        held.refresh_at = time.monotonic() + max(MIN_REFRESH_SECONDS,
                                                 lifetime * REFRESH_FRACTION)
        return token

    def _refresh_loop(self) -> None:
        while not self._stop.is_set():
            due = min(held.refresh_at for held in self._held)
            if self._stop.wait(max(0.0, due - time.monotonic())):
                return
            for held in self._held:
                if self._stop.is_set():
                    return
                if held.refresh_at <= time.monotonic():
                    self._refresh(held)

    def _refresh(self, held: _Held) -> None:
        try:
            self._renew(held)
        except Exception as exc:  # never ends the refresher; the next try may succeed
            message = str(exc) if isinstance(exc, IacError) else type(exc).__name__
            logger.warning("Refreshing the %s identity token failed: %s", held.identity.cloud,
                           message)
            self._on_line("stderr", f"{held.identity.cloud}: refreshing the identity token "
                                    f"failed ({message}); retrying.")
            held.refresh_at = time.monotonic() + self._retry_seconds

    def _private_directory(self) -> str:
        if self._directory is None:
            self._directory = tempfile.mkdtemp(prefix="identity_", dir=self._scratch)
        return self._directory

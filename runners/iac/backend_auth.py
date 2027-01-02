"""How the engine signs in to the customer's own state backend.

The backend finds its credentials in the engine's environment, as the providers do, so the
order is the one identity.py and the engine's environment already give (first match):

    1. the Stack's identity for the backend's cloud (the plan's or the apply's)
    2. the Stack's env variables, then attached variable collections
    3. the runner's own platform identity

This module says in the step log which one it is (names only, never values) and refuses the
one case where the engine would quietly use something else than the Stack's identity.
"""
import configparser
import os
from pathlib import Path
from typing import Callable, Mapping

from . import backend, identity
from .errors import IacError

CLOUD_OF = {"azurerm": identity.AZURE, "s3": identity.AWS, "gcs": identity.GCP}
TERRAFORM = "terraform"
# What a run can sign in to the backend with when the Stack has no identity for its cloud.
SIGN_IN_VARIABLES = {
    identity.AZURE: ("ARM_CLIENT_ID", "ARM_CLIENT_ID_FILE_PATH", "ARM_CLIENT_SECRET",
                     "ARM_CLIENT_SECRET_FILE_PATH", "ARM_CLIENT_CERTIFICATE",
                     "ARM_CLIENT_CERTIFICATE_PATH", "ARM_USE_OIDC", "ARM_OIDC_TOKEN",
                     "ARM_OIDC_TOKEN_FILE_PATH", "ARM_USE_MSI",
                     "ARM_USE_AKS_WORKLOAD_IDENTITY", "ARM_ACCESS_KEY", "ARM_SAS_TOKEN"),
    identity.AWS: ("AWS_ACCESS_KEY_ID", "AWS_ACCESS_KEY", "AWS_SECRET_ACCESS_KEY",
                   "AWS_SECRET_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE", "AWS_ROLE_ARN",
                   "AWS_WEB_IDENTITY_TOKEN_FILE"),
    identity.GCP: ("GOOGLE_BACKEND_CREDENTIALS", "GOOGLE_CREDENTIALS",
                   "GOOGLE_OAUTH_ACCESS_TOKEN", "GOOGLE_APPLICATION_CREDENTIALS"),
}


def prepare(stack: dict, identities: tuple, env: Mapping[str, str],
            on_line: Callable[[str, str], None],
            runner_env: Mapping[str, str] | None = None) -> None:
    """Log the backend's sign-in, or raise IacError when it can't be the Stack's identity.
    ``env`` is the engine's environment; ``runner_env`` the runner's own (os.environ)."""
    kind = backend.backend_type(stack)
    cloud = CLOUD_OF.get(kind)
    if cloud is None:  # Bentra-managed
        return
    selected = next((entry for entry in identities if entry.cloud == cloud), None)
    if selected is not None and selected.mode == identity.BENTRA:
        _check_credentials_file(stack, kind, env)
        source = f"the Stack's {cloud} identity"
    elif selected is not None:
        source = "the runner's own identity"
    else:
        source = _from_variables(cloud, env, os.environ if runner_env is None else runner_env)
    on_line("stdout", f"State backend ({kind}): signing in with {source}.")


def _from_variables(cloud: str, env: Mapping[str, str], runner_env: Mapping[str, str]) -> str:
    names = [name for name in SIGN_IN_VARIABLES[cloud]
             if env.get(name) and env[name] != runner_env.get(name)]
    return f"variables of the run ({', '.join(names)})" if names else "the runner's own identity"


def _check_credentials_file(stack: dict, kind: str, env: Mapping[str, str]) -> None:
    """Terraform up to 1.5.7 reads the shared credentials file before the web identity.
    OpenTofu does it the other way round."""
    if kind != "s3" or stack.get("engine") != TERRAFORM:
        return
    path = _credentials_file(env)
    if path is not None and _has_default_keys(path):
        raise IacError(
            f"The runner has access keys in {path}, and Terraform's s3 backend uses them before "
            "the Stack's aws identity. Remove the file's default profile from the runner, or "
            "use OpenTofu for this Stack.")


def _credentials_file(env: Mapping[str, str]) -> Path | None:
    if env.get("AWS_SHARED_CREDENTIALS_FILE"):
        return Path(env["AWS_SHARED_CREDENTIALS_FILE"])
    return Path(env["HOME"], ".aws", "credentials") if env.get("HOME") else None


def _has_default_keys(path: Path) -> bool:
    parser = configparser.RawConfigParser(strict=False)
    try:
        parser.read_string(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, configparser.Error):
        return False  # the engine can't read it either
    return parser.has_option("default", "aws_access_key_id")

import json
import logging
import os
from typing import Optional

import hvac
import hvac.exceptions
import requests

logger = logging.getLogger(__name__)


class OpenBaoAuthError(RuntimeError):
    pass


def _read_file(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read().strip()


def ensure_openbao_token_in_env() -> Optional[str]:
    """
    Ensure a Vault/OpenBao token exists in the process environment.

    Behavior:
    - If OPENBAO_TOKEN (or VAULT_TOKEN/BAO_TOKEN) already exists, do nothing.
    - If OPENBAO_AUTH_METHOD is not "jwt" or "kubernetes", do nothing.
    - If OPENBAO_AUTH_METHOD == "jwt", read a JWT from OPENBAO_JWT_TOKEN_FILE and exchange it
      via OpenBao's /v1/auth/<jwt-path>/login endpoint.
    - If OPENBAO_AUTH_METHOD == "kubernetes", read the pod ServiceAccount token (JWT) and exchange it
      via OpenBao's /v1/auth/<kubernetes-path>/login endpoint.
      On success sets:
        - OPENBAO_TOKEN
        - BAO_TOKEN
        - VAULT_TOKEN

    Returns:
        None on success / no-op; otherwise an error string describing what went wrong.
    """
    existing = os.environ.get("OPENBAO_TOKEN") or os.environ.get("BAO_TOKEN") or os.environ.get("VAULT_TOKEN")
    if existing:
        # Normalize to OPENBAO_TOKEN for downstream use.
        os.environ.setdefault("OPENBAO_TOKEN", existing)
        os.environ.setdefault("BAO_TOKEN", existing)
        os.environ.setdefault("VAULT_TOKEN", existing)
        return None

    method = os.environ.get("OPENBAO_AUTH_METHOD", "").lower().strip()
    if method not in ("jwt", "kubernetes"):
        return None

    addr = os.environ.get("OPENBAO_ADDR", "").strip()
    if not addr:
        return "OPENBAO_AUTH_METHOD=jwt but OPENBAO_ADDR is not set"

    if method == "jwt":
        auth_path = os.environ.get("OPENBAO_JWT_AUTH_PATH", "jwt").strip().strip("/")
        role = os.environ.get("OPENBAO_JWT_ROLE", "").strip()
        token_file = os.environ.get("OPENBAO_JWT_TOKEN_FILE", "/var/run/secrets/openbao/token")
        if not role:
            return "OPENBAO_AUTH_METHOD=jwt but OPENBAO_JWT_ROLE is not set"
        if not os.path.exists(token_file):
            return f"OPENBAO_AUTH_METHOD=jwt but token file does not exist: {token_file}"
    else:
        auth_path = os.environ.get("OPENBAO_K8S_AUTH_PATH", "kubernetes").strip().strip("/")
        role = os.environ.get("OPENBAO_K8S_ROLE", "").strip()
        token_file = os.environ.get(
            "OPENBAO_K8S_TOKEN_FILE",
            "/var/run/secrets/kubernetes.io/serviceaccount/token",
        )
        if not role:
            return "OPENBAO_AUTH_METHOD=kubernetes but OPENBAO_K8S_ROLE is not set"
        if not os.path.exists(token_file):
            return f"OPENBAO_AUTH_METHOD=kubernetes but token file does not exist: {token_file}"

    try:
        jwt = _read_file(token_file)
        if not jwt:
            return f"token file is empty: {token_file}"
    except Exception as e:
        return f"failed reading token file {token_file}: {e}"

    login_url = f"{addr.rstrip('/')}/v1/auth/{auth_path}/login"
    timeout_s = float(os.environ.get("OPENBAO_HTTP_TIMEOUT_SECONDS", "5"))
    verify = True

    # Optional: allow mounting a CA bundle file for HTTPS OpenBao.
    # If OPENBAO_CACERT is set, requests will use it as a CA bundle path.
    cacert = os.environ.get("OPENBAO_CACERT") or os.environ.get("VAULT_CACERT")
    if cacert:
        verify = cacert

    # Optional: insecure TLS (NOT recommended). Mirrors VAULT_SKIP_VERIFY semantics.
    if os.environ.get("OPENBAO_SKIP_VERIFY", "").lower() in ("1", "true", "yes") or os.environ.get("VAULT_SKIP_VERIFY", "").lower() in (
        "1",
        "true",
        "yes",
    ):
        verify = False

    # Both auth/jwt/login and auth/kubernetes/login take { role, jwt }
    payload = {"role": role, "jwt": jwt}
    try:
        resp = requests.post(login_url, json=payload, timeout=timeout_s, verify=verify)
    except Exception as e:
        return f"OpenBao {method} login request failed: {e}"

    if resp.status_code != 200:
        snippet = resp.text[:500] if resp.text else ""
        return f"OpenBao {method} login failed: HTTP {resp.status_code} {snippet}"

    try:
        data = resp.json()
    except json.JSONDecodeError:
        return f"OpenBao {method} login returned non-JSON response: {resp.text[:500] if resp.text else ''}"

    token = ((data or {}).get("auth") or {}).get("client_token")
    if not token:
        return f"OpenBao {method} login response missing auth.client_token: {json.dumps(data)[:500]}"

    os.environ["OPENBAO_TOKEN"] = token
    os.environ["BAO_TOKEN"] = token
    os.environ["VAULT_TOKEN"] = token
    return None


def fetch_vcs_credentials(mount_point: str, openbao_secret_path: str) -> dict:
    """
    Read VCS credentials from OpenBao at the given path.
    Returns dict with at least {"token": "<clone-capable-token>"}.
    Raises RuntimeError on failure.
    """
    addr = os.environ.get("OPENBAO_ADDR", "").strip()
    if not addr:
        raise RuntimeError("OPENBAO_ADDR is not set")

    token = (
        os.environ.get("OPENBAO_TOKEN")
        or os.environ.get("BAO_TOKEN")
        or os.environ.get("VAULT_TOKEN")
    )
    if not token:
        raise RuntimeError("No OpenBao token found in environment")

    verify: object = True
    cacert = os.environ.get("OPENBAO_CACERT") or os.environ.get("VAULT_CACERT")
    if cacert:
        verify = cacert
    if os.environ.get("OPENBAO_SKIP_VERIFY", "").lower() in ("1", "true", "yes") or os.environ.get("VAULT_SKIP_VERIFY", "").lower() in ("1", "true", "yes"):
        verify = False

    client = hvac.Client(url=addr, token=token, verify=verify)
    try:
        resp = client.secrets.kv.v2.read_secret_version(mount_point=mount_point, path=openbao_secret_path)
    except Exception as e:
        raise RuntimeError(f"Failed to read VCS credentials from OpenBao at {openbao_secret_path}: {e}")

    data = resp.get("data", {}).get("data", {})
    if "token" not in data:
        raise RuntimeError(f"VCS credentials at {openbao_secret_path} do not contain a 'token' key")
    return data


def fetch_variable_collection_secrets(openbao_data: dict) -> tuple[Optional[str], dict]:
    """
    Fetch secrets from OpenBao variable collections and workflow variables, returning
    them as a flat dict with uppercased keys suitable for injection as environment variables.

    Args:
        openbao_data: Dict with 'mount_point', 'variable_collection_ids', and
                      'workflow_variables' keys.

    Returns:
        (None, secrets_dict) on success; (error_string, {}) on failure.
    """
    if not openbao_data:
        return (None, {})

    collection_ids = openbao_data.get("variable_collection_ids", [])
    workflow_variables = openbao_data.get("workflow_variables", [])
    mount_point = openbao_data.get("mount_point", "bento")

    if not collection_ids and not workflow_variables:
        return (None, {})

    secret_wf_vars = [v for v in workflow_variables if v.get("is_secret") and v.get("openbao_path")]
    needs_client = bool(collection_ids) or bool(secret_wf_vars)

    client = None
    if needs_client:
        addr = os.environ.get("OPENBAO_ADDR", "").strip()
        if not addr:
            return ("OPENBAO_ADDR is not set", {})

        token = (
            os.environ.get("OPENBAO_TOKEN")
            or os.environ.get("BAO_TOKEN")
            or os.environ.get("VAULT_TOKEN")
        )
        if not token:
            return ("No OpenBao token found in environment", {})

        # Determine TLS verify setting (mirrors ensure_openbao_token_in_env logic)
        verify: object = True
        cacert = os.environ.get("OPENBAO_CACERT") or os.environ.get("VAULT_CACERT")
        if cacert:
            verify = cacert
        if os.environ.get("OPENBAO_SKIP_VERIFY", "").lower() in ("1", "true", "yes") or os.environ.get(
            "VAULT_SKIP_VERIFY", ""
        ).lower() in ("1", "true", "yes"):
            verify = False

        client = hvac.Client(url=addr, token=token, verify=verify)

    secrets: dict[str, str] = {}

    for collection_id in collection_ids:
        collection_path = f"variable_collections/{collection_id}"

        # List variable keys under this collection
        try:
            list_response = client.secrets.kv.v2.list_secrets(
                mount_point=mount_point,
                path=collection_path,
            )
        except hvac.exceptions.InvalidPath:
            return (f"Variable collection not found: {collection_id}", {})
        except Exception as e:
            return (f"Failed to list secrets for collection {collection_id}: {e}", {})

        keys = list_response.get("data", {}).get("keys", [])

        # Read each variable's secret data
        for key in keys:
            # Skip directory entries (trailing slash)
            if key.endswith("/"):
                continue

            secret_path = f"{collection_path}/{key}"
            try:
                read_response = client.secrets.kv.v2.read_secret_version(
                    mount_point=mount_point,
                    path=secret_path,
                )
            except Exception as e:
                return (f"Failed to read secret {secret_path}: {e}", {})

            secret_data = read_response.get("data", {}).get("data", {})
            for var_name, var_value in secret_data.items():
                secrets[var_name.upper()] = str(var_value)

    # Workflow variables are applied after collections so they override on key collision
    for var in workflow_variables:
        key = var.get("key", "").upper()
        if not key:
            continue
        if var.get("is_secret"):
            path = var.get("openbao_path")
            if not path:
                continue
            try:
                resp = client.secrets.kv.v2.read_secret_version(mount_point=mount_point, path=path)
                val = resp.get("data", {}).get("data", {}).get("value", "")
                secrets[key] = str(val)
            except Exception as e:
                return (f"Failed to read workflow variable secret {key}: {e}", {})
        else:
            value = var.get("value")
            if value is not None:
                secrets[key] = str(value)

    logger.info(
        f"Fetched {len(secrets)} secret(s) from {len(collection_ids)} collection(s)"
        f" and {len(workflow_variables)} workflow variable(s)"
    )
    return (None, secrets)


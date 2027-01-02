import json

import requests

from http_retry import send_with_retry
from iac.variables import run_secrets


class SecretsClient:
    """Fetch resolved variables for a run from the Bentra API.

    Runners never talk to a secret store. Bentra resolves variable collections and
    workflow variables server-side and returns plaintext values scoped
    to a RUNNING run that this runner's pool currently holds.
    """

    _PATH = "/api/v1/runner/runs/{run_id}/secrets/"

    def __init__(self, api_url: str, session: requests.Session):
        self._api_url = api_url.rstrip("/")
        self._session = session
        # From the last fetch: the secret values (for masking.add_active), and
        # every variable by env name with "Treat as JSON" values parsed.
        self.secret_values: tuple = ()
        self.variables: dict = {}
        self.secret_names: set = set()  # env names of the secret ones
        # A run on a Stack: [{key, value, is_secret, category, hcl}] for the engine only
        # (iac/variables.py); never part of a script step's environment.
        self.stack_variables: list = []
        # The variables given for this run only, [{key, value, masks}], also for the engine.
        self.run_variables: list = []

    def fetch_run_secrets(self, run_id: str) -> dict[str, str]:
        """Return `{ENV_KEY: value}` for the run. Keys are uppercased for env injection.

        Raises RuntimeError on any failure (network, 404, 502, malformed body).
        """
        try:
            resp = send_with_retry(lambda: self._session.get(
                f"{self._api_url}{self._PATH.format(run_id=run_id)}", timeout=15
            ))
        except requests.exceptions.RequestException as e:
            raise RuntimeError(f"Failed to fetch run secrets: {e}")

        if resp.status_code == 404:
            raise RuntimeError(f"Run not authorized for secrets: {run_id}")
        if resp.status_code == 502:
            raise RuntimeError(f"Secret resolution failed: {_error_from(resp)}")

        try:
            resp.raise_for_status()
        except requests.exceptions.HTTPError as e:
            raise RuntimeError(f"Unexpected HTTP error fetching run secrets: {e}")

        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(data.get("error", "unknown error"))

        variables = data.get("variables")
        if not isinstance(variables, list):
            raise RuntimeError("Run secrets response missing 'variables' list")

        env: dict[str, str] = {}
        typed: dict = {}
        secrets: list[str] = []
        secret_names: set = set()
        for entry in variables:
            key = entry.get("key") if isinstance(entry, dict) else None
            if not isinstance(key, str) or not key:
                raise RuntimeError("Run secrets response contained a variable without a key")
            name = key.upper()
            raw = str(entry.get("value", ""))
            typed[name] = _json_value(name, raw) if entry.get("treat_as_json") else raw
            # JSON variables reach the env as compact one-line JSON (`echo "$X" | jq`).
            env[name] = raw if typed[name] is raw else json.dumps(typed[name], separators=(",", ":"))
            if entry.get("is_secret"):
                secrets.extend({raw, env[name]})
                secret_names.add(name)
        stack_variables = data.get("stack_variables")
        self.stack_variables = stack_variables if isinstance(stack_variables, list) else []
        secrets.extend(str(entry["value"]) for entry in self.stack_variables
                       if isinstance(entry, dict) and entry.get("is_secret")
                       and entry.get("value") not in (None, ""))
        self.run_variables = _run_variables(data.get("run_variables"))
        secrets.extend(run_secrets(self.run_variables))
        self.secret_names = secret_names
        self.secret_values = tuple(dict.fromkeys(secrets))
        self.variables = typed
        return env


def _run_variables(entries) -> list:
    if entries is None:
        return []
    if not isinstance(entries, list) or not all(
            isinstance(entry, dict) and isinstance(entry.get("key"), str)
            and isinstance(entry.get("value"), str) for entry in entries):
        raise RuntimeError("Run secrets response has run variables this runner can't read")
    return entries


def _json_value(name: str, raw: str):
    """A variable marked "Treat as JSON": a list, object, number, bool or null."""
    try:
        return json.loads(raw)
    except ValueError:
        raise RuntimeError(f"Variable {name} is marked JSON but its value is not valid JSON")


def _error_from(resp) -> str:
    if "application/json" in resp.headers.get("content-type", ""):
        try:
            return resp.json().get("error", "unknown error")
        except ValueError:
            pass
    return "unknown error"

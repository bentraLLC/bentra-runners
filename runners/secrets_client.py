import requests


class SecretsClient:
    """Fetch resolved variables for a run from the Bentra API.

    Runners never talk to OpenBao. Bentra resolves variable collections and
    workflow/process variables server-side and returns plaintext values scoped
    to a RUNNING run that this runner's pool currently holds.
    """

    _PATHS = {
        "deployment": "/api/v1/runner/runs/{run_id}/secrets/",
        "process": "/api/v1/runner/processes/runs/{run_id}/secrets/",
    }

    def __init__(self, api_url: str, session: requests.Session):
        self._api_url = api_url.rstrip("/")
        self._session = session

    def fetch_run_secrets(self, run_id: str, kind: str = "deployment") -> dict[str, str]:
        """Return `{ENV_KEY: value}` for the run. Keys are uppercased for env injection.

        Raises RuntimeError on any failure (network, 404, 502, malformed body).
        """
        path = self._PATHS.get(kind)
        if path is None:
            raise RuntimeError(f"Unknown run kind for secrets fetch: {kind}")

        try:
            resp = self._session.get(
                f"{self._api_url}{path.format(run_id=run_id)}", timeout=15
            )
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
        for entry in variables:
            key = entry.get("key") if isinstance(entry, dict) else None
            if not isinstance(key, str) or not key:
                raise RuntimeError("Run secrets response contained a variable without a key")
            env[key.upper()] = str(entry.get("value", ""))
        return env


def _error_from(resp) -> str:
    if "application/json" in resp.headers.get("content-type", ""):
        try:
            return resp.json().get("error", "unknown error")
        except ValueError:
            pass
    return "unknown error"

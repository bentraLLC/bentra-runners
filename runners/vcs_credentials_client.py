import requests


class VCSCredentialsClient:
    ALLOWED_AUTH_TYPES = {"pat", "github_app"}

    def __init__(self, api_url: str, session: requests.Session):
        self._api_url = api_url.rstrip("/")
        self._session = session

    def fetch_token(self, connector_id: str, run_id: str = "", kind: str = "deployment") -> str:
        """Fetch VCS token from Bentra API.

        Args:
            connector_id: The VCS connector UUID.
            run_id: The run this token is for. Bentra scopes the token to a run
                the pool currently holds; omit only for legacy control planes.
            kind: "deployment" or "process".

        Returns:
            The VCS token string.

        Raises:
            RuntimeError on failure (404, 502, missing token, etc).
        """
        params = {"run_id": run_id, "kind": kind} if run_id else None
        try:
            resp = self._session.get(
                f"{self._api_url}/api/v1/runner/connectors/{connector_id}/token/",
                params=params,
                timeout=15,
            )
        except requests.exceptions.RequestException as e:
            raise RuntimeError(f"Failed to fetch VCS token: {e}")

        if resp.status_code == 404:
            raise RuntimeError(f"VCS connector not found: {connector_id}")
        if resp.status_code == 502:
            data = resp.json() if "application/json" in resp.headers.get("content-type", "") else {}
            raise RuntimeError(f"Token fetch failed upstream: {data.get('error', 'unknown error')}")

        try:
            resp.raise_for_status()
        except requests.exceptions.HTTPError as e:
            raise RuntimeError(f"Unexpected HTTP error: {e}")

        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(data.get("error", "unknown error"))

        token = data.get("token")
        if not isinstance(token, str) or not token:
            raise RuntimeError("VCS token response missing token string")

        return token

import requests


class VCSCredentialsClient:
    ALLOWED_AUTH_TYPES = {"pat", "github_app"}

    def __init__(self, api_url: str, session: requests.Session):
        self._api_url = api_url.rstrip("/")
        self._session = session

    def fetch_token(self, connector_id: str, job_id: str = "", kind: str = "run") -> str:
        """Fetch VCS token from Bentra API.

        Args:
            connector_id: The VCS connector UUID.
            job_id: The held job (workflow attempt or process run) this token is for.
                Bentra scopes the token to a job the pool currently holds.
            kind: "run" (workflow attempt) or "process".

        Returns:
            The VCS token string.

        Raises:
            RuntimeError on failure (404, 502, missing token, etc).
        """
        params = {"job_id": job_id, "kind": kind} if job_id else None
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

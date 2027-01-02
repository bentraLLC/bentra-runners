import requests

from http_retry import send_with_retry


class VCSCredentialsClient:
    ALLOWED_AUTH_TYPES = {"pat", "github_app"}

    def __init__(self, api_url: str, session: requests.Session):
        self._api_url = api_url.rstrip("/")
        self._session = session

    def fetch_token(self, connector_id: str, job_id: str = "", repo: str | None = None) -> str:
        """Fetch VCS token from Bentra API.

        Args:
            connector_id: The VCS connector UUID.
            job_id: The held attempt this token is for. Bentra scopes the token to an
                attempt the pool currently holds.
            repo: "owner/name". Bentra checks the owner against the connector's and narrows
                GitHub App tokens to that repository (github_workflow_dispatch).

        Returns:
            The VCS token string.

        Raises:
            RuntimeError on failure (404, 502, missing token, etc).
        """
        params = {"job_id": job_id} if job_id else {}
        if repo:
            params["repo"] = repo
        try:
            resp = send_with_retry(lambda: self._session.get(
                f"{self._api_url}/api/v1/runner/connectors/{connector_id}/token/",
                params=params or None,
                timeout=15,
            ))
        except requests.exceptions.RequestException as e:
            raise RuntimeError(f"Failed to fetch VCS token: {e}")

        if resp.status_code in (400, 403):
            data = resp.json() if "application/json" in resp.headers.get("content-type", "") else {}
            raise RuntimeError(data.get("error") or f"Token request refused (HTTP {resp.status_code})")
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

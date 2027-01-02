"""Trigger a GitHub Actions workflow and wait for its run (the `github_workflow_dispatch` step).

Duplicate deployments are the main risk: a dispatch is retried only when the request
provably never reached GitHub (connection refused, DNS, connect timeout) or GitHub
rate-limited it. A read timeout or 5xx may have started a run, so the step fails instead.
"""
import os
import time
from dataclasses import dataclass

import requests
from urllib3.exceptions import NewConnectionError

import masking

GITHUB_API_URL = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
POLL_INTERVAL = int(os.environ.get("GITHUB_POLL_INTERVAL", 15))
# Consecutive transient poll errors tolerated before the step gives up.
LOST_CONTACT_SECONDS = 600
# Installation tokens live 60 minutes; Bentra may hand out one minted earlier.
TOKEN_MAX_AGE = 1800
MAX_RATE_LIMIT_WAIT = 300
DISPATCH_ATTEMPTS = 3
REQUEST_TIMEOUT = 30
API_VERSION = "2022-11-28"


class GitHubError(Exception):
    """A definite failure: GitHub answered and the step can't continue."""


class TransientError(Exception):
    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


class AmbiguousDispatch(Exception):
    """The dispatch may or may not have started a run."""


@dataclass(frozen=True)
class DispatchedRun:
    run_id: int | None
    html_url: str | None


class TokenProvider:
    """A repo-scoped token from Bentra, refreshed after TOKEN_MAX_AGE or on demand."""

    def __init__(self, fetch, clock=time.monotonic):
        self._fetch = fetch
        self._clock = clock
        self._token = None
        self._fetched_at = 0.0

    def get(self, refresh=False) -> str:
        if refresh or self._token is None or self._clock() - self._fetched_at > TOKEN_MAX_AGE:
            self._token = self._fetch()
            self._fetched_at = self._clock()
            masking.add_active([self._token])
        return self._token


def _never_sent(exc: requests.RequestException) -> bool:
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return True
    if isinstance(exc, requests.exceptions.ConnectionError):
        reason = getattr(exc.args[0], "reason", None) if exc.args else None
        return isinstance(reason, NewConnectionError)
    return False


def _message(resp) -> str:
    try:
        return (resp.json() or {}).get("message") or resp.text
    except ValueError:
        return resp.text


def _rate_limit_wait(resp) -> float | None:
    """Seconds to wait when GitHub rate-limited the request, else None."""
    if resp.status_code not in (403, 429):
        return None
    retry_after = resp.headers.get("retry-after")
    if retry_after and retry_after.isdigit():
        return float(retry_after)
    if resp.headers.get("x-ratelimit-remaining") == "0":
        reset = resp.headers.get("x-ratelimit-reset", "")
        return max(1.0, float(reset) - time.time()) if reset.isdigit() else 60.0
    if resp.status_code == 429 or "rate limit" in _message(resp).lower():
        return 60.0
    return None


# Who the step dispatched as, for error messages (github_auth kinds).
_CREDENTIALS = {
    "connector": "The workflow's GitHub connector",
    "token": "GITHUB_TOKEN",
    "app": "The GitHub App installation",
}


class GitHubClient:
    def __init__(self, tokens: TokenProvider, session=None, api_url=GITHUB_API_URL, sleep=time.sleep,
                 auth: str = "connector"):
        self._tokens = tokens
        self._auth = auth
        self._session = session or requests.Session()
        self._api = api_url
        self._sleep = sleep

    def _request(self, method, path, refresh=False, **kwargs):
        headers = {
            "Authorization": f"Bearer {self._tokens.get(refresh=refresh)}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
        }
        return self._session.request(method, f"{self._api}{path}", headers=headers, timeout=REQUEST_TIMEOUT, **kwargs)

    def dispatch(self, repo, workflow, ref, inputs) -> DispatchedRun:
        body = {"ref": ref, "inputs": inputs, "return_run_details": True}
        path = f"/repos/{repo}/actions/workflows/{workflow}/dispatches"
        refreshed = False
        for attempt in range(1, DISPATCH_ATTEMPTS + 1):
            try:
                resp = self._request("POST", path, refresh=refreshed, json=body)
            except requests.RequestException as e:
                if not _never_sent(e):
                    raise AmbiguousDispatch(str(e))
                if attempt == DISPATCH_ATTEMPTS:
                    raise GitHubError(f"Can't reach GitHub: {e}")
                self._sleep(2 ** attempt)
                continue

            if resp.status_code == 200:
                data = resp.json() or {}
                return DispatchedRun(data.get("workflow_run_id"), data.get("html_url"))
            if resp.status_code == 204:
                return DispatchedRun(None, None)
            wait = _rate_limit_wait(resp)
            if wait is not None and attempt < DISPATCH_ATTEMPTS:
                self._sleep(min(wait, MAX_RATE_LIMIT_WAIT))
                continue
            if resp.status_code == 401 and not refreshed:
                refreshed = True
                continue
            if resp.status_code == 422 and "return_run_details" in _message(resp) and "return_run_details" in body:
                # Older GitHub Enterprise Server: nothing was dispatched, retry without the flag.
                body = {k: v for k, v in body.items() if k != "return_run_details"}
                continue
            raise self._dispatch_error(resp, repo, workflow)
        raise GitHubError("GitHub kept rate-limiting the dispatch")

    def _dispatch_error(self, resp, repo, workflow):
        if resp.status_code >= 500:
            return AmbiguousDispatch(f"GitHub returned HTTP {resp.status_code}")
        detail = _message(resp)
        if resp.status_code == 401 and self._auth == "token":
            return GitHubError("GITHUB_TOKEN was rejected: expired or invalid")
        if resp.status_code in (401, 403):
            return GitHubError(
                f"{_CREDENTIALS.get(self._auth, _CREDENTIALS['connector'])} can't dispatch to {repo} "
                f"(needs Actions: write on {repo}): {detail}"
            )
        if resp.status_code == 404:
            return GitHubError(f"{repo} or its workflow {workflow} wasn't found, or the credentials can't see it")
        return GitHubError(f"GitHub rejected the dispatch (HTTP {resp.status_code}): {detail}")

    def get_run(self, repo, run_id) -> dict:
        path = f"/repos/{repo}/actions/runs/{run_id}"
        try:
            resp = self._request("GET", path)
            if resp.status_code == 401:
                resp = self._request("GET", path, refresh=True)
        except requests.RequestException as e:
            raise TransientError(str(e))
        if resp.status_code == 200:
            return resp.json() or {}
        wait = _rate_limit_wait(resp)
        if wait is not None:
            raise TransientError("GitHub rate limit", retry_after=wait)
        if resp.status_code >= 500:
            raise TransientError(f"GitHub returned HTTP {resp.status_code}")
        raise GitHubError(f"Can't read GitHub run {run_id} (HTTP {resp.status_code}): {_message(resp)}")

    def cancel(self, repo, run_id) -> bool:
        try:
            resp = self._request("POST", f"/repos/{repo}/actions/runs/{run_id}/cancel")
        except requests.RequestException:
            return False
        return resp.status_code in (202, 409)  # 409: already finished

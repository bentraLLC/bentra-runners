"""The Bentra calls an infrastructure step makes about its job, with the attempt token in
X-Attempt-Token like every other job call (the runner's session carries it):

    PUT  runs/<job>/stack/plans/?step=<step id>      upload a plan bundle
    POST runs/<job>/stack/plans/<id>/changes/        the plan's changed resources
    PUT  runs/<job>/stack/plans/<id>/diff/           their attribute changes (masked, gzip)
    PUT  runs/<job>/stack/plans/<id>/generated-config/   configuration it generated (gzip)
    GET  runs/<job>/stack/plans/<id>/                download a plan for apply (gated)
    POST runs/<job>/stack/inventory/                 resources and outputs after apply
    GET  <token_path>?audience=<aud>                 the run's identity token (identity.py)

The engine's own state calls are not here: the engine makes them with the state password.
Bentra's errors are ``{"error": "<code>", "message": ...}``; a step's failure message carries
the code and the HTTP status, never the body. 5xx (``unavailable``) and network errors are
retried.
"""
import requests

from http_retry import send_with_retry

from .errors import AttemptClosed, IacError

UPLOAD_TIMEOUT = 120
CALL_TIMEOUT = 30
SHA_HEADER = "X-Plan-Sha256"
SUMMARY_HEADER = "X-Plan-Summary"

# Why Bentra refuses to hand out a plan (403 on the download).
REFUSALS = {
    "plan_not_approved": "This plan has not been approved, so it can't be applied.",
    "plan_stale": ("The Stack's state changed after this plan was made, so the plan is "
                   "stale. Run a new plan."),
    "plan_expired": "This plan is older than Bentra keeps plans for. Run a new plan.",
    "plan_discarded": "This plan was discarded. Run a new plan.",
}


def error_code(response) -> str:
    """The ``error`` of a JSON error body, "" when there is none."""
    try:
        body = response.json()
    except ValueError:
        return ""
    code = body.get("error") if isinstance(body, dict) else None
    return code if isinstance(code, str) else ""


class StackApi:
    def __init__(self, api_url: str, session: requests.Session, job_id: str):
        self._api_url = api_url.rstrip('/')
        self._base = f"{self._api_url}/api/v1/runner/runs/{job_id}/stack"
        self._session = session

    def _send(self, what: str, call):
        try:
            return send_with_retry(call)
        except requests.RequestException as exc:
            raise IacError(f"{what}: Bentra could not be reached "
                           f"({type(exc).__name__}).") from exc

    def _refused(self, what: str, response) -> IacError:
        code = error_code(response)
        detail = f" ({code})" if code else ""
        if code == "not_running":
            return AttemptClosed(f"{what}: Bentra no longer counts this attempt as running "
                                 "(it was cancelled, timed out or replaced).")
        return IacError(f"{what}: Bentra answered HTTP {response.status_code}{detail}.")

    def identity_token(self, token_path: str, audience: str) -> tuple[str, str]:
        """(token, expires_at) for one of the Stack's Bentra-issued identities.
        ``token_path`` is a path on the Bentra URL (identity.read checks it)."""
        what = "Fetching the identity token"
        response = self._send(what, lambda: self._session.get(
            f"{self._api_url}{token_path}", params={"audience": audience},
            timeout=CALL_TIMEOUT))
        if response.status_code != 200:
            raise self._refused(what, response)
        try:
            body = response.json()
        except ValueError:
            body = None
        token = body.get("token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token:
            raise IacError(f"{what}: Bentra's answer has no token.")
        return token, str(body.get("expires_at") or "")

    def upload_plan(self, step_id: str, body: bytes, sha256: str, summary: str) -> str:
        """Returns the plan's id."""
        what = "Uploading the plan"
        response = self._send(what, lambda: self._session.put(
            f"{self._base}/plans/", params={"step": step_id}, data=body,
            headers={"Content-Type": "application/octet-stream",
                     SHA_HEADER: sha256, SUMMARY_HEADER: summary},
            timeout=UPLOAD_TIMEOUT))
        if response.status_code != 201:
            raise self._refused(what, response)
        try:
            plan_id = response.json().get("id")
        except (ValueError, AttributeError):
            plan_id = None
        if not isinstance(plan_id, str) or not plan_id:
            raise IacError(f"{what}: Bentra's answer has no plan id.")
        return plan_id

    def post_changes(self, plan_id: str, resources: list) -> None:
        what = "Reporting the plan's changes"
        response = self._send(what, lambda: self._session.post(
            f"{self._base}/plans/{plan_id}/changes/", json={"resources": resources},
            timeout=CALL_TIMEOUT))
        if response.status_code not in (200, 204):
            raise self._refused(what, response)

    def upload_plan_diff(self, plan_id: str, body: bytes) -> None:
        """The plan's attribute changes (plan_diff.py), already masked and gzipped."""
        self._put_gzip("Reporting the plan's attribute changes", f"plans/{plan_id}/diff/", body)

    def upload_generated_config(self, plan_id: str, body: bytes) -> None:
        """The configuration the plan generated (generated_config.py), gzipped."""
        self._put_gzip("Sending the generated configuration",
                       f"plans/{plan_id}/generated-config/", body)

    def _put_gzip(self, what: str, path: str, body: bytes) -> None:
        response = self._send(what, lambda: self._session.put(
            f"{self._base}/{path}", data=body,
            headers={"Content-Type": "application/gzip"}, timeout=UPLOAD_TIMEOUT))
        if response.status_code not in (200, 201, 204):
            raise self._refused(what, response)

    def download_plan(self, plan_id: str) -> tuple[bytes, str]:
        """(the bundle as uploaded, the sha256 Bentra states for it). Call it only to apply
        the plan: Bentra counts a downloaded plan as applied when its run succeeds."""
        what = "Downloading the plan"
        response = self._send(what, lambda: self._session.get(
            f"{self._base}/plans/{plan_id}/", timeout=UPLOAD_TIMEOUT))
        if response.status_code == 403:
            reason = REFUSALS.get(error_code(response))
            raise IacError(reason) if reason else self._refused(what, response)
        if response.status_code == 404:
            raise IacError("Bentra no longer has this plan. Run a new plan.")
        if response.status_code != 200:
            raise self._refused(what, response)
        return response.content, str(response.headers.get(SHA_HEADER) or "").lower()

    def post_inventory(self, body: dict) -> None:
        what = "Reporting the Stack's resources"
        response = self._send(what, lambda: self._session.post(
            f"{self._base}/inventory/", json=body, timeout=CALL_TIMEOUT))
        if response.status_code not in (200, 204):
            raise self._refused(what, response)

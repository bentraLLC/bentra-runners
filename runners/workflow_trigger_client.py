"""Ask Bentra to start another workflow for a ``trigger_workflow`` step.

Bentra creates at most one child per run and step position, so a 5xx, a connection error or
a read timeout is retried (three times, with backoff): a retry can't create a second child.
A 4xx is Bentra refusing the trigger and is never retried.
"""
import requests

from http_retry import send_with_retry

PATH = "/api/v1/runner/runs/{job_id}/workflow-triggers/"
STACK_PATH = "/api/v1/runner/runs/{job_id}/stacks/"
ATTEMPTS = 4  # the first try and three retries
TIMEOUT = 30
CHILD_KINDS = ("run", "request")


class TriggerRejected(RuntimeError):
    """Bentra refused the trigger; the message is safe to show."""

    def __init__(self, message: str, code: str = ""):
        super().__init__(message)
        self.code = code


def _json(resp) -> dict:
    try:
        data = resp.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


class WorkflowTriggerClient:
    def __init__(self, api_url: str, session: requests.Session):
        self._api_url = api_url.rstrip("/")
        self._session = session

    def trigger(self, job_id: str, body: dict) -> dict:
        """The child Bentra created (or had already created for this step). Raises
        TriggerRejected when Bentra refuses, RuntimeError on any other failure."""
        return _accepted_child(self._post(PATH.format(job_id=job_id), body, "trigger the workflow"))

    def create_stack(self, job_id: str, body: dict) -> dict:
        """The stack's first run Bentra created (or had already created for this step), with
        ``stack``. Raises TriggerRejected when Bentra refuses, RuntimeError otherwise."""
        return _accepted_stack(self._post(STACK_PATH.format(job_id=job_id), body, "create the stack"))

    def _post(self, path: str, body: dict, what: str) -> dict:
        url = f"{self._api_url}{path}"
        try:
            resp = send_with_retry(lambda: self._session.post(url, json=body, timeout=TIMEOUT),
                                   attempts=ATTEMPTS)
        except requests.exceptions.RequestException as exc:
            raise RuntimeError(f"Couldn't reach Bentra to {what}: {exc}") from None
        if 400 <= resp.status_code < 500:
            data = _json(resp)
            raise TriggerRejected(
                data.get("error") or f"Bentra refused to {what} (HTTP {resp.status_code})",
                str(data.get("code") or ""),
            )
        if resp.status_code not in (200, 201):
            raise RuntimeError(f"Bentra couldn't {what} (HTTP {resp.status_code})")
        return _json(resp)

def _accepted_child(data: dict) -> dict:
    child = data.get("child")
    if data.get("outcome") != "accepted" or not isinstance(child, dict) or child.get("kind") not in CHILD_KINDS:
        raise RuntimeError("Bentra's answer to the trigger is not one the runner understands")
    return dict(child)


def _accepted_stack(data: dict) -> dict:
    child = data.get("child")
    if (data.get("outcome") != "accepted" or not isinstance(child, dict)
            or not isinstance(child.get("stack"), dict)):
        raise RuntimeError("Bentra's answer to the stack step is not one the runner understands")
    return dict(child)

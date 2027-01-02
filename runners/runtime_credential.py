"""The credential a script step calls Bentra with, as its workflow's identity.

Bentra issues it for the job's attempt (``POST runs/<job>/identity-credential/``, with the
attempt token, which steps never get) and it lasts minutes. The step reads it from the file
``$BENTRA_CREDENTIAL_FILE``, which is replaced before the credential expires and deleted when the
step ends. Script steps of a workflow only: a module's or a stack's code isn't the workflow's own.

A step runs whether or not there is a credential: most never call Bentra.
"""
import logging
import os
import shutil
import tempfile
import threading
from dataclasses import dataclass

import requests

logger = logging.getLogger(__name__)

PATH = "/api/v1/runner/runs/{job_id}/identity-credential/"
FILE_VARIABLE = "BENTRA_CREDENTIAL_FILE"
URL_VARIABLE = "BENTRA_RUNTIME_URL"
INSECURE_VARIABLE = "BENTRA_RUNTIME_INSECURE"
VARIABLES = (FILE_VARIABLE, URL_VARIABLE, INSECURE_VARIABLE)
TIMEOUT = 10
RETRY_SECONDS = 30
RENEW_AFTER = 0.6  # of the lifetime


@dataclass(frozen=True)
class Issued:
    credential: str
    path: str
    expires_in: float


class CredentialClient:
    def __init__(self, api_url: str, session: requests.Session, job_id: str):
        self.api_url = (api_url or "").rstrip("/")
        self._session = session
        self._job_id = job_id

    @property
    def verifies_tls(self) -> bool:
        return self._session.verify is not False

    def issue(self) -> Issued | None:
        """A fresh credential, or None: Bentra doesn't offer it, refuses it or can't be
        reached."""
        try:
            resp = self._session.post(f"{self.api_url}{PATH.format(job_id=self._job_id)}",
                                      json={}, timeout=TIMEOUT)
            data = resp.json() if resp.status_code == 200 else {}
        except (requests.RequestException, ValueError) as exc:
            logger.warning("No Bentra credential for the step: %s", type(exc).__name__)
            return None
        if resp.status_code != 200:
            if resp.status_code != 404:  # 404: this Bentra has no such API, or it is off
                logger.warning("No Bentra credential for the step (HTTP %s)", resp.status_code)
            return None
        credential, path = data.get("credential"), data.get("path")
        if not isinstance(credential, str) or not isinstance(path, str):
            logger.warning("Bentra's answer holds no credential the runner understands")
            return None
        expires_in = data.get("expires_in")
        return Issued(credential, path,
                      float(expires_in) if isinstance(expires_in, (int, float)) else 60.0)


class StepCredential:
    """``with StepCredential(client) as env``: the variables the step gets ({} without a
    credential), and the file behind them for as long as the block runs."""

    def __init__(self, client: CredentialClient | None):
        self._client = client
        self._directory = None
        self._stop = threading.Event()
        self._thread = None

    def __enter__(self) -> dict:
        issued = self._client.issue() if self._client is not None else None
        if issued is None:
            return {}
        self._directory = tempfile.mkdtemp(prefix="bentra_credential_")  # mode 0700
        self._write(issued.credential)
        self._thread = threading.Thread(target=self._renew, args=(issued.expires_in,), daemon=True)
        self._thread.start()
        env = {FILE_VARIABLE: self._file, URL_VARIABLE: f"{self._client.api_url}{issued.path}"}
        return env if self._client.verifies_tls else {**env, INSECURE_VARIABLE: "true"}

    def __exit__(self, *_exc) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=TIMEOUT + 1)
        if self._directory is not None:
            shutil.rmtree(self._directory, ignore_errors=True)

    @property
    def _file(self) -> str:
        return os.path.join(self._directory, "credential")

    def _write(self, credential: str) -> None:
        """Replaced whole: a reader gets the old one or the new one, never half."""
        descriptor, temporary = tempfile.mkstemp(dir=self._directory)  # mode 0600
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(credential)
        os.replace(temporary, self._file)

    def _renew(self, expires_in: float) -> None:
        wait = max(1.0, expires_in * RENEW_AFTER)
        while not self._stop.wait(wait):
            issued = self._client.issue()
            if issued is None:
                wait = min(wait, RETRY_SECONDS)
                continue
            wait = max(1.0, issued.expires_in * RENEW_AFTER)
            if self._stop.is_set():
                return
            try:
                self._write(issued.credential)
            except OSError as exc:  # the step may have deleted the directory
                logger.warning("Couldn't renew the step's Bentra credential: %s", exc)
                return

"""Hearing that the run has to stop: someone cancelled it, or the runner itself is about to be
killed (worker._must_wind_down).

Bentra never cuts a running engine off: it asks the runner to stop it. The request arrives in the answer to a log post, or from ``GET cancellation/``,
which is polled because an engine may print nothing for minutes. Both calls carry the attempt's
own token, so nothing else can stop this job.
"""
import logging
import threading
from typing import Callable

import requests

logger = logging.getLogger(__name__)

POLL_SECONDS = 3.0
CALL_TIMEOUT = 5


def asker(api_url: str, session, job_id: str) -> Callable[[], bool]:
    """Asks Bentra whether the attempt should stop. No answer means no."""
    url = f"{api_url.rstrip('/')}/api/v1/runner/runs/{job_id}/cancellation/"

    def ask() -> bool:
        try:
            response = session.get(url, timeout=CALL_TIMEOUT)
            body = response.json() if response.status_code == 200 else {}
        except (requests.RequestException, ValueError):
            return False
        return isinstance(body, dict) and body.get("cancel") is True

    return ask


class CancelSignal:
    """One job's: set once, never cleared."""

    def __init__(self, ask: Callable[[], bool] = lambda: False, interval: float = POLL_SECONDS,
                 shutting_down: Callable[[], bool] = lambda: False):
        self._ask = ask
        self._shutting_down = shutting_down
        self._interval = interval
        self._requested = threading.Event()
        self._done = threading.Event()
        self._thread: threading.Thread | None = None

    def set(self) -> None:
        if not self._requested.is_set():
            logger.info("Bentra asked this job to stop")
            self._requested.set()

    def is_set(self) -> bool:
        return self._requested.is_set() or self._shutting_down()

    def by_shutdown(self) -> bool:
        """Nobody cancelled the run: it failed because its runner had to go."""
        return not self._requested.is_set() and self._shutting_down()

    def reason(self) -> str:
        return "The runner was shut down" if self.by_shutdown() else "The run was cancelled"

    def check(self) -> bool:
        """Ask now instead of waiting for the next poll."""
        if not self.is_set() and self._ask():
            self.set()
        return self.is_set()

    def start(self) -> None:
        """Poll until the job is over or the request arrives."""
        if self._thread is None:
            self._thread = threading.Thread(target=self._poll, daemon=True, name="cancel-poll")
            self._thread.start()

    def stop(self) -> None:
        self._done.set()
        if self._thread is not None:
            self._thread.join(timeout=CALL_TIMEOUT + 1)

    def _poll(self) -> None:
        while not self.is_set() and not self._done.wait(self._interval):
            self.check()

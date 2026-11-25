"""Shared control-plane connectivity classification and failure-budget tracking.

Used by worker.py (continuous mode) and orchestrator.py to decide when a
poll/health failure against the Bentra control plane should be tolerated
(retried) versus treated as fatal — log loudly and exit non-zero instead of
retrying forever.
"""
import time
from typing import Optional
from urllib.parse import urlsplit

import requests

# HTTP statuses where retrying the identical request will never succeed on
# its own — a client/protocol error, not a transient condition.
FATAL_STATUS_CODES = frozenset({400, 401, 403, 404, 405, 410, 422})

# Consecutive failures (of either class) tolerated before the first
# successful poll. Startup has no prior success to compare against, so it
# fails fast rather than waiting on the steady-state budgets below.
STARTUP_FAILURE_LIMIT = 3

# Consecutive fatal (4xx) failures tolerated once connectivity has been
# established at least once.
STEADY_STATE_FATAL_LIMIT = 3

# How long a transient (network / 5xx) failure streak is tolerated once
# connectivity has been established at least once, before giving up.
STEADY_STATE_TRANSIENT_SECONDS = 30 * 60  # 30 minutes

# How long a transient-failure streak is tolerated before is_ready() flips
# to False — well before the harder exit threshold above, so a readiness
# probe surfaces trouble early without killing an otherwise-healthy runner.
NOT_READY_TRANSIENT_SECONDS = 30


def classify_failure(resp: Optional[requests.Response] = None, exc: Optional[Exception] = None) -> str:
    """Classify a poll/health-check failure as "fatal" or "transient"."""
    if exc is not None:
        return "transient"
    if resp is not None and resp.status_code in FATAL_STATUS_CODES:
        return "fatal"
    return "transient"


class ConnectivityTracker:
    """Tracks consecutive control-plane failures and decides when to give up.

    Two budgets: a tight one before the first successful poll (startup — no
    prior success to compare against, so anything fails fast), and a more
    patient one afterward (fatal/4xx still fails fast; transient/network-5xx
    gets real retry patience since it's plausibly a blip).
    """

    def __init__(self) -> None:
        self.has_ever_succeeded = False
        self._consecutive_failures = 0
        self._consecutive_fatal = 0
        self._transient_streak_started_at: Optional[float] = None
        self._last_fatal_response_body = ""
        self._last_exception: Optional[Exception] = None
        self._last_status_code: Optional[int] = None

    def record_success(self) -> None:
        self.has_ever_succeeded = True
        self._consecutive_failures = 0
        self._consecutive_fatal = 0
        self._transient_streak_started_at = None

    def record_failure(self, resp: Optional[requests.Response] = None, exc: Optional[Exception] = None) -> str:
        """Record a failure and return its classification ("fatal"/"transient")."""
        kind = classify_failure(resp, exc)
        self._consecutive_failures += 1
        self._last_exception = exc
        self._last_status_code = resp.status_code if resp is not None else None

        if kind == "fatal":
            self._consecutive_fatal += 1
            self._transient_streak_started_at = None
            if resp is not None:
                self._last_fatal_response_body = (resp.text or "")[:200]
        else:
            self._consecutive_fatal = 0
            if self._transient_streak_started_at is None:
                self._transient_streak_started_at = time.monotonic()

        return kind

    def is_ready(self) -> bool:
        """For an HTTP readiness probe: has connectivity been proven and does it currently hold?"""
        if not self.has_ever_succeeded:
            return False
        if self._consecutive_fatal > 0:
            return False
        if self._transient_streak_started_at is not None:
            if time.monotonic() - self._transient_streak_started_at > NOT_READY_TRANSIENT_SECONDS:
                return False
        return True

    def should_exit(self) -> bool:
        """Should the process give up and exit non-zero right now?"""
        if not self.has_ever_succeeded:
            return self._consecutive_failures >= STARTUP_FAILURE_LIMIT
        if self._consecutive_fatal >= STEADY_STATE_FATAL_LIMIT:
            return True
        if self._transient_streak_started_at is not None:
            if time.monotonic() - self._transient_streak_started_at >= STEADY_STATE_TRANSIENT_SECONDS:
                return True
        return False

    def exit_reason(self) -> str:
        """A clear, terminal-log-friendly explanation of why should_exit() is True."""
        if not self.has_ever_succeeded:
            return (
                f"never reached control plane after {self._consecutive_failures} "
                f"attempt(s) — {self._describe_last_failure()}"
            )
        if self._consecutive_fatal >= STEADY_STATE_FATAL_LIMIT:
            return (
                f"control plane rejected request {self._consecutive_fatal}x consecutively "
                f"(HTTP {self._last_status_code}): {self._last_fatal_response_body!r}"
            )
        if self._transient_streak_started_at is not None:
            elapsed = int(time.monotonic() - self._transient_streak_started_at)
            return f"control plane unreachable for {elapsed}s — {self._describe_last_failure()}"
        return "unknown"

    def _describe_last_failure(self) -> str:
        if self._last_exception is not None:
            return f"{type(self._last_exception).__name__}: {self._last_exception}"
        if self._last_status_code is not None:
            return f"HTTP {self._last_status_code}"
        return "unknown failure"


def api_url_problem(api_url: str, tls_verify: bool) -> Optional[str]:
    """Why the runner must not talk to ``api_url``, or None. The runner token and every
    job's secrets travel on this connection, so plain HTTP is refused unless the operator
    has already switched TLS verification off (BENTRA_TLS_VERIFY=false, local development)."""
    parts = urlsplit(api_url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return f"BENTRA_API_URL must be an http(s) URL, not {api_url!r}"
    if parts.scheme == "http" and tls_verify:
        return (
            "BENTRA_API_URL is plain http://, which would send the runner token and job "
            "secrets unencrypted. Use https://, or for local development only set "
            "BENTRA_TLS_VERIFY=false"
        )
    return None

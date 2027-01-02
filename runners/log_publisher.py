"""Streams log lines and step lifecycle events from a runner to Bentra.

Lines are batched; events (``step_start``, ``step_end``, ``step_check``) are
posted individually. Both go through one ordered queue so Bentra receives
``step_start`` → lines → ``step_end`` in the order they happened.

Everything is best-effort except ``publish_plan``: the ``steps_planned`` ack
is Bentra's proceed/veto signal and must round-trip synchronously.
"""
import logging
import os
import queue as queue_mod
import threading
from datetime import datetime, timezone
from typing import Callable

import requests

from http_retry import SETUP_ATTEMPTS, RunnerSession, send_with_retry
from masking import active, mask, mask_value

logger = logging.getLogger(__name__)

# Bentra accepts up to 1000 lines in a batch.
LOG_BATCH_SIZE = max(1, min(int(os.environ.get("LOG_BATCH_SIZE", 100)), 1000))
# Lines and events waiting to be sent. When Bentra can't keep up with a step that prints
# without end, further lines are dropped at once (and counted): never kept in memory, and
# never holding the step back, which would turn a slow Bentra into a step timeout.
MAX_QUEUED_ITEMS = 20000
LOG_BATCH_FLUSH_INTERVAL = float(os.environ.get("LOG_BATCH_FLUSH_INTERVAL", 0.2))
REQUEST_TIMEOUT = 15
EVENT_ENQUEUE_SECONDS = 5
EVENT_RETRIES = 2


class LogPublisher:
    def __init__(self, api_url: str, job_id: str, headers: dict, attempt: int = 1,
                 verify: bool = True, on_cancel: Callable[[], None] = lambda: None):
        self._url = f"{api_url}/api/v1/runner/runs/{job_id}/logs/"
        self._headers = headers
        # One connection for the whole stream, not a TLS handshake per batch.
        self._session = RunnerSession()
        self._session.verify = verify
        self._dropped = 0
        self._attempt = attempt
        self._on_cancel = on_cancel  # Bentra's answer asks this job to stop (iac/cancel.py)
        self._failed = False
        self._closed = False
        self._seq = 0
        self._queue: queue_mod.Queue = queue_mod.Queue(maxsize=MAX_QUEUED_ITEMS)
        self._lock = threading.Lock()
        self._flush_lock = threading.Lock()

        if not self._post({"type": "stream_start", "attempt": attempt}, retries=SETUP_ATTEMPTS):
            logger.warning("LogPublisher: failed to send stream_start — log streaming disabled")
            self._failed = True
            return

        self._stop_event = threading.Event()
        self._flush_thread = threading.Thread(target=self._flush_loop, daemon=True)
        self._flush_thread.start()

    @property
    def failed(self) -> bool:
        return self._failed

    # -- producers -----------------------------------------------------------

    def publish_line(self, step_name: str, stream: str, content: str, step_index: int | None = None) -> None:
        """Enqueue a log line for batched publishing. Thread-safe."""
        if self._failed or self._closed:
            return
        with self._lock:
            seq = self._seq
            self._seq += 1
        line = {
            "seq": seq,
            "step_name": step_name,
            "stream": stream,
            "content": mask(content, active()),
            "timestamp": _utc_now(),
        }
        if step_index is not None:
            line["step_index"] = step_index
        try:
            self._queue.put_nowait({"kind": "line", "line": line})
        except queue_mod.Full:
            with self._lock:
                self._dropped += 1

    def publish_event(self, payload: dict) -> None:
        """Enqueue a step lifecycle event; preserves ordering relative to lines."""
        if self._failed or self._closed:
            return
        if payload.get("type") == "step_check":
            # Check messages and details can carry user-influenced values.
            payload = {**payload, "check": mask_value(payload.get("check"), active())}
        try:
            # Events carry the run's step states and are few: wait briefly for room.
            self._queue.put({"kind": "event", "payload": payload}, timeout=EVENT_ENQUEUE_SECONDS)
        except queue_mod.Full:
            logger.warning("LogPublisher: %s event dropped, the log queue is full",
                           payload.get("type"))

    def publish_plan(
        self, steps: list[dict], outputs: dict | None = None, inputs: dict | None = None
    ) -> tuple[bool, str]:
        """Synchronously send ``steps_planned`` and return Bentra's ack.

        Returns ``(True, "")`` when Bentra says proceed, else ``(False, reason)``.
        """
        if self._failed:
            return False, "log stream unavailable; cannot submit step plan"
        self._flush_batch()
        payload = {
            "type": "steps_planned",
            "steps": steps,
            **({"outputs": outputs} if outputs else {}),
            **({"inputs": inputs} if inputs else {}),
        }
        try:
            resp = send_with_retry(lambda: self._session.post(
                self._url, json=payload, headers=self._headers, timeout=REQUEST_TIMEOUT,
            ))
        except requests.RequestException as exc:
            return False, f"failed to submit step plan: {exc}"
        body = _json_or_empty(resp)
        if resp.status_code >= 400 or not body.get("proceed", False):
            return False, body.get("reason") or f"control plane answered HTTP {resp.status_code}"
        return True, ""

    # -- flushing --------------------------------------------------------------

    def _flush_loop(self) -> None:
        while not self._stop_event.is_set():
            self._stop_event.wait(timeout=LOG_BATCH_FLUSH_INTERVAL)
            self._flush_batch()

    def _flush_batch(self) -> None:
        """Drain the queue in order: consecutive lines become one ``log_batch``,
        each event is posted on its own."""
        with self._flush_lock:
            pending_lines: list[dict] = []
            while True:
                try:
                    item = self._queue.get_nowait()
                except queue_mod.Empty:
                    break
                if item["kind"] == "line":
                    pending_lines.append(item["line"])
                    if len(pending_lines) >= LOG_BATCH_SIZE:
                        self._post_lines(pending_lines)
                        pending_lines = []
                    continue
                self._post_lines(pending_lines)
                pending_lines = []
                self._post(item["payload"], retries=EVENT_RETRIES)
            self._post_lines(pending_lines)

    def _post_lines(self, lines: list[dict]) -> None:
        if lines:
            self._post({"type": "log_batch", "lines": lines})

    def _post(self, payload: dict, retries: int = 1) -> bool:
        try:
            resp = send_with_retry(lambda: self._session.post(
                self._url, json=payload, headers=self._headers, timeout=REQUEST_TIMEOUT
            ), attempts=retries)
            resp.raise_for_status()
            if _json_or_empty(resp).get("cancel") is True:
                self._on_cancel()
            return True
        except requests.RequestException:
            logger.debug("LogPublisher: failed to publish %s", payload.get("type"))
            return False

    def close(self, status: str = "success") -> None:
        """Stop the flush thread, drain remaining items, publish ``stream_end``."""
        if self._failed or self._closed:
            return
        self._closed = True
        self._stop_event.set()
        self._flush_thread.join(timeout=5)
        self._flush_batch()
        if self._dropped:
            self._post({"type": "log_batch", "lines": [{
                "seq": self._seq, "step_name": "Runner", "stream": "stderr",
                "content": f"[{self._dropped} log line(s) were dropped: Bentra could not "
                           "take them as fast as the step printed them]",
                "timestamp": _utc_now(),
            }]})
        self._post({"type": "stream_end", "status": status})
        self._session.close()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _json_or_empty(resp) -> dict:
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}

"""Saving the state an apply could not write.

An engine that can't store its new state writes it to ``errored.tfstate`` in its working
directory and fails. That file is the only record of what the apply created, and it goes with
the job's workspace, so the runner stores it before anything is cleaned up: in Bentra through
the same state address the engine used, in a customer's backend with ``state push``.

It holds every value of the state, secrets included: it is never logged, and never copied out
of the workspace.
"""
import json
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import requests

from . import backend
from .errors import IacError

STATE_FILE = "errored.tfstate"
SAVE_SECONDS = 600.0  # rides out a Bentra deploy
CALL_TIMEOUT = (10, 120)
FIRST_WAIT, MAX_WAIT = 2.0, 30.0
MAX_RETRY_AFTER = 120.0
LOCK_REQUIRED = "state_lock_required"  # a running attempt writes only under its lock
PUSH_WAITS = (5.0, 20.0)
_sleep = time.sleep  # tests patch this


def forget(directory) -> None:
    """Before an apply: a file of that name in the workflow's own files is not this apply's."""
    Path(directory, STATE_FILE).unlink(missing_ok=True)


def save(engine, block: dict, bentra_url: str, tls_verify: bool, on_line) -> bool:
    """Store the state the engine left behind, if it did. False when there was one and it is not
    stored. Raises nothing: the apply has already failed, and the log says so."""
    path = Path(engine.cwd, STATE_FILE)
    if path.is_symlink() or not path.is_file():
        return True
    on_line("stderr", "The engine could not save the state after this apply. Trying to save it "
                      "from the runner.")
    try:
        if block.get("type") == backend.HTTP:
            _Bentra(block, bentra_url, tls_verify, on_line).save(path.read_bytes())
        else:
            _push(engine, on_line)
    except (IacError, OSError) as exc:
        reason = exc if isinstance(exc, IacError) else type(exc).__name__
        on_line("stderr", f"THE STATE OF THIS APPLY WAS NOT SAVED: {reason} What the apply "
                          "created or changed may be missing from the Stack's state: compare "
                          "them before the next apply, and import what is missing.")
        return False
    path.unlink(missing_ok=True)
    on_line("stdout", "The state of this apply is saved.")
    return True


def _push(engine, on_line) -> None:
    """A customer's backend: only the engine knows how to write there."""
    engine.allow(SAVE_SECONDS)
    for wait in (*PUSH_WAITS, None):
        try:
            return engine.run("state", "push", "-lock-timeout=60s", STATE_FILE)
        except IacError as exc:
            if wait is None:
                raise
            on_line("stderr", f"{exc} Trying again in {wait:.0f} seconds.")
            _sleep(wait)


@dataclass(frozen=True)
class _Answer:
    status: int
    body: object


class _Bentra:
    def __init__(self, block: dict, bentra_url: str, tls_verify: bool,
                 on_line: Callable[[str, str], None]):
        env = backend.engine_env(block, bentra_url)
        self._state, self._lock = env["TF_HTTP_ADDRESS"], env["TF_HTTP_LOCK_ADDRESS"]
        self._session = requests.Session()
        self._session.trust_env = False  # a .netrc must not replace the state credentials
        self._session.proxies = requests.utils.get_environ_proxies(self._state)
        self._session.auth = (env["TF_HTTP_USERNAME"], env[backend.PASSWORD_ENV])
        self._session.verify = _verify(tls_verify)
        self._on_line = on_line
        self._deadline = time.monotonic() + SAVE_SECONDS

    def save(self, state: bytes) -> None:
        """Without a lock first: Bentra takes the state of an attempt it has given up on only
        that way. It names the lock the engine could not release, or asks for one, and never
        takes a write under another attempt's lock."""
        with self._session:
            answer, lock_id = self._write(state), ""
            if answer.status == 409:
                lock_id = _lock_id(answer) or (self._take_lock() if _wants_lock(answer) else "")
                if lock_id:
                    answer = self._write(state, lock_id)
            if answer.status != 200 and not (answer.status == 409 and self._is_stored(state)):
                raise IacError(f"Bentra answered HTTP {answer.status}{_reason(answer)}.")
            if lock_id:
                self._release(lock_id)

    def _write(self, state: bytes, lock_id: str = "") -> _Answer:
        return self._call("POST", self._state, data=state,
                          params={"ID": lock_id} if lock_id else None,
                          headers={"Content-Type": "application/json"})

    def _take_lock(self) -> str:
        """The id of a new lock, or of the one that is in the way; "" when there is neither."""
        lock_id = str(uuid.uuid4())
        answer = self._call("POST", self._lock, json={
            "ID": lock_id, "Operation": "OperationTypeApply",
            "Info": "saving the state the engine could not save", "Who": "bentra-runner"})
        return lock_id if answer.status == 200 else _lock_id(answer)

    def _release(self, lock_id: str) -> None:
        """Best effort: Bentra drops an attempt's lock when the attempt ends."""
        try:
            self._session.delete(self._lock, json={"ID": lock_id}, timeout=CALL_TIMEOUT,
                                 allow_redirects=False)
        except requests.RequestException as exc:
            self._on_line("stderr", f"The state lock was not released ({type(exc).__name__}).")

    def _is_stored(self, state: bytes) -> bool:
        """Whether an earlier write arrived although its answer was lost."""
        try:
            return self._call("GET", self._state).body == json.loads(state)
        except ValueError:
            return False

    def _call(self, method: str, url: str, **options) -> _Answer:
        """One request, sent again on a network error, 429 and 5xx until time is up."""
        wait = FIRST_WAIT
        while True:
            pause = wait
            try:
                response = self._session.request(method, url, timeout=CALL_TIMEOUT,
                                                 allow_redirects=False, **options)
            except requests.RequestException as exc:
                problem = f"Bentra could not be reached ({type(exc).__name__})"
            else:
                if response.status_code != 429 and response.status_code < 500:
                    return _Answer(response.status_code, _json(response))
                problem = f"Bentra answered HTTP {response.status_code}"
                pause = max(wait, _retry_after(response))
            if time.monotonic() + pause > self._deadline:
                raise IacError(f"{problem}.")
            self._on_line("stderr", f"{problem}. Trying again in {pause:.0f} seconds.")
            _sleep(pause)
            wait = min(MAX_WAIT, wait * 2)


def _lock_id(answer: _Answer) -> str:
    """The id in the lock info Bentra answers with while the state is locked."""
    held = answer.body.get("ID") if isinstance(answer.body, dict) else None
    return held if isinstance(held, str) else ""


def _wants_lock(answer: _Answer) -> bool:
    return isinstance(answer.body, dict) and LOCK_REQUIRED in (
        answer.body.get("code"), answer.body.get("error"))


def _verify(tls_verify: bool):
    if not tls_verify:
        return False
    return os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("CURL_CA_BUNDLE") or True


def _json(response):
    try:
        return response.json()
    except ValueError:
        return None


def _reason(answer: _Answer) -> str:
    """Bentra's own words for a refusal; never a body it didn't write as an error."""
    body = answer.body if isinstance(answer.body, dict) else {}
    error = body.get("error") or body.get("code")
    return f" ({error})" if isinstance(error, str) and len(error) < 300 else ""


def _retry_after(response) -> float:
    try:
        return min(MAX_RETRY_AFTER, max(0.0, float(response.headers.get("Retry-After", 0))))
    except ValueError:
        return 0.0

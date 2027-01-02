"""Running the engine.

Output goes to the step log line by line as it arrives (the log publisher masks the job's
secrets). ``show -json`` and ``state pull`` hold values, so their stdout goes to a file of
the job's own and never to a log.

Stopping: an engine that is killed mid-apply leaves resources its state doesn't know. On a
timeout, and when the run is cancelled (cancel.py), it gets SIGINT, which both engines treat
as "stop after the operation in flight and write the state", then INTERRUPT_GRACE_SECONDS,
then SIGKILL. Script steps keep proc.kill_group (SIGTERM, 10 s).
"""
import json
import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import masking

from .cancel import CancelSignal
from .errors import IacError, StepCancelled, StepTimeout

INTERRUPT_GRACE_SECONDS = 120.0
MAX_LINE_CHARS = 16384
MAX_CAPTURE_BYTES = 512 * 1024 * 1024
READER_JOIN_SECONDS = 5
CANCEL_CHECK_SECONDS = 0.5


def interrupt_group(process, grace: float = INTERRUPT_GRACE_SECONDS) -> None:
    """SIGINT to the engine and everything it started, ``grace`` seconds, then SIGKILL."""
    for sig in (signal.SIGINT, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            process.wait(timeout=grace)
            return
        except subprocess.TimeoutExpired:
            continue


def pump(pipe, emit: Callable[[str], None]) -> None:
    """Pass a pipe's lines to ``emit``. A line longer than MAX_LINE_CHARS arrives in pieces,
    cut so that no secret is split between two of them."""
    held = ""
    while True:
        piece = pipe.readline(MAX_LINE_CHARS)
        text, held = held + piece, ""
        if not text:
            break
        if piece and not text.endswith("\n"):
            text, held = masking.split_for_masking(text, masking.active())
            if len(held) > 4 * MAX_LINE_CHARS:
                text, held = text + held, ""
            if not text:
                continue
        try:
            emit(text.rstrip("\n"))
        except Exception:  # a log line that can't be sent never stops the engine
            pass
    pipe.close()


@dataclass(frozen=True)
class Outcome:
    exit_code: int
    timed_out: bool
    cancelled: bool = False


def _wait(process, timeout: float, cancel: CancelSignal | None) -> str:
    """Until the process ends ("") or has to be stopped: "timeout" or "cancelled"."""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        left = max(0.0, deadline - time.monotonic())
        try:
            process.wait(timeout=left if cancel is None else min(left, CANCEL_CHECK_SECONDS))
            return ""
        except subprocess.TimeoutExpired:
            if cancel is not None and cancel.is_set():
                return "cancelled"
            if time.monotonic() >= deadline:
                return "timeout"


def run(argv: list, cwd: str, env: dict, timeout: float, on_line: Callable[[str, str], None],
        capture_to: str | None = None, grace: float = INTERRUPT_GRACE_SECONDS,
        cancel: CancelSignal | None = None) -> Outcome:
    """Run one engine command. stdout goes to ``capture_to`` when given (not logged), else
    to ``on_line("stdout", line)``; stderr always to ``on_line("stderr", line)``."""
    sink = open(capture_to, "wb") if capture_to else None
    try:
        process = subprocess.Popen(  # argv is built by the runner; no shell
            argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            stdout=sink or subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", start_new_session=True)
    except OSError as exc:
        if sink:
            sink.close()
        raise IacError(f"The engine could not be started: {exc.strerror or exc}") from exc
    readers = [threading.Thread(target=pump, daemon=True,
                                args=(process.stderr, lambda line: on_line("stderr", line)))]
    if sink is None:
        readers.append(threading.Thread(
            target=pump, daemon=True,
            args=(process.stdout, lambda line: on_line("stdout", line))))
    for reader in readers:
        reader.start()
    stopped = ""
    try:
        stopped = _wait(process, timeout, cancel)
        if stopped:
            interrupt_group(process, grace)
    finally:
        for reader in readers:
            reader.join(timeout=READER_JOIN_SECONDS)
        if sink:
            sink.close()
    return Outcome(process.returncode if process.returncode is not None else -1,
                   timed_out=stopped == "timeout", cancelled=stopped == "cancelled")


class Engine:
    """One step's engine: the executable, its working directory and environment, the step's
    deadline and its log."""

    def __init__(self, binary: str, cwd: str, env: dict, deadline: float,
                 on_line: Callable[[str, str], None], scratch: str,
                 grace: float = INTERRUPT_GRACE_SECONDS, cancel: CancelSignal | None = None):
        self.binary = binary
        self.cwd = cwd
        self._env = env
        self._deadline = deadline
        self._on_line = on_line
        self._scratch = scratch
        self._grace = grace
        self._cancel = cancel
        self.last_exit_code = 0

    def remaining(self) -> float:
        return self._deadline - time.monotonic()

    def allow(self, seconds: float) -> None:
        """Make sure at least ``seconds`` are left, for what must run after a timeout or a
        cancel. Neither stops this engine's commands from here on."""
        self._cancel = None
        self._deadline = max(self._deadline, time.monotonic() + seconds)

    def run(self, *args: str) -> None:
        """A command whose output is the step's log. Raises IacError when it fails."""
        self._on_line("stdout", f"$ {Path(self.binary).name} {' '.join(args)}")
        self._finish(args, self._execute(args, None))

    def read_json(self, *args: str):
        """A command whose stdout is JSON that may hold values: parsed, never logged. None
        when it printed nothing."""
        target = os.path.join(self._scratch, "engine_output.json")
        try:
            self._finish(args, self._execute(args, target))
            if os.path.getsize(target) > MAX_CAPTURE_BYTES:
                raise IacError(f"The engine's {args[0]} output is too large to read.")
            with open(target, "rb") as handle:
                data = handle.read()
        finally:
            Path(target).unlink(missing_ok=True)
        if not data.strip():
            return None
        try:
            return json.loads(data)
        except ValueError as exc:
            raise IacError(f"The engine's {args[0]} output is not JSON.") from exc

    def _execute(self, args, capture_to) -> Outcome:
        if self.remaining() <= 0:
            raise StepTimeout("The step's time limit was reached.")
        if self._cancel is not None and self._cancel.is_set():
            raise StepCancelled(f"{self._cancel.reason()} before {args[0]}.")
        return run([self.binary, *args], self.cwd, self._env, self.remaining(),
                   self._on_line, capture_to=capture_to, grace=self._grace,
                   cancel=self._cancel)

    def _finish(self, args, outcome: Outcome) -> None:
        self.last_exit_code = outcome.exit_code
        if outcome.timed_out:
            raise StepTimeout(
                f"The step's time limit was reached during {args[0]}; the engine was "
                "interrupted.")
        if outcome.exit_code == 0:
            return  # also when it finished in spite of the interrupt
        if outcome.cancelled:
            raise StepCancelled(self._stopped_during(args[0], outcome.exit_code))
        raise IacError(f"{Path(self.binary).name} {args[0]} failed "
                       f"(exit code {outcome.exit_code}).")

    def _stopped_during(self, command: str, exit_code: int) -> str:
        reason = self._cancel.reason() if self._cancel else "The run was cancelled"
        if exit_code != -signal.SIGKILL:
            return f"{reason} during {command}; the engine was interrupted."
        return (f"{reason} during {command}. The engine did not stop within "
                f"{self._grace:.0f} seconds and was killed: what it was changing then may be "
                "missing from the state.")

"""Stopping the processes the runner starts."""
import os
import signal
import subprocess


def kill_group(process, grace: float = 10.0) -> None:
    """Stop a process started with start_new_session and everything it spawned."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            process.wait(timeout=grace)
            return
        except subprocess.TimeoutExpired:
            continue

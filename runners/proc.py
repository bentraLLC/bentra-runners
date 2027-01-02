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


def kill_leftovers(process) -> None:
    """Kill what a finished process left running in its group: it still has the process's
    environment and files. One that made a session of its own is not reached."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass

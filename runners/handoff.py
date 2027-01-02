"""Claimer / executor split: the pool token never reaches a workflow step.

Two containers share a pod. The **claimer** (its own uid) holds BENTRA_RUNNER_TOKEN, polls
jobs/next/, hands each job over and heartbeats it. The **executor** (another uid, no pool
token) runs the job with its attempt token only. Its PID-1 **supervisor** runs each job in a
child process; afterwards it kills every other process in the container and wipes the
writable directories, so nothing a step left behind sees the next job.

Shared files (``BENTRA_HANDOFF_DIR``, mounted in both):

* ``ctl/`` belongs to the claimer (0755): the executor can read it but not write it.
* ``ctl/lock``: the supervisor holds an exclusive flock on it from picking a job up until
  its cleanup is done. A step can neither release nor take it. The claimer waits on it
  before it claims, so it never hands a job to a container where an earlier job's process
  still runs.
* ``ctl/job.json``: the job (written only while the claimer holds the lock).
* ``ctl/stop``: no more jobs (one-job pods).

The executor's own state dir (``BENTRA_EXECUTOR_STATE_DIR``, read-only in the claimer):

* ``ready``: the supervisor has started (the claimer's first claim waits for it).
* ``ack``: the job the supervisor took; the claimer heartbeats only once it saw it.
* ``done``: the job whose cleanup is finished, written after the wipe and before the lock is
  released. A step can write these files while its job runs, but the claimer trusts ``done``
  only while it holds the lock, i.e. after the cleanup that killed that step.
"""
import fcntl
import json
import logging
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

HANDOFF_DIR = Path(os.environ.get("BENTRA_HANDOFF_DIR", "/handoff"))
STATE_DIR = Path(os.environ.get("BENTRA_EXECUTOR_STATE_DIR", "/executor-state"))
WIPE_DIRS = tuple(
    Path(p) for p in os.environ.get(
        "BENTRA_EXECUTOR_WIPE_DIRS", "/workspace:/tmp:/home/runner:/dev/shm"
    ).split(":") if p
)
JOB_FILE, LOCK_FILE, STOP_FILE = "job.json", "lock", "stop"
ACK_FILE, DONE_FILE, READY_FILE = "ack", "done", "ready"
POLL_SECONDS = 0.2
KILL_TIMEOUT_SECONDS = 30
READY_TIMEOUT_SECONDS = 600
EXECUTOR_GONE_SECONDS = 60
PR_SET_DUMPABLE = 4
# The pool's plan key on its way to one job's process. The claimer alone keeps it: the
# executor's environment and files are within a step's reach, since both run as one user.
PLAN_KEY_ENV, PLAN_KEY_FIELD = "RUNNER_PLAN_KEY", "runner_plan_key"
START_TIMEOUT_SECONDS = 120
# How long the executor waits for the claimer to take the job's content back out of the handoff.
WITHDRAW_TIMEOUT_SECONDS = 60
HEARTBEAT_SECONDS = 45
# A job's process handles SIGTERM only once it has started; before that the signal kills it.
SIGNAL_AFTER_SECONDS = 10.0


def control_dir(root: Path = HANDOFF_DIR) -> Path:
    return root / "ctl"


def _flock(fd: int, blocking: bool = True) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def _unlock(fd: int) -> None:
    fcntl.flock(fd, fcntl.LOCK_UN)


def _write_new(dir_fd: int, name: str, text: str) -> None:
    """Write `name` in the directory `dir_fd` by renaming a fresh file over it: never
    through a link someone left."""
    tmp = f".{name}.{os.getpid()}.{time.monotonic_ns()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644,
                 dir_fd=dir_fd)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)


def _read(dir_fd: int, name: str) -> str | None:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except (FileNotFoundError, NotADirectoryError, OSError):
        return None
    with os.fdopen(fd) as f:
        return f.read()


def _exists(dir_fd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def _unlink(dir_fd: int, name: str) -> None:
    try:
        os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        pass


def _open_dir(path: Path) -> int:
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


def _own_control_dir(path: Path) -> int:
    """The claimer's control dir, opened once: everything after goes through this fd, so a
    step that renames or replaces the path (the shared volume's root may be writable by the
    executor) changes nothing. One left by someone else is replaced."""
    try:
        if os.lstat(path).st_uid != os.getuid():
            shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()
    except FileNotFoundError:
        pass
    path.mkdir(mode=0o755, parents=True, exist_ok=True)
    fd = _open_dir(path)
    if os.fstat(fd).st_uid != os.getuid():
        raise RuntimeError(f"{path} is not owned by the claimer")
    os.fchmod(fd, 0o755)  # nosec B103: the executor (another uid) must read it, never write
    return fd


def _with_plan_key(job: dict) -> dict:
    """The job with the plan key when its Stack's plans are encrypted by the runner. Never a
    key that came with the job: Bentra must not choose it."""
    job, _sent = _without_plan_key(job)
    stack = job.get("stack")
    key = os.environ.get(PLAN_KEY_ENV, "")
    wanted = isinstance(stack, dict) and stack.get("plan_encryption") == "runner"
    return {**job, PLAN_KEY_FIELD: key} if key and wanted else job


def _without_plan_key(job: dict) -> tuple[dict, str]:
    rest = {name: value for name, value in job.items() if name != PLAN_KEY_FIELD}
    return rest, str(job.get(PLAN_KEY_FIELD) or "")


def adopt_plan_key(job: dict) -> dict:
    """In the job's own process (undumpable, and its steps don't inherit the key)."""
    job, key = _without_plan_key(job)
    if key:
        os.environ[PLAN_KEY_ENV] = key
    return job


class Claimer:
    """The side with the pool token. `claim()` returns the next job or None (nothing
    queued); `heartbeat(job)` renews its lease; both are the caller's HTTP calls."""

    def __init__(self, claim: Callable[[], dict | None], heartbeat: Callable[[dict], None],
                 handoff_dir: Path = HANDOFF_DIR, state_dir: Path = STATE_DIR,
                 clock=time.monotonic, sleep=time.sleep):
        self._claim, self._heartbeat = claim, heartbeat
        self._state = state_dir
        self._clock, self._sleep = clock, sleep
        self._ctl = _own_control_dir(control_dir(handoff_dir))
        if not _exists(self._ctl, LOCK_FILE):
            _write_new(self._ctl, LOCK_FILE, "")
        self._fd = os.open(LOCK_FILE, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=self._ctl)
        _unlink(self._ctl, STOP_FILE)
        self._executor_ready = False

    def run_once(self, stop_when_idle: bool = False) -> bool:
        """Claim and see one job through. False when nothing was queued."""
        self._wait_ready()
        _flock(self._fd)  # the executor is idle and clean
        try:
            _unlink(self._ctl, JOB_FILE)
            job = self._claim()
            if job is None:
                if stop_when_idle:
                    _write_new(self._ctl, STOP_FILE, "")
                return False
            _write_new(self._ctl, JOB_FILE, json.dumps(_with_plan_key(job)))
        finally:
            _unlock(self._fd)
        self._wait_done(job)
        return True

    def stop(self) -> None:
        _flock(self._fd)
        try:
            _write_new(self._ctl, STOP_FILE, "")
        finally:
            _unlock(self._fd)

    def _wait_ready(self) -> None:
        """Before the first claim: the supervisor has started (it skips a job file it finds
        at start, so a job written before it ran would be lost). Raises after
        READY_TIMEOUT_SECONDS: an executor that never comes up must not hang the pod."""
        deadline = self._clock() + READY_TIMEOUT_SECONDS
        while not self._executor_ready:
            self._executor_ready = _state_file(self._state, READY_FILE) is not None
            if self._executor_ready:
                return
            if self._clock() >= deadline:
                raise RuntimeError(f"The executor did not start within {READY_TIMEOUT_SECONDS}s")
            self._sleep(POLL_SECONDS)

    def _wait_done(self, job: dict) -> None:
        """Until the supervisor reports `job` done. It writes `done` after its cleanup, while
        it still holds the lock, so the lock free plus `done` naming the job means nothing
        from the job is left. Heartbeats once the job is seen taken (`ack`), so a dead
        executor can't keep an attempt alive."""
        job_id = str(job.get("job_id", ""))
        started = False
        give_up = self._clock() + START_TIMEOUT_SECONDS
        next_beat = self._clock() + HEARTBEAT_SECONDS
        gone_since = None
        while True:
            if _flock(self._fd, blocking=False):
                try:
                    if _state_file(self._state, DONE_FILE) == job_id:
                        return
                    if not started and self._clock() >= give_up:
                        logger.error("Executor did not take job %s within %ss; Bentra's "
                                     "reaper will end it", job_id, START_TIMEOUT_SECONDS)
                        return
                    # Taken, lock free, not done: the supervisor died mid-job. Give a
                    # restarted one time to mark it done, then let the reaper have it.
                    if started:
                        gone_since = gone_since or self._clock()
                        if self._clock() - gone_since >= EXECUTOR_GONE_SECONDS:
                            logger.error("Executor stopped during job %s; Bentra's reaper "
                                         "will end it", job_id)
                            self._executor_ready = False
                            return
                finally:
                    _unlock(self._fd)
            else:
                gone_since = None
            if not started and _state_file(self._state, ACK_FILE) == job_id:
                started = True
                # Steps can read this file: only the id stays, for a restarted supervisor.
                _write_new(self._ctl, JOB_FILE, json.dumps({"job_id": job_id}))
            if started and self._clock() >= next_beat:
                try:
                    self._heartbeat(job)
                except Exception as exc:  # best effort: the reaper allows 300 s
                    logger.warning("Heartbeat failed: %s", exc)
                next_beat = self._clock() + HEARTBEAT_SECONDS
            self._sleep(POLL_SECONDS)


class Supervisor:
    """The executor's PID 1. `run_job(job)` runs one job (a child process) and returns its
    exit code."""

    def __init__(self, run_job: Callable[[dict], int], handoff_dir: Path = HANDOFF_DIR,
                 state_dir: Path = STATE_DIR, wipe_dirs=WIPE_DIRS, sleep=time.sleep,
                 prepare: Callable[[dict, Callable[[], None]], dict] | None = None):
        self._run_job = run_job
        # Runs before the job's process, with the cleanup to call between its own steps
        # (env_prepare.py: module environments for the sealed cache).
        self._prepare = prepare
        self._ctl_path, self._state = control_dir(handoff_dir), state_dir
        self._ctl = None
        self._wipe_dirs = (*wipe_dirs, state_dir)
        self._sleep = sleep
        self._fd = None

    def serve(self, once: bool = False) -> int:
        """Run jobs until the claimer says stop (or after one job with `once`)."""
        make_undumpable()
        self._cleanup()  # a container restart keeps emptyDirs: start clean
        self._ctl, self._fd = self._open_control()
        state = _open_dir(self._state)
        _flock(self._fd)
        try:
            # A job file found at start is one a crashed container may have half run: never
            # run it again (the reaper ends that attempt); tell the claimer it is done.
            stale = self._take(None)
            last_job = str(stale.get("job_id", "")) if stale else None
            if last_job:
                _write_new(state, DONE_FILE, last_job)
            _write_new(state, READY_FILE, "")
        finally:
            _unlock(self._fd)
        last_code = 0
        while True:
            _flock(self._fd)
            try:
                if _exists(self._ctl, STOP_FILE):
                    return last_code
                job = self._take(last_job)
                if job is not None:
                    last_job = str(job.get("job_id", ""))
                    _write_new(state, ACK_FILE, last_job)
                    try:
                        if self._withdrawn(last_job):
                            last_code = self._run_prepared(job)
                    finally:
                        self._cleanup()  # CleanupError: no `done`; the container is replaced
                    _write_new(state, DONE_FILE, last_job)
                    _write_new(state, READY_FILE, "")  # the wipe removed it
            finally:
                _unlock(self._fd)
            if job is not None and once:
                return last_code
            self._sleep(0.5 if job is None else POLL_SECONDS)  # let the claimer take the lock

    def _run_prepared(self, job: dict) -> int:
        """Module code runs while environments are prepared, so the plan key stays out."""
        job, key = _without_plan_key(job)
        if self._prepare is not None:
            job = self._prepare(job, self._cleanup)
        return self._run_job({**job, PLAN_KEY_FIELD: key} if key else job)

    def _open_control(self) -> tuple[int, int]:
        """(control dir fd, lock fd), opened once; refuses a control dir the executor's own
        uid made (a step could have planted one)."""
        while True:
            try:
                ctl = _open_dir(self._ctl_path)
            except (FileNotFoundError, NotADirectoryError):
                self._sleep(0.5)  # the claimer creates it
                continue
            if os.fstat(ctl).st_uid == os.getuid() and os.getuid() != _claimer_uid():
                os.close(ctl)
                logger.error("Ignoring %s: it is not the claimer's", self._ctl_path)
                self._sleep(0.5)
                continue
            try:
                return ctl, os.open(LOCK_FILE, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=ctl)
            except FileNotFoundError:
                os.close(ctl)
                self._sleep(0.5)

    def _take(self, last_job):
        raw = _read(self._ctl, JOB_FILE)
        try:
            job = json.loads(raw) if raw else None
        except ValueError:
            logger.error("Ignoring an unreadable job file")
            return None
        if not isinstance(job, dict) or str(job.get("job_id", "")) == last_job:
            return None
        return job

    def _withdrawn(self, job_id: str) -> bool:
        """Wait until the claimer has taken the job out of the handoff file, which any step or
        module could read: its attempt token opens the job's secrets and its workflow's identity.
        False (the job must not run; Bentra's reaper ends it) when that doesn't happen."""
        deadline = time.monotonic() + WITHDRAW_TIMEOUT_SECONDS
        while True:
            raw = _read(self._ctl, JOB_FILE)
            if raw is None or raw == json.dumps({"job_id": job_id}):
                return True
            if time.monotonic() >= deadline:
                logger.error("Job %s was not run: the claimer left it readable to its steps",
                             job_id)
                return False
            self._sleep(POLL_SECONDS)

    def _cleanup(self) -> None:
        kill_everything_else()
        for root in self._wipe_dirs:
            wipe(root)


MAX_STATE_BYTES = 256


def _state_file(state_dir: Path, name: str) -> str | None:
    """A small regular file the executor wrote, or None. A step can plant anything there
    while its job runs (a FIFO, a link to /dev/zero), so: no links, never block, regular
    files only, at most MAX_STATE_BYTES."""
    try:
        fd = os.open(state_dir / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        return os.read(fd, MAX_STATE_BYTES).decode("utf-8", "replace")
    except OSError:
        return None
    finally:
        os.close(fd)


def _claimer_uid() -> int:
    """The claimer's uid (the image's appuser); a test or dev setup running both as one user
    sets BENTRA_CLAIMER_UID to it."""
    return int(os.environ.get("BENTRA_CLAIMER_UID", "1000"))


def kill_everything_else() -> None:
    """SIGKILL every other process in the container and reap them. Only as PID 1 of the
    container's own PID namespace; anywhere else kill(-1) would reach the user's other
    processes, so it is skipped."""
    if os.getpid() != 1:
        logger.warning("Supervisor is not PID 1: leftover step processes are not killed")
        return
    deadline = time.monotonic() + KILL_TIMEOUT_SECONDS
    while True:
        try:
            os.kill(-1, signal.SIGKILL)  # the kernel blocks forks while it signals
        except ProcessLookupError:
            return  # nothing left to signal
        reap_children()
        if time.monotonic() >= deadline:
            raise CleanupError("processes survived SIGKILL (stuck in the kernel?)")
        time.sleep(0.05)


def reap_children() -> None:
    """Reap every exited child without blocking (PID 1 inherits a job's orphans)."""
    while True:
        try:
            pid, _status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
            return


def wipe(root: Path) -> None:
    """Remove everything inside `root` (a mount point stays). Fails closed: a step can leave
    read-only trees (chmod 555, Go's module cache), so permissions are opened and the removal
    retried, and anything still there raises CleanupError."""
    def make_writable_and_retry(function, path, _exc):
        try:
            os.chmod(os.path.dirname(path), 0o700)
            if not os.path.islink(path):
                os.chmod(path, 0o700)
        except OSError:
            pass
        function(path)

    try:
        entries = list(os.scandir(root))
    except FileNotFoundError:
        return
    for entry in entries:
        try:
            if entry.is_dir(follow_symlinks=False):
                os.chmod(entry.path, 0o700)
                shutil.rmtree(entry.path, onexc=make_writable_and_retry)
            else:
                os.unlink(entry.path)
        except OSError as exc:
            logger.warning("Could not remove %s: %s", entry.path, exc)
    left = [e.name for e in os.scandir(root)]
    if left:
        raise CleanupError(f"{root} is not empty after the wipe: {', '.join(sorted(left)[:5])}")


class CleanupError(RuntimeError):
    """A job's leftovers could not be removed: the executor exits instead of taking another
    job (its container is replaced; the claimer moves on)."""


def make_undumpable() -> None:
    """PR_SET_DUMPABLE 0: /proc/<pid> becomes root-owned, so a step (same uid) can't ptrace
    this process, write its memory or read its fds, whatever kernel.yama.ptrace_scope is.
    Linux only; reset by execve, so the job's process calls it too and steps are unaffected."""
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "prctl(PR_SET_DUMPABLE) failed")
    except (OSError, AttributeError) as exc:
        if sys.platform.startswith("linux"):
            raise
        logger.debug("Not on Linux, this process stays dumpable: %s", exc)


def run_job_in_child(job: dict, worker_path: str = "/app/worker.py",
                     wind_down: Callable[[], bool] = lambda: False) -> int:
    """One job in a fresh interpreter, the job on stdin (never in its environment). The
    platform's SIGTERM reaches PID 1 only: once ``wind_down()`` says the container's time is
    nearly up, the job's process gets one, and stops its engine before SIGKILL comes."""
    started, told = time.monotonic(), False
    process = subprocess.Popen(
        [sys.executable, worker_path, "--run-job"], stdin=subprocess.PIPE, text=True,
    )
    try:
        process.stdin.write(json.dumps(job))
        process.stdin.close()
    except BrokenPipeError:
        pass
    # As PID 1 the supervisor also inherits every process the job orphans: reap them as they
    # exit, so a step that forks a lot can't fill the pid table with zombies.
    while process.poll() is None:
        if os.getpid() == 1:
            reap_children()
        if not told and time.monotonic() - started >= SIGNAL_AFTER_SECONDS and wind_down():
            process.send_signal(signal.SIGTERM)
            told = True
        time.sleep(0.5)
    return process.returncode

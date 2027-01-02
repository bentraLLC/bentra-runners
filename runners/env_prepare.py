"""Build a job's missing module environments before its own process starts, so they can go
into the sealed cache (sealing.py).

The executor's supervisor does this per pinned module, with nothing else running:

1. a **plan** child verifies the package and works out the environment's key. It runs no
   module code, so what it reports can be trusted;
2. if that environment isn't sealed yet, a **build** child builds it (module_env.py). This
   one runs the module's installs and setup script;
3. the supervisor kills whatever the build left running, offers the result to the keeper
   under the key from step 1, and wipes the executor's directories.

Each build starts from a wiped container and can only ever be stored under its own key. The
job's process then finds the sealed environments, or builds what is missing itself, exactly
as it does when there is no cache.
"""
import json
import logging
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import masking
import module_env
import sealing
from module_manager import ModuleError, ModuleManager, default_cache_dir

logger = logging.getLogger(__name__)

RESULT_FILE = "prepare.json"
MAX_RESULT_BYTES = 512 * 1024
MAX_LOG_LINES = 300
CHILD_TIMEOUT = module_env.PREPARE_TIMEOUT * 3 + 300
ATTEMPT_TOKEN_HEADER = "X-Attempt-Token"
PLAN_KEY_NAMES = ("RUNNER_PLAN_KEY", "RUNNER_PLAN_KEY_FILE")


# -- the supervisor's side ---------------------------------------------------------------

class EnvPreparer:
    def __init__(self, state_dir: Path, kill, sealer, worker_path: str = "/app/worker.py",
                 run_child=None):
        """``sealer`` holds the cache's locks since before the first job (None: this
        executor has no sealed cache, and nothing here runs)."""
        self._state_dir, self._kill = Path(state_dir), kill
        self._worker_path = worker_path
        self._run_child = run_child or self._spawn
        self._sealer = sealer

    def prepare(self, job: dict, cleanup) -> dict:
        """The job, with a note for each environment built here. A failure only means the
        job builds that environment itself; only losing the cache's locks raises."""
        locks = [lock for lock in job.get("modules") or [] if isinstance(lock, dict)]
        if not locks or self._sealer is None:
            return job
        notes = []
        for lock in locks:
            try:
                note = self._prepare_one(job, lock, cleanup)
            except sealing.SealError:
                raise  # the locks are gone: the executor stops rather than run a job
            except Exception:
                logger.exception("Preparing a module environment failed")
                cleanup()
                note = None
            if note:
                notes.append(note)
        return {**job, "prepared_environments": notes} if notes else job

    def _prepare_one(self, job: dict, lock: dict, cleanup) -> dict | None:
        plan = self._run_child("plan", job, lock)
        key = str((plan or {}).get("key", ""))
        if not plan or not plan.get("needs_environment") or plan.get("sealed") or not key:
            return None
        built = self._run_child("build", job, lock) or {}
        self._kill()
        sealed = bool(built.get("ok")) and self._sealer.seal(
            key, sealing.SOURCE_DIR / key)
        cleanup()
        lines = [str(line) for line in built.get("lines") or []][-MAX_LOG_LINES:]
        return {"label": str(plan.get("label", "")), "key": key, "sealed": sealed,
                "lines": lines}

    def _spawn(self, mode: str, job: dict, lock: dict) -> dict | None:
        result_path = self._state_dir / RESULT_FILE
        result_path.unlink(missing_ok=True)
        payload = {"mode": mode, "job": job, "lock": lock, "result_path": str(result_path)}
        process = subprocess.Popen(
            [sys.executable, self._worker_path, "--prepare-env"], stdin=subprocess.PIPE,
            text=True, env=_without_plan_key(os.environ))
        try:
            process.stdin.write(json.dumps(payload))
            process.stdin.close()
        except BrokenPipeError:
            pass
        try:
            process.wait(timeout=CHILD_TIMEOUT)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            return None
        result = _read_result(result_path)
        result_path.unlink(missing_ok=True)
        return result if process.returncode == 0 else None


def _without_plan_key(environ) -> dict:
    """A build needs no plan key, and the module's setup runs under it."""
    return {name: value for name, value in environ.items() if name not in PLAN_KEY_NAMES}


def _read_result(path: Path) -> dict | None:
    """What a child reported: a regular file of bounded size, never a link."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_RESULT_BYTES:
            return None
        with os.fdopen(fd, "rb", closefd=False) as handle:
            result = json.loads(handle.read(MAX_RESULT_BYTES))
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)
    return result if isinstance(result, dict) else None


# -- the children ------------------------------------------------------------------------

def run_child(payload: dict, api_url: str, session, secrets_client) -> int:
    """``--prepare-env``: plan or build one module's environment and report to a file."""
    job, lock = payload["job"], payload["lock"]
    job_id = str(job["job_id"])
    session.headers[ATTEMPT_TOKEN_HEADER] = str(job.get("attempt_token") or "")
    manager = ModuleManager(api_url, session, default_cache_dir())
    packages = tempfile.mkdtemp(prefix="modules_")
    workflow_id = str(job.get("workflow_id") or "")
    try:
        if payload["mode"] == "plan":
            result = manager.plan(job_id, lock, packages,
                                  module_env.BuildContext(workflow_id=workflow_id))
        else:
            result = _build(manager, job_id, lock, packages, workflow_id, secrets_client)
    except (ModuleError, RuntimeError, KeyError) as exc:
        logger.warning("Environment not prepared ahead of the job: %s",
                       masking.mask(str(exc), masking.active()))
        return 1
    Path(payload["result_path"]).write_text(json.dumps(result), encoding="utf-8")
    return 0


def _build(manager, job_id, lock, packages, workflow_id, secrets_client) -> dict:
    variables = secrets_client.fetch_run_secrets(job_id)
    masking.add_active(secrets_client.secret_values)
    lines = []

    def log(message):
        masked = masking.mask(str(message), masking.active())
        lines.append(masked)
        logger.info(masked)

    started = time.monotonic()
    manager.prepare(job_id, lock, packages, log=log, build=module_env.BuildContext(
        variables=dict(variables), secret_names=frozenset(secrets_client.secret_names),
        workflow_id=workflow_id))
    lines.append(f"Built in {time.monotonic() - started:.0f}s, before the job started.")
    return {"ok": True, "lines": [masking.mask(line, masking.active())
                                  for line in lines[-MAX_LOG_LINES:]]}

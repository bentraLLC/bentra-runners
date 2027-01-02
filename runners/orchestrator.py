#!/usr/bin/env python3
"""
Bentra Docker Orchestrator

Polls GET /api/v1/runner/jobs/next/ and spawns a fresh worker container for
each job, maintaining at most BENTRA_MAX_REPLICAS concurrent containers.
Jobs that arrive while all slots are busy are held in a local queue.

Required env vars:
  BENTRA_API_URL          Bentra control-plane URL (no trailing slash)
  BENTRA_RUNNER_TOKEN     Bearer token (rnr_...)

Optional env vars:
  BENTRA_MAX_REPLICAS     Max concurrent worker containers  (default: 5, cap: 10)
  BENTRA_RUNNER_IMAGE     Docker image for workers          (default: bentra-runner:latest)
  BENTRA_RUNNER_NAME      Runner name reported to API       (default: hostname)
  BENTRA_RUNNER_LABELS    Comma-separated labels            (default: "")
  BENTRA_TLS_VERIFY       "false" to skip TLS verification  (default: "true")
  DOCKER_NETWORK          Docker network for workers        (default: bridge)
  BENTRA_WORKER_MEMORY    Memory limit per worker container (default: 2g)
  BENTRA_WORKER_CPUS      CPU limit per worker container    (default: 2)
  BENTRA_WORKER_PIDS      Process limit per worker container (default: 1024)
  BENTRA_WORKER_TMP_SIZE  Size of a worker's /tmp (in memory) (default: 1g)
  BENTRA_WORKER_READ_ONLY "false" for a writable root filesystem (default: "true")
  POLL_INTERVAL           Seconds between polls when idle   (default: 5)
  RUNNER_VERSION          Version string                    (default: dev)
  LOG_LEVEL               Logging level                     (default: INFO)
"""

import io
import json
import logging
import os
import queue
import signal
import socket
import sys
import tarfile
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Optional

import docker
import requests

from control_plane_health import ConnectivityTracker, api_url_problem

# Exit code for control-plane connectivity/protocol failures — matches
# worker.py's EXIT_INFRASTRUCTURE convention.
EXIT_INFRASTRUCTURE = 2

# ── Configuration ─────────────────────────────────────────────────────────────

BENTRA_API_URL: str = os.environ.get("BENTRA_API_URL", "").rstrip("/")
BENTRA_RUNNER_TOKEN: str = os.environ.get("BENTRA_RUNNER_TOKEN", "")
BENTRA_RUNNER_IMAGE: str = os.environ.get("BENTRA_RUNNER_IMAGE", "bentra-runner:latest")
BENTRA_RUNNER_NAME: str = (
    os.environ.get("BENTRA_RUNNER_NAME", "") or socket.gethostname()
)
BENTRA_RUNNER_LABELS: str = os.environ.get("BENTRA_RUNNER_LABELS", "")
_tls_raw: str = os.environ.get("BENTRA_TLS_VERIFY", "true").lower()
BENTRA_TLS_VERIFY: bool = _tls_raw not in ("false", "0", "no")
DOCKER_NETWORK: str = os.environ.get("DOCKER_NETWORK", "bridge")
POLL_INTERVAL: float = float(os.environ.get("POLL_INTERVAL", "5"))
RUNNER_VERSION: str = os.environ.get("RUNNER_VERSION", "dev")
LOG_LEVEL: str = os.environ.get("LOG_LEVEL", "INFO")

_MAX_REPLICAS_RAW: int = int(os.environ.get("BENTRA_MAX_REPLICAS", "5"))
MAX_REPLICAS: int = max(1, min(_MAX_REPLICAS_RAW, 10))  # hard cap at 10

ORCHESTRATOR_INSTANCE_ID: str = os.environ.get("HOSTNAME", socket.gethostname())

# What a worker container may use. A job's steps are the customer's code: every limit here
# is one the container can't lift for itself.
WORKER_MEMORY: str = os.environ.get("BENTRA_WORKER_MEMORY", "2g")
WORKER_CPUS: float = float(os.environ.get("BENTRA_WORKER_CPUS", "2"))
WORKER_PIDS: int = int(os.environ.get("BENTRA_WORKER_PIDS", "1024"))
WORKER_TMP_SIZE: str = os.environ.get("BENTRA_WORKER_TMP_SIZE", "1g")
WORKER_READ_ONLY: bool = (
    os.environ.get("BENTRA_WORKER_READ_ONLY", "true").lower() not in ("false", "0", "no")
)
# The image's runner user and the directories it owns (runners/Dockerfile).
WORKER_UID = 1000
WORKER_HOME = "/home/appuser"
WORKER_WORKSPACE = "/workspace"
# Settings of infrastructure steps (runners/iac/engines.py) a worker container inherits from
# the orchestrator. Not RUNNER_PLAN_KEY: `docker inspect` shows a container's environment, so
# the key goes in as a file next to the job (PLAN_KEY_FILE_NAME), read and deleted by the
# worker before any step runs.
IAC_PASSTHROUGH_ENV = ("RUNNER_IAC_MIRROR_OPENTOFU", "RUNNER_IAC_MIRROR_TERRAFORM")
JOB_DIR = "/handoff"
JOB_FILE_NAME = "job.json"
PLAN_KEY_FILE_NAME = "plan.key"
MANAGED_LABEL = "bentra.managed"
RUNNER_LABEL = "bentra.runner_name"
# Worker exit codes after which the worker itself has told Bentra how the job ended.
REPORTED_EXIT_CODES = (0, 1)
COMPLETION_ATTEMPTS = 3
SWEEP_AFTER_SECONDS = 300

# ── Logging ───────────────────────────────────────────────────────────────────

_level = getattr(logging, LOG_LEVEL.upper(), None)
logging.basicConfig(
    level=_level if isinstance(_level, int) else logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("orchestrator")


# ── Banner ────────────────────────────────────────────────────────────────────

def _print_banner(version: str) -> None:
    G = "\033[92m"
    C = "\033[96m"
    Y = "\033[93m"
    R = "\033[0m"

    print(
        f"\n{G}"
        "  ██████╗  ███████╗ ███╗   ██╗ ████████╗ ██████╗   █████╗ \n"
        "  ██╔══██╗ ██╔════╝ ████╗  ██║ ╚══██╔══╝ ██╔══██╗ ██╔══██╗\n"
        "  ██████╔╝ █████╗   ██╔██╗ ██║    ██║    ██████╔╝ ███████║\n"
        "  ██╔══██╗ ██╔══╝   ██║╚██╗██║    ██║    ██╔══██╗ ██╔══██║\n"
        "  ██████╔╝ ███████╗ ██║ ╚████║    ██║    ██║  ██║ ██║  ██║\n"
        f"  ╚═════╝  ╚══════╝ ╚═╝  ╚═══╝    ╚═╝    ╚═╝  ╚═╝ ╚═╝  ╚═╝{R}\n"
    )

    host = (BENTRA_API_URL.replace("https://", "").replace("http://", "")
            or "not configured")[:32]

    lw, rw = 32, 14
    h = "═"
    print(
        f"{C}"
        f"  ╔{h*lw}╦{h*rw}╗\n"
        f"  ║{Y}{'  docker orchestrator'.ljust(lw)}{C}║{Y}{'  v' + version:14}{C}║\n"
        f"  ║{''.ljust(lw)}╠{h*rw}╣\n"
        f"  ╠{h*lw}╣{Y}{'  orchestrator':14}{C}║\n"
        f"  ║{Y}{'  ' + host:32}{C}║{'  mode':14}║\n"
        f"  ╠{h*lw}╬{h*rw}╣\n"
        f"  ║{Y}{'  max replicas: ' + str(MAX_REPLICAS):32}{C}║{Y}{'  poll: ' + str(int(POLL_INTERVAL)) + 's':14}{C}║\n"
        f"  ╚{h*lw}╩{h*rw}╝\n"
        f"{R}"
    )


# ── Orchestrator ──────────────────────────────────────────────────────────────

DRAIN_CHECK_SECONDS = 2
HEARTBEAT_SECONDS = 45


class Orchestrator:
    """
    Polls Bentra API for jobs and dispatches each to a fresh Docker worker
    container. Keeps at most MAX_REPLICAS containers running concurrently.
    Excess jobs are buffered in a local queue (maxsize = MAX_REPLICAS).
    """

    # What Bentra is told: the workers' version, since they run the jobs.
    _version: str = RUNNER_VERSION

    def __init__(self) -> None:
        self._session = requests.Session()
        self._session.verify = BENTRA_TLS_VERIFY
        self._session.headers.update({
            "Authorization": f"Bearer {BENTRA_RUNNER_TOKEN}",
            "X-Runner-Instance-Id": ORCHESTRATOR_INSTANCE_ID,
            "X-Runner-Name": BENTRA_RUNNER_NAME,
        })

        self._docker = docker.from_env()
        self._connectivity = ConnectivityTracker()

        # container_name → Container; mutated only under _lock
        self._active: dict[str, docker.models.containers.Container] = {}
        # container_name → the job it runs: the orchestrator heartbeats it, since the worker
        # has no pool token. Mutated only under _lock.
        self._jobs: dict[str, dict] = {}
        self._lock = threading.Lock()

        # Bounded queue — never buffer more jobs than MAX_REPLICAS
        self._job_queue: queue.Queue = queue.Queue(maxsize=MAX_REPLICAS)

        self._shutdown = threading.Event()
        # The monitor outlives the shutdown signal: while claimed jobs drain it still
        # notices finished workers and renews the leases of running ones.
        self._monitor_stop = threading.Event()

        # Failure reports in flight: sent off the monitor thread (a slow Bentra must not
        # hold up other jobs' heartbeats) and waited for before the process exits.
        self._reports: list[threading.Thread] = []

        self._monitor_thread = threading.Thread(
            target=self._monitor_containers,
            daemon=True,
            name="monitor",
        )

    # ── Public ────────────────────────────────────────────────────────────────

    def run(self) -> None:
        """Main orchestration loop. Blocks until shutdown signal."""
        _print_banner(RUNNER_VERSION)
        logger.info(
            f"Orchestrator ready — image={BENTRA_RUNNER_IMAGE} "
            f"max_replicas={MAX_REPLICAS} network={DOCKER_NETWORK} "
            f"poll_interval={POLL_INTERVAL}s"
        )
        self._read_worker_version()
        self._report_health("idle")
        self._sweep_exited()
        self._monitor_thread.start()

        try:
            while not self._shutdown.is_set():
                self._dispatch_queued_jobs()

                with self._lock:
                    active_count = len(self._active)
                queued_count = self._job_queue.qsize()
                total_committed = active_count + queued_count

                if total_committed < MAX_REPLICAS:
                    job = self._poll_once()
                    if self._connectivity.should_exit():
                        logger.error(f"FATAL: {self._connectivity.exit_reason()} — exiting")
                        sys.exit(EXIT_INFRASTRUCTURE)
                    if job is not None:
                        self._enqueue_or_spawn(job)
                    else:
                        # No job available — wait before next poll
                        self._shutdown.wait(POLL_INTERVAL)
                else:
                    logger.debug(
                        f"At capacity (active={active_count} queued={queued_count}), "
                        f"skipping poll"
                    )
                    self._shutdown.wait(POLL_INTERVAL)

        except KeyboardInterrupt:
            pass
        finally:
            self._drain()
            self._monitor_stop.set()
            for report in list(self._reports):
                report.join(timeout=60)
            self._report_health("idle")

    def _drain(self) -> None:
        """Shutting down: claim nothing new, but start every job already claimed (Bentra can't
        take one back) and wait until all worker containers have finished."""
        logger.info("Orchestrator shutting down — finishing claimed jobs and active workers")
        while True:
            self._dispatch_queued_jobs()
            with self._lock:
                active_count = len(self._active)
            if active_count == 0 and self._job_queue.empty():
                break
            time.sleep(DRAIN_CHECK_SECONDS)  # the monitor thread prunes finished containers
        logger.info("All workers finished")

    def _read_worker_version(self) -> None:
        """The version stamped on the worker image: Bentra hands out jobs by it, and the image
        may be another release than this orchestrator. One without a stamp (a local build)
        counts as this orchestrator's."""
        try:
            image = self._docker.images.get(BENTRA_RUNNER_IMAGE)
        except (docker.errors.DockerException, requests.exceptions.RequestException) as e:
            logger.debug(f"The worker image could not be read: {type(e).__name__}")
            return
        variables = dict(entry.partition("=")[::2] for entry in
                         (image.attrs.get("Config") or {}).get("Env") or [])
        version = variables.get("RUNNER_VERSION", "dev")
        version = RUNNER_VERSION if version in ("", "dev") else version
        if version != self._version:
            logger.info(f"Worker image {BENTRA_RUNNER_IMAGE} is version {version}")
        self._version = version

    # ── Polling ───────────────────────────────────────────────────────────────

    def _poll_once(self) -> Optional[dict]:
        """
        Poll GET /api/v1/runner/jobs/next/ once.
        Returns a job dict (HTTP 200) or None (HTTP 204 / error).
        """
        self._read_worker_version()
        try:
            resp = self._session.get(
                f"{BENTRA_API_URL}/api/v1/runner/jobs/next/",
                headers={"X-Runner-Version": self._version},
                timeout=35,
            )
        except requests.exceptions.RequestException as e:
            self._connectivity.record_failure(exc=e)
            logger.warning(f"Poll request failed: {e}")
            return None

        if resp.status_code == 204:
            self._connectivity.record_success()
            return None
        if not resp.ok:
            self._connectivity.record_failure(resp=resp)
            logger.warning(f"Unexpected poll status {resp.status_code}: {(resp.text or '')[:200]}")
            return None

        self._connectivity.record_success()
        try:
            job = resp.json()
        except ValueError as e:
            logger.error(f"Malformed job JSON from API: {e}")
            return None

        logger.info(f"Claimed job {job.get('job_id', '?')} from API")
        return job

    # ── Dispatch ──────────────────────────────────────────────────────────────

    def _enqueue_or_spawn(self, job: dict) -> None:
        """Spawn immediately if a slot is open, otherwise queue the job."""
        with self._lock:
            has_slot = len(self._active) < MAX_REPLICAS
            started = has_slot and self._spawn_worker(job)
        if has_slot:
            if not started:
                self._report_failed(job, "The runner could not start a container for this job")
            return

        # All slots full at this instant — queue it
        try:
            self._job_queue.put_nowait(job)
            logger.info(
                f"Queued job {job.get('job_id', '?')} "
                f"(queue depth: {self._job_queue.qsize()}/{MAX_REPLICAS})"
            )
        except queue.Full:
            logger.error(
                f"Queue full: job {job.get('job_id', '?')} can't be run here. "
                f"Consider raising BENTRA_MAX_REPLICAS (current: {MAX_REPLICAS})."
            )
            self._report_failed(job, "The runner had no free slot for this job")

    def _dispatch_queued_jobs(self) -> None:
        """Drain the queue into available worker slots."""
        while True:
            with self._lock:
                if len(self._active) >= MAX_REPLICAS:
                    return
                try:
                    job = self._job_queue.get_nowait()
                except queue.Empty:
                    return
                started = self._spawn_worker(job)
            if not started:
                self._report_failed(job, "The runner could not start a container for this job")

    # ── Worker lifecycle ──────────────────────────────────────────────────────

    def _container_options(self, container_name: str, job_id: str) -> dict:
        """How a worker container is confined. Steps are the customer's code, so nothing
        here depends on the worker behaving: no capabilities, no way to gain privileges, a
        root filesystem it can't change, and hard memory, CPU and process limits."""
        home = WORKER_HOME
        environment = {
            "BENTRA_API_URL": BENTRA_API_URL,
            # No BENTRA_RUNNER_TOKEN: the worker runs steps, so it gets only the job's
            # attempt token (in the job file). The orchestrator heartbeats for it.
            "BENTRA_RUNNER_NAME": BENTRA_RUNNER_NAME,
            "BENTRA_RUNNER_LABELS": BENTRA_RUNNER_LABELS,
            "BENTRA_TLS_VERIFY": "true" if BENTRA_TLS_VERIFY else "false",
            # The job is a file the worker reads and deletes, never an environment
            # variable: `docker inspect` would show its password answers and attempt token.
            "BENTRA_PREFETCHED_JOB_FILE": f"{JOB_DIR}/{JOB_FILE_NAME}",
            "HOME": home,
            "BENTRA_WORKSPACE_DIR": WORKER_WORKSPACE,
            "BENTRA_SNAPSHOT_CACHE": "/tmp/snapshots",  # nosec B108: a path in the container
            # Terraform / OpenTofu versions install under the home volume, not the image.
            "TFENV_CONFIG_DIR": f"{home}/.tfenv",
            "TOFUENV_CONFIG_DIR": f"{home}/.tofuenv",
        }
        # Where infrastructure steps download engines from, when the operator set a mirror.
        environment.update({name: os.environ[name] for name in IAC_PASSTHROUGH_ENV
                            if os.environ.get(name)})
        if _plan_key():
            environment["RUNNER_PLAN_KEY_FILE"] = f"{JOB_DIR}/{PLAN_KEY_FILE_NAME}"
        return {
            "image": BENTRA_RUNNER_IMAGE,
            "name": container_name,
            "environment": environment,
            "network": DOCKER_NETWORK,
            "labels": {
                "bentra.job_id": job_id,
                MANAGED_LABEL: "orchestrator",
                RUNNER_LABEL: BENTRA_RUNNER_NAME,
            },
            "user": f"{WORKER_UID}:{WORKER_UID}",
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges"],
            "privileged": False,
            "init": True,  # reaps orphans and forwards signals to the worker
            "mem_limit": WORKER_MEMORY,
            "memswap_limit": WORKER_MEMORY,  # no swap on top of the memory limit
            "nano_cpus": int(WORKER_CPUS * 1_000_000_000),
            "pids_limit": WORKER_PIDS,
            "read_only": WORKER_READ_ONLY,
            "tmpfs": {  # nosec B108: the container's own /tmp, in memory
                "/tmp": f"rw,exec,nosuid,nodev,size={WORKER_TMP_SIZE},mode=1777"},
            # Anonymous volumes, removed with the container: the only places a job can write.
            "mounts": [
                docker.types.Mount(target=target, source=None, type="volume")
                for target in (WORKER_WORKSPACE, home, JOB_DIR)
            ],
        }

    def _spawn_worker(self, job: dict) -> bool:
        """
        Start a fresh worker container for *job*. False when it could not be started (the
        caller tells Bentra). Must be called with _lock held.
        """
        job_id = str(job.get("job_id", "unknown"))
        container_name = f"bentra-worker-{uuid.uuid4().hex[:8]}"
        container = None
        try:
            container = self._docker.containers.create(
                **self._container_options(container_name, job_id))
            container.put_archive(JOB_DIR, _job_archive(job, _plan_key()))
            container.start()
        except Exception as e:  # docker errors, a refused archive: the job can't run here
            if isinstance(e, docker.errors.ImageNotFound):
                logger.error(
                    f"Worker image '{BENTRA_RUNNER_IMAGE}' not found. "
                    f"Build it first: docker build -t {BENTRA_RUNNER_IMAGE} runners/"
                )
            else:
                logger.error(f"Could not start a worker for job {job_id}: {e}")
            if container is not None:
                self._remove(container)
            return False
        self._active[container_name] = container
        self._jobs[container_name] = job
        logger.info(
            f"Spawned {container_name} for job {job_id} "
            f"(active: {len(self._active)}/{MAX_REPLICAS})"
        )
        self._report_health("active", job_id=job.get("job_id"))
        return True

    @staticmethod
    def _remove(container) -> None:
        """Remove a container and its anonymous volumes. Best effort."""
        try:
            container.remove(v=True, force=True)
        except Exception as e:
            logger.debug(f"Could not remove container {getattr(container, 'name', '?')}: {e}")

    # ── Monitor thread ────────────────────────────────────────────────────────

    def _monitor_containers(self) -> None:
        """
        Background daemon thread. Checks tracked containers every 2s and
        removes finished ones from the active registry.
        """
        next_beat = time.monotonic() + HEARTBEAT_SECONDS
        while not self._monitor_stop.is_set():
            self._monitor_stop.wait(2)
            try:
                self._prune_finished()
                if time.monotonic() >= next_beat:
                    self._heartbeat_active()
                    self._sweep_exited()
                    next_beat = time.monotonic() + HEARTBEAT_SECONDS
            except Exception:  # this thread must outlive any one bad container
                logger.exception("Monitor pass failed")

    def _prune_finished(self) -> None:
        """Take finished containers out of the registry, tell Bentra about any that died
        without reporting their job, and remove them."""
        finished: list[tuple[str, object, dict, Optional[str]]] = []

        with self._lock:
            for name, container in list(self._active.items()):
                problem = None
                try:
                    container.reload()
                    if container.status not in ("exited", "dead"):
                        continue
                    problem = _death_reason(container)
                except docker.errors.NotFound:
                    problem = "Its container disappeared before the job was reported"
                except docker.errors.APIError as e:
                    logger.debug(f"Could not reload container {name}: {e}")
                    continue
                finished.append((name, container, self._jobs.get(name) or {}, problem))

            for name, _container, _job, _problem in finished:
                del self._active[name]
                self._jobs.pop(name, None)
            remaining = len(self._active)

        for name, container, job, problem in finished:
            if problem:
                logger.error(f"Worker {name} (job {job.get('job_id', '?')}): {problem}")
                self._report_failed_in_background(job, problem)
            self._remove(container)

        if finished:
            logger.info(
                f"Pruned {len(finished)} finished worker(s) "
                f"(active: {remaining}/{MAX_REPLICAS})"
            )
            if remaining == 0:
                self._report_health("idle")

    def _sweep_exited(self) -> None:
        """Remove this runner's exited worker containers that nothing tracks any more (left
        by an orchestrator that was restarted). Best effort."""
        # Listed under the lock: a container this orchestrator is creating right now (not
        # started, not tracked yet) is created under the same lock, so it is never listed.
        with self._lock:
            tracked = set(self._active)
            try:
                leftovers = self._docker.containers.list(all=True, filters={
                    "status": ["exited", "dead", "created"],
                    "label": [f"{MANAGED_LABEL}=orchestrator",
                              f"{RUNNER_LABEL}={BENTRA_RUNNER_NAME}"],
                })
            except Exception as e:
                logger.debug(f"Could not list leftover worker containers: {e}")
                return
        for container in leftovers:
            # Old ones only: another orchestrator on this host may be about to read the
            # exit code of a container that has only just stopped.
            if container.name not in tracked and _idle_seconds(container) >= SWEEP_AFTER_SECONDS:
                logger.info(f"Removing leftover worker container {container.name}")
                self._remove(container)

    def _heartbeat_active(self) -> None:
        """Renew the lease of every job a worker is running. Best effort."""
        with self._lock:
            jobs = list(self._jobs.items())
        # One presence entry per worker container: an instance holds one job at a time.
        for container_name, job in jobs:
            try:
                self._session.put(
                    f"{BENTRA_API_URL}/api/v1/runner/heartbeat/",
                    json={"instance_id": container_name,
                          "runner_name": BENTRA_RUNNER_NAME, "version": self._version,
                          "job_id": str(job.get("job_id", ""))},
                    headers={"X-Attempt-Token": str(job.get("attempt_token") or "")},
                    timeout=5,
                )
            except Exception as e:
                logger.debug(f"Heartbeat for job {job.get('job_id')} failed: {e}")

    # ── Reporting a job no worker reported ────────────────────────────────────

    def _report_failed_in_background(self, job: dict, error: str) -> None:
        report = threading.Thread(
            target=self._report_failed, args=(job, error), daemon=True, name="report")
        self._reports = [r for r in self._reports if r.is_alive()] + [report]
        report.start()

    def _report_failed(self, job: dict, error: str) -> None:
        """Tell Bentra a claimed job failed without a worker reporting it (it never started,
        or its container died). Otherwise the run stays "running" until Bentra's reaper
        gives up on it. Best effort, with the job's own attempt token."""
        job_id = job.get("job_id")
        if not job_id:
            return
        now = datetime.now(timezone.utc).isoformat()
        payload = {
            "run_id": job.get("run_id"),
            "status": "failed",
            "steps": [],
            "error": error,
            "started_at": now,
            "completed_at": now,
            "runner_version": self._version,
        }
        problem = ""
        for attempt in range(1, COMPLETION_ATTEMPTS + 1):
            try:
                resp = self._session.post(
                    f"{BENTRA_API_URL}/api/v1/runner/runs/{job_id}/complete/",
                    json=payload,
                    headers={"X-Attempt-Token": str(job.get("attempt_token") or "")},
                    timeout=15,
                )
            except requests.exceptions.RequestException as e:
                problem = type(e).__name__
            else:
                if resp.status_code < 300:
                    logger.info(f"Reported job {job_id} as failed: {error}")
                    return
                problem = f"HTTP {resp.status_code}"
                if resp.status_code < 500:
                    break
            if attempt < COMPLETION_ATTEMPTS:
                time.sleep(2 ** attempt)
        logger.error(f"Could not report job {job_id} as failed ({problem})")

    # ── Health reporting ──────────────────────────────────────────────────────

    def _report_health(
        self, status: str, job_id: Optional[str] = None
    ) -> None:
        """Best-effort POST to Bentra health endpoint. Never raises."""
        if not BENTRA_API_URL or not BENTRA_RUNNER_TOKEN:
            return
        try:
            self._session.post(
                f"{BENTRA_API_URL}/api/v1/runner/health/",
                json={
                    "instance_id": ORCHESTRATOR_INSTANCE_ID,
                    "runner_name": BENTRA_RUNNER_NAME,
                    "runner_labels": BENTRA_RUNNER_LABELS,
                    "version": self._version,
                    "mode": "orchestrator",
                    "status": status,
                    "job_id": str(job_id) if job_id else None,
                },
                timeout=5,
            )
        except Exception:
            pass


def _plan_key() -> str:
    """The pool's plan key (RUNNER_PLAN_KEY, or the file RUNNER_PLAN_KEY_FILE names), or ""."""
    key = os.environ.get("RUNNER_PLAN_KEY", "").strip()
    path = os.environ.get("RUNNER_PLAN_KEY_FILE", "")
    if key or not path:
        return key
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError as e:
        logger.error(f"RUNNER_PLAN_KEY_FILE could not be read: {e}")
        return ""


def _job_archive(job: dict, plan_key: str = "") -> bytes:
    """A tar holding the job, and the plan key when the pool has one, as files only the
    worker's user can read."""
    files = {JOB_FILE_NAME: json.dumps(job).encode()}
    if plan_key:
        files[PLAN_KEY_FILE_NAME] = plan_key.encode()
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o400
            info.uid = info.gid = WORKER_UID
            info.mtime = int(time.time())
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _idle_seconds(container) -> float:
    """How long ago a container stopped (or, never started, was created). 0 when unknown."""
    attrs = getattr(container, "attrs", None) or {}
    stamp = (attrs.get("State") or {}).get("FinishedAt") or ""
    if not stamp or stamp.startswith("0001"):
        stamp = attrs.get("Created") or ""
    try:
        # Docker prints nanoseconds; fromisoformat takes microseconds.
        head, _, fraction = stamp.rstrip("Z").partition(".")
        when = datetime.fromisoformat(f"{head}.{(fraction + '000000')[:6]}+00:00")
    except ValueError:
        return 0.0
    return (datetime.now(timezone.utc) - when).total_seconds()


def _death_reason(container) -> Optional[str]:
    """Why an exited worker left its job unreported, or None when the worker itself told
    Bentra how the job ended."""
    state = (getattr(container, "attrs", None) or {}).get("State") or {}
    code = state.get("ExitCode")
    # First: Docker also sets OOMKilled when only a step was killed, and the worker then
    # reports that step's failure itself.
    if code in REPORTED_EXIT_CODES:
        return None
    if state.get("OOMKilled"):
        return (f"The job's container ran out of memory (limit {WORKER_MEMORY}) "
                "and was stopped")
    return f"The job's container stopped unexpectedly (exit code {code})"


# ── Signal handling ───────────────────────────────────────────────────────────

def _install_signal_handlers(orchestrator: Orchestrator) -> None:
    def _handle(sig, frame):
        logger.info(f"Received signal {sig}, initiating graceful shutdown...")
        orchestrator._shutdown.set()

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)


# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> None:
    if not BENTRA_API_URL:
        logger.error("BENTRA_API_URL is not configured")
        sys.exit(1)
    if not BENTRA_RUNNER_TOKEN:
        logger.error("BENTRA_RUNNER_TOKEN is not configured")
        sys.exit(1)
    problem = api_url_problem(BENTRA_API_URL, BENTRA_TLS_VERIFY)
    if problem:
        logger.error(problem)
        sys.exit(1)
    if not BENTRA_TLS_VERIFY:
        logger.warning("TLS verification is OFF (BENTRA_TLS_VERIFY=false): the runner token "
                       "and every job's secrets can be read on the network. Development only.")

    orchestrator = Orchestrator()
    _install_signal_handlers(orchestrator)
    orchestrator.run()


if __name__ == "__main__":
    main()

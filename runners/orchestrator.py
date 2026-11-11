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
  POLL_INTERVAL           Seconds between polls when idle   (default: 5)
  RUNNER_VERSION          Version string                    (default: dev)
  LOG_LEVEL               Logging level                     (default: INFO)
"""

import json
import logging
import os
import queue
import signal
import socket
import sys
import threading
import time
import uuid
from typing import Optional

import docker
import requests

from control_plane_health import ConnectivityTracker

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

# ── Logging ───────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL.upper(), logging.INFO),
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

    def __init__(self) -> None:
        self._session = requests.Session()
        self._session.verify = BENTRA_TLS_VERIFY
        self._session.headers.update({
            "Authorization": f"Bearer {BENTRA_RUNNER_TOKEN}",
            "X-Runner-Instance-Id": ORCHESTRATOR_INSTANCE_ID,
            "X-Runner-Name": BENTRA_RUNNER_NAME,
            "X-Runner-Version": RUNNER_VERSION,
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
        self._report_health("idle")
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
            self._report_health("idle")

    def _drain(self) -> None:
        """Shutting down: claim nothing new, but start every job already claimed (Bento can't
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

    # ── Polling ───────────────────────────────────────────────────────────────

    def _poll_once(self) -> Optional[dict]:
        """
        Poll GET /api/v1/runner/jobs/next/ once.
        Returns a job dict (HTTP 200) or None (HTTP 204 / error).
        """
        try:
            resp = self._session.get(
                f"{BENTRA_API_URL}/api/v1/runner/jobs/next/",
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
            if len(self._active) < MAX_REPLICAS:
                self._spawn_worker(job)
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
                f"Queue full — dropping job {job.get('job_id', '?')}. "
                f"Consider raising BENTRA_MAX_REPLICAS (current: {MAX_REPLICAS})."
            )

    def _dispatch_queued_jobs(self) -> None:
        """Drain the queue into available worker slots."""
        while True:
            try:
                job = self._job_queue.get_nowait()
            except queue.Empty:
                break

            with self._lock:
                if len(self._active) >= MAX_REPLICAS:
                    # Put job back — no room yet
                    try:
                        self._job_queue.put_nowait(job)
                    except queue.Full:
                        pass
                    break
                self._spawn_worker(job)

    # ── Worker lifecycle ──────────────────────────────────────────────────────

    def _spawn_worker(self, job: dict) -> None:
        """
        Start a fresh worker container for *job*.
        Must be called with _lock held.
        """
        job_id = str(job.get("job_id", "unknown"))
        container_name = f"bentra-worker-{uuid.uuid4().hex[:8]}"

        env_vars = {
            "BENTRA_API_URL": BENTRA_API_URL,
            # No BENTRA_RUNNER_TOKEN: the worker runs steps, so it gets only the job's
            # attempt token (in the job). The orchestrator heartbeats for it.
            "BENTRA_RUNNER_NAME": BENTRA_RUNNER_NAME,
            "BENTRA_RUNNER_LABELS": BENTRA_RUNNER_LABELS,
            "BENTRA_TLS_VERIFY": "true" if BENTRA_TLS_VERIFY else "false",
            "RUNNER_VERSION": RUNNER_VERSION,
            "BENTRA_PREFETCHED_JOB": json.dumps(job),
        }

        try:
            container = self._docker.containers.run(
                image=BENTRA_RUNNER_IMAGE,
                name=container_name,
                environment=env_vars,
                network=DOCKER_NETWORK,
                detach=True,
                remove=True,  # auto-removed by Docker daemon on exit
                labels={
                    "bentra.job_id": job_id,
                    "bentra.managed": "orchestrator",
                },
            )
            self._active[container_name] = container
            self._jobs[container_name] = job
            logger.info(
                f"Spawned {container_name} for job {job_id} "
                f"(active: {len(self._active)}/{MAX_REPLICAS})"
            )
            self._report_health("active", job_id=job.get("job_id"))
        except docker.errors.ImageNotFound:
            logger.error(
                f"Worker image '{BENTRA_RUNNER_IMAGE}' not found. "
                f"Build it first: docker build -t {BENTRA_RUNNER_IMAGE} runners/"
            )
        except docker.errors.APIError as e:
            logger.error(f"Docker API error spawning worker for job {job_id}: {e}")

    # ── Monitor thread ────────────────────────────────────────────────────────

    def _monitor_containers(self) -> None:
        """
        Background daemon thread. Checks tracked containers every 2s and
        removes finished ones from the active registry.
        """
        next_beat = time.monotonic() + HEARTBEAT_SECONDS
        while not self._shutdown.is_set():
            self._shutdown.wait(2)
            self._prune_finished()
            if time.monotonic() >= next_beat:
                self._heartbeat_active()
                next_beat = time.monotonic() + HEARTBEAT_SECONDS

    def _prune_finished(self) -> None:
        """Remove stopped/exited containers from the _active dict."""
        finished: list[str] = []

        with self._lock:
            for name, container in list(self._active.items()):
                try:
                    container.reload()
                    if container.status in ("exited", "dead", "removing"):
                        finished.append(name)
                except docker.errors.NotFound:
                    # remove=True already cleaned it up from Docker side
                    finished.append(name)
                except docker.errors.APIError as e:
                    logger.debug(f"Could not reload container {name}: {e}")

            for name in finished:
                del self._active[name]
                self._jobs.pop(name, None)

        if finished:
            with self._lock:
                remaining = len(self._active)
            logger.info(
                f"Pruned {len(finished)} finished worker(s) "
                f"(active: {remaining}/{MAX_REPLICAS})"
            )
            if remaining == 0:
                self._report_health("idle")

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
                          "runner_name": BENTRA_RUNNER_NAME, "version": RUNNER_VERSION,
                          "job_id": str(job.get("job_id", ""))},
                    headers={"X-Attempt-Token": str(job.get("attempt_token") or "")},
                    timeout=5,
                )
            except Exception as e:
                logger.debug(f"Heartbeat for job {job.get('job_id')} failed: {e}")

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
                    "version": RUNNER_VERSION,
                    "mode": "orchestrator",
                    "status": status,
                    "job_id": str(job_id) if job_id else None,
                },
                timeout=5,
            )
        except Exception:
            pass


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

    orchestrator = Orchestrator()
    _install_signal_handlers(orchestrator)
    orchestrator.run()


if __name__ == "__main__":
    main()

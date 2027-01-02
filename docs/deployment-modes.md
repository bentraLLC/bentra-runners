# Deployment modes and job isolation

Workflow steps never run in a process that holds the runner token (`rnr_...`). Bentra
serves a job's secrets, code and logs to whoever presents that job's attempt token, which
the claim hands out; the runner token only claims jobs. [SECURITY.md](../SECURITY.md) has the
full threat model.

| Mode | Command | Use case |
|------|---------|----------|
| Claimer + executor | `--claimer` and `--executor` (`--once` for one job) in two containers of one pod | Helm chart, Deployment and KEDA ScaledJob |
| Prefetched | `BENTRA_PREFETCHED_JOB_FILE` (a job file, deleted once read) | Spawned by the Docker orchestrator, which keeps the token |
| Continuous / ephemeral | `python worker.py --continuous` / `python worker.py` | Local development only: steps share the process that holds the token |

## Kubernetes: claimer, executor and cache keeper

In a claimer/executor pod (`runners/handoff.py`) the claimer (uid 1000) holds the token,
claims a job, writes it to a directory the executor can only read, and heartbeats it. The
executor (uid 1001, no token, read-only root filesystem) runs the job in a child process;
then its PID-1 supervisor kills every other process in the container and wipes
`/workspace`, `/tmp` and the home directory before it releases the handoff lock, so nothing
one job left behind sees the next. Terraform and OpenTofu versions install into the wiped
home (`TFENV_CONFIG_DIR`, `TOFUENV_CONFIG_DIR`; the versions the image ships are linked in,
not downloaded); snapshot archives stay cached in `/cache` (re-hashed on every use).

Module environments are kept across jobs in `/sealed`, which only a third container, the
cache keeper (uid 1002, no token, never runs workflow or module code), can write
(`runners/sealing.py`). The supervisor builds a missing environment before the job's own
process starts, kills what the build left running, and has the keeper copy it; the executor
reads the cache and can't change it. `cache.epoch` in the chart values rebuilds everything;
`cache.existingClaim` shares the cache between pods. Without the cache (KEDA one-job pods,
Docker and local modes, `cache.enabled: false`) environments are built per job.

## Docker orchestrator

The orchestrator polls the Bentra API and spawns a fresh worker container per job, up to a
configurable concurrency limit. It holds the runner token; each job's container gets only its
job, runs with no capabilities, a read-only root filesystem and memory / CPU / process
limits, and is removed when the job ends. The orchestrator needs the Docker socket, so give it
a host of its own.

`docker stop` lets the orchestrator finish the jobs it has claimed (hence the long stop
timeout in the README's example). For a local Bentra over plain HTTP, set
`BENTRA_API_URL=http://host.docker.internal:8000` and `BENTRA_TLS_VERIFY=false`: without the
second, the runner refuses to send its token unencrypted. `scripts/dev/dev-docker.sh` does both.

### Orchestrator environment variables

| Variable | Default | Description |
|----------|---------|-------------|
| `BENTRA_API_URL` | required | Bentra control-plane URL |
| `BENTRA_RUNNER_TOKEN` | required | Runner pool token (`rnr_...`) |
| `BENTRA_MAX_REPLICAS` | `5` | Max concurrent worker containers (hard cap: 10) |
| `BENTRA_RUNNER_IMAGE` | `bentra-runner:latest` | Worker image to spawn (set it to `ghcr.io/bentrallc/runner:<version>`) |
| `BENTRA_RUNNER_NAME` | hostname | Runner name shown in Bentra UI |
| `BENTRA_RUNNER_LABELS` | `""` | Comma-separated labels for job targeting |
| `DOCKER_NETWORK` | `bridge` | Docker network worker containers join |
| `BENTRA_TLS_VERIFY` | `true` | `false` only for local development (allows `http://` and unverified certificates) |
| `BENTRA_WORKER_MEMORY` | `2g` | Memory limit of each job container (no swap on top) |
| `BENTRA_WORKER_CPUS` | `2` | CPU limit of each job container |
| `BENTRA_WORKER_PIDS` | `1024` | Process limit of each job container |
| `BENTRA_WORKER_TMP_SIZE` | `1g` | Size of each job container's in-memory `/tmp` |
| `BENTRA_WORKER_READ_ONLY` | `true` | `false` gives job containers a writable root filesystem |
| `POLL_INTERVAL` | `5` | Seconds between API polls when idle |
| `LOG_LEVEL` | `INFO` | Logging level |

### Monitoring worker containers

```bash
docker ps --filter label=bentra.managed=orchestrator   # active workers
docker logs -f bentra-orchestrator                     # orchestrator logs
```

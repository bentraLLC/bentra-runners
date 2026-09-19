# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Bentra workflow runner infrastructure. Contains the worker runner, a Docker orchestrator for local development, Kubernetes manifests, and Helm chart. Workers clone GitHub repos, parse `.bento/WORKFLOW/workflow.yml`, and execute steps as bash subprocesses.

## Architecture

**Docker (local dev):**
```
Bentra API → orchestrator.py (Docker) → ephemeral worker containers (one per job)
```

**Kubernetes (production):**
```
Bentra API → KEDA ScaledJob → ephemeral worker pods (one per job)
```

The worker polls `GET /api/v1/runner/jobs/next/` — returns HTTP 200 (job payload) or 204 (no job). Jobs are claimed server-side on first return.

## Key Components

- **`runners/worker.py`** - Main runner: `WorkflowRunner` (API polling, repo cloning, job dispatch), `WorkflowExecutor` (step execution, tool version management), `ActiveHeartbeat` (keep-alive during long jobs), `LogPublisher` (real-time log streaming)
- **`runners/orchestrator.py`** - Docker orchestrator: polls API, spawns sibling worker containers via Docker SDK, maintains job queue and replica cap
- **`runners/Dockerfile`** - Worker image: Python 3.11-slim + kubectl + tfenv + tofuenv. Pre-installs Terraform 1.5.5, OpenTofu 1.6.0/1.7.0/latest. Runs as non-root (uid 1000)
- **`runners/Dockerfile.orchestrator`** - Orchestrator image: python:3.11-slim + requests + docker SDK only (~150MB)
- **`runners/process_worker.py`** - Process jobs: clone or inline source, run one entrypoint, parse JSON output
- **`runners/secrets_client.py`** - Fetches resolved variables for the current run from the Bentra API (`/runs/<id>/secrets/`). Runners never contact OpenBao; Bentra resolves collections + workflow/process variables server-side and scopes them to a RUNNING run held by this pool
- **`runners/vcs_credentials_client.py`** - Fetches VCS clone tokens from Bentra API, scoped to the current run via `?run_id=`
- **`runners/deploy.sh`** - Build and deploy to Kubernetes. Supports `--kind NAME` for local Kind clusters
- **`runners/install.sh`** - Install runner as systemd service on a Linux VM

## Common Commands

### Docker — Local Dev
```bash
# Build images
docker build -t bentra-runner:latest runners/
docker build -t bentra-orchestrator:latest -f runners/Dockerfile.orchestrator runners/

# Create network (once)
docker network create bentra-runners

# Run orchestrator
docker run -d \
  --name bentra-orchestrator \
  --network bentra-runners \
  --restart unless-stopped \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -e BENTRA_API_URL=http://host.docker.internal:8000 \
  -e BENTRA_RUNNER_TOKEN=rnr_... \
  -e BENTRA_MAX_REPLICAS=5 \
  -e BENTRA_RUNNER_IMAGE=bentra-runner:latest \
  -e DOCKER_NETWORK=bentra-runners \
  bentra-orchestrator:latest

# Watch workers
docker ps --filter label=bentra.managed=orchestrator
docker logs -f bentra-orchestrator
```

### Kubernetes — Kind cluster
```bash
cd runners
./deploy.sh --kind desktop   # build and load into Kind
./deploy.sh --skip-deploy    # build only
./deploy.sh --skip-build     # deploy only
```

### Kubernetes — Operations
```bash
kubectl apply -f runners/kubernetes_deployment/configmap.yaml
kubectl apply -f runners/kubernetes_deployment/scaledjob.yaml
kubectl get pods,jobs -n bento-dev -l app=workflow-runner
kubectl logs -f job/<job-name> -n bento-dev
```

### Python Environment
```bash
cd runners
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Worker Modes

- **Ephemeral (default)**: `python worker.py` — polls once, processes one job, exits with code 0 (success), 1 (job failure), 2 (infrastructure error), 3 (no job). Used by KEDA ScaledJob.
- **Continuous**: `python worker.py --continuous` — long-running poll loop with health server (`:8080/health`, `:8080/ready`).
- **Prefetched**: Set `BENTRA_PREFETCHED_JOB='{...}'` — used by Docker orchestrator. Worker skips polling and processes the provided job JSON directly.

## Orchestrator Design

`orchestrator.py` manages a pool of up to `BENTRA_MAX_REPLICAS` (default 5, cap 10) worker containers:
- Main thread: polls API every `POLL_INTERVAL` seconds (default 5s), spawns containers or queues jobs
- Monitor thread (daemon): checks container status every 2s, prunes finished containers from tracking
- Job queue: `queue.Queue(maxsize=MAX_REPLICAS)` — buffers jobs when at capacity
- Poll throttle: skips polling when `active + queued >= MAX_REPLICAS` to avoid over-claiming jobs
- Worker containers spawned with `remove=True` (Docker auto-removes on exit), labelled `bentra.managed=orchestrator`
- Passes job to worker via `BENTRA_PREFETCHED_JOB` environment variable (full JSON)

## Configuration

Key worker env vars: `BENTRA_API_URL`, `BENTRA_RUNNER_TOKEN`, `BENTRA_RUNNER_NAME`, `BENTRA_RUNNER_LABELS`, `BENTRA_TLS_VERIFY`, `EXECUTION_TIMEOUT` (1800s), `STEP_TIMEOUT` (300s), `LOG_STREAMING_ENABLED`.

Kubernetes config in `runners/kubernetes_deployment/configmap.yaml`. Secrets in `secret.yaml` (gitignored, create from `secret.example.yaml`).

# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Bentra workflow runner infrastructure. Contains the worker runner, a Docker orchestrator (one confined container per job), Kubernetes manifests, and Helm chart. Workers download the version Bentra published (a checksum-verified snapshot for repository workflows, inline files for Bentra-stored ones), parse its workflow.yml, and execute steps as bash subprocesses.

## Architecture

**Docker:**
```
Bentra API → orchestrator.py (Docker) → ephemeral worker containers (one per job)
```

**Kubernetes (production):**
```
Bentra API → claimer container (token) → executor container (no token)
# Helm chart: a Deployment by default, or a KEDA ScaledJob (one pod per job) with keda.enabled
```

The worker polls `GET /api/v1/runner/jobs/next/` — returns HTTP 200 (job payload) or 204 (no job). Jobs are claimed server-side on first return.

## Key Components

- **`runners/worker.py`** - Main runner: `WorkflowRunner` (API polling, workspace setup, job dispatch), `WorkflowExecutor` (step execution under a strict shell, tool version management), `ActiveHeartbeat` (keep-alive during long jobs)
- **`runners/log_publisher.py`** - `LogPublisher`: one ordered queue for log lines (batched) and step events (`step_start`/`step_end`/`step_check`); `publish_plan()` sends `steps_planned` synchronously and returns Bentra's proceed/veto ack
- **`runners/step_plan.py`** - Builds the step plan reported to Bentra: index 0 "Set up job", then dependency installs, then `workflow.yml` steps
- **`runners/checks.py`** - Parses `::bentra-check …::message` output lines into `Check` events
- **`runners/orchestrator.py`** - Docker orchestrator: polls API, spawns sibling worker containers via Docker SDK, maintains job queue and replica cap
- **`runners/Dockerfile`** - Worker image: Python 3.12-slim + uv (Python 3.13, 3.14) + Node 22 + kubectl + tfenv + tofuenv. Pre-installs Terraform 1.5.5, OpenTofu 1.6.0/1.7.0/latest. Runs as non-root (uid 1000)
- **`runners/Dockerfile.orchestrator`** - Orchestrator image: python:3.11-slim + requests + docker SDK only (~150MB)
- **`runners/secrets_client.py`** - Fetches resolved variables for the current run from the Bentra API (`/runs/<id>/secrets/`). Runners never contact OpenBao; Bentra resolves collections + workflow/process variables server-side and scopes them to a RUNNING run held by this pool
- **`runners/snapshot_client.py`** - Downloads a repository version's snapshot (`/runs/<job>/snapshot/`), verifies size + sha256, extracts only regular files at safe paths
- **`runners/vcs_credentials_client.py`** - Fetches a job-scoped provider token from Bentra (`?job_id=&repo=`), for `github_workflow_dispatch` steps that use the workflow's connector
- **`runners/iac/`** - Infrastructure steps (`infrastructure: validate|plan|apply`, runner 0.26.0+; operator docs `docs/infrastructure-steps.md`, `docs/cloud-authentication.md`; contract "Stack runs" / "Stack plans and inventory" in Bentra's `docs/RUNNER_PROTOCOL.md`). `engines.py` downloads the Stack's exact OpenTofu (>= 1.6.0) / Terraform (<= 1.5.7) release, `signature.py` checks SHA256SUMS with gpg against `iac/keys/*.asc` (fail closed with `RUNNER_IAC_REQUIRE_SIGNATURE=true`, set in the image), cache under `BENTRA_IAC_CACHE` re-verified on every use; `backend.py` writes `backend_override.tf.json` (http: an empty block, every setting through `TF_HTTP_*` env, because a saved plan records the backend block and a later attempt applies it; azurerm/s3/gcs: `config` verbatim); `variables.py` (tfvars 0600, `TF_VAR_*` for HCL, env-only variables); `plan_bundle.py` (bundle, `RUNNER_PLAN_KEY` AES-256-GCM, summary without values); `inventory.py`; `api.py` (the four stack endpoints, `X-Attempt-Token` from the session); `process.py` (SIGINT, 120 s, SIGKILL; `show -json` / `state pull` output never logged); `spec.py` (step value, validation); `step.py` `InfrastructureSteps`. `worker.py` dispatches them in `_run_workflow_steps` after the `if:` and approval checks, and runs the job's `steps` instead of workflow.yml for a Stack operation. Plan output `has_changes` is the text "true"/"false" (conditions compare without type conversion). Reported step kind is `workflow` (`spec.KIND`) until Bentra has an infrastructure kind. New files must be added to the Dockerfile `COPY`, `.dockerignore` and `install.sh` (`iac/` is copied as a directory)
- **`runners/github_auth.py`** - Chooses a dispatch step's GitHub credentials from the run's variables: `GITHUB_TOKEN`, the `GITHUB_APP_*` trio (mints an installation token, RS256 JWT via `cryptography`), or the connector. No fallback from explicit to connector; checked in "Set up job" once variables are known
- **`runners/trigger_workflow.py`** / **`runners/workflow_trigger_client.py`** - `trigger_workflow` steps: plan-time validation, input resolution (refuses secret variables and password fields), `POST /runs/<job>/workflow-triggers/`. `wait: true` pauses the run (`paused.kind: child_run`); a resume with `resume.kind: child_run` completes that step from `resume.child` without triggering again
- **`runners/approval_step.py`** - `approval:` steps pause the run (`result.paused`, no `kind`); `resume.steps` restores earlier results and outputs
- **`runners/deploy.sh`** - Build and deploy to Kubernetes. Supports `--kind NAME` for local Kind clusters
- **`runners/install.sh`** - Install runner as systemd service on a Linux VM

## Common Commands

### Docker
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
  -e BENTRA_TLS_VERIFY=false \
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
helm upgrade --install bentra-runner charts/bentra-runner -n bentra-runners --set runner.token=rnr_...
kubectl get pods,jobs -n bentra-runners
kubectl logs -f job/<job-name> -n bento-dev
```

### Python Environment
```bash
cd runners
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Step Lifecycle Protocol

All messages go to `POST /api/v1/runner/runs/<job_id>/logs/` with a `type` field.

| Order | `type` | Notes |
|---|---|---|
| 1 | `stream_start` | opens the log stream |
| 2 | `step_start` index 0 "Set up job" | before snapshot/source/YAML/tools/secrets |
| 3 | `steps_planned` `{steps:[{index,name,kind,command,continue_on_error}]}` | **sync**; response `{proceed: true}` or 4xx `{proceed: false, reason}` aborts the run |
| 4 | `step_end` index 0 | success, or failed with the error published as a "Set up job" stderr line |
| 5… | `step_start` → `log_batch` (lines carry `step_index`) → `step_check`* → `step_end` | per dependency/workflow step |
| last | `stream_end` then `POST …/complete/` | completion payload `steps[]` now includes `index`, `checks`, `continue_on_error` |

Steps run as `bash --noprofile --norc -eo pipefail -c <run>` (`STEP_SHELL`). A step
fails on non-zero exit, on timeout, or when it printed a `status=failed` check.
Fail-fast stops the run unless the step has `continue_on_error: true` (the run is
still reported failed). A `workflow.yml` step without `run:` is reported `skipped`.

Check line: `::bentra-check status=passed,name=Health,url=https://x::message` —
comma-separated `key=value`, `status` required, `name` optional (default "Check"),
other keys become `details`; escape `,` as `%2C` and `::` as `%3A%3A`.

## Worker Modes

- **Claimer + executor** (Helm chart, `handoff.py`): `--claimer` holds `BENTRA_RUNNER_TOKEN`, polls, hands the job to the executor container through `/handoff/ctl` (read-only to the executor) and heartbeats it; `--executor` (uid 1001, no token) is PID 1, runs each job as `worker.py --run-job` (job on stdin), then `kill(-1, SIGKILL)` and wipes `/workspace`, `/tmp`, `/home/runner` and `/executor-state` before releasing the handoff flock. `--once` on both for one-job pods (KEDA ScaledJob). Never give the executor the token: it refuses to start with one.
- **Prefetched**: `BENTRA_PREFETCHED_JOB_FILE=/handoff/job.json` — used by the Docker orchestrator, which copies the job in as a file (0400, uid 1000); the worker reads it, deletes it and processes it with the job's attempt token only. `BENTRA_PREFETCHED_JOB='{...}'` (the job in the environment) is still read for older orchestrators; never use it for new code, `docker inspect` shows it.
- **Ephemeral / continuous**: `python worker.py` / `--continuous` — one process polls and runs steps, so steps can read the token. Local development only.

## Orchestrator Design

`orchestrator.py` manages a pool of up to `BENTRA_MAX_REPLICAS` (default 5, cap 10) worker containers:
- Main thread: polls API every `POLL_INTERVAL` seconds (default 5s), spawns containers or queues jobs
- Monitor thread (daemon): checks container status every 2s, prunes finished containers from tracking
- Job queue: `queue.Queue(maxsize=MAX_REPLICAS)` — buffers jobs when at capacity
- Poll throttle: skips polling when `active + queued >= MAX_REPLICAS` to avoid over-claiming jobs
- Worker containers are confined in `_container_options`: `cap_drop ALL`, `no-new-privileges`, read-only root, memory/CPU/pids limits, init, anonymous volumes for `/workspace`, home and `/handoff`, tmpfs `/tmp`. Never add a host mount or the Docker socket there.
- Created, given the job file with `put_archive`, then started; labelled `bentra.managed=orchestrator`. The monitor removes them (and their volumes) after reading the exit code: a container that died without reporting (exit code other than 0/1) is reported to Bentra as a failed run, and so is a job that could not be started
- The monitor thread runs until drain has finished (`_monitor_stop`), not until the shutdown signal: drain depends on it
- Never the runner token in a worker container
- Heartbeats each active worker's job every 45s (instance id = container name), since the worker has no token

## Configuration

`BENTRA_API_URL` must be `https://` unless `BENTRA_TLS_VERIFY=false` (`control_plane_health.api_url_problem`). Key worker env vars: `BENTRA_API_URL`, `BENTRA_RUNNER_TOKEN`, `BENTRA_RUNNER_NAME`, `BENTRA_RUNNER_LABELS`, `BENTRA_TLS_VERIFY`, `EXECUTION_TIMEOUT` (1800s), `STEP_TIMEOUT` (300s), `LOG_STREAMING_ENABLED`.

Kubernetes config comes from the Helm chart values (`charts/bentra-runner/values.yaml`); the runner token is the chart's Secret, mounted only in the claimer.

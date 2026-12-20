# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

`bentra-runners` builds and ships the Bentra workflow runner: a worker that downloads the workflow version Bentra published (a verified repository snapshot, or inline files), parses its workflow.yml, and executes its steps as bash subprocesses, reporting status/logs back to the Bentra control plane. The runner is distributed as a Docker image plus a Helm chart, and can be deployed either as ephemeral Kubernetes pods (KEDA `ScaledJob`, production) or as hardened Docker containers spawned one per job by the orchestrator (a Docker host). `SECURITY.md` says what the runner enforces and what the host must.

All runner/orchestrator source lives under `runners/`, which has its own more detailed `runners/CLAUDE.md` — read that before touching `worker.py`, `orchestrator.py`, or the Kubernetes manifests. This file covers the repo as a whole: layout, release flow, and top-level dev commands.

## Repository Layout

```
bentra-runners/
├── runners/                    # Worker + orchestrator source (see runners/CLAUDE.md)
│   ├── worker.py                 Main runner: polls jobs, prepares the version (snapshot or files), executes workflow steps
│   ├── orchestrator.py           Docker orchestrator: spawns ephemeral worker containers (no runner token; it heartbeats them)
│   ├── handoff.py                Claimer/executor split: the runner token never reaches a step
│   ├── iac/                      Infrastructure steps: engine download + verification, state backend override, plans, inventory
│   ├── Dockerfile                Worker image (Python 3.12-slim, uv, Node 22, kubectl, tfenv/tofuenv)
│   ├── Dockerfile.orchestrator   Orchestrator image (lightweight, no IaC tooling)
│   ├── kubernetes_deployment/    Supporting K8s manifests (RBAC, pushgateway); runners deploy only via the Helm chart
│   ├── deploy.sh                 Build + deploy to a Kind cluster
│   ├── install.sh                Install runner as a systemd service on a VM
│   └── tests/                    pytest suite
├── charts/bentra-runner/       # Helm chart (production deploy path, published as OCI to GHCR)
├── docker-compose.yml          # Local orchestrator + Docker socket wiring
├── scripts/dev/                 dev-deploy.sh (build → kind load → helm upgrade) and dev-docker.sh (both images → docker compose up)
├── examples/                    Sample workflows (github-smoke-test: GitHub API round-trip)
├── SECURITY.md                 # Threat model: what the runner enforces, what the host must provide
├── VERSION                     # Single source of truth for the released version
└── CHANGELOG.md                # Keep a Changelog format; release notes are extracted from here
```

## Common Commands

### Local dev — Kubernetes (Kind)
```bash
export BENTRA_RUNNER_TOKEN=rnr_...
scripts/dev/dev-deploy.sh                 # build image, kind load, helm upgrade --install
# env overrides: KIND_CLUSTER, REPLICAS, CONTROL_PLANE
```

### Local dev — Docker orchestrator
```bash
export BENTRA_RUNNER_TOKEN=rnr_...
scripts/dev/dev-docker.sh                 # builds both images, then `docker compose up`
# SKIP_BUILD=1 to skip rebuilding images
```

### Tests
```bash
cd runners
python3 -m venv .venv && source .venv/bin/activate
pip install --require-hashes -r requirements.txt && pip install pytest pytest-cov uv
python -m pytest tests/ -v
```
Run a single test: `python -m pytest tests/test_worker_vcs_auth.py -v` or `-k <name>`.

### Lint (mirrors CI)
```bash
helm lint charts/bentra-runner/ --set runner.token=rnr_placeholder
hadolint runners/Dockerfile runners/Dockerfile.orchestrator
uvx ruff check --select E9,F runners/
uvx bandit -q -ll -r runners/ -x runners/tests,runners/.venv
uvx pip-audit --require-hashes -r runners/requirements.txt
```

Dependencies: edit `runners/requirements.in` (or `requirements-orchestrator.in`), then
regenerate the hashed file with the `uv pip compile` command in its header. The image installs
with `--require-hashes`, so a hand-edited `requirements.txt` fails the build.

## CI/CD (`.github/workflows/`)

- **`scan.yml`** — weekly Trivy scan of the released `stable` image (a released image is never rebuilt).
- **`ci.yml`** — runs on every PR and push to `main`/tags: Helm lint + hadolint + kubeconform + shellcheck, security checks (ruff, bandit, pip-audit, gitleaks), pytest (`runners/tests/`), and a build-validate step (builds the worker image, no push). Runs on GitHub-hosted `ubuntu-24.04` (the repository is public; the org's self-hosted runners don't serve public repositories).
- **`publish.yml`** — runs on push to `main` and `vX.Y.Z` tags, gated on `ci.yml` passing first:
  - `main` push → builds/pushes the worker image tagged `edge` + `sha-<short>` to `ghcr.io/bentrallc/runner`.
  - `vX.Y.Z` tag push → additionally tags `X.Y.Z`/`X.Y`/`X`/`stable`, packages and pushes the Helm chart as an OCI artifact (`ghcr.io/bentrallc/charts/bentra-runner`) with its version stamped from the tag, and cuts a GitHub Release with notes extracted from the matching `## [X.Y.Z]` section of `CHANGELOG.md`.

To cut a release: bump `VERSION` and `BENTRA_VERSION` in `runners/install.sh` (CI fails if they differ), add a dated section to `CHANGELOG.md` under `## [X.Y.Z]`, then push a `vX.Y.Z` tag.

## Architecture Notes

Two deployment topologies produce the same worker container, wired differently:

```
Docker:               Bentra API → orchestrator.py (Docker)      → ephemeral worker containers (one per job)
Kubernetes (prod):    Bentra API → claimer container (token)     → executor container (no token, wiped after each job); Deployment or KEDA ScaledJob (--once)
```

The worker polls `GET /api/v1/runner/jobs/next/` (200 = job claimed, 204 = none); jobs are claimed server-side on first return, so the orchestrator's poll throttle (skip polling once `active + queued >= MAX_REPLICAS`) exists to avoid over-claiming work it can't run yet. See `runners/CLAUDE.md` for the full breakdown of worker modes (ephemeral/continuous/prefetched), orchestrator internals, and configuration env vars.

# bentra-runners

Bentra workflow runner — deploy ephemeral workers via Kubernetes (KEDA) or Docker.

## Images

| Image | Purpose |
|-------|---------|
| `ghcr.io/bentrallc/runner:<version>` | Worker — executes workflow jobs |
| `ghcr.io/bentrallc/orchestrator:<version>` | Docker orchestrator — manages worker pool |

---

## Quick Start — Docker

The Docker orchestrator polls the Bentra API and spawns a fresh worker container per job, up to a configurable concurrency limit. It holds the runner token; each job's container gets only its job, runs with no capabilities, a read-only root filesystem and memory / CPU / process limits, and is removed when the job ends. Read [SECURITY.md](SECURITY.md) before running it for real workloads: the orchestrator needs the Docker socket, so give it a host of its own.

```bash
# 1. Pull images (use the same version for both)
docker pull ghcr.io/bentrallc/runner:<version>
docker pull ghcr.io/bentrallc/orchestrator:<version>

# 2. Create the shared network (once)
docker network create bentra-runners

# 3. Run the orchestrator
docker run -d \
  --name bentra-orchestrator \
  --network bentra-runners \
  --restart unless-stopped \
  -v /var/run/docker.sock:/var/run/docker.sock \
  --read-only --cap-drop ALL --security-opt no-new-privileges \
  --stop-timeout 2400 \
  -e BENTRA_API_URL=https://app.bentralabs.com \
  -e BENTRA_RUNNER_TOKEN=rnr_... \
  -e BENTRA_MAX_REPLICAS=5 \
  -e BENTRA_RUNNER_IMAGE=ghcr.io/bentrallc/runner:<version> \
  -e DOCKER_NETWORK=bentra-runners \
  ghcr.io/bentrallc/orchestrator:<version>
```

Both images are signed; check them before running (`cosign verify ghcr.io/bentrallc/orchestrator:<version> --certificate-identity-regexp '^https://github.com/bentraLLC/bentra-runners/' --certificate-oidc-issuer https://token.actions.githubusercontent.com`, the same for `runner`). To build them from source instead: `docker build -t bentra-runner:latest runners/` and `docker build -t bentra-orchestrator:latest -f runners/Dockerfile.orchestrator runners/`.

`docker stop` lets the orchestrator finish the jobs it has claimed (hence the long stop
timeout). For a local Bentra over plain HTTP, set `BENTRA_API_URL=http://host.docker.internal:8000`
and `BENTRA_TLS_VERIFY=false`: without the second, the runner refuses to send its token
unencrypted. `./dev-docker.sh` does both.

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
# Watch active workers
docker ps --filter label=bentra.managed=orchestrator

# Follow orchestrator logs
docker logs -f bentra-orchestrator
```

---

## Quick Start — Kubernetes (Helm)

```bash
helm install bentra-runner oci://ghcr.io/bentrallc/charts/bentra-runner \
  --set runner.token=rnr_... \
  --set runner.controlPlane=https://app.bentralabs.com \
  --set image.tag=0.25.0
```

For local Kind cluster development:

```bash
cd runners
./deploy.sh --kind desktop
```

---

## Worker modes

Workflow steps never run in a process that holds the runner token (`rnr_...`). Bentra
serves a job's secrets, code and logs to whoever presents that job's attempt token, which
the claim hands out; the runner token only claims jobs.

| Mode | Command | Use case |
|------|---------|----------|
| Claimer + executor | `--claimer` and `--executor` (`--once` for one job) in two containers of one pod | Helm chart, Deployment and KEDA ScaledJob |
| Prefetched | `BENTRA_PREFETCHED_JOB_FILE` (a job file, deleted once read) | Spawned by the Docker orchestrator, which keeps the token |
| Continuous / ephemeral | `python worker.py --continuous` / `python worker.py` | Local development only: steps share the process that holds the token |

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

## What the image provides

Python 3.12, 3.13 and 3.14, `uv`, Node.js 22 with npm, git, curl, jq, kubectl, and
Terraform / OpenTofu through `tools:` in workflow.yml. The runner installs nothing else for
a workflow: its steps do, as the non-root step user, into the job's own directories.

```yaml
steps:
  - name: Set up Python
    run: |
      uv venv --python 3.13
      uv pip install -r requirements.txt
  - name: Run
    run: .venv/bin/python main.py
```

`uv tool install <tool>`, `npm install -g <package>` and installers that take a user prefix
put commands on the step's `PATH` (`$HOME/.local/bin`, `$HOME/.npm-global/bin`). Variables
and secrets are in every step's environment, so a private index is
`UV_INDEX_URL` / `NPM_CONFIG_REGISTRY` set as a workflow variable.

For system packages, certificates or tools every job needs, build your own image from this
one and set `image.repository` / `image.tag`:

```dockerfile
FROM ghcr.io/bentrallc/runner:0.24.1
USER root
RUN apt-get update && apt-get install -y --no-install-recommends libpq5 \
    && rm -rf /var/lib/apt/lists/*
COPY corp-root-ca.crt /usr/local/share/ca-certificates/
RUN update-ca-certificates
USER appuser
```

Keep the users (uid 1000, 1001 and 1002), `/app` and the entrypoint as they are.

---

## Repository structure

```
bentra-runners/
├── runners/
│   ├── Dockerfile              # Worker image (terraform, tofu, kubectl)
│   ├── Dockerfile.orchestrator # Orchestrator image (lightweight)
│   ├── worker.py               # Workflow runner
│   ├── orchestrator.py         # Docker orchestrator
│   └── kubernetes_deployment/  # Supporting K8s manifests (RBAC, pushgateway); deploy runners with the Helm chart
├── charts/
│   └── bentra-runner/          # Helm chart
├── docker-compose.yml          # Local Docker setup
├── .github/workflows/          # CI/CD pipelines
├── VERSION                     # Single source of truth for versioning
└── CHANGELOG.md
```

## Links

- [Runner source](runners/)
- [Helm chart](charts/bentra-runner/)
- [Changelog](CHANGELOG.md)

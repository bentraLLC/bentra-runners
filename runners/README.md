# Runner

Bentra workflow runner — executes YAML-defined workflows triggered from the Bentra control plane.

## Architecture

```
Bentra API → Docker Orchestrator → ephemeral worker containers (one per job)
Bentra API → claimer container (token) → executor container (no token), one pod per job with KEDA
```

## Components

| File | Purpose |
|------|---------|
| `worker.py` | Main runner — prepares the published version, parses workflow YAML, executes steps |
| `orchestrator.py` | Docker orchestrator — polls API, spawns worker containers |
| `Dockerfile` | Worker image (Python 3.12, uv, Node 22, kubectl, tfenv, tofuenv) |
| `Dockerfile.orchestrator` | Orchestrator image (Python 3.12-slim, requests, docker SDK) |
| `secrets_client.py` | Fetches resolved run variables from Bentra API (runners never contact a secret store) |
| `vcs_credentials_client.py` | VCS token fetch from Bentra API, scoped to the current run |
| `deploy.sh` | Build the image, load it into Kind or push it to your registry |
| `install.sh` | Install runner as a systemd service on a Linux VM |

## Worker modes

| Mode | How to run | Use case |
|------|-----------|----------|
| Claimer and executor | `python worker.py --claimer`, `python worker.py --executor` | The Helm chart; with `--once` for one-job pods (KEDA) |
| Ephemeral | `python worker.py` | One job, then exit. Development only: steps share the process that holds the token |
| Continuous | `python worker.py --continuous` | The VM service. Development only, as above |
| Prefetched | `BENTRA_PREFETCHED_JOB_FILE=/handoff/job.json python worker.py` | Spawned by Docker orchestrator |

## Docker

```bash
# Build worker image
docker build -t bentra-runner:latest .

# Build orchestrator image
docker build -t bentra-orchestrator:latest -f Dockerfile.orchestrator .

# Create shared network (once)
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

## Kubernetes — Local Kind cluster

```bash
./deploy.sh --kind desktop
```

## Python environment

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Configuration

Worker env vars:

| Variable | Default | Description |
|----------|---------|-------------|
| `BENTRA_API_URL` | required | Control plane URL |
| `BENTRA_RUNNER_TOKEN` | required | Bearer token |
| `BENTRA_RUNNER_NAME` | hostname | Runner display name |
| `BENTRA_RUNNER_LABELS` | `""` | Comma-separated labels |
| `BENTRA_TLS_VERIFY` | `true` | Set `false` for local dev only: plain `http://` is refused while it is `true` |
| `EXECUTION_TIMEOUT` | `1800` | Max seconds per workflow |
| `STEP_TIMEOUT` | `300` | Max seconds per step |
| `LOG_STREAMING_ENABLED` | `true` | Stream logs to Bentra in real-time |

## Workflow YAML format

Put `workflow.yml` (or `workflow.yaml`) in the workflow's working directory: the folder set on
the workflow in Bentra, or the repository root. Steps start in that folder and the whole
repository is checked out around it, so `../tools/build.sh` works:

```yaml
name: "My Workflow"
version: "1.0"

steps:
  - name: "Step name"
    run: |
      #!/bin/bash
      set -e
      echo "Form data is available as uppercase env vars"
      echo "MY_FIELD = $MY_FIELD"
```

Form data submitted by the user is injected as uppercase environment variables (`field_name` → `FIELD_NAME`).

# bentra-runners

Bentra workflow runner — deploy ephemeral workers via Kubernetes (KEDA) or Docker.

## Images

| Image | Purpose |
|-------|---------|
| `ghcr.io/bentrallc/runner:<version>` | Worker — executes workflow jobs |
| `ghcr.io/bentrallc/orchestrator:<version>` | Docker orchestrator — manages worker pool |

---

## Quick Start — Docker (Local Dev)

The Docker orchestrator polls the Bentra API and spawns a fresh worker container per job, up to a configurable concurrency limit.

```bash
# 1. Build images
docker build -t bentra-runner:latest runners/
docker build -t bentra-orchestrator:latest -f runners/Dockerfile.orchestrator runners/

# 2. Create the shared network (once)
docker network create bentra-runners

# 3. Run the orchestrator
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
```

### Orchestrator environment variables

| Variable | Default | Description |
|----------|---------|-------------|
| `BENTRA_API_URL` | required | Bentra control-plane URL |
| `BENTRA_RUNNER_TOKEN` | required | Runner pool token (`rnr_...`) |
| `BENTRA_MAX_REPLICAS` | `5` | Max concurrent worker containers (hard cap: 10) |
| `BENTRA_RUNNER_IMAGE` | `bentra-runner:latest` | Worker image to spawn |
| `BENTRA_RUNNER_NAME` | hostname | Runner name shown in Bentra UI |
| `BENTRA_RUNNER_LABELS` | `""` | Comma-separated labels for job targeting |
| `DOCKER_NETWORK` | `bridge` | Docker network worker containers join |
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
  --set image.tag=0.1.0
```

For local Kind cluster development:

```bash
cd runners
./deploy.sh --kind desktop
```

---

## Worker modes

The worker image (`bentra-runner`) supports three modes:

| Mode | Command | Use case |
|------|---------|----------|
| Ephemeral | `python worker.py` | Kubernetes KEDA ScaledJob (default) |
| Continuous | `python worker.py --continuous` | Long-running deployment |
| Prefetched | Set `BENTRA_PREFETCHED_JOB` env var | Spawned by Docker orchestrator |

---

## Repository structure

```
bentra-runners/
├── runners/
│   ├── Dockerfile              # Worker image (terraform, tofu, kubectl)
│   ├── Dockerfile.orchestrator # Orchestrator image (lightweight)
│   ├── worker.py               # Workflow runner
│   ├── orchestrator.py         # Docker orchestrator
│   └── kubernetes_deployment/  # K8s manifests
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

# bentra-runners

Bentra workflow runner — deploy ephemeral KEDA-scaled workers to your Kubernetes cluster.

## Image

```
ghcr.io/bentrallc/runner:<version>
```

## Quick Start — Kubernetes (Helm)

```bash
helm install bentra-runner oci://ghcr.io/bentrallc/charts/bentra-runner \
  --set runner.token=rnr_... \
  --set runner.controlPlane=https://app.bentra.io \
  --set image.tag=0.1.0
```

## Repository Structure

```
bentra-runners/
├── runners/          # Runner source code (Dockerfile, worker.py)
├── charts/
│   └── bentra-runner/  # Helm chart
├── .github/
│   └── workflows/    # CI/CD pipelines
├── VERSION           # Single source of truth for image + chart version
└── CHANGELOG.md
```

## Local Development

```bash
cd runners
./deploy.sh --kind desktop    # build and load into local Kind cluster
```

## Links

- [Runner source](runners/)
- [Helm chart](charts/bentra-runner/)
- [Changelog](CHANGELOG.md)

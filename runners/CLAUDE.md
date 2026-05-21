# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Bento Kubernetes Deployments - Kubernetes infrastructure for the Bento platform. Contains workflow runner workers, RabbitMQ/PostgreSQL deployments, and OpenBao secret management configuration. All resources deploy to the `bento-dev` namespace.

## Architecture

```
Django App (separate repo) → RabbitMQ ('bento-main' queue) → K8s ScaledJob Workers → RabbitMQ ('bento-results' queue) → Django Consumer
```

The workflow runner (`runners/worker.py`) is the core component. It operates as a KEDA ScaledJob (ephemeral by default): each Kubernetes Job processes exactly one RabbitMQ message then exits. Workers clone a GitHub repo, parse a `.bento/WORKFLOW/workflow.yml` YAML file, and execute each step as a bash subprocess. Form data from Django is converted to uppercase environment variables for steps.

RabbitMQ queues (all quorum type): `bento-main` (work), `bento-retry` (delayed retry with TTL), `bento-dlq` (permanent failures), `bento-results` (back to Django).

## Key Components

- **`runners/worker.py`** - Main worker: `WorkflowRunner` (RabbitMQ consumer, repo cloning, message routing), `WorkflowExecutor` (step execution, tool version management), `RetryPolicy` (configurable retry with exponential backoff)
- **`runners/metrics.py`** - Prometheus metrics with Pushgateway support for ephemeral jobs
- **`runners/openbao_auth.py`** - OpenBao/Vault authentication via Kubernetes ServiceAccount JWT exchange. Sets `OPENBAO_TOKEN`/`BAO_TOKEN`/`VAULT_TOKEN` in env before workflow steps run
- **`runners/deploy.sh`** - Build, optionally push to registry, and deploy to Kubernetes. Supports `--kind NAME` for local Kind clusters
- **`runners/test/send_test_payload.py`** - Sends test workflow payloads to RabbitMQ
- **`openbao/`** - OpenBao secret engine setup scripts (Python, uses `hvac` client)

## Common Commands

### Build and Deploy Runners
```bash
# Build Docker image and load into Kind cluster
cd runners
./deploy.sh --kind desktop

# Build only (no deploy)
./deploy.sh --skip-deploy

# Deploy only (no build)
./deploy.sh --skip-build
```

### Local Development
```bash
# Start port forwards for all services (PostgreSQL, RabbitMQ)
./start-port-forwards.sh

# Run worker locally (ephemeral mode - default)
cd runners && python worker.py

# Run worker in continuous mode (long-running)
cd runners && python worker.py --continuous

# Send test payload to RabbitMQ
cd runners && python test/send_test_payload.py

# Stop port forwards
./stop-port-forwards.sh
```

### Kubernetes Operations
```bash
# Apply individual manifests
kubectl apply -f runners/kubernetes_deployment/configmap.yaml
kubectl apply -f runners/kubernetes_deployment/scaledjob.yaml

# Check runner pods/jobs
kubectl get pods,jobs -n bento-dev -l app=workflow-runner

# View worker logs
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

The worker entrypoint (`worker.py`) has two modes:
- **Ephemeral (default)**: `python worker.py` - processes one message via `basic_get`, exits with code 0 (success), 1 (job failure), 2 (infrastructure error), or 3 (no message). Used by KEDA ScaledJob.
- **Continuous**: `python worker.py --continuous` - long-running consumer with health server (`:8080/health`, `:8080/ready`) and Prometheus metrics server (`:9090`).

## Configuration

Worker configuration is via environment variables, defined in `runners/kubernetes_deployment/configmap.yaml`. Key settings: `RABBITMQ_HOST`, `RABBITMQ_VHOST` (bento-vhost), `RABBITMQ_WORKER_QUEUE` (bento-main), `EXECUTION_TIMEOUT` (1800s), `STEP_TIMEOUT` (300s), `OPENBAO_ADDR`, `OPENBAO_AUTH_METHOD`.

Secrets go in `runners/kubernetes_deployment/secret.yaml` (gitignored, create from `secret.example.yaml`).

## Docker Image

Multi-stage build (`runners/Dockerfile`) based on Python 3.11-slim. Includes: kubectl, tfenv (Terraform version manager), tofuenv (OpenTofu version manager), git, jq. Pre-installs Terraform 1.5.5 and OpenTofu 1.6.0/1.7.0/latest. Runs as non-root user (uid 1000).

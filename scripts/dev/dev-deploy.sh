#!/usr/bin/env bash
# dev-deploy.sh — build locally, load into Kind, and deploy via Helm.
# Lets you test worker changes without pushing to GitHub or creating a release.
#
# Usage:
#   export BENTRA_RUNNER_TOKEN=""
#   scripts/dev/dev-deploy.sh

# Options (env vars):
#   KIND_CLUSTER   Kind cluster name (default: desktop)
#   REPLICAS       Number of runner pods (default: 1)
#   CONTROL_PLANE  Bentra URL reachable from the pod (default: http://host.docker.internal:8000)
#                  Same machine:      http://host.docker.internal:8000  (Docker → your Mac)
# set -euo pipefail

TOKEN="${BENTRA_RUNNER_TOKEN:?ERROR: BENTRA_RUNNER_TOKEN is not set. Export it first.}"
KIND_CLUSTER="${KIND_CLUSTER:-desktop}"
REPLICAS="${REPLICAS:-1}"
CONTROL_PLANE="${CONTROL_PLANE:-http://host.docker.internal:8000}"
IMAGE="bentra-runner:local"
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit 1

echo "==> Building Docker image ($IMAGE)..."
# APT_REFRESH: Debian security updates of today, as the release build takes them.
docker build --build-arg APT_REFRESH="$(date -u +%F)" -t "$IMAGE" runners/

echo "==> Loading image into Kind cluster '$KIND_CLUSTER'..."
kind load docker-image "$IMAGE" --name "$KIND_CLUSTER"

echo "==> Deploying via Helm (controlPlane=$CONTROL_PLANE, replicas=$REPLICAS)..."
helm upgrade --install bentra-runner ./charts/bentra-runner \
  --namespace bentra-runners \
  --create-namespace \
  --set image.repository=bentra-runner \
  --set image.tag=local \
  --set image.pullPolicy=Never \
  --set runner.token="$TOKEN" \
  --set runner.controlPlane="$CONTROL_PLANE" \
  --set config.tlsVerify="false" \
  --set deployment.replicas="$REPLICAS"

echo ""
echo "==> Done. Useful commands:"
echo "    kubectl get pods -n bentra-runners -w"
echo "    kubectl logs -n bentra-runners deploy/bentra-runner -f"
echo "    kubectl describe pod -n bentra-runners -l app.kubernetes.io/name=bentra-runner"

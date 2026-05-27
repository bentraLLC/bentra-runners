#!/usr/bin/env bash
# dev-deploy.sh — build locally, load into Kind, and deploy via Helm.
# Lets you test worker changes without pushing to GitHub or creating a release.
#
# Usage:
#   export BENTRA_RUNNER_TOKEN=""
#   ./dev-deploy.sh

# Options (env vars):
#   KIND_CLUSTER   Kind cluster name (default: desktop)
#   REPLICAS       Number of runner pods (default: 1)
#   CONTROL_PLANE  Bento URL reachable from the pod (default: http://host.docker.internal:8000)
#                  Same machine:      http://host.docker.internal:8000  (Docker → your Mac)
#                  Remote mac server: http://100.110.197.30:8000        (Docker → server over Tailscale)
# set -euo pipefail

TOKEN="${BENTRA_RUNNER_TOKEN:?ERROR: BENTRA_RUNNER_TOKEN is not set. Export it first.}"
KIND_CLUSTER="${KIND_CLUSTER:-desktop}"
REPLICAS="${REPLICAS:-5}"
CONTROL_PLANE="${CONTROL_PLANE:-http://host.docker.internal:8000}"
IMAGE="bentra-runner:local"

echo "==> Building Docker image ($IMAGE)..."
docker build -t "$IMAGE" runners/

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
  --set runner.wsUrl="${CONTROL_PLANE/http/ws}" \
  --set config.tlsVerify="false" \
  --set deployment.replicas="$REPLICAS"

echo ""
echo "==> Done. Useful commands:"
echo "    kubectl get pods -n bentra-runners -w"
echo "    kubectl logs -n bentra-runners deploy/bentra-runner -f"
echo "    kubectl describe pod -n bentra-runners -l app.kubernetes.io/name=bentra-runner"

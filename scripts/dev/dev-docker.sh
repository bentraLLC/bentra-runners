#!/usr/bin/env bash
# dev-docker.sh — Build both Docker images and start the Bentra orchestrator locally.
#
# The orchestrator polls the Bentra API and spawns a fresh worker container
# per job, up to BENTRA_MAX_REPLICAS (default: 5, max: 10).
#
# Usage:
#   export BENTRA_RUNNER_TOKEN=rnr_...
#   scripts/dev/dev-docker.sh
#
# Env vars (all optional except BENTRA_RUNNER_TOKEN):
#   BENTRA_API_URL        Control plane URL  (default: http://host.docker.internal:8000)
#   BENTRA_MAX_REPLICAS   Max concurrent workers (default: 5)
#   BENTRA_RUNNER_NAME    Runner name in UI      (default: docker-local)
#   BENTRA_RUNNER_LABELS  Comma-separated labels (default: "")
#   POLL_INTERVAL         Seconds between polls  (default: 5)
#   SKIP_BUILD            Set to "1" to skip image builds

set -euo pipefail

RUNNER_IMAGE="${BENTRA_RUNNER_IMAGE:-bentra-runner:latest}"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

info()  { echo -e "${GREEN}[INFO]${NC}  $1"; }
warn()  { echo -e "${YELLOW}[WARN]${NC}  $1"; }
error() { echo -e "${RED}[ERROR]${NC} $1"; exit 1; }

# Validate required env vars
[[ -z "${BENTRA_RUNNER_TOKEN:-}" ]] && error "BENTRA_RUNNER_TOKEN is not set. Export it first:\n  export BENTRA_RUNNER_TOKEN=rnr_..."

SKIP_BUILD="${SKIP_BUILD:-0}"

if [[ "$SKIP_BUILD" != "1" ]]; then
    info "Building worker image: ${RUNNER_IMAGE}"
    # APT_REFRESH: Debian security updates of today, as the release build takes them.
    docker build --build-arg APT_REFRESH="$(date -u +%F)" \
        -t "${RUNNER_IMAGE}" "${REPO_ROOT}/runners/"

    info "Building orchestrator image: bentra-orchestrator:latest"
    docker build --build-arg APT_REFRESH="$(date -u +%F)" \
        -t bentra-orchestrator:latest \
        -f "${REPO_ROOT}/runners/Dockerfile.orchestrator" \
        "${REPO_ROOT}/runners/"
else
    warn "Skipping image builds (SKIP_BUILD=1)"
fi

echo ""
info "Starting orchestrator..."
echo ""
echo "  BENTRA_API_URL      = ${BENTRA_API_URL:-http://host.docker.internal:8000}"
echo "  BENTRA_MAX_REPLICAS = ${BENTRA_MAX_REPLICAS:-5}"
echo "  POLL_INTERVAL       = ${POLL_INTERVAL:-5}s"
echo "  RUNNER_IMAGE        = ${RUNNER_IMAGE}"
echo ""
info "Useful commands while running:"
echo "    # Watch active worker containers"
echo "    docker ps --filter label=bentra.managed=orchestrator"
echo ""
echo "    # Follow orchestrator logs"
echo "    docker logs -f \$(docker ps -q --filter name=bentra-runners-orchestrator)"
echo ""

export BENTRA_RUNNER_IMAGE="${RUNNER_IMAGE}"
docker compose -f "${REPO_ROOT}/docker-compose.yml" up

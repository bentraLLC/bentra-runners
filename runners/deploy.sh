#!/bin/bash
set -e

# Configuration
IMAGE_NAME="workflow-runner"
IMAGE_TAG="${IMAGE_TAG:-latest}"
NAMESPACE="bento-dev"
REGISTRY="${REGISTRY:-}"  # Set via environment variable if pushing to remote registry

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

log_info() {
    echo -e "${GREEN}[INFO]${NC} $1"
}

log_warn() {
    echo -e "${YELLOW}[WARN]${NC} $1"
}

log_error() {
    echo -e "${RED}[ERROR]${NC} $1"
}

# Parse arguments
SKIP_BUILD=false
SKIP_PUSH=false
SKIP_DEPLOY=false
KIND_CLUSTER=""

while [[ $# -gt 0 ]]; do
    case $1 in
        --skip-build)
            SKIP_BUILD=true
            shift
            ;;
        --skip-push)
            SKIP_PUSH=true
            shift
            ;;
        --skip-deploy)
            SKIP_DEPLOY=true
            shift
            ;;
        --registry)
            REGISTRY="$2"
            shift 2
            ;;
        --tag)
            IMAGE_TAG="$2"
            shift 2
            ;;
        --kind)
            KIND_CLUSTER="$2"
            shift 2
            ;;
        --help)
            echo "Usage: $0 [options]"
            echo ""
            echo "Options:"
            echo "  --skip-build    Skip Docker build step"
            echo "  --skip-push     Skip pushing to registry"
            echo "  --skip-deploy   Skip Kubernetes deployment"
            echo "  --registry URL  Container registry URL"
            echo "  --tag TAG       Image tag (default: latest)"
            echo "  --kind NAME     Load image into kind cluster (e.g., --kind desktop)"
            echo "  --help          Show this help message"
            exit 0
            ;;
        *)
            log_error "Unknown option: $1"
            exit 1
            ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Build Docker image
if [ "$SKIP_BUILD" = false ]; then
    log_info "Building Docker image: ${IMAGE_NAME}:${IMAGE_TAG}"
    docker build -t "${IMAGE_NAME}:${IMAGE_TAG}" .
    log_info "Docker build complete"

    # Load image into kind cluster if specified
    if [ -n "$KIND_CLUSTER" ]; then
        log_info "Loading image into kind cluster: ${KIND_CLUSTER}"
        kind load docker-image "${IMAGE_NAME}:${IMAGE_TAG}" --name "${KIND_CLUSTER}"
        log_info "Image loaded into kind"
    fi
else
    log_warn "Skipping Docker build"
fi

# Push to registry if specified
if [ "$SKIP_PUSH" = false ] && [ -n "$REGISTRY" ]; then
    FULL_IMAGE="${REGISTRY}/${IMAGE_NAME}:${IMAGE_TAG}"
    log_info "Tagging image: ${FULL_IMAGE}"
    docker tag "${IMAGE_NAME}:${IMAGE_TAG}" "${FULL_IMAGE}"

    log_info "Pushing image to registry: ${FULL_IMAGE}"
    docker push "${FULL_IMAGE}"
    log_info "Image push complete"
elif [ -z "$REGISTRY" ]; then
    log_warn "No registry specified, skipping push (use --registry to specify)"
fi

# Deploy to Kubernetes
if [ "$SKIP_DEPLOY" = false ]; then
    log_info "Deploying to Kubernetes namespace: ${NAMESPACE}"

    # Apply manifests
    log_info "Applying ServiceAccount..."
    kubectl apply -f kubernetes_deployment/serviceaccount.yaml

    log_info "Applying ConfigMap..."
    kubectl apply -f kubernetes_deployment/configmap.yaml

    if [ -f kubernetes_deployment/secret.yaml ]; then
        log_info "Applying Secret..."
        kubectl apply -f kubernetes_deployment/secret.yaml
    else
        log_warn "kubernetes_deployment/secret.yaml not found; skipping. (See kubernetes_deployment/secret.example.yaml)"
    fi

    # Using ScaledJob for ephemeral workers (self-destruct after each job)
    log_info "Applying ScaledJob (ephemeral workers)..."
    kubectl apply -f kubernetes_deployment/scaledjob.yaml

    log_info "Deployment complete"

    # Show status
    echo ""
    log_info "Current pod/job status:"
    kubectl get pods,jobs -n "${NAMESPACE}" -l app=workflow-runner
else
    log_warn "Skipping Kubernetes deployment"
fi

echo ""
log_info "Done!"

# syntax=docker/dockerfile:1
# Multi-stage Dockerfile for Bento Runner Platform
# Executes infrastructure and deployment workflows in isolated containers

# Stage 1: Base system dependencies
FROM python:3.12-slim AS base

# Install core system tools required for workflow execution. Upgrade the base image's own
# packages first: Debian security fixes (e.g. zlib1g) often land before a new python:slim tag.
# APT_REFRESH (the build date, set by publish.yml) keeps a cached copy of this layer from
# outliving a day, so the upgrade actually picks up new fixes.
ARG APT_REFRESH=unset
RUN echo "apt refresh: ${APT_REFRESH}" && apt-get update && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends \
    git \
    curl \
    wget \
    jq \
    ca-certificates \
    gnupg \
    unzip \
    build-essential \
    && rm -rf /var/lib/apt/lists/*
# pip stays for steps that call it; keep it and its build tooling current (the base image's
# setuptools/wheel carry known CVEs).
RUN pip install --no-cache-dir --upgrade pip setuptools wheel

# uv: what workflow steps and module environments use for Python versions, virtual
# environments and packages. More interpreters than the base image's 3.12 are installed
# here and put on PATH, where uv finds them without a download; any other version is
# downloaded by uv when a step or module asks for it. These interpreters come with a pip
# older than the base image's (its vendored certifi fails the image scan); uv installs into
# them and into their virtual environments, so that pip is removed.
COPY --from=ghcr.io/astral-sh/uv:0.12.9 /uv /uvx /usr/local/bin/
ARG EXTRA_PYTHON_VERSIONS="3.13 3.14"
RUN UV_PYTHON_INSTALL_DIR=/opt/uv/python uv python install --no-bin ${EXTRA_PYTHON_VERSIONS} \
    && for version in ${EXTRA_PYTHON_VERSIONS}; do \
         ln -s "$(UV_PYTHON_INSTALL_DIR=/opt/uv/python uv python find --managed-python "${version}")" \
               "/usr/local/bin/python${version}"; \
       done \
    && rm -rf /opt/uv/python/*/lib/python3.*/site-packages/pip \
              /opt/uv/python/*/lib/python3.*/site-packages/pip-*.dist-info \
              /opt/uv/python/*/bin/pip* \
    && rm -rf /root/.cache/uv

# Node.js LTS for module actions written in JavaScript (docs: runners/modules). Copied from
# the official image rather than added as an apt source.
COPY --from=node:22-slim /usr/local/bin/node /usr/local/bin/node
COPY --from=node:22-slim /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    # The npm bundled with the Node image lags its own dependency fixes (image scan).
    && npm install -g npm@11 \
    && npm cache clean --force

# Stage 2: Install kubectl
FROM base AS kubectl

# Install kubectl v1.31 via direct binary download (avoids GPG v3 signature issue in Debian trixie)
RUN ARCH=$(dpkg --print-architecture) && \
    curl -fsSL "https://dl.k8s.io/release/v1.31.0/bin/linux/${ARCH}/kubectl" -o /usr/local/bin/kubectl && \
    chmod +x /usr/local/bin/kubectl

# Stage 3: Install Terraform version manager (tfenv)
FROM kubectl AS terraform

# Install tfenv for Terraform version management
RUN git clone --depth=1 --branch v3.2.2 https://github.com/tfutils/tfenv.git /opt/tfenv && \
    ln -s /opt/tfenv/bin/* /usr/local/bin/

# Pre-install common Terraform versions for faster workflow execution
RUN tfenv install 1.5.5 && \
    tfenv use 1.5.5

# Stage 4: Install OpenTofu version manager (tofuenv)
FROM terraform AS opentofu

# Install tofuenv for OpenTofu version management
RUN git clone --depth=1 --branch v1.0.7 https://github.com/tofuutils/tofuenv.git /opt/tofuenv && \
    ln -s /opt/tofuenv/bin/* /usr/local/bin/

# Pre-install common OpenTofu versions
RUN tofuenv install 1.6.0 && \
    tofuenv install 1.7.0 && \
    tofuenv install latest && \
    tofuenv use latest

# Stage 5: Final application image
FROM opentofu AS final

# Version stamping — passed by CI as --build-arg RUNNER_VERSION=vX.Y.Z
ARG RUNNER_VERSION=dev
ENV RUNNER_VERSION=${RUNNER_VERSION}
LABEL org.opencontainers.image.source=https://github.com/bentraLLC/bentra-runners
LABEL org.opencontainers.image.description="Bentra workflow runner"
LABEL org.opencontainers.image.version=${RUNNER_VERSION}

# Ensure version managers are in PATH
ENV PATH="/opt/tfenv/bin:/opt/tofuenv/bin:${PATH}"

# Create non-root users and directories first (rarely changes, maximizes cache hits).
# appuser (1000) runs the runner or, in a claimer/executor pod, the claimer; stepuser (1001)
# runs the executor, which never gets the pool token (handoff.py). Its home, workspace and
# tmp are emptyDirs wiped after every job.
# cacheuser (1002) runs the cache keeper, the only writer of the sealed environment cache
# (sealing.py).
RUN useradd -m -u 1000 appuser && \
    useradd -M -u 1001 -d /home/runner stepuser && \
    useradd -M -u 1002 -d /nonexistent cacheuser && \
    mkdir -p /app /workspace /home/runner /handoff /executor-state && \
    chown -R appuser:appuser /app /workspace /opt/tfenv /opt/tofuenv /handoff && \
    chown stepuser:stepuser /home/runner /executor-state

WORKDIR /app

# Copy and install Python dependencies with BuildKit cache mount
# Cache persists between builds, dramatically speeding up pip installs
COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -r requirements.txt

# Copy application code last (changes most frequently)
COPY --chown=appuser:appuser worker.py metrics.py secrets_client.py vcs_credentials_client.py checks.py log_publisher.py step_plan.py datasets.py control_plane_health.py http_retry.py masking.py snapshot_client.py archive_cache.py form_values.py input_env.py handoff.py step_env.py image_tools.py github_dispatch.py github_client.py github_step.py capabilities.py proc.py sealing.py env_prepare.py module_env.py module_expressions.py module_manager.py module_contract.py module_step.py module_auth.py conditions.py step_outputs.py approval_step.py ./

# Switch to non-root user for security
USER appuser

# Execute workflows in workspace directory
WORKDIR /workspace

# Start the worker
ENTRYPOINT ["python3", "/app/worker.py"]


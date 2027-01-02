# syntax=docker/dockerfile:1
# Multi-stage Dockerfile for Bentra Runner Platform
# Executes infrastructure and deployment workflows in isolated containers

# Stage 1: Base system dependencies
# Base and tool images are pinned by digest (Dependabot proposes the updates), so a build
# can't silently pick up a different image under the same tag.
FROM python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b AS base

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
COPY --from=ghcr.io/astral-sh/uv:0.12.9@sha256:8b940d3a9d65bed080436972241af2e21c84b5e8c9193f7014ed71479ee795ff /uv /uvx /usr/local/bin/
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

# Node.js LTS for module actions written in JavaScript. Copied from
# the official image rather than added as an apt source.
COPY --from=node:22-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb /usr/local/bin/node /usr/local/bin/node
COPY --from=node:22-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    # The npm bundled with the Node image lags its own dependency fixes (image scan).
    && npm install -g npm@11 \
    && npm cache clean --force

# Stage 2: Install kubectl
FROM base AS kubectl

# Install kubectl via direct binary download (avoids GPG v3 signature issue in Debian
# trixie), checked against the release's published sha256 for each architecture.
ARG KUBECTL_VERSION=v1.31.0
ARG KUBECTL_SHA256_AMD64=7c27adc64a84d1c0cc3dcf7bf4b6e916cc00f3f576a2dbac51b318d926032437
ARG KUBECTL_SHA256_ARM64=f42832db7d77897514639c6df38214a6d8ae1262ee34943364ec1ffaee6c009c
RUN ARCH=$(dpkg --print-architecture) && \
    case "${ARCH}" in \
      amd64) KUBECTL_SHA256="${KUBECTL_SHA256_AMD64}" ;; \
      arm64) KUBECTL_SHA256="${KUBECTL_SHA256_ARM64}" ;; \
      *) echo "no kubectl checksum for ${ARCH}" >&2; exit 1 ;; \
    esac && \
    curl -fsSL "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${ARCH}/kubectl" -o /usr/local/bin/kubectl && \
    echo "${KUBECTL_SHA256}  /usr/local/bin/kubectl" | sha256sum -c - && \
    chmod +x /usr/local/bin/kubectl

# Stage 3: Install Terraform version manager (tfenv)
FROM kubectl AS terraform

# Install tfenv for Terraform version management
RUN git clone --depth=1 --branch v3.2.2 https://github.com/tfutils/tfenv.git /opt/tfenv && \
    ln -s /opt/tfenv/bin/* /usr/local/bin/

# Pre-install common Terraform versions for faster workflow execution. Owned by the runner
# user (uid 1000, created in the final stage) in this same layer: a later `chown -R` would
# store every file a second time.
RUN tfenv install 1.5.5 && \
    tfenv use 1.5.5 && \
    chown -R 1000:1000 /opt/tfenv

# Stage 4: Install OpenTofu version manager (tofuenv)
FROM terraform AS opentofu

# Install tofuenv for OpenTofu version management
RUN git clone --depth=1 --branch v1.0.7 https://github.com/tofuutils/tofuenv.git /opt/tofuenv && \
    ln -s /opt/tofuenv/bin/* /usr/local/bin/

# Pre-install common OpenTofu versions. The default is an exact version, not "latest": the
# same Dockerfile then always builds the same image. Raise it deliberately.
ARG OPENTOFU_DEFAULT_VERSION=1.13.10
RUN tofuenv install 1.6.0 && \
    tofuenv install 1.7.0 && \
    tofuenv install "${OPENTOFU_DEFAULT_VERSION}" && \
    tofuenv use "${OPENTOFU_DEFAULT_VERSION}" && \
    chown -R 1000:1000 /opt/tofuenv

# Stage 5: Final application image
FROM opentofu AS final

# Version stamping — passed by CI as --build-arg RUNNER_VERSION=vX.Y.Z
ARG RUNNER_VERSION=dev
ENV RUNNER_VERSION=${RUNNER_VERSION}
LABEL org.opencontainers.image.source=https://github.com/bentraLLC/bentra-runners
LABEL org.opencontainers.image.description="Bentra workflow runner"
LABEL org.opencontainers.image.version=${RUNNER_VERSION}
LABEL org.opencontainers.image.licenses=Apache-2.0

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
    chown appuser:appuser /workspace /handoff && \
    chown stepuser:stepuser /home/runner /executor-state

WORKDIR /app

# Python dependencies: every package, direct and transitive, is pinned with its hash
# (requirements.txt is generated from requirements.in), and pip refuses anything else.
COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --require-hashes -r requirements.txt

# Copy application code last (changes most frequently)
COPY --chown=root:root --chmod=0644 worker.py secrets_client.py vcs_credentials_client.py checks.py log_publisher.py step_plan.py datasets.py control_plane_health.py http_retry.py masking.py secret_structure.py snapshot_client.py archive_cache.py form_values.py input_env.py handoff.py step_env.py image_tools.py github_dispatch.py github_client.py github_step.py capabilities.py proc.py sealing.py env_prepare.py module_env.py module_expressions.py module_manager.py module_contract.py module_step.py module_auth.py conditions.py step_outputs.py approval_step.py trigger_workflow.py stack_step.py step_types.py runtime_credential.py workflow_trigger_client.py github_auth.py ./
# What a script step calls Bentra with (docs/calling-bentra.md).
COPY --chown=root:root --chmod=0755 bentra_cli.py /usr/local/bin/bentra
# Infrastructure steps (docs/infrastructure-steps.md): the package and the publisher keys the
# engines' release signatures are checked against.
COPY --chown=root:root iac/ ./iac/
# Compiled once here: the code directory is not writable at run time.
RUN chmod -R u=rwX,go=rX /app/iac && python3 -m compileall -q /app

# An engine release whose signature can't be checked is refused (gpg is in this image; a
# laptop without it only warns).
ENV RUNNER_IAC_REQUIRE_SIGNATURE=true

# Switch to non-root user for security. The code above belongs to root and is read-only to
# every runner user: a step can't rewrite the runner it is running under.
USER appuser

# Execute workflows in workspace directory
WORKDIR /workspace

# Start the worker
ENTRYPOINT ["python3", "/app/worker.py"]


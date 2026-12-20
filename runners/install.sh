#!/usr/bin/env bash
# Bentra Runner — Linux VM installer
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/bentraLLC/bentra-runners/v0.26.0/runners/install.sh \
#     | sudo bash -s -- --token rnr_... --url https://app.bentralabs.com
#
# Flags:
#   --token     rnr_...              Required. Runner pool token.
#   --url       https://...          Optional. Control plane URL (default: https://app.bentralabs.com).
#   --name      my-runner            Optional. Human-readable name (default: hostname).
#   --labels    linux,prod           Optional. Comma-separated tags.
#   --instance  runner-2             Optional. Instance slug for multi-runner on same VM.
#                                    Defaults to --name. Used to namespace dirs + service name.
#   --version   X.Y.Z                Optional. Runner release to install (default: this script's).
#   --source    /path/to/runners     Optional. Install from a local checkout's runners/ directory
#                                    instead of downloading a release (testing).
#
# Multi-runner (same VM):
#   Run the script again with a different --instance value.
#   Each instance gets its own service, config dir, state dir and venv.
#
# Tools match the runner image (runners/Dockerfile): uv, Node.js, kubectl, tfenv and tofuenv
# with Terraform / OpenTofu default versions, installed once per VM under /usr/local and /opt.

set -euo pipefail

# ──────────────────────────────────────────────────────────────
# Defaults
# ──────────────────────────────────────────────────────────────
# Kept equal to the repo's VERSION file (CI checks it): bump both when cutting a release.
BENTRA_VERSION="0.26.0"
GITHUB_REPO="bentraLLC/bentra-runners"
RUNNER_USER="bentra-runner"
BASE_INSTALL_DIR="/opt/bentra-runner"
BASE_CONFIG_DIR="/etc/bentra-runner"
BASE_LOG_DIR="/var/log/bentra-runner"
BASE_STATE_DIR="/var/lib/bentra-runner"

# Pinned tool versions — same as runners/Dockerfile.
UV_VERSION="0.12.9"
UV_SHA256_X86_64="ec7a99cd05e0cd7f80243f135ce1361c76835cb0ee60055d14d20eba8eba1460"
UV_SHA256_AARCH64="c36fe17937ff6bd16dc42fc13854b5465999fcab2efe0af559381e945e3c6001"
NODE_VERSION="v22.23.5"
NODE_SHA256_X64="cdeb8670a0c81f51b4dc4ac61919f9b1ad917b304bf8221eb939570663d240f8"
NODE_SHA256_ARM64="2babb9eb5264860d540849f4b064a6fbdebcdc323657d9d382ce23d313fd5e09"
KUBECTL_VERSION="v1.31.0"
KUBECTL_SHA256_AMD64="7c27adc64a84d1c0cc3dcf7bf4b6e916cc00f3f576a2dbac51b318d926032437"
KUBECTL_SHA256_ARM64="f42832db7d77897514639c6df38214a6d8ae1262ee34943364ec1ffaee6c009c"
TFENV_REF="v3.2.2"
TOFUENV_REF="v1.0.7"
TERRAFORM_DEFAULT_VERSION="1.5.5"
OPENTOFU_DEFAULT_VERSION="1.13.10"

TOKEN=""
CONTROL_PLANE="https://app.bentralabs.com"
RUNNER_NAME="$(hostname -s 2>/dev/null || hostname)"
RUNNER_LABELS=""
INSTANCE_SLUG=""
SOURCE_DIR=""

# ──────────────────────────────────────────────────────────────
# Colours
# ──────────────────────────────────────────────────────────────
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
RESET='\033[0m'

info()    { echo -e "${CYAN}[bentra]${RESET} $*"; }
success() { echo -e "${GREEN}[bentra]${RESET} $*"; }
warn()    { echo -e "${YELLOW}[bentra]${RESET} $*"; }
fatal()   { echo -e "${RED}[bentra] ERROR:${RESET} $*" >&2; exit 1; }
bold()    { echo -e "${BOLD}$*${RESET}"; }

# ──────────────────────────────────────────────────────────────
# Parse flags
# ──────────────────────────────────────────────────────────────
while [[ $# -gt 0 ]]; do
    [[ $# -ge 2 ]] || fatal "Flag $1 needs a value."
    case "$1" in
        --token)     TOKEN="$2"; shift 2 ;;
        --url)       CONTROL_PLANE="${2%/}"; shift 2 ;;
        --name)      RUNNER_NAME="$2"; shift 2 ;;
        --labels)    RUNNER_LABELS="$2"; shift 2 ;;
        --instance)  INSTANCE_SLUG="$2"; shift 2 ;;
        --version)   BENTRA_VERSION="${2#v}"; shift 2 ;;
        --source)    SOURCE_DIR="${2%/}"; shift 2 ;;
        *)           fatal "Unknown flag: $1" ;;
    esac
done

[[ -z "$TOKEN" ]] && fatal "--token is required. Get a token from Settings → Runner Pools in Bentra."
[[ "$BENTRA_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fatal "--version must look like X.Y.Z (got '${BENTRA_VERSION}')."
if [[ -n "$SOURCE_DIR" && ! -f "${SOURCE_DIR}/worker.py" ]]; then
    fatal "--source ${SOURCE_DIR} has no worker.py: point it at a checkout's runners/ directory."
fi

# Instance slug defaults to runner name (sanitised for filesystem/service name use)
if [[ -z "$INSTANCE_SLUG" ]]; then
    INSTANCE_SLUG="$(echo "$RUNNER_NAME" | tr '[:upper:]' '[:lower:]' | sed 's/[^a-z0-9-]/-/g' | sed 's/--*/-/g' | sed 's/^-//;s/-$//')"
    [[ -z "$INSTANCE_SLUG" ]] && INSTANCE_SLUG="runner"
fi
[[ "$INSTANCE_SLUG" =~ ^[a-z0-9][a-z0-9-]*$ ]] || fatal "--instance must be lowercase letters, digits and dashes."

INSTALL_DIR="${BASE_INSTALL_DIR}/${INSTANCE_SLUG}"
CONFIG_DIR="${BASE_CONFIG_DIR}/${INSTANCE_SLUG}"
LOG_DIR="${BASE_LOG_DIR}/${INSTANCE_SLUG}"
STATE_DIR="${BASE_STATE_DIR}/${INSTANCE_SLUG}"
ENV_FILE="${CONFIG_DIR}/env"
SERVICE_NAME="bentra-runner-${INSTANCE_SLUG}"
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"
PYTHON_BIN=""

# ──────────────────────────────────────────────────────────────
# Root check
# ──────────────────────────────────────────────────────────────
[[ "$EUID" -ne 0 ]] && fatal "This script must be run as root (use sudo)."
command -v systemctl &>/dev/null || fatal "systemd is required (the runner is installed as a systemd service)."

# ──────────────────────────────────────────────────────────────
# OS detection
# ──────────────────────────────────────────────────────────────
detect_os() {
    if [[ -f /etc/os-release ]]; then
        # shellcheck source=/dev/null
        source /etc/os-release
        OS_ID="${ID:-unknown}"
    else
        OS_ID="unknown"
    fi

    if command -v apt-get &>/dev/null; then
        PKG_MANAGER="apt"
    elif command -v dnf &>/dev/null; then
        PKG_MANAGER="dnf"
    elif command -v yum &>/dev/null; then
        PKG_MANAGER="yum"
    else
        fatal "Unsupported package manager. Supported distros: Ubuntu, Debian, RHEL, Rocky, Amazon Linux."
    fi

    case "$(uname -m)" in
        x86_64)        ARCH_GNU="x86_64";  ARCH_NODE="x64";   ARCH_DEB="amd64" ;;
        aarch64|arm64) ARCH_GNU="aarch64"; ARCH_NODE="arm64"; ARCH_DEB="arm64" ;;
        *)             fatal "Unsupported CPU architecture: $(uname -m) (x86_64 and arm64 are supported)." ;;
    esac
    info "Detected OS: ${OS_ID} (package manager: ${PKG_MANAGER}, arch: ${ARCH_GNU})"
}

# ──────────────────────────────────────────────────────────────
# Python 3.11+ installation
# ──────────────────────────────────────────────────────────────
find_python311() {
    for candidate in python3.13 python3.12 python3.11; do
        if command -v "$candidate" &>/dev/null && "$candidate" -c 'import sys, venv; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
            PYTHON_BIN="$(command -v "$candidate")"
            return 0
        fi
    done
    return 1
}

install_python() {
    if find_python311; then
        info "Python 3.11+ already available: ${PYTHON_BIN}"
        # Debian/Ubuntu split ensurepip out of the interpreter: venv needs it.
        if [[ "$PKG_MANAGER" == "apt" ]] && ! "$PYTHON_BIN" -c 'import ensurepip' 2>/dev/null; then
            apt-get install -y -qq "$(basename "$PYTHON_BIN")-venv"
        fi
        return
    fi

    info "Installing Python 3.11..."
    case "$PKG_MANAGER" in
        apt)
            # Try direct package first (Ubuntu 22.04+, Debian 12+)
            if apt-get install -y -qq python3.11 python3.11-venv python3.11-dev 2>/dev/null; then
                PYTHON_BIN="$(command -v python3.11)"
            else
                # Older Ubuntu/Debian — use deadsnakes PPA
                apt-get install -y -qq software-properties-common
                add-apt-repository -y ppa:deadsnakes/ppa
                apt-get update -qq
                apt-get install -y -qq python3.11 python3.11-venv python3.11-dev
                PYTHON_BIN="$(command -v python3.11)"
            fi
            ;;
        dnf|yum)
            # RHEL/Rocky 8/9, Amazon Linux 2023
            if [[ "$OS_ID" == "amzn" ]]; then
                # Amazon Linux 2023 ships Python 3.11 natively
                $PKG_MANAGER install -y -q python3.11 python3.11-devel 2>/dev/null || \
                $PKG_MANAGER install -y -q python3 python3-devel
            else
                # RHEL/Rocky — enable EPEL if needed
                $PKG_MANAGER install -y -q epel-release 2>/dev/null || true
                $PKG_MANAGER install -y -q python3.11 python3.11-devel 2>/dev/null || \
                $PKG_MANAGER install -y -q python3 python3-devel
            fi
            find_python311 || fatal "Could not install Python 3.11+. Install it manually and re-run."
            ;;
    esac
    success "Python installed: ${PYTHON_BIN}"
}

# Same core tools as the image's base stage.
install_system_deps() {
    info "Installing system dependencies..."
    case "$PKG_MANAGER" in
        apt)
            apt-get update -qq
            apt-get install -y -qq --no-install-recommends \
                git curl wget jq ca-certificates gnupg unzip xz-utils tar build-essential
            ;;
        dnf|yum)
            $PKG_MANAGER install -y -q git curl wget jq ca-certificates gnupg2 unzip xz tar \
                gcc gcc-c++ make
            ;;
    esac
    success "System dependencies installed."
}

# ──────────────────────────────────────────────────────────────
# Tools (shared by every instance on the VM)
# ──────────────────────────────────────────────────────────────
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

# download URL DEST SHA256 — fails the install on a checksum mismatch.
download_verified() {
    curl -fsSL "$1" -o "$2"
    echo "$3  $2" | sha256sum -c --quiet - || fatal "Checksum mismatch for $1"
}

install_uv() {
    if command -v uv &>/dev/null && [[ "$(uv --version | awk '{print $2}')" == "$UV_VERSION" ]]; then
        info "uv ${UV_VERSION} already installed."
        return
    fi
    info "Installing uv ${UV_VERSION}..."
    local sha name
    if [[ "$ARCH_GNU" == "x86_64" ]]; then sha="$UV_SHA256_X86_64"; else sha="$UV_SHA256_AARCH64"; fi
    name="uv-${ARCH_GNU}-unknown-linux-gnu"
    download_verified "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/${name}.tar.gz" \
        "${TMP_DIR}/uv.tar.gz" "$sha"
    tar -xzf "${TMP_DIR}/uv.tar.gz" -C "$TMP_DIR"
    install -m 0755 "${TMP_DIR}/${name}/uv" "${TMP_DIR}/${name}/uvx" /usr/local/bin/
    success "uv installed."
}

install_node() {
    if command -v node &>/dev/null && [[ "$(node --version)" == "$NODE_VERSION" ]]; then
        info "Node.js ${NODE_VERSION} already installed."
        return
    fi
    info "Installing Node.js ${NODE_VERSION}..."
    local sha name
    if [[ "$ARCH_NODE" == "x64" ]]; then sha="$NODE_SHA256_X64"; else sha="$NODE_SHA256_ARM64"; fi
    name="node-${NODE_VERSION}-linux-${ARCH_NODE}"
    download_verified "https://nodejs.org/dist/${NODE_VERSION}/${name}.tar.xz" "${TMP_DIR}/node.tar.xz" "$sha"
    tar -xJf "${TMP_DIR}/node.tar.xz" -C /usr/local --strip-components=1 --no-same-owner \
        "${name}/bin" "${name}/lib" "${name}/include" "${name}/share"
    success "Node.js installed."
}

install_kubectl() {
    if command -v kubectl &>/dev/null && kubectl version --client 2>/dev/null | grep -q "$KUBECTL_VERSION"; then
        info "kubectl ${KUBECTL_VERSION} already installed."
        return
    fi
    info "Installing kubectl ${KUBECTL_VERSION}..."
    local sha
    if [[ "$ARCH_DEB" == "amd64" ]]; then sha="$KUBECTL_SHA256_AMD64"; else sha="$KUBECTL_SHA256_ARM64"; fi
    download_verified "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${ARCH_DEB}/kubectl" \
        "${TMP_DIR}/kubectl" "$sha"
    install -m 0755 "${TMP_DIR}/kubectl" /usr/local/bin/kubectl
    success "kubectl installed."
}

# install_version_manager NAME REPO REF TOOL_VERSION — clones the manager into /opt/NAME and
# installs its default version there. The worker links these versions into each instance's
# own config directory (image_tools.py), where further versions install.
install_version_manager() {
    local name="$1" repo="$2" ref="$3" version="$4" dir="/opt/$1"
    if [[ ! -x "${dir}/bin/${name}" ]]; then
        info "Installing ${name} ${ref}..."
        git -c advice.detachedHead=false clone --quiet --depth=1 --branch "$ref" "https://github.com/${repo}.git" "$dir"
    fi
    ln -sf "${dir}"/bin/* /usr/local/bin/
    if [[ ! -d "${dir}/versions/${version}" ]]; then
        info "Installing default version ${version} with ${name}..."
        "${dir}/bin/${name}" install "$version" >/dev/null
    fi
    "${dir}/bin/${name}" use "$version" >/dev/null
    success "${name} ready (default ${version})."
}

install_tools() {
    install_uv
    install_node
    install_kubectl
    install_version_manager tfenv tfutils/tfenv "$TFENV_REF" "$TERRAFORM_DEFAULT_VERSION"
    install_version_manager tofuenv tofuutils/tofuenv "$TOFUENV_REF" "$OPENTOFU_DEFAULT_VERSION"
}

# ──────────────────────────────────────────────────────────────
# User + directories
# ──────────────────────────────────────────────────────────────
setup_user() {
    if id "$RUNNER_USER" &>/dev/null; then
        info "System user '${RUNNER_USER}' already exists."
    else
        info "Creating system user '${RUNNER_USER}'..."
        useradd --system --no-create-home --home-dir "$BASE_STATE_DIR" --shell /sbin/nologin "$RUNNER_USER"
        success "User '${RUNNER_USER}' created."
    fi
}

# Code and venv belong to root (read-only to the runner, as in the image); the runner writes
# only its state dir (home, workspaces, caches) and logs.
setup_directories() {
    info "Creating directories..."
    mkdir -p "$INSTALL_DIR" "$CONFIG_DIR" "$LOG_DIR" \
        "${STATE_DIR}/home" "${STATE_DIR}/workspace" "${STATE_DIR}/modules" "${STATE_DIR}/snapshots"
    chown root:root "$INSTALL_DIR" "$CONFIG_DIR"
    chmod 755 "$INSTALL_DIR"
    chmod 750 "$CONFIG_DIR"
    chown -R "${RUNNER_USER}:${RUNNER_USER}" "$LOG_DIR" "$STATE_DIR"
    chmod 700 "$STATE_DIR"
    success "Directories ready."
}

# ──────────────────────────────────────────────────────────────
# Runner code
# ──────────────────────────────────────────────────────────────
# Everything the worker imports lives in runners/ — copy all of its modules rather than keep
# a list here that drifts from worker.py.
copy_runner_files() {
    local src="$1"
    find "$INSTALL_DIR" -maxdepth 1 -name '*.py' -delete
    cp "${src}"/*.py "${src}/requirements.txt" "$INSTALL_DIR/"
    chown root:root "$INSTALL_DIR"/*.py "${INSTALL_DIR}/requirements.txt"
    chmod 644 "$INSTALL_DIR"/*.py "${INSTALL_DIR}/requirements.txt"
    # Infrastructure steps: the iac package and the publisher keys it verifies engines with.
    rm -rf "${INSTALL_DIR}/iac"
    mkdir -p "${INSTALL_DIR}/iac/keys"
    cp "${src}"/iac/*.py "${INSTALL_DIR}/iac/"
    cp "${src}"/iac/keys/*.asc "${INSTALL_DIR}/iac/keys/"
    chown -R root:root "${INSTALL_DIR}/iac"
    chmod -R u=rwX,go=rX "${INSTALL_DIR}/iac"
}

download_runner() {
    if [[ -n "$SOURCE_DIR" ]]; then
        info "Copying runner from ${SOURCE_DIR}..."
        copy_runner_files "$SOURCE_DIR"
        success "Runner files copied to ${INSTALL_DIR}."
        return
    fi
    local url="https://github.com/${GITHUB_REPO}/archive/refs/tags/v${BENTRA_VERSION}.tar.gz"
    info "Downloading Bentra runner v${BENTRA_VERSION}..."
    curl -fsSL "$url" -o "${TMP_DIR}/runner.tar.gz" \
        || fatal "Could not download ${url}. Is v${BENTRA_VERSION} a released version?"
    tar -xzf "${TMP_DIR}/runner.tar.gz" -C "$TMP_DIR" --strip-components=1 --wildcards '*/runners/*'
    copy_runner_files "${TMP_DIR}/runners"
    success "Runner files downloaded to ${INSTALL_DIR}."
}

# ──────────────────────────────────────────────────────────────
# Python venv + dependencies
# ──────────────────────────────────────────────────────────────
# requirements.txt pins every package with its hash, as the image installs it.
setup_venv() {
    local venv_dir="${INSTALL_DIR}/venv"
    info "Creating Python virtual environment..."
    rm -rf "$venv_dir"
    "$PYTHON_BIN" -m venv "$venv_dir"

    info "Installing Python dependencies..."
    "${venv_dir}/bin/pip" install --quiet --upgrade pip
    "${venv_dir}/bin/pip" install --quiet --require-hashes -r "${INSTALL_DIR}/requirements.txt"
    "${venv_dir}/bin/python" -m compileall -q "$INSTALL_DIR"/*.py "${INSTALL_DIR}/iac"
    success "Virtual environment ready."
}

# ──────────────────────────────────────────────────────────────
# Environment file (secure token storage)
# ──────────────────────────────────────────────────────────────
write_env_file() {
    info "Writing environment configuration..."
    cat > "$ENV_FILE" <<EOF
# Bentra Runner configuration — $(date -u +%Y-%m-%dT%H:%M:%SZ)
# This file is readable only by root and the bentra-runner service user.
BENTRA_API_URL=${CONTROL_PLANE}
BENTRA_RUNNER_TOKEN=${TOKEN}
BENTRA_RUNNER_NAME=${RUNNER_NAME}
BENTRA_RUNNER_LABELS=${RUNNER_LABELS}
RUNNER_VERSION=${BENTRA_VERSION}
LOG_LEVEL=INFO
HOME=${STATE_DIR}/home
BENTRA_WORKSPACE_DIR=${STATE_DIR}/workspace
BENTRA_MODULE_CACHE=${STATE_DIR}/modules
BENTRA_SNAPSHOT_CACHE=${STATE_DIR}/snapshots
TFENV_CONFIG_DIR=${STATE_DIR}/home/.tfenv
TOFUENV_CONFIG_DIR=${STATE_DIR}/home/.tofuenv
PATH=/opt/tfenv/bin:/opt/tofuenv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
EOF
    chmod 640 "$ENV_FILE"
    chown "root:${RUNNER_USER}" "$ENV_FILE"
    success "Environment file written: ${ENV_FILE}"
}

# ──────────────────────────────────────────────────────────────
# Systemd service
# ──────────────────────────────────────────────────────────────
write_systemd_unit() {
    info "Writing systemd service: ${SERVICE_NAME}..."
    cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=Bentra Runner (${INSTANCE_SLUG})
Documentation=https://github.com/${GITHUB_REPO}
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${RUNNER_USER}
Group=${RUNNER_USER}
EnvironmentFile=${ENV_FILE}
WorkingDirectory=${STATE_DIR}/workspace
ExecStart=${INSTALL_DIR}/venv/bin/python ${INSTALL_DIR}/worker.py --continuous
Restart=always
RestartSec=10
# Lets a running job finish on stop/upgrade before systemd kills it.
TimeoutStopSec=2400
StandardOutput=journal
StandardError=journal
SyslogIdentifier=${SERVICE_NAME}

# Security hardening
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=${STATE_DIR} ${LOG_DIR}

[Install]
WantedBy=multi-user.target
EOF
    chmod 644 "$SERVICE_FILE"
    success "Systemd unit written: ${SERVICE_FILE}"
}

enable_service() {
    info "Enabling and starting ${SERVICE_NAME}..."

    # Stop existing service if running (idempotent re-install)
    if systemctl is-active --quiet "$SERVICE_NAME" 2>/dev/null; then
        systemctl stop "$SERVICE_NAME"
    fi

    systemctl daemon-reload
    systemctl enable --now "$SERVICE_NAME"
    success "Service ${SERVICE_NAME} started."
}

# ──────────────────────────────────────────────────────────────
# Post-install check
# ──────────────────────────────────────────────────────────────
# The service counts as up once it has stayed active past the worker's first connection
# attempts (a bad token or URL makes it exit after about 15s); Restart=always would otherwise
# read as "active" in between.
check_service() {
    info "Checking that the runner stays up (30s)..."
    sleep 30
    if systemctl is-active --quiet "$SERVICE_NAME" \
        && [[ "$(systemctl show -p NRestarts --value "$SERVICE_NAME")" == "0" ]]; then
        success "Runner service is running."
        return 0
    fi
    warn "The service is restarting. Last log lines:"
    journalctl -u "$SERVICE_NAME" -n 20 --no-pager || true
    return 0  # non-fatal — the files are in place; fix the config and restart the service
}

# ──────────────────────────────────────────────────────────────
# Success banner
# ──────────────────────────────────────────────────────────────
print_success() {
    echo ""
    bold "═══════════════════════════════════════════════════"
    success "Bentra Runner installed."
    bold "═══════════════════════════════════════════════════"
    echo ""
    echo -e "  ${BOLD}Runner name:${RESET}    ${RUNNER_NAME}"
    echo -e "  ${BOLD}Version:${RESET}        ${BENTRA_VERSION}${SOURCE_DIR:+ (from ${SOURCE_DIR})}"
    echo -e "  ${BOLD}Instance:${RESET}       ${INSTANCE_SLUG}"
    echo -e "  ${BOLD}Service:${RESET}        ${SERVICE_NAME}"
    echo -e "  ${BOLD}Install dir:${RESET}    ${INSTALL_DIR}"
    echo -e "  ${BOLD}Config dir:${RESET}     ${CONFIG_DIR}"
    echo -e "  ${BOLD}State dir:${RESET}      ${STATE_DIR}"
    echo -e "  ${BOLD}Control plane:${RESET}  ${CONTROL_PLANE}"
    echo ""
    bold "Verify the runner is online:"
    echo ""
    echo -e "  systemctl status ${SERVICE_NAME}"
    echo -e "  journalctl -u ${SERVICE_NAME} -f"
    echo ""
    bold "To install a second runner on this VM:"
    echo ""
    echo -e "  Re-run the install command with ${CYAN}--instance runner-2${RESET}"
    echo ""
    bold "To uninstall:"
    echo ""
    echo -e "  systemctl disable --now ${SERVICE_NAME}"
    echo -e "  rm -rf ${INSTALL_DIR} ${CONFIG_DIR} ${STATE_DIR} ${LOG_DIR} ${SERVICE_FILE}"
    echo -e "  systemctl daemon-reload"
    echo ""
    warn "Security: The runner token is stored in ${ENV_FILE}"
    warn "          (readable only by root and the ${RUNNER_USER} service user)."
    warn "          Steps run as the same user as the runner, so they can read it too:"
    warn "          give the runner a VM of its own (see SECURITY.md)."
    echo ""
}

# ──────────────────────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────────────────────
main() {
    echo ""
    bold "Installing Bentra Runner v${BENTRA_VERSION}..."
    echo ""

    detect_os
    install_system_deps
    install_python
    install_tools
    setup_user
    setup_directories
    download_runner
    setup_venv
    write_env_file
    write_systemd_unit
    enable_service
    check_service
    print_success
}

main

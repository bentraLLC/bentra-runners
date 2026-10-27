#!/usr/bin/env bash
# Bentra Runner — Linux VM installer
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/bentraLLC/bentra-runners/v0.1.0/runners/install.sh \
#     | sudo bash -s -- --token rnr_... --url https://app.bentralabs.com
#
# Flags:
#   --token     rnr_...              Required. Runner pool token.
#   --url       https://...          Optional. Control plane URL (default: https://app.bentralabs.com).
#   --name      my-runner            Optional. Human-readable name (default: hostname).
#   --labels    linux,prod           Optional. Comma-separated tags.
#   --instance  runner-2             Optional. Instance slug for multi-runner on same VM.
#                                    Defaults to --name. Used to namespace dirs + service name.
#
# Multi-runner (same VM):
#   Run the script again with a different --instance value.
#   Each instance gets its own service, config dir, and venv.

set -euo pipefail

# ──────────────────────────────────────────────────────────────
# Defaults
# ──────────────────────────────────────────────────────────────
BENTRA_VERSION="0.1.0"
GITHUB_RAW_BASE="https://raw.githubusercontent.com/bentraLLC/bentra-runners/v${BENTRA_VERSION}/runners"
RUNNER_USER="bentra-runner"
BASE_INSTALL_DIR="/opt/bentra-runner"
BASE_CONFIG_DIR="/etc/bentra-runner"
BASE_LOG_DIR="/var/log/bentra-runner"
RUNNER_FILES=(worker.py requirements.txt secrets_client.py vcs_credentials_client.py metrics.py checks.py log_publisher.py step_plan.py)

TOKEN=""
CONTROL_PLANE="https://app.bentralabs.com"
RUNNER_NAME="$(hostname -s 2>/dev/null || hostname)"
RUNNER_LABELS=""
INSTANCE_SLUG=""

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
    case "$1" in
        --token)     TOKEN="$2"; shift 2 ;;
        --url)       CONTROL_PLANE="${2%/}"; shift 2 ;;
        --name)      RUNNER_NAME="$2"; shift 2 ;;
        --labels)    RUNNER_LABELS="$2"; shift 2 ;;
        --instance)  INSTANCE_SLUG="$2"; shift 2 ;;
        --version)   BENTRA_VERSION="$2"; GITHUB_RAW_BASE="https://raw.githubusercontent.com/bentraLLC/bentra-runners/v${BENTRA_VERSION}/runners"; shift 2 ;;
        --source-dir) GITHUB_RAW_BASE="file://$2"; shift 2 ;;  # local testing
        *)           fatal "Unknown flag: $1" ;;
    esac
done

[[ -z "$TOKEN" ]] && fatal "--token is required. Get a token from Settings → Runner Pools in Bento."

# Instance slug defaults to runner name (sanitised for filesystem/service name use)
if [[ -z "$INSTANCE_SLUG" ]]; then
    INSTANCE_SLUG="$(echo "$RUNNER_NAME" | tr '[:upper:]' '[:lower:]' | sed 's/[^a-z0-9-]/-/g' | sed 's/--*/-/g' | sed 's/^-//;s/-$//')"
    [[ -z "$INSTANCE_SLUG" ]] && INSTANCE_SLUG="runner"
fi

INSTALL_DIR="${BASE_INSTALL_DIR}/${INSTANCE_SLUG}"
CONFIG_DIR="${BASE_CONFIG_DIR}/${INSTANCE_SLUG}"
LOG_DIR="${BASE_LOG_DIR}/${INSTANCE_SLUG}"
ENV_FILE="${CONFIG_DIR}/env"
SERVICE_NAME="bentra-runner-${INSTANCE_SLUG}"
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"
PYTHON_BIN=""

# ──────────────────────────────────────────────────────────────
# Root check
# ──────────────────────────────────────────────────────────────
[[ "$EUID" -ne 0 ]] && fatal "This script must be run as root (use sudo)."

# ──────────────────────────────────────────────────────────────
# OS detection
# ──────────────────────────────────────────────────────────────
detect_os() {
    if [[ -f /etc/os-release ]]; then
        # shellcheck source=/dev/null
        source /etc/os-release
        OS_ID="${ID:-unknown}"
        OS_ID_LIKE="${ID_LIKE:-}"
    else
        OS_ID="unknown"
        OS_ID_LIKE=""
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
    info "Detected OS: ${OS_ID} (package manager: ${PKG_MANAGER})"
}

# ──────────────────────────────────────────────────────────────
# Python 3.11+ installation
# ──────────────────────────────────────────────────────────────
find_python311() {
    for candidate in python3.13 python3.12 python3.11; do
        if command -v "$candidate" &>/dev/null; then
            local ver
            ver="$("$candidate" -c 'import sys; print(sys.version_info[:2])')"
            if [[ "$ver" > "(3, 10)" ]]; then
                PYTHON_BIN="$(command -v "$candidate")"
                return 0
            fi
        fi
    done
    return 1
}

install_python() {
    if find_python311; then
        info "Python 3.11+ already available: ${PYTHON_BIN}"
        return
    fi

    info "Installing Python 3.11..."
    case "$PKG_MANAGER" in
        apt)
            apt-get update -qq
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

install_system_deps() {
    info "Installing system dependencies (git, curl, ca-certificates)..."
    case "$PKG_MANAGER" in
        apt)
            apt-get update -qq
            apt-get install -y -qq git curl ca-certificates
            ;;
        dnf|yum)
            $PKG_MANAGER install -y -q git curl ca-certificates
            ;;
    esac
    success "System dependencies installed."
}

# ──────────────────────────────────────────────────────────────
# User + directories
# ──────────────────────────────────────────────────────────────
setup_user() {
    if id "$RUNNER_USER" &>/dev/null; then
        info "System user '${RUNNER_USER}' already exists."
    else
        info "Creating system user '${RUNNER_USER}'..."
        useradd --system --no-create-home --shell /sbin/nologin "$RUNNER_USER"
        success "User '${RUNNER_USER}' created."
    fi
}

setup_directories() {
    info "Creating directories..."
    mkdir -p "$INSTALL_DIR" "$CONFIG_DIR" "$LOG_DIR"
    chown -R "${RUNNER_USER}:${RUNNER_USER}" "$INSTALL_DIR" "$LOG_DIR"
    chown root:root "$CONFIG_DIR"
    chmod 750 "$CONFIG_DIR"
    success "Directories ready."
}

# ──────────────────────────────────────────────────────────────
# Download runner files
# ──────────────────────────────────────────────────────────────
download_runner() {
    info "Downloading Bentra runner v${BENTRA_VERSION}..."
    for file in "${RUNNER_FILES[@]}"; do
        local src="${GITHUB_RAW_BASE}/${file}"
        local dst="${INSTALL_DIR}/${file}"
        if [[ "$src" == file://* ]]; then
            cp "${src#file://}/${file}" "$dst"
        else
            curl -fsSL "$src" -o "$dst"
        fi
        chown "${RUNNER_USER}:${RUNNER_USER}" "$dst"
    done
    success "Runner files downloaded to ${INSTALL_DIR}."
}

# ──────────────────────────────────────────────────────────────
# Python venv + dependencies
# ──────────────────────────────────────────────────────────────
setup_venv() {
    local venv_dir="${INSTALL_DIR}/venv"
    info "Creating Python virtual environment..."
    "$PYTHON_BIN" -m venv "$venv_dir"
    chown -R "${RUNNER_USER}:${RUNNER_USER}" "$venv_dir"

    info "Installing Python dependencies..."
    "${venv_dir}/bin/pip" install --quiet --upgrade pip
    "${venv_dir}/bin/pip" install --quiet -r "${INSTALL_DIR}/requirements.txt"
    success "Virtual environment ready."
}

# ──────────────────────────────────────────────────────────────
# Environment file (secure token storage)
# ──────────────────────────────────────────────────────────────
write_env_file() {
    info "Writing environment configuration..."
    cat > "$ENV_FILE" <<EOF
# Bentra Runner configuration — $(date -u +%Y-%m-%dT%H:%M:%SZ)
# This file is readable only by the bentra-runner service user.
BENTRA_API_URL=${CONTROL_PLANE}
BENTRA_RUNNER_TOKEN=${TOKEN}
BENTRA_RUNNER_NAME=${RUNNER_NAME}
BENTRA_RUNNER_LABELS=${RUNNER_LABELS}
RUNNER_VERSION=${BENTRA_VERSION}
LOG_LEVEL=INFO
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
Documentation=https://docs.bentralabs.com/runners
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${RUNNER_USER}
Group=${RUNNER_USER}
EnvironmentFile=${ENV_FILE}
WorkingDirectory=${INSTALL_DIR}
ExecStart=${INSTALL_DIR}/venv/bin/python worker.py --continuous
Restart=always
RestartSec=10
StandardOutput=journal
StandardError=journal
SyslogIdentifier=${SERVICE_NAME}

# Security hardening
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ReadWritePaths=${INSTALL_DIR} ${LOG_DIR}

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
# Post-install connectivity check
# ──────────────────────────────────────────────────────────────
check_connectivity() {
    info "Waiting for runner to register with Bento (up to 30s)..."
    local attempts=0
    local max=6
    while [[ $attempts -lt $max ]]; do
        sleep 5
        ((attempts++))
        if systemctl is-active --quiet "$SERVICE_NAME"; then
            success "Runner service is running."
            return 0
        fi
        warn "Attempt ${attempts}/${max}: service not yet active, waiting..."
    done
    warn "Service may not have started cleanly. Check logs with: journalctl -u ${SERVICE_NAME} -n 50"
    return 0  # non-fatal — service may still be starting
}

# ──────────────────────────────────────────────────────────────
# Success banner
# ──────────────────────────────────────────────────────────────
print_success() {
    echo ""
    bold "═══════════════════════════════════════════════════"
    success "Bentra Runner installed successfully!"
    bold "═══════════════════════════════════════════════════"
    echo ""
    echo -e "  ${BOLD}Runner name:${RESET}    ${RUNNER_NAME}"
    echo -e "  ${BOLD}Instance:${RESET}       ${INSTANCE_SLUG}"
    echo -e "  ${BOLD}Service:${RESET}        ${SERVICE_NAME}"
    echo -e "  ${BOLD}Install dir:${RESET}    ${INSTALL_DIR}"
    echo -e "  ${BOLD}Config dir:${RESET}     ${CONFIG_DIR}"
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
    echo -e "  rm -rf ${INSTALL_DIR} ${CONFIG_DIR} ${SERVICE_FILE}"
    echo -e "  systemctl daemon-reload"
    echo ""
    warn "Security: The runner token is stored in ${ENV_FILE}"
    warn "          (readable only by root and the ${RUNNER_USER} service user)"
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
    setup_user
    setup_directories
    download_runner
    setup_venv
    write_env_file
    write_systemd_unit
    enable_service
    check_connectivity
    print_success
}

main

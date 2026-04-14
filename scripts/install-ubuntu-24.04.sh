#!/usr/bin/env bash
#
# Install WebMonitor on Ubuntu 24.04 (and similar): venv, deps, systemd service.
# Run from the repository root:  sudo ./scripts/install-ubuntu-24.04.sh
#
# Environment:
#   INSTALL_ROOT   Target directory (default: /opt/webmonitor)
#   RUN_USER       Unprivileged service user (default: webmonitor)
#

set -euo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

die() { echo -e "${RED}error:${NC} $*" >&2; exit 1; }
info() { echo -e "${GREEN}==>${NC} $*"; }
warn() { echo -e "${YELLOW}warn:${NC} $*" >&2; }

[[ "$(id -u)" -eq 0 ]] || die "Run as root (sudo)."

if [[ -f /etc/os-release ]]; then
  # shellcheck source=/dev/null
  . /etc/os-release
  [[ "${ID:-}" == "ubuntu" ]] || warn "This script targets Ubuntu; detected ID=${ID:-unknown}"
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
INSTALL_ROOT="${INSTALL_ROOT:-/opt/webmonitor}"
SERVICE_NAME="webmonitor"
RUN_USER="${RUN_USER:-webmonitor}"

info "Repository:  ${REPO_ROOT}"
info "Install to:  ${INSTALL_ROOT}"

command -v python3 >/dev/null || die "python3 not found"
PYVER="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
info "Python:      ${PYVER}"

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y rsync python3-venv

if ! id -u "${RUN_USER}" &>/dev/null; then
  info "Creating system user ${RUN_USER}"
  useradd --system --home "${INSTALL_ROOT}" --create-home --shell /usr/sbin/nologin "${RUN_USER}"
else
  info "User ${RUN_USER} already exists"
fi

info "Syncing application files to ${INSTALL_ROOT}"
install -d -m 0755 "${INSTALL_ROOT}"
rsync -a \
  --exclude '.venv/' \
  --exclude '__pycache__/' \
  --exclude '.git/' \
  --exclude '*.pyc' \
  --exclude 'data/' \
  --exclude 'config/' \
  "${REPO_ROOT}/" "${INSTALL_ROOT}/"

# Ensure writable state directories (may be populated later by the app)
install -d -m 0755 "${INSTALL_ROOT}/data" "${INSTALL_ROOT}/config"
chown -R "${RUN_USER}:${RUN_USER}" "${INSTALL_ROOT}"

if [[ ! -x "${INSTALL_ROOT}/venv/bin/python" ]]; then
  info "Creating virtualenv"
  sudo -u "${RUN_USER}" python3 -m venv "${INSTALL_ROOT}/venv"
fi
info "Installing Python dependencies"
sudo -u "${RUN_USER}" "${INSTALL_ROOT}/venv/bin/pip" install --upgrade pip wheel -q
sudo -u "${RUN_USER}" "${INSTALL_ROOT}/venv/bin/pip" install -r "${INSTALL_ROOT}/requirements.txt" -q

DEFAULT_ENV="/etc/default/webmonitor"
if [[ ! -f "${DEFAULT_ENV}" ]]; then
  info "Creating ${DEFAULT_ENV} (edit BIND to change listen address/port)"
  cat >"${DEFAULT_ENV}" <<'EOF'
# WebMonitor / gunicorn listen address. Examples:
# BIND=127.0.0.1:8080
# BIND=0.0.0.0:8080
BIND=0.0.0.0:8080
# Optional: FLASK_SECRET_KEY=...
# Optional: MONITOR_TICK_SECONDS=30
EOF
  chmod 0644 "${DEFAULT_ENV}"
else
  info "Keeping existing ${DEFAULT_ENV}"
fi

UNIT_DST="/etc/systemd/system/${SERVICE_NAME}.service"
info "Installing systemd unit ${UNIT_DST}"
sed "s|INSTALL_ROOT_PLACEHOLDER|${INSTALL_ROOT}|g" "${REPO_ROOT}/deploy/webmonitor.service" >"${UNIT_DST}"
chmod 0644 "${UNIT_DST}"

systemctl daemon-reload
systemctl enable "${SERVICE_NAME}.service"
systemctl restart "${SERVICE_NAME}.service"

info "Service status:"
systemctl --no-pager -l status "${SERVICE_NAME}.service" || true

LISTEN="$(grep -E '^BIND=' "${DEFAULT_ENV}" | tail -1 || true)"
info "Done. ${LISTEN:-BIND=(see ${DEFAULT_ENV})}"
info "Journal:   journalctl -u ${SERVICE_NAME} -f"
info "URL:       http://$(hostname -I 2>/dev/null | awk '{print $1}'):8080/   (if BIND allows; adjust firewall)"

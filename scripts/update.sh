#!/usr/bin/env bash
#
# Pull latest code from git and sync to the installed WebMonitor tree, then restart the service.
# Run from the repository root (or anywhere):  ./scripts/update.sh
#
# Requires: git checkout with .git present; sudo for deploy to INSTALL_ROOT.
#
# Environment (same defaults as install-ubuntu-24.04.sh):
#   INSTALL_ROOT   Target directory (default: /opt/webmonitor)
#   RUN_USER       Service user (default: webmonitor)
#

set -euo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

die() { echo -e "${RED}error:${NC} $*" >&2; exit 1; }
info() { echo -e "${GREEN}==>${NC} $*"; }
warn() { echo -e "${YELLOW}warn:${NC} $*" >&2; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
INSTALL_ROOT="${INSTALL_ROOT:-/opt/webmonitor}"
RUN_USER="${RUN_USER:-webmonitor}"
SERVICE_NAME="webmonitor"

cd "${REPO_ROOT}"

[[ -d .git ]] || die "No .git here (${REPO_ROOT}). Clone the repo and run this script from that checkout."

command -v git >/dev/null || die "git not found"
command -v rsync >/dev/null || die "rsync not found (apt install rsync)"

info "Pulling latest commits…"
git pull --ff-only

info "Syncing application files to ${INSTALL_ROOT}"
sudo install -d -m 0755 "${INSTALL_ROOT}"
sudo rsync -a \
  --exclude '.venv/' \
  --exclude '__pycache__/' \
  --exclude '.git/' \
  --exclude '*.pyc' \
  --exclude 'data/' \
  --exclude 'config/' \
  "${REPO_ROOT}/" "${INSTALL_ROOT}/"

sudo chown -R "${RUN_USER}:${RUN_USER}" "${INSTALL_ROOT}"

if [[ ! -x "${INSTALL_ROOT}/venv/bin/python" ]]; then
  die "No venv at ${INSTALL_ROOT}/venv — run scripts/install-ubuntu-24.04.sh first"
fi

info "Installing Python dependencies"
sudo -u "${RUN_USER}" "${INSTALL_ROOT}/venv/bin/pip" install --upgrade pip wheel -q
sudo -u "${RUN_USER}" "${INSTALL_ROOT}/venv/bin/pip" install -r "${INSTALL_ROOT}/requirements.txt" -q

if systemctl is-enabled "${SERVICE_NAME}.service" &>/dev/null; then
  info "Restarting ${SERVICE_NAME}.service"
  sudo systemctl restart "${SERVICE_NAME}.service"
  sudo systemctl --no-pager -l status "${SERVICE_NAME}.service" || true
else
  warn "systemd unit ${SERVICE_NAME}.service is not enabled — code updated under ${INSTALL_ROOT}; start the service manually if needed."
fi

info "Done."

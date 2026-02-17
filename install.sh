#!/usr/bin/env bash
set -euo pipefail

INSTALL_DIR="/opt/routerrecuscitator"
SERVICE_NAME="router-watchdog.service"
SYSTEMD_SERVICE_PATH="/etc/systemd/system/${SERVICE_NAME}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run as root, for example: sudo /absolute/path/to/routerrecuscitator/install.sh"
  exit 1
fi

echo "Installing from: ${SCRIPT_DIR}"
echo "Install target: ${INSTALL_DIR}"

mkdir -p "${INSTALL_DIR}"

for item in "${SCRIPT_DIR}"/* "${SCRIPT_DIR}"/.[!.]* "${SCRIPT_DIR}"/..?*; do
  [[ -e "${item}" ]] || continue
  base="$(basename "${item}")"
  if [[ "${base}" == ".git" ]]; then
    continue
  fi
  cp -a "${item}" "${INSTALL_DIR}/"
done

ln -sf "${INSTALL_DIR}/systemd/${SERVICE_NAME}" "${SYSTEMD_SERVICE_PATH}"

if [[ ! -f /etc/router-watchdog.env ]]; then
  cp -a "${INSTALL_DIR}/systemd/router-watchdog.env.example" /etc/router-watchdog.env
  echo "Created /etc/router-watchdog.env from example."
  echo "Edit it with your router credentials before relying on auto-reboots."
fi

systemctl daemon-reload
systemctl enable --now "${SERVICE_NAME}"
systemctl restart "${SERVICE_NAME}"

echo "Install/update complete."
echo "Check status with: systemctl status ${SERVICE_NAME}"

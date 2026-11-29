#!/usr/bin/env bash
# OMP Studio uninstaller
#
# Usage:
#   ./uninstall.sh [--user | --system] [--purge]
set -euo pipefail

INSTALL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MODE="auto"
PURGE=0

while [ $# -gt 0 ]; do
  case "$1" in
    --user) MODE="user"; shift ;;
    --system) MODE="system"; shift ;;
    --purge) PURGE=1; shift ;;
    -h|--help)
      echo "Usage: ./uninstall.sh [--user | --system] [--purge]"
      echo "  --purge  Also remove .venv, data/, logs/, .env, .studio-token (keeps git repos)"
      exit 0
      ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

remove_user_unit() {
  local unit="$HOME/.config/systemd/user/omp-studio.service"
  if [ -f "$unit" ]; then
    systemctl --user disable --now omp-studio.service 2>/dev/null || true
    rm -f "$unit"
    systemctl --user daemon-reload 2>/dev/null || true
    echo "[ok] Removed user systemd service: $unit"
  fi
}

remove_system_unit() {
  local unit="/etc/systemd/system/omp-studio.service"
  if [ -f "$unit" ]; then
    if [ "$(id -u)" -ne 0 ]; then
      echo "[fail] Removing $unit requires root: sudo ./uninstall.sh --system" >&2
      exit 1
    fi
    systemctl disable --now omp-studio.service 2>/dev/null || true
    rm -f "$unit"
    systemctl daemon-reload 2>/dev/null || true
    echo "[ok] Removed system systemd service: $unit"
  fi
}

case "$MODE" in
  user) remove_user_unit ;;
  system) remove_system_unit ;;
  auto)
    remove_user_unit
    if [ -f "/etc/systemd/system/omp-studio.service" ]; then
      remove_system_unit
    fi
    ;;
esac

if [ "$PURGE" -eq 1 ]; then
  rm -rf "$INSTALL_DIR/.venv" "$INSTALL_DIR/data" "$INSTALL_DIR/logs" "$INSTALL_DIR/.env" "$INSTALL_DIR/.studio-token"
  echo "[ok] Purged runtime artifacts (.venv, data/, logs/, .env, .studio-token)"
else
  echo "[info] Preserved .env, configs/, data/, and logs/. Pass --purge to delete runtime data."
fi

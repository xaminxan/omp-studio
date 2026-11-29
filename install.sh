#!/usr/bin/env bash
# OMP Studio - One-click Linux installer & environment doctor
#
# Usage:
#   ./install.sh [options]
#
# Options:
#   --user              Install as systemd --user service (default, no root required)
#   --system            Install as /etc/systemd/system/omp-studio.service (requires sudo)
#   --port <port>       Listen port (default: 8092 or $OMP_STUDIO_PORT)
#   --host <host>       Listen host (default: 0.0.0.0 or $OMP_STUDIO_HOST)
#   --omp-bin <path>    Path to installed `omp` binary (default: auto-detect)
#   --workspace <dir>   Allowed project root dir(s) (default: $HOME)
#   --build-frontend    Rebuild frontend/ into static/ (requires Node.js & npm)
#   --no-start          Install venv & config only, skip systemd installation/start
#   --check, --doctor   Run read-only environment & health diagnostics
#   -h, --help          Show this help
set -euo pipefail

INSTALL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MODE="user"
PORT="${OMP_STUDIO_PORT:-8092}"
HOST="${OMP_STUDIO_HOST:-0.0.0.0}"
OMP_BIN_ARG="${OMP_BIN:-}"
WORKSPACE_ARG="${OMP_FACTORY_ROOT:-}"
BUILD_FRONTEND=0
NO_START=0
CHECK_ONLY=0

usage() {
  sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
  case "$1" in
    --user) MODE="user"; shift ;;
    --system) MODE="system"; shift ;;
    --port) PORT="$2"; shift 2 ;;
    --host) HOST="$2"; shift 2 ;;
    --omp-bin) OMP_BIN_ARG="$2"; shift 2 ;;
    --workspace) WORKSPACE_ARG="$2"; shift 2 ;;
    --build-frontend) BUILD_FRONTEND=1; shift ;;
    --no-start) NO_START=1; shift ;;
    --check|--doctor) CHECK_ONLY=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

info()  { printf '\033[1;34m[omp-studio]\033[0m %s\n' "$*"; }
ok()    { printf '\033[1;32m[   ok   ]\033[0m %s\n' "$*"; }
warn()  { printf '\033[1;33m[  warn  ]\033[0m %s\n' "$*"; }
err()   { printf '\033[1;31m[  fail  ]\033[0m %s\n' "$*" >&2; }

detect_omp_bin() {
  if [ -n "$OMP_BIN_ARG" ]; then
    echo "$OMP_BIN_ARG"
    return 0
  fi
  if command -v omp >/dev/null 2>&1; then
    command -v omp
    return 0
  fi
  local cand
  for cand in \
    "$HOME/.local/bin/omp" \
    "/usr/local/bin/omp" \
    "$(dirname "$INSTALL_DIR")/oh-my-pi/bin/omp"; do
    if [ -x "$cand" ]; then
      echo "$cand"
      return 0
    fi
  done
  return 1
}

check_python_version() {
  command -v python3 >/dev/null 2>&1 || return 1
  python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'
}

run_doctor() {
  local fail=0
  info "Running OMP Studio environment check in $INSTALL_DIR"

  if check_python_version; then
    ok "python3: $(python3 --version 2>&1)"
  else
    err "python3 >= 3.10 is required"
    fail=1
  fi

  local tool
  for tool in git flock timeout md5sum bash; do
    if command -v "$tool" >/dev/null 2>&1; then
      ok "$tool: $(command -v "$tool")"
    else
      err "missing required command: $tool"
      fail=1
    fi
  done

  local detected_omp=""
  if detected_omp="$(detect_omp_bin)"; then
    if [ -x "$detected_omp" ]; then
      ok "omp: $detected_omp"
    else
      err "omp found at $detected_omp but is not executable"
      fail=1
    fi
  else
    err "omp binary not found in PATH (pass --omp-bin /path/to/omp or add omp to PATH)"
    fail=1
  fi

  if [ -x "$INSTALL_DIR/.venv/bin/uvicorn" ]; then
    ok "venv: $INSTALL_DIR/.venv ready"
  else
    warn "venv: $INSTALL_DIR/.venv not created yet (run ./install.sh)"
  fi

  if [ -f "$INSTALL_DIR/.env" ]; then
    if grep -q 'replace-with-your-api-key' "$INSTALL_DIR/.env" 2>/dev/null; then
      warn ".env: OMP_LLM_API_KEY is still a placeholder — edit $INSTALL_DIR/.env before using AI planning/diagnosis"
    else
      ok ".env: present"
    fi
  else
    warn ".env: missing (will be initialized from .env.example)"
  fi

  if [ -f "$HOME/.omp-approve.key" ]; then
    ok "approval key: $HOME/.omp-approve.key"
  else
    warn "approval key: $HOME/.omp-approve.key missing (./install.sh will generate it)"
  fi

  if command -v systemctl >/dev/null 2>&1; then
    if systemctl --user status >/dev/null 2>&1; then
      ok "systemd --user: available"
      if command -v loginctl >/dev/null 2>&1; then
        local linger
        linger="$(loginctl show-user "$USER" -p Linger --value 2>/dev/null || true)"
        if [ "$linger" = "yes" ]; then
          ok "systemd linger: enabled for $USER"
        else
          warn "systemd linger: not enabled (timers pause after logout; run: sudo loginctl enable-linger $USER)"
        fi
      fi
    else
      warn "systemd --user: unavailable in this session (use --system or run uvicorn manually)"
    fi
  else
    warn "systemctl not found"
  fi

  if python3 - "$PORT" <<'PY' 2>/dev/null
import sys, urllib.request
with urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}/healthz", timeout=3) as r:
    sys.exit(0 if r.status == 200 else 1)
PY
  then
    ok "service health: http://127.0.0.1:${PORT}/healthz is UP"
  else
    warn "service health: http://127.0.0.1:${PORT}/healthz not responding"
  fi

  [ "$fail" -eq 0 ] && ok "Doctor check passed" || { err "Doctor check found blocking issues"; exit 1; }
}

if [ "$CHECK_ONLY" -eq 1 ]; then
  run_doctor
  exit 0
fi

# 1. Verify prerequisites
info "Checking prerequisites..."
if ! check_python_version; then
  err "Python 3.10+ is required (found: $(python3 --version 2>/dev/null || echo none))"
  exit 1
fi

for tool in git flock timeout md5sum bash; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    err "Required Linux utility missing: $tool"
    exit 1
  fi
done

OMP_BIN_RESOLVED=""
if ! OMP_BIN_RESOLVED="$(detect_omp_bin)"; then
  err "Could not locate 'omp' binary. Install oh-my-pi (omp) first or pass --omp-bin /path/to/omp."
  exit 1
fi
if [ ! -x "$OMP_BIN_RESOLVED" ]; then
  err "OMP binary is not executable: $OMP_BIN_RESOLVED"
  exit 1
fi
ok "Detected omp: $OMP_BIN_RESOLVED"

# Resolve target user & home for --system vs --user
TARGET_USER="${OMP_USER:-${SUDO_USER:-$USER}}"
if [ "$MODE" = "system" ]; then
  if [ "$(id -u)" -ne 0 ]; then
    err "--system mode requires root privileges. Re-run with: sudo ./install.sh --system"
    exit 1
  fi
  TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
  [ -n "$TARGET_HOME" ] || TARGET_HOME="/home/$TARGET_USER"
else
  TARGET_HOME="$HOME"
fi

WORKSPACE_ROOT="${WORKSPACE_ARG:-$TARGET_HOME}"
WORKSPACE_ROOT="$(cd "$WORKSPACE_ROOT" 2>/dev/null && pwd || echo "$WORKSPACE_ROOT")"

# 2. Create Python virtualenv and install minimal dependencies
VENV_DIR="$INSTALL_DIR/.venv"
if [ ! -x "$VENV_DIR/bin/python" ]; then
  info "Creating virtual environment at $VENV_DIR..."
  if ! python3 -m venv "$VENV_DIR"; then
    err "Failed to create Python venv. On Debian/Ubuntu, install: sudo apt install python3-venv"
    exit 1
  fi
fi

info "Installing Python dependencies from requirements.txt..."
"$VENV_DIR/bin/pip" install --quiet --upgrade pip >/dev/null 2>&1 || true
"$VENV_DIR/bin/pip" install --quiet -r "$INSTALL_DIR/requirements.txt"
ok "Python environment ready ($("$VENV_DIR/bin/python" --version))"

# 3. Optional frontend rebuild
if [ "$BUILD_FRONTEND" -eq 1 ]; then
  if ! command -v npm >/dev/null 2>&1; then
    err "--build-frontend requires Node.js and npm"
    exit 1
  fi
  info "Building frontend bundle into static/..."
  (cd "$INSTALL_DIR/frontend" && npm ci && npm run build)
  ok "Frontend rebuilt"
fi

# 4. Initialize directories, permissions, templates, and approval key
mkdir -p "$INSTALL_DIR/configs" "$INSTALL_DIR/data" "$INSTALL_DIR/logs" "$INSTALL_DIR/systemd"
chmod +x "$INSTALL_DIR/run-phases.sh" "$INSTALL_DIR/install.sh" "$INSTALL_DIR/uninstall.sh" "$INSTALL_DIR/install-units.sh" 2>/dev/null || true

if [ ! -f "$INSTALL_DIR/.env" ]; then
  info "Initializing $INSTALL_DIR/.env from .env.example..."
  cp "$INSTALL_DIR/.env.example" "$INSTALL_DIR/.env"
  python3 - "$INSTALL_DIR/.env" "$HOST" "$PORT" "$OMP_BIN_RESOLVED" "$WORKSPACE_ROOT" <<'PY'
import os, re, sys
path, host, port, omp_bin, ws = sys.argv[1:6]
text = open(path, encoding="utf-8").read()
updates = {
    "OMP_STUDIO_HOST": host,
    "OMP_STUDIO_PORT": port,
    "OMP_BIN": omp_bin,
    "OMP_FACTORY_ROOT": ws,
}
for k in ("OMP_LLM_BASE_URL", "OMP_LLM_API_KEY", "OMP_LLM_MODELS",
          "OMP_ALERT_WEBHOOK_URL", "OMP_ALERT_WEBHOOK_SECRET", "HINDSIGHT_API"):
    if os.environ.get(k):
        updates[k] = os.environ[k]
for k, v in updates.items():
    text = re.sub(rf"^{re.escape(k)}=.*$", f"{k}={v}", text, count=1, flags=re.M)
open(path, "w", encoding="utf-8").write(text)
PY
  chmod 600 "$INSTALL_DIR/.env"
  ok "Created .env (mode 600)"
else
  ok "Keeping existing $INSTALL_DIR/.env"
fi

if [ ! -f "$INSTALL_DIR/engine/env.json" ] && [ -f "$INSTALL_DIR/engine/env.example.json" ]; then
  cp "$INSTALL_DIR/engine/env.example.json" "$INSTALL_DIR/engine/env.json"
  ok "Initialized engine/env.json from template"
fi

APPROVE_KEY="$TARGET_HOME/.omp-approve.key"
if [ ! -f "$APPROVE_KEY" ]; then
  info "Generating human approval signing key at $APPROVE_KEY..."
  python3 - "$APPROVE_KEY" <<'PY'
import os, secrets, sys
path = sys.argv[1]
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w", encoding="ascii") as f:
    f.write(secrets.token_hex(32) + "\n")
PY
  if [ "$MODE" = "system" ]; then
    chown "$TARGET_USER:$TARGET_USER" "$APPROVE_KEY" 2>/dev/null || true
  fi
  ok "Created approval key $APPROVE_KEY (mode 600)"
else
  ok "Approval key already exists: $APPROVE_KEY"
fi

if [ "$MODE" = "system" ]; then
  chown -R "$TARGET_USER:$TARGET_USER" "$INSTALL_DIR/.venv" "$INSTALL_DIR/configs" "$INSTALL_DIR/data" "$INSTALL_DIR/logs" "$INSTALL_DIR/.env" 2>/dev/null || true
fi

# 5. Install and start systemd service
if [ "$NO_START" -eq 1 ]; then
  ok "Installation complete (--no-start). Run manually:"
  echo "  cd \"$INSTALL_DIR\" && \"$VENV_DIR/bin/uvicorn\" app:app --host \"$HOST\" --port \"$PORT\""
  exit 0
fi

OMP_DIR="$(dirname "$OMP_BIN_RESOLVED")"
UNIT_PATH="$OMP_DIR:$VENV_DIR/bin:$TARGET_HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"

render_unit() {
  local dst="$1" user_line="$2" wanted_by="$3"
  mkdir -p "$(dirname "$dst")"
  python3 - "$INSTALL_DIR/templates/omp-studio.service.tmpl" "$dst" \
    "$user_line" "$TARGET_HOME" "$INSTALL_DIR" "$OMP_BIN_RESOLVED" "$WORKSPACE_ROOT" \
    "$UNIT_PATH" "$VENV_DIR" "$HOST" "$PORT" "$wanted_by" <<'PY'
import sys
tmpl, dst, user_line, home, inst, omp_bin, ws, path_val, venv, host, port, wanted = sys.argv[1:13]
text = open(tmpl, encoding="utf-8").read()
rep = {
    "{{USER_LINE}}": user_line,
    "{{HOME}}": home,
    "{{INSTALL_DIR}}": inst,
    "{{OMP_BIN}}": omp_bin,
    "{{WORKSPACE_ROOT}}": ws,
    "{{PATH}}": path_val,
    "{{VENV_DIR}}": venv,
    "{{HOST}}": host,
    "{{PORT}}": port,
    "{{WANTED_BY}}": wanted,
}
for k, v in rep.items():
    text = text.replace(k, v)
open(dst, "w", encoding="utf-8").write(text)
PY
}

STARTED=0
if [ "$MODE" = "system" ]; then
  UNIT_DST="/etc/systemd/system/omp-studio.service"
  render_unit "$UNIT_DST" "$(printf 'User=%s\n' "$TARGET_USER")" "multi-user.target"
  systemctl daemon-reload
  systemctl enable --now omp-studio.service
  STARTED=1
  ok "Installed & started system service: $UNIT_DST"
elif command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
  UNIT_DST="$TARGET_HOME/.config/systemd/user/omp-studio.service"
  render_unit "$UNIT_DST" "" "default.target"
  systemctl --user daemon-reload
  systemctl --user enable --now omp-studio.service
  STARTED=1
  ok "Installed & started user service: $UNIT_DST"
  if command -v loginctl >/dev/null 2>&1; then
    linger="$(loginctl show-user "$USER" -p Linger --value 2>/dev/null || true)"
    if [ "$linger" != "yes" ]; then
      if loginctl enable-linger "$USER" >/dev/null 2>&1; then
        ok "Enabled systemd linger for $USER (services persist after SSH logout)"
      else
        warn "To keep background timers running after logout, run once:"
        echo "  sudo loginctl enable-linger $USER"
      fi
    fi
  fi
else
  warn "systemctl --user is not available in this environment."
  echo "  You can either:"
  echo "    1) Install system-wide: sudo $INSTALL_DIR/install.sh --system"
  echo "    2) Run directly:        cd \"$INSTALL_DIR\" && \"$VENV_DIR/bin/uvicorn\" app:app --host \"$HOST\" --port \"$PORT\""
fi

# 6. Probe healthz & display onboarding info
if [ "$STARTED" -eq 1 ]; then
  info "Waiting for OMP Studio on http://127.0.0.1:${PORT}/healthz ..."
  READY=0
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    if python3 - "$PORT" <<'PY' 2>/dev/null
import sys, urllib.request
with urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}/healthz", timeout=2) as r:
    sys.exit(0 if r.status == 200 else 1)
PY
    then
      READY=1
      break
    fi
    sleep 1
  done

  # Trigger initial auth bootstrap so .studio-token exists right away
  if [ "$READY" -eq 1 ]; then
    python3 - "$PORT" <<'PY' 2>/dev/null || true
import sys, urllib.request
urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}/v1/auth/status", timeout=2).read()
PY
    ok "OMP Studio is up and healthy!"
  else
    warn "Service started but /healthz did not reply in 10s. Check logs: $INSTALL_DIR/logs/omp-studio.log"
  fi
fi

LAN_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
echo ""
echo "================================================================"
echo "  OMP Studio installation finished"
echo "================================================================"
echo "  Local URL:      http://127.0.0.1:${PORT}"
[ -n "$LAN_IP" ] && echo "  LAN URL:        http://${LAN_IP}:${PORT}"
echo "  Workspace root: ${WORKSPACE_ROOT}"
echo "  OMP binary:     ${OMP_BIN_RESOLVED}"
if [ -f "$INSTALL_DIR/.studio-token" ]; then
  echo "  Initial token:  $(cat "$INSTALL_DIR/.studio-token")"
  echo "                  (saved in $INSTALL_DIR/.studio-token; set admin password after login)"
fi
if grep -q 'replace-with-your-api-key' "$INSTALL_DIR/.env" 2>/dev/null; then
  echo ""
  echo "  [Next step] Configure your OpenAI-compatible LLM key in:"
  echo "    $INSTALL_DIR/.env"
  echo "  Then restart the service:"
  if [ "$MODE" = "system" ]; then
    echo "    sudo systemctl restart omp-studio.service"
  else
    echo "    systemctl --user restart omp-studio.service"
  fi
fi
echo "================================================================"

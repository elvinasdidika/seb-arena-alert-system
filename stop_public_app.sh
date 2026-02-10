#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_APP_FILE="$ROOT_DIR/.public_app.pid"
PID_TUNNEL_FILE="$ROOT_DIR/.public_tunnel.pid"
URL_FILE="$ROOT_DIR/.public_url"

stop_pid_file() {
  local file="$1"
  if [[ ! -f "$file" ]]; then
    return
  fi
  local pid
  pid="$(cat "$file" 2>/dev/null || true)"
  if [[ -n "${pid:-}" ]] && kill -0 "$pid" 2>/dev/null; then
    kill "$pid" 2>/dev/null || true
    sleep 0.3
    if kill -0 "$pid" 2>/dev/null; then
      kill -9 "$pid" 2>/dev/null || true
    fi
    echo "Stopped PID $pid"
  fi
  rm -f "$file"
}

stop_pid_file "$PID_TUNNEL_FILE"
stop_pid_file "$PID_APP_FILE"
rm -f "$URL_FILE"
echo "Public app and tunnel stopped."

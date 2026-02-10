#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT="${1:-8098}"
APP_LOG="$ROOT_DIR/logs/public_app.log"
TUNNEL_LOG="$ROOT_DIR/logs/public_tunnel.log"
PID_APP_FILE="$ROOT_DIR/.public_app.pid"
PID_TUNNEL_FILE="$ROOT_DIR/.public_tunnel.pid"
URL_FILE="$ROOT_DIR/.public_url"

mkdir -p "$ROOT_DIR/logs"

if [[ -f "$PID_APP_FILE" ]]; then
  OLD_APP_PID="$(cat "$PID_APP_FILE" 2>/dev/null || true)"
  if [[ -n "${OLD_APP_PID:-}" ]] && kill -0 "$OLD_APP_PID" 2>/dev/null; then
    echo "App already running (PID $OLD_APP_PID). Stop first with ./stop_public_app.sh"
    exit 1
  fi
fi

if [[ -f "$PID_TUNNEL_FILE" ]]; then
  OLD_TUNNEL_PID="$(cat "$PID_TUNNEL_FILE" 2>/dev/null || true)"
  if [[ -n "${OLD_TUNNEL_PID:-}" ]] && kill -0 "$OLD_TUNNEL_PID" 2>/dev/null; then
    echo "Tunnel already running (PID $OLD_TUNNEL_PID). Stop first with ./stop_public_app.sh"
    exit 1
  fi
fi

nohup "$ROOT_DIR/.venv/bin/python" "$ROOT_DIR/phone_app.py" \
  --host 127.0.0.1 \
  --port "$PORT" \
  --poll-seconds 180 \
  --no-debug \
  >>"$APP_LOG" 2>&1 &
APP_PID=$!
echo "$APP_PID" >"$PID_APP_FILE"

sleep 1
if ! kill -0 "$APP_PID" 2>/dev/null; then
  echo "Failed to start app. Check $APP_LOG"
  exit 1
fi

rm -f "$TUNNEL_LOG" "$URL_FILE"
nohup ssh \
  -o StrictHostKeyChecking=no \
  -o ExitOnForwardFailure=yes \
  -R "80:127.0.0.1:$PORT" \
  nokey@localhost.run \
  >>"$TUNNEL_LOG" 2>&1 &
TUNNEL_PID=$!
echo "$TUNNEL_PID" >"$PID_TUNNEL_FILE"

URL=""
for _ in $(seq 1 25); do
  URL="$(grep -Eo 'https?://[a-zA-Z0-9.-]+(\.lhr\.life|\.localhost\.run)' "$TUNNEL_LOG" | head -n1 || true)"
  if [[ -n "$URL" ]]; then
    break
  fi
  sleep 1
done

if [[ -z "$URL" ]]; then
  echo "Tunnel started but URL not detected yet. Check $TUNNEL_LOG"
  echo "App log: $APP_LOG"
  exit 1
fi

echo "$URL" >"$URL_FILE"
echo "Public URL: $URL"
echo "App PID: $APP_PID"
echo "Tunnel PID: $TUNNEL_PID"
echo "Logs: $APP_LOG and $TUNNEL_LOG"

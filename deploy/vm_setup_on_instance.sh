#!/usr/bin/env bash
set -euo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Run as root: sudo bash deploy/vm_setup_on_instance.sh"
  exit 1
fi

APP_DIR="${APP_DIR:-/opt/seb-time-checker}"
SERVICE_NAME="seb-alerts"
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"
LOW_COST_MODE="${LOW_COST_MODE:-1}"
POLL_SECONDS="${POLL_SECONDS:-}"
GCP_SECRET_SMTP_PASSWORD="${GCP_SECRET_SMTP_PASSWORD:-}"
GCP_SECRET_RESEND_API_KEY="${GCP_SECRET_RESEND_API_KEY:-}"
GCP_SECRET_SENDGRID_API_KEY="${GCP_SECRET_SENDGRID_API_KEY:-}"
RUNTIME_ENV_FILE="$APP_DIR/.runtime.env"
DUCKDNS_DOMAIN="${DUCKDNS_DOMAIN:-}"
DUCKDNS_TOKEN="${DUCKDNS_TOKEN:-}"
DUCKDNS_SCRIPT="$APP_DIR/duckdns.sh"
DUCKDNS_SERVICE="/etc/systemd/system/duckdns.service"
DUCKDNS_TIMER="/etc/systemd/system/duckdns.timer"

export DEBIAN_FRONTEND=noninteractive

apt-get update
apt-get install -y python3 python3-venv python3-pip ca-certificates curl

mkdir -p "$APP_DIR/logs"
cd "$APP_DIR"

if [[ -z "$POLL_SECONDS" ]]; then
  if [[ "$LOW_COST_MODE" == "1" ]]; then
    POLL_SECONDS="300"
  else
    POLL_SECONDS="180"
  fi
fi

dotenv_set() {
  local key="$1"
  local value="$2"
  local escaped="$value"
  local tmp_file
  escaped="${escaped//\\/\\\\}"
  escaped="${escaped//\"/\\\"}"
  tmp_file="$(mktemp)"
  awk -v k="$key" -v v="$escaped" '
    BEGIN { found = 0 }
    $0 ~ ("^" k "=") { print k "=\"" v "\""; found = 1; next }
    { print }
    END {
      if (!found) {
        print k "=\"" v "\""
      }
    }
  ' "$RUNTIME_ENV_FILE" > "$tmp_file"
  mv "$tmp_file" "$RUNTIME_ENV_FILE"
}

fetch_secret_into_env() {
  local key="$1"
  local secret_name="$2"
  local value
  if [[ -z "$secret_name" ]]; then
    return 0
  fi
  if ! command -v gcloud >/dev/null 2>&1; then
    return 0
  fi
  if ! value="$(gcloud secrets versions access latest --secret "$secret_name" 2>/dev/null)"; then
    return 0
  fi
  if [[ -z "$value" ]]; then
    return 0
  fi
  dotenv_set "$key" "$value"
  echo "Loaded runtime secret for $key from Secret Manager."
}

if [[ -f "$APP_DIR/.env" ]]; then
  cp "$APP_DIR/.env" "$RUNTIME_ENV_FILE"
else
  : > "$RUNTIME_ENV_FILE"
fi

fetch_secret_into_env "SMTP_PASSWORD" "$GCP_SECRET_SMTP_PASSWORD"
fetch_secret_into_env "RESEND_API_KEY" "$GCP_SECRET_RESEND_API_KEY"
fetch_secret_into_env "SENDGRID_API_KEY" "$GCP_SECRET_SENDGRID_API_KEY"

if [[ -n "$DUCKDNS_DOMAIN" && -n "$DUCKDNS_TOKEN" ]]; then
  cat >"$DUCKDNS_SCRIPT" <<EOF
#!/usr/bin/env bash
set -euo pipefail
curl -fsS "https://www.duckdns.org/update?domains=${DUCKDNS_DOMAIN}&token=${DUCKDNS_TOKEN}&ip=" >/dev/null
EOF
  chmod +x "$DUCKDNS_SCRIPT"

  cat >"$DUCKDNS_SERVICE" <<EOF
[Unit]
Description=DuckDNS update
After=network.target

[Service]
Type=oneshot
ExecStart=$DUCKDNS_SCRIPT
EOF

  cat >"$DUCKDNS_TIMER" <<EOF
[Unit]
Description=DuckDNS update timer

[Timer]
OnBootSec=1min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
EOF

  systemctl daemon-reload
  systemctl enable --now duckdns.timer
fi

python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install --with-deps chromium

cat >"$SERVICE_FILE" <<EOF
[Unit]
Description=SEB Court Alerts Web App
After=network.target

[Service]
Type=simple
WorkingDirectory=$APP_DIR
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=-$RUNTIME_ENV_FILE
ExecStart=$APP_DIR/.venv/bin/python $APP_DIR/phone_app.py --host 0.0.0.0 --port 8080 --poll-seconds $POLL_SECONDS --no-debug
Restart=always
RestartSec=5
StandardOutput=append:$APP_DIR/logs/cloud.out.log
StandardError=append:$APP_DIR/logs/cloud.err.log

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable "$SERVICE_NAME"
systemctl restart "$SERVICE_NAME"

echo "Service status:"
systemctl --no-pager --full status "$SERVICE_NAME" | sed -n '1,20p'

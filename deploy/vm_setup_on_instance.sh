#!/usr/bin/env bash
set -euo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Run as root: sudo bash deploy/vm_setup_on_instance.sh"
  exit 1
fi

APP_DIR="${APP_DIR:-/opt/seb-time-checker}"
SERVICE_NAME="seb-alerts"
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"

export DEBIAN_FRONTEND=noninteractive

apt-get update
apt-get install -y python3 python3-venv python3-pip ca-certificates curl

mkdir -p "$APP_DIR/logs"
cd "$APP_DIR"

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
ExecStart=$APP_DIR/.venv/bin/python $APP_DIR/phone_app.py --host 0.0.0.0 --port 8080 --poll-seconds 180 --no-debug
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

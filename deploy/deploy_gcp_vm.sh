#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

PROJECT_ID="${PROJECT_ID:-}"
REGION="${REGION:-us-central1}"
ZONE="${ZONE:-us-central1-a}"
VM_NAME="${VM_NAME:-seb-alerts-vm}"
MACHINE_TYPE="${MACHINE_TYPE:-e2-micro}"
DISK_SIZE_GB="${DISK_SIZE_GB:-30}"
APP_DIR="${APP_DIR:-/opt/seb-time-checker}"
FIREWALL_RULE="${FIREWALL_RULE:-seb-alerts-allow-8080}"

if [[ -z "$PROJECT_ID" ]]; then
  echo "Set PROJECT_ID before running."
  echo "Example: PROJECT_ID=my-gcp-project ./deploy/deploy_gcp_vm.sh"
  exit 1
fi

if ! command -v gcloud >/dev/null 2>&1; then
  echo "gcloud CLI is required. Install from https://cloud.google.com/sdk/docs/install"
  exit 1
fi

echo "Using project=$PROJECT_ID region=$REGION zone=$ZONE vm=$VM_NAME machine=$MACHINE_TYPE"

gcloud config set project "$PROJECT_ID" >/dev/null
gcloud services enable compute.googleapis.com >/dev/null

if ! gcloud compute firewall-rules describe "$FIREWALL_RULE" >/dev/null 2>&1; then
  gcloud compute firewall-rules create "$FIREWALL_RULE" \
    --allow=tcp:8080 \
    --target-tags=seb-alerts \
    --description="Allow SEB alerts app traffic on port 8080"
fi

if ! gcloud compute instances describe "$VM_NAME" --zone "$ZONE" >/dev/null 2>&1; then
  gcloud compute instances create "$VM_NAME" \
    --zone "$ZONE" \
    --machine-type "$MACHINE_TYPE" \
    --image-family debian-12 \
    --image-project debian-cloud \
    --boot-disk-size "${DISK_SIZE_GB}GB" \
    --tags seb-alerts \
    --scopes cloud-platform
fi

ARCHIVE="/tmp/seb-time-checker-deploy-$$.tar.gz"
tar -C "$ROOT_DIR" -czf "$ARCHIVE" \
  --exclude=.git \
  --exclude=.venv \
  --exclude=__pycache__ \
  --exclude=logs \
  --exclude=debug.html \
  --exclude=debug.png \
  --exclude=state.json \
  --exclude=alerts.db \
  --exclude=.public_app.pid \
  --exclude=.public_tunnel.pid \
  --exclude=.public_url \
  .

gcloud compute scp "$ARCHIVE" "$VM_NAME:~/seb-time-checker.tar.gz" --zone "$ZONE"
rm -f "$ARCHIVE"

gcloud compute ssh "$VM_NAME" --zone "$ZONE" --command "
  sudo mkdir -p '$APP_DIR' && \
  sudo tar -xzf ~/seb-time-checker.tar.gz -C '$APP_DIR' && \
  sudo chmod +x '$APP_DIR'/deploy/*.sh && \
  APP_DIR='$APP_DIR' sudo bash '$APP_DIR/deploy/vm_setup_on_instance.sh'
"

EXTERNAL_IP="$(gcloud compute instances describe "$VM_NAME" --zone "$ZONE" --format='get(networkInterfaces[0].accessConfigs[0].natIP)')"

echo
echo "Deployment completed."
echo "App URL: http://$EXTERNAL_IP:8080"
echo "SSH: gcloud compute ssh $VM_NAME --zone $ZONE"
echo "Service logs: sudo journalctl -u seb-alerts -f"

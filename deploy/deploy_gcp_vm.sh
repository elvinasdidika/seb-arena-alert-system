#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

PROJECT_ID="${PROJECT_ID:-}"
REGION="${REGION:-us-central1}"
ZONE="${ZONE:-us-central1-a}"
VM_NAME="${VM_NAME:-seb-alerts-vm}"
MACHINE_TYPE="${MACHINE_TYPE:-e2-micro}"
DISK_SIZE_GB="${DISK_SIZE_GB:-30}"
DISK_TYPE="${DISK_TYPE:-pd-standard}"
APP_DIR="${APP_DIR:-/opt/seb-time-checker}"
FIREWALL_RULE="${FIREWALL_RULE:-seb-alerts-allow-8080}"
LOW_COST_MODE="${LOW_COST_MODE:-1}"
POLL_SECONDS="${POLL_SECONDS:-}"
SYNC_GCP_SECRETS="${SYNC_GCP_SECRETS:-1}"
GCP_SECRET_SMTP_PASSWORD="${GCP_SECRET_SMTP_PASSWORD:-seb-smtp-password}"
GCP_SECRET_RESEND_API_KEY="${GCP_SECRET_RESEND_API_KEY:-seb-resend-api-key}"
GCP_SECRET_SENDGRID_API_KEY="${GCP_SECRET_SENDGRID_API_KEY:-seb-sendgrid-api-key}"
DUCKDNS_DOMAIN="${DUCKDNS_DOMAIN:-}"
DUCKDNS_TOKEN="${DUCKDNS_TOKEN:-}"

if [[ -z "$POLL_SECONDS" ]]; then
  if [[ "$LOW_COST_MODE" == "1" ]]; then
    POLL_SECONDS="300"
  else
    POLL_SECONDS="180"
  fi
fi

if [[ -z "$PROJECT_ID" ]]; then
  echo "Set PROJECT_ID before running."
  echo "Example: PROJECT_ID=my-gcp-project ./deploy/deploy_gcp_vm.sh"
  exit 1
fi

if ! command -v gcloud >/dev/null 2>&1; then
  echo "gcloud CLI is required. Install from https://cloud.google.com/sdk/docs/install"
  exit 1
fi

# Load local .env so deploy can sync email secrets to Secret Manager.
if [[ -f "$ROOT_DIR/.env" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$ROOT_DIR/.env"
  set +a
fi

sync_secret_if_value() {
  local secret_name="$1"
  local secret_value="$2"
  if [[ -z "$secret_value" ]]; then
    return 0
  fi
  if ! gcloud secrets describe "$secret_name" >/dev/null 2>&1; then
    gcloud secrets create "$secret_name" --replication-policy=automatic >/dev/null
  fi
  printf "%s" "$secret_value" | gcloud secrets versions add "$secret_name" --data-file=- >/dev/null
  echo "Synced secret: $secret_name"
}

echo "Using project=$PROJECT_ID region=$REGION zone=$ZONE vm=$VM_NAME machine=$MACHINE_TYPE"

gcloud config set project "$PROJECT_ID" >/dev/null
gcloud services enable compute.googleapis.com >/dev/null

if [[ "$SYNC_GCP_SECRETS" == "1" ]]; then
  gcloud services enable secretmanager.googleapis.com >/dev/null
  PROJECT_NUMBER="$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')"
  COMPUTE_SA="${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"
  gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:$COMPUTE_SA" \
    --role="roles/secretmanager.secretAccessor" >/dev/null

  sync_secret_if_value "$GCP_SECRET_SMTP_PASSWORD" "${SMTP_PASSWORD:-}"
  sync_secret_if_value "$GCP_SECRET_RESEND_API_KEY" "${RESEND_API_KEY:-}"
  sync_secret_if_value "$GCP_SECRET_SENDGRID_API_KEY" "${SENDGRID_API_KEY:-}"
fi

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
    --boot-disk-type "$DISK_TYPE" \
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
  APP_DIR='$APP_DIR' \
  LOW_COST_MODE='$LOW_COST_MODE' \
  POLL_SECONDS='$POLL_SECONDS' \
  GCP_SECRET_SMTP_PASSWORD='$GCP_SECRET_SMTP_PASSWORD' \
  GCP_SECRET_RESEND_API_KEY='$GCP_SECRET_RESEND_API_KEY' \
  GCP_SECRET_SENDGRID_API_KEY='$GCP_SECRET_SENDGRID_API_KEY' \
  DUCKDNS_DOMAIN='$DUCKDNS_DOMAIN' \
  DUCKDNS_TOKEN='$DUCKDNS_TOKEN' \
  sudo bash '$APP_DIR/deploy/vm_setup_on_instance.sh'
"

EXTERNAL_IP="$(gcloud compute instances describe "$VM_NAME" --zone "$ZONE" --format='get(networkInterfaces[0].accessConfigs[0].natIP)')"

echo
echo "Deployment completed."
echo "App URL: http://$EXTERNAL_IP:8080"
echo "SSH: gcloud compute ssh $VM_NAME --zone $ZONE"
echo "Service logs: sudo journalctl -u seb-alerts -f"
echo "Low-cost mode: $LOW_COST_MODE (poll every ${POLL_SECONDS}s)"
if [[ "$SYNC_GCP_SECRETS" == "1" ]]; then
  echo "Secret sync: enabled (Secret Manager)"
else
  echo "Secret sync: disabled"
fi
if [[ -n "$DUCKDNS_DOMAIN" && -n "$DUCKDNS_TOKEN" ]]; then
  echo "DuckDNS: enabled (https://$DUCKDNS_DOMAIN.duckdns.org)"
else
  echo "DuckDNS: disabled (set DUCKDNS_DOMAIN + DUCKDNS_TOKEN)"
fi

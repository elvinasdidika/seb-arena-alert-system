# SEB Court Alerts

Mobile-first app that monitors SEB booking availability and notifies you when a requested interval opens up.

## Features

- Interval alerts in 30-minute slots (`17:00` to `18:00` => `17:00`, `17:30`).
- Local accounts (email + password).
- Optional social login (Google OAuth, Apple Sign in).
- User-isolated alerts (each account sees and manages its own alerts).
- Background polling + manual "Check now".
- Installable PWA for iPhone (Add to Home Screen).
- Email delivery via:
  - `RESEND_API_KEY` + `RESEND_FROM` (recommended for hosted deployments)
  - `SENDGRID_API_KEY` + `SENDGRID_FROM` (Google Cloud Marketplace-friendly)
  - SMTP (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM`)

## Setup

1. Install dependencies:

```bash
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium
```

2. Configure `.env`:

```env
# Required
BOOKING_URL=...

# Optional: app URL used by OAuth callbacks and secure cookies
APP_BASE_URL=http://127.0.0.1:8080

# Optional: Resend (recommended on cloud hosts)
RESEND_API_KEY=re_...
RESEND_FROM=SEB Court Alerts <alerts@yourdomain.com>
RESEND_REPLY_TO=you@example.com

# Optional: SendGrid API (can be provisioned via Google Cloud Marketplace)
SENDGRID_API_KEY=SG...
SENDGRID_FROM=alerts@yourdomain.com
SENDGRID_REPLY_TO=you@example.com

# Optional: DuckDNS free domain
DUCKDNS_DOMAIN=your-subdomain
DUCKDNS_TOKEN=your-duckdns-token

# Optional: SMTP fallback
SMTP_HOST=smtp.yourprovider.com
SMTP_PORT=587
SMTP_USERNAME=your_user
SMTP_PASSWORD=
SMTP_FROM=your@email.com

# Optional: Google OAuth
GOOGLE_CLIENT_ID=...
GOOGLE_CLIENT_SECRET=...

# Optional: Apple Sign In
APPLE_CLIENT_ID=...
APPLE_CLIENT_SECRET=...
```

## Run

```bash
.venv/bin/python phone_app.py --host 0.0.0.0 --port 8080 --poll-seconds 180 --no-debug
```

Manual-only mode (no background polling):

```bash
.venv/bin/python phone_app.py --host 0.0.0.0 --port 8080 --disable-background-checks --no-debug
```

## iPhone install

1. Open the app URL in Safari.
2. Tap Share.
3. Tap **Add to Home Screen**.

## Recommended cloud hosting (Google Always Free VM)

This option keeps the app running when your Mac is off.

1. Install and authenticate gcloud:

```bash
gcloud auth login
gcloud auth application-default login
```

2. Set your `.env` locally first (`BOOKING_URL`, email provider keys, optional OAuth keys).

3. Deploy:

```bash
PROJECT_ID=your-gcp-project ./deploy/deploy_gcp_vm.sh
```

Low-cost defaults already enabled in the deploy script:

- `MACHINE_TYPE=e2-micro`
- `DISK_TYPE=pd-standard`
- `DISK_SIZE_GB=30` (within Compute Engine free-tier disk allowance)
- `LOW_COST_MODE=1` (polling every 300 seconds by default)

Optional explicit command:

```bash
PROJECT_ID=your-gcp-project LOW_COST_MODE=1 POLL_SECONDS=300 ./deploy/deploy_gcp_vm.sh
```

4. Open the printed URL:

```text
http://<VM_EXTERNAL_IP>:8080
```

5. For updates, run the same deploy command again.

Email on Google Cloud (Secret Manager):

- Deployment auto-syncs these local `.env` values into Secret Manager when present:
  - `SMTP_PASSWORD` -> `seb-smtp-password`
  - `RESEND_API_KEY` -> `seb-resend-api-key`
  - `SENDGRID_API_KEY` -> `seb-sendgrid-api-key`
- VM startup loads these secrets into runtime environment automatically.
- You can override secret names:

```bash
PROJECT_ID=your-gcp-project \
GCP_SECRET_SMTP_PASSWORD=my-smtp-password-secret \
GCP_SECRET_SENDGRID_API_KEY=my-sendgrid-key-secret \
./deploy/deploy_gcp_vm.sh
```

If `SMTP_PASSWORD` is empty in your local `.env`, set it directly in Secret Manager:

```bash
printf '%s' 'your-gmail-app-password' | gcloud secrets versions add seb-smtp-password --data-file=-
PROJECT_ID=your-gcp-project ./deploy/deploy_gcp_vm.sh
```

Free domain (DuckDNS):

```bash
PROJECT_ID=your-gcp-project DUCKDNS_DOMAIN=your-subdomain DUCKDNS_TOKEN=your-duckdns-token ./deploy/deploy_gcp_vm.sh
```

Useful commands:

```bash
gcloud compute ssh seb-alerts-vm --zone us-central1-a
sudo systemctl status seb-alerts
sudo journalctl -u seb-alerts -f
```

Notes:
- Always Free eligibility depends on region/machine constraints.
- A billing account is still required by Google Cloud.
- Public IPv4 addresses are billed separately on GCP; keeping a public VM URL can still incur small monthly cost.
- For hosted deployments, prefer API-based providers (`RESEND_*` or `SENDGRID_*`) over raw SMTP.

## Alternative cloud deploy (Render)

This repo also includes `render.yaml` + `Dockerfile` if you prefer Render.

## OAuth callback URLs

Set these in provider consoles:

- Google callback: `https://<your-domain>/auth/google/callback`
- Apple callback: `https://<your-domain>/auth/apple/callback`

`APP_BASE_URL` must match the deployed HTTPS origin.

## API (authenticated)

- `GET /api/status`
- `GET /api/alerts`
- `POST /api/alerts` with JSON: `{ "request": "I want a court on Friday from 17:00 to 18:00" }`
- `POST /api/check-once`

API POST endpoints require:

- logged-in session cookie
- valid `csrf_token` in body

## CLI

Create alert:

```bash
.venv/bin/python alert_engine.py add --request "I want a court on Friday from 17:00 to 18:00" --destination you@example.com
```

List alerts:

```bash
.venv/bin/python alert_engine.py list --all
```

Run one cycle:

```bash
.venv/bin/python alert_engine.py check-once --no-debug
```

Run continuous polling:

```bash
.venv/bin/python alert_engine.py run --poll-seconds 180 --no-debug
```

## Tests

```bash
.venv/bin/python -m unittest -v tests/test_alert_engine.py
```

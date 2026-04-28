#!/usr/bin/env bash
# =============================================================================
# Cloud Scheduler setup for the auto-trading trigger endpoint.
#
# This script creates (or updates) the Cloud Scheduler job that periodically
# calls POST /api/v1/auto-trading/run on the trading-backend Cloud Run service.
# It also provisions the SCHEDULER_SECRET in Secret Manager and ensures the
# Cloud Scheduler service account has the necessary IAM roles.
#
# Prerequisites
# -------------
# - gcloud CLI authenticated with a principal that has:
#     roles/cloudscheduler.admin
#     roles/secretmanager.admin
#     roles/iam.serviceAccountAdmin
#     roles/run.invoker  (on the backend service)
# - The trading-backend Cloud Run service must already be deployed.
#
# Usage
# -----
#   export PROJECT_ID=your-gcp-project-id
#   export REGION=us-central1
#   export BACKEND_URL=https://trading-backend-<hash>-uc.a.run.app
#   bash infra/cloud-scheduler.sh
#
# All values below can be overridden via environment variables before running.
# =============================================================================

set -euo pipefail

# ---------------------------------------------------------------------------
# Required configuration — override via env before running
# ---------------------------------------------------------------------------
PROJECT_ID="${PROJECT_ID:?ERROR: PROJECT_ID must be set}"
REGION="${REGION:-us-central1}"
BACKEND_URL="${BACKEND_URL:?ERROR: BACKEND_URL must be set (e.g. https://trading-backend-xxx-uc.a.run.app)}"

# Cloud Scheduler job settings
JOB_NAME="${SCHEDULER_JOB_NAME:-auto-trading-trigger}"
# Default: every 5 minutes during market hours Mon–Fri (09:30–16:00 ET / 14:30–21:00 UTC).
# Adjust as needed; Cloud Scheduler uses UTC.
CRON_SCHEDULE="${CRON_SCHEDULE:-*/5 14-20 * * 1-5}"
SCHEDULER_TIMEZONE="${SCHEDULER_TIMEZONE:-UTC}"

# Secret Manager secret name for the shared Bearer token
SECRET_NAME="${SECRET_NAME:-trading-scheduler-secret}"

# Service account used by Cloud Scheduler to authenticate HTTP requests
SA_NAME="${SA_NAME:-trading-scheduler-sa}"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

AUTO_TRADE_ENDPOINT="${BACKEND_URL}/api/v1/auto-trading/run"

# ---------------------------------------------------------------------------
# Step 1: Create the Cloud Scheduler service account (idempotent)
# ---------------------------------------------------------------------------
echo "==> Ensuring service account ${SA_EMAIL} exists..."
if ! gcloud iam service-accounts describe "${SA_EMAIL}" \
       --project="${PROJECT_ID}" &>/dev/null; then
  gcloud iam service-accounts create "${SA_NAME}" \
    --display-name="Trading Platform Cloud Scheduler" \
    --project="${PROJECT_ID}"
  echo "    Created service account ${SA_EMAIL}."
else
  echo "    Service account already exists."
fi

# ---------------------------------------------------------------------------
# Step 2: Grant the service account permission to invoke the Cloud Run service
# ---------------------------------------------------------------------------
echo "==> Granting roles/run.invoker to ${SA_EMAIL} on service trading-backend..."
gcloud run services add-iam-policy-binding trading-backend \
  --region="${REGION}" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/run.invoker" \
  --project="${PROJECT_ID}"

# ---------------------------------------------------------------------------
# Step 3: Create the SCHEDULER_SECRET in Secret Manager (if it does not exist)
#
# A cryptographically random 48-byte token is generated and stored.
# The same value must be set as the SCHEDULER_SECRET env var on the
# Cloud Run backend service (injected via --set-secrets in cloudbuild.yaml).
# ---------------------------------------------------------------------------
echo "==> Ensuring secret ${SECRET_NAME} exists in Secret Manager..."
if ! gcloud secrets describe "${SECRET_NAME}" \
       --project="${PROJECT_ID}" &>/dev/null; then
  # Generate a URL-safe random token and store it.
  TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
  printf '%s' "${TOKEN}" | gcloud secrets create "${SECRET_NAME}" \
    --data-file=- \
    --replication-policy="automatic" \
    --project="${PROJECT_ID}"
  echo "    Secret created. Value stored in Secret Manager — never printed here."
else
  echo "    Secret already exists. To rotate: gcloud secrets versions add ${SECRET_NAME} --data-file=-"
fi

# Allow the Cloud Run backend service account to read this secret.
# Replace BACKEND_SA with the service account used by the backend Cloud Run service.
BACKEND_SA="${BACKEND_SA:-}"
if [[ -n "${BACKEND_SA}" ]]; then
  echo "==> Granting Secret Manager accessor role to backend SA ${BACKEND_SA}..."
  gcloud secrets add-iam-policy-binding "${SECRET_NAME}" \
    --member="serviceAccount:${BACKEND_SA}" \
    --role="roles/secretmanager.secretAccessor" \
    --project="${PROJECT_ID}"
fi

# ---------------------------------------------------------------------------
# Step 4: Create or update the Cloud Scheduler job
#
# Authentication strategy (two layers):
#
#   Layer 1 — Cloud Run IAM:
#     --oidc-service-account-email instructs Cloud Scheduler to attach a
#     Google-signed OIDC token as the "Authorization: Bearer <oidc_token>"
#     header.  Cloud Run validates this token before the request reaches the
#     application, enforcing that only the scheduler service account can call
#     the endpoint.
#
#   Layer 2 — Application-level shared secret:
#     The backend validates "X-Scheduler-Secret: <token>" against the
#     SCHEDULER_SECRET env var (sourced from Secret Manager).  A distinct
#     header name is used deliberately so this token never collides with the
#     OIDC "Authorization" header managed by Cloud Scheduler.
# ---------------------------------------------------------------------------
echo "==> Creating / updating Cloud Scheduler job ${JOB_NAME}..."

# Read the current secret value to embed in the X-Scheduler-Secret header.
SCHEDULER_TOKEN="$(gcloud secrets versions access latest \
  --secret="${SECRET_NAME}" \
  --project="${PROJECT_ID}")"

# Attempt to update an existing job; create if it does not exist.
if gcloud scheduler jobs describe "${JOB_NAME}" \
     --location="${REGION}" \
     --project="${PROJECT_ID}" &>/dev/null; then
  gcloud scheduler jobs update http "${JOB_NAME}" \
    --location="${REGION}" \
    --schedule="${CRON_SCHEDULE}" \
    --time-zone="${SCHEDULER_TIMEZONE}" \
    --uri="${AUTO_TRADE_ENDPOINT}" \
    --http-method=POST \
    --headers="Content-Type=application/json,X-Scheduler-Secret=${SCHEDULER_TOKEN}" \
    --message-body='{}' \
    --oidc-service-account-email="${SA_EMAIL}" \
    --oidc-token-audience="${BACKEND_URL}" \
    --attempt-deadline=540s \
    --project="${PROJECT_ID}"
  echo "    Scheduler job updated."
else
  gcloud scheduler jobs create http "${JOB_NAME}" \
    --location="${REGION}" \
    --schedule="${CRON_SCHEDULE}" \
    --time-zone="${SCHEDULER_TIMEZONE}" \
    --uri="${AUTO_TRADE_ENDPOINT}" \
    --http-method=POST \
    --headers="Content-Type=application/json,X-Scheduler-Secret=${SCHEDULER_TOKEN}" \
    --message-body='{}' \
    --oidc-service-account-email="${SA_EMAIL}" \
    --oidc-token-audience="${BACKEND_URL}" \
    --attempt-deadline=540s \
    --project="${PROJECT_ID}"
  echo "    Scheduler job created."
fi

# ---------------------------------------------------------------------------
# Step 5: Verify
# ---------------------------------------------------------------------------
echo ""
echo "==> Current scheduler job configuration:"
gcloud scheduler jobs describe "${JOB_NAME}" \
  --location="${REGION}" \
  --project="${PROJECT_ID}"

echo ""
echo "==> Setup complete."
echo "    Next steps:"
echo "    1. Ensure SCHEDULER_SECRET env var is set on the Cloud Run backend service:"
echo "       gcloud run services update trading-backend \\"
echo "         --update-secrets=SCHEDULER_SECRET=${SECRET_NAME}:latest \\"
echo "         --region=${REGION} --project=${PROJECT_ID}"
echo "    2. Test the scheduler job manually:"
echo "       gcloud scheduler jobs run ${JOB_NAME} --location=${REGION} --project=${PROJECT_ID}"
echo "    3. Monitor logs:"
echo "       gcloud logging read 'resource.type=cloud_run_revision AND resource.labels.service_name=trading-backend' \\"
echo "         --limit=50 --project=${PROJECT_ID}"

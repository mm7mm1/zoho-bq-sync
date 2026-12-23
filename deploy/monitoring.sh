#!/usr/bin/env bash
# Log-based metrics for alerting. Attach alert policies to them in Cloud Monitoring
# (UI or `gcloud alpha monitoring policies create --policy-from-file`).
# Usage (after: set -a; source .env; set +a): bash deploy/monitoring.sh
set -euo pipefail
source "$(dirname "$0")/env.sh"

BASE='resource.type="cloud_run_job" AND resource.labels.job_name="'"$JOB_NAME"'"'

# Describe first, so that a create or update that fails (no permission, API disabled) stops the
# script instead of passing for "already exists", and a re-run applies a changed filter.
create_or_update() {
  local name="$1" description="$2" filter="$3" verb
  if gcloud logging metrics describe "$name" --project "$PROJECT_ID" >/dev/null 2>&1; then
    verb=update
  else
    verb=create
  fi
  gcloud logging metrics "$verb" "$name" --project "$PROJECT_ID" \
    --description="$description" --log-filter="${BASE} AND ${filter}"
}

create_or_update zoho_bq_sync_module_failures \
  "Modules that failed to sync (data and checkpoint untouched)" \
  'jsonPayload.event="module_sync_failed"'

create_or_update zoho_bq_sync_reconciliation_mismatch \
  "Row-count reconciliation mismatches" \
  'jsonPayload.event="reconciliation_mismatch"'

create_or_update zoho_bq_sync_schema_changes \
  "Columns added automatically (informational)" \
  'jsonPayload.event="schema_evolved"'

create_or_update zoho_bq_sync_rate_limited \
  "Zoho 429 retries (approaching concurrency or credit limits)" \
  'jsonPayload.event="zoho_retry" AND jsonPayload.reason:"429"'

echo "Also alert on metric run.googleapis.com/job/completed_execution_count with result=\"failed\"."

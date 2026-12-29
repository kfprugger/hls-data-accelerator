#!/usr/bin/env bash
# 06-run-and-gate.sh
# Run batch and stream-to-Gold gates on demand. Leave the stream schedule paused.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BUNDLE_DIR="$(dirname "$SCRIPT_DIR")/bundle"
ROOT_DIR="$(dirname "$SCRIPT_DIR")"
: "${ENVIRONMENT:?}" "${EVENTHUB_NAMESPACE:?}"
NAMESPACE="${DATABRICKS_NAMESPACE:-${STORAGE_ACCOUNT_NAME:-$ENVIRONMENT}}"
[[ "$NAMESPACE" =~ ^[a-z][a-z0-9_]{0,120}$ ]] || { echo "FAIL: DATABRICKS_NAMESPACE must be a lowercase SQL identifier" >&2; exit 1; }
CATALOG="hls_${NAMESPACE}"
WAREHOUSE_ID="${WAREHOUSE_ID:-}"
if [[ -z "$WAREHOUSE_ID" && -f "$ROOT_DIR/.state/warehouse-${ENVIRONMENT}.json" ]]; then
  WAREHOUSE_ID="$(jq -r '.warehouse_id // empty' "$ROOT_DIR/.state/warehouse-${ENVIRONMENT}.json")"
fi
[[ -n "$WAREHOUSE_ID" ]] || { echo "FAIL: no serverless warehouse id found" >&2; exit 1; }

common_vars=(
  --var "catalog=${CATALOG}"
  --var "eventhub_namespace=${EVENTHUB_NAMESPACE}"
  --var "telemetry_hub=${TELEMETRY_HUB:-telemetry-stream}"
  --var "claims_hub=${CLAIMS_HUB:-claim-stream}"
  --var "telemetry_consumer_group=${TELEMETRY_CONSUMER_GROUP:-hls-dbx-telemetry}"
  --var "claims_consumer_group=${CLAIMS_CONSUMER_GROUP:-hls-dbx-claims}"
  --var "eventhub_secret_scope=${EVENTHUB_SECRET_SCOPE:-hls-eventhubs}"
  --var "eventhub_secret_key=${EVENTHUB_SECRET_KEY:-listen-key}"
  --var "fhir_export_volume=/Volumes/${CATALOG}/bronze/fhir_export"
  --var "dicom_volume=/Volumes/${CATALOG}/bronze/dicom_source"
  --var "state_volume=/Volumes/${CATALOG}/meta/ingestion_state"
  --var "workload_principal=${WORKLOAD_PRINCIPAL:-}"
  --var "alert_email=${ALERT_EMAIL:-}"
  --var "warehouse_id=${WAREHOUSE_ID}"
)

cd "$BUNDLE_DIR"

echo "== Batch medallion =="
databricks bundle run -t "$ENVIRONMENT" "${common_vars[@]}" hls_batch_medallion

echo
echo "== On-demand stream-to-Gold workflow =="
stream_log="$(mktemp)"
trap 'rm -f "$stream_log"' EXIT
if ! databricks bundle run -t "$ENVIRONMENT" "${common_vars[@]}" hls_stream_freshness_gate 2>&1 | tee "$stream_log"; then
  if grep -q 'no Bronze events ingested' "$stream_log" &&
     ! grep -Eq 'newest Bronze event|Bronze has rows but Silver is empty|deduplication failed' "$stream_log"; then
    echo "The first triggered run established latest-offset checkpoints before new events arrived."
    echo "Waiting 30 seconds for the dedicated consumer groups, then retrying once..."
    sleep 30
    databricks bundle run -t "$ENVIRONMENT" "${common_vars[@]}" hls_stream_freshness_gate
  else
    exit 1
  fi
fi
echo
echo "== Genie spaces =="
# A fresh workspace can only create Genie spaces after their Gold and Silver tables exist.
deploy_flags=()
[[ "${HLS_NONINTERACTIVE:-0}" != "1" ]] || deploy_flags+=(--auto-approve)
databricks bundle deploy -t "$ENVIRONMENT" "${common_vars[@]}" "${deploy_flags[@]}"


echo
echo "All pipelines ran and every gate passed."
echo "A green pipeline alone is not completion. Run scripts/07-validate-deployment.py next."

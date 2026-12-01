#!/usr/bin/env bash
set -euo pipefail
umask 077
if [[ "${HLS_HOSTED:-0}" == 1 ]]; then
  : "${HLS_GATEWAY_KEY:?Hosted sandbox requires its gateway key}"
  : "${HLS_SANDBOX_USER_OID:?Hosted sandbox requires its portal object ID}"
  : "${HLS_SANDBOX_USER_TID:?Hosted sandbox requires its portal tenant ID}"
fi
mkdir -p "${HLS_DATA_DIR:-/data}" "${AZURE_CONFIG_DIR}" "${HOME}/.Azure"
# Configure this ephemeral CLI profile before any noninteractive phase invokes an extension.
az config set extension.use_dynamic_install=yes_without_prompt --only-show-errors
export HLS_STATE_DIR="${HLS_DATA_DIR:-/data}/state-tracking"
mkdir -p "$HLS_STATE_DIR"
# Operator hotfix tars apply only from this sandbox's own HLS_DATA_DIR and only when their
# .hls-hotfix-commit marker equals HLS_IMAGE_COMMIT; an unpack failure stops the sandbox.
/app/hls-data-accelerator/orchestrator/.venv/bin/python /app/hls-data-accelerator/orchestrator/shared/hotfix.py
# Same backend launch used by Start-WebUI.ps1; exec preserves SIGTERM delivery.
# HOME (Azure credentials) is container-local. HLS_DATA_DIR is this sandbox's own share folder;
# HLS_SHARED_DATA_DIR is the whole share, mounted read-only.
exec /app/hls-data-accelerator/orchestrator/.venv/bin/python /app/hls-data-accelerator/orchestrator/local_server.py

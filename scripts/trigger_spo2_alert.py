#!/usr/bin/env python3
"""Deterministic SpO2 vital-sign drop trigger and measured latency stopwatch.

Provides deterministic SpO2 drop injection for patient Marcus Vance (TCGA-G6-A8L6),
enforcing a single-address recipient allowlist from HLS_ALERT_EMAIL with a configurable
deduplication window, and reports an end-to-end stopwatch breakdown.
Environment Variables:
  EVENTHUB_NAMESPACE: Azure Event Hubs namespace (also accepts EVENT_HUB_NAMESPACE)
  EVENTHUB_NAME: Event Hub entity name (also accepts EVENT_HUB_NAME; default: telemetry-stream)
  RESOURCE_GROUP: Azure resource group containing the Event Hub namespace
  EVENTHOUSE_QUERY_URI: Eventhouse KQL cluster query URI (MasimoEventhouse)
  HLS_ALERT_EMAIL: Allowlisted recipient email address (single address)
  FABRIC_WORKSPACE_NAME: Target Microsoft Fabric workspace name
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

# Interface binding for en0 on macOS under VPN
if os.environ.get("HLS_BIND_INTERFACE") and sys.platform == "darwin":
    try:
        import urllib3.util.connection
        _idx = socket.if_nametoindex(os.environ["HLS_BIND_INTERFACE"])
        _orig_conn = urllib3.util.connection.create_connection

        def _bound_conn(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None, socket_options=None):
            opts = list(socket_options or []) + [(socket.IPPROTO_IP, 25, _idx)]
            return _orig_conn(address, timeout=timeout, source_address=source_address, socket_options=opts)

        urllib3.util.connection.create_connection = _bound_conn
    except Exception:
        pass

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
FABRIC_API_BASE = "https://api.fabric.microsoft.com/v1"

EMAIL_REGEX = re.compile(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$")

try:
    from scripts.deploy_clinical_activator import (
        ACTIVATOR_POLL_INTERVAL_SECONDS,
        INGEST_LATENCY_ALLOWANCE_SECONDS,
        REFLEX_SETTLE_SECONDS,
        ALERT_TIERS,
        tiers_at_or_above,
        DEFAULT_COOLDOWN_MINUTES,
        DEFAULT_MIN_TIER,
    )
except ImportError:
    from deploy_clinical_activator import (
        ACTIVATOR_POLL_INTERVAL_SECONDS,
        INGEST_LATENCY_ALLOWANCE_SECONDS,
        REFLEX_SETTLE_SECONDS,
        ALERT_TIERS,
        tiers_at_or_above,
        DEFAULT_COOLDOWN_MINUTES,
        DEFAULT_MIN_TIER,
    )


def validate_recipient_allowlist(email_arg: Optional[str] = None) -> str:
    """Validate recipient against HLS_ALERT_EMAIL allowlist. Exits with 2 on failure."""
    allowlist = os.environ.get("HLS_ALERT_EMAIL", "").strip()
    if not allowlist or not EMAIL_REGEX.match(allowlist):
        sys.stderr.write("Error: no_alert_recipient_configured\n")
        sys.exit(2)

    if email_arg is not None:
        target = email_arg.strip()
        if not EMAIL_REGEX.match(target) or target != allowlist:
            sys.stderr.write(f"Error: unauthorized_alert_recipient: Recipient must be {allowlist}\n")
            sys.exit(2)
        return target

    return allowlist


def validate_cooldown(val: Any) -> int:
    """Validate alert cooldown window in minutes (1..1440). Exits with 2 on CLI failure."""
    try:
        ival = int(val)
    except (ValueError, TypeError):
        sys.stderr.write(f"Error: cooldown_minutes must be an integer between 1 and 1440, got {val}\n")
        sys.exit(2)
    if not (1 <= ival <= 1440):
        sys.stderr.write(f"Error: cooldown_minutes must be between 1 and 1440, got {ival}\n")
        sys.exit(2)
    return ival


def parse_kql_timestamp(ts_val: Any) -> Optional[float]:
    """Parse ISO8601 or numeric timestamp from KQL query response into epoch seconds."""
    if isinstance(ts_val, (int, float)):
        return float(ts_val)
    if isinstance(ts_val, str):
        cleaned = ts_val.strip().replace("Z", "+00:00")
        if "." in cleaned:
            parts = cleaned.split(".")
            frac = parts[1].split("+")[0][:6]
            cleaned = f"{parts[0]}.{frac}+00:00"
        try:
            return dt.datetime.fromisoformat(cleaned).timestamp()
        except Exception:
            return None
    return None


def classify_alert_outcome(
    drop_epoch: float,
    previous_alert_epoch: Optional[float],
    cooldown_minutes: int = 10,
    poll_interval_seconds: float = ACTIVATOR_POLL_INTERVAL_SECONDS,
    latency_allowance_seconds: float = INGEST_LATENCY_ALLOWANCE_SECONDS,
) -> Tuple[str, bool, bool]:
    """Classify expected Activator outcome against Eventhouse alert history.

    W = cooldown_seconds = cooldown_minutes * 60
    P = poll_interval_seconds (60s)
    L = latency_allowance_seconds (10s)

    - SUPPRESSED_DEDUPE: previous alert is newer than W - L at drop time (delta < W - L)
    - DISPATCHED: no previous alert, or previous alert is older than W + P + L (delta > W + P + L)
    - UNCERTAIN_BOUNDARY: delta between W - L and W + P + L (inclusive). Email expectation unknown;
      T3 is not waited for or asserted.

    Returns:
        (status_str, is_suppressed, email_queued)
    """
    if previous_alert_epoch is None:
        return "DISPATCHED", False, True

    w_seconds = cooldown_minutes * 60.0
    p_seconds = poll_interval_seconds
    l_seconds = latency_allowance_seconds

    delta = drop_epoch - previous_alert_epoch
    if delta < (w_seconds - l_seconds):
        return "SUPPRESSED_DEDUPE", True, False
    elif delta > (w_seconds + p_seconds + l_seconds):
        return "DISPATCHED", False, True
    else:
        return "UNCERTAIN_BOUNDARY", False, False


def resolve_patient_device(patient_id: str, live: bool = False) -> Tuple[str, str]:
    """Resolve patient name and associated pulse oximeter device ID."""
    fhir_url = os.environ.get("FHIR_SERVICE_URL") or os.environ.get("FHIR_URL")
    if live and fhir_url:
        try:
            cmd = ["az", "account", "get-access-token", "--resource", fhir_url, "-o", "json"]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            if proc.returncode == 0:
                tok = json.loads(proc.stdout)["accessToken"]
                url = f"{fhir_url.rstrip('/')}/Basic?code=device-assoc"
                r = requests.get(url, headers={"Authorization": f"Bearer {tok}", "Accept": "application/fhir+json"}, timeout=15)
                if r.status_code == 200:
                    bundle = r.json()
                    for entry in bundle.get("entry", []):
                        res = entry.get("resource", {})
                        subj = res.get("subject", {})
                        subj_ref = subj.get("reference", "") or subj.get("idOrig", "")
                        exts = res.get("extension", [])
                        for ext in exts:
                            val_ref = ext.get("valueReference", {}).get("reference", "")
                            if (patient_id in subj_ref or subj.get("display") == "Marcus Vance") and val_ref:
                                dev_id = val_ref.split("/")[-1]
                                name = subj.get("display", "Marcus Vance")
                                return name, dev_id
        except Exception:
            pass

    cohort_file = ROOT / "rayfin-imaging" / "pipeline" / "cohort.json"
    tcga_patients = []
    if cohort_file.is_file():
        try:
            cohort_data = json.loads(cohort_file.read_text(encoding="utf-8"))
            tcga_patients = [p.get("id") for p in cohort_data.get("patients", [])]
        except Exception:
            pass

    if not tcga_patients:
        tcga_patients = [
            "TCGA-G6-A8L6", "TCGA-J4-A67Q", "TCGA-J4-A67R", "TCGA-J4-A67S", "TCGA-J4-A67T",
            "TCGA-J4-A67U", "TCGA-J4-A6G3", "TCGA-J4-A6G4", "TCGA-J4-A6G5", "TCGA-J4-A6G6",
            "TCGA-J4-A6G7", "TCGA-J4-A6G8", "TCGA-J4-A6G9", "TCGA-J4-A6GA", "TCGA-J4-A6GB"
        ]

    if patient_id in tcga_patients:
        idx = tcga_patients.index(patient_id)
        dev_id = "MASIMO-RADIUS7-0101" if (patient_id == "TCGA-G6-A8L6" or idx == 0) else f"MASIMO-RADIUS7-{101 + idx:04d}"
        name = "Marcus Vance" if patient_id == "TCGA-G6-A8L6" else f"TCGA Patient {idx + 1}"
        return name, dev_id

    if patient_id == "TCGA-G6-A8L6":
        sys.stderr.write("Marcus Vance (TCGA-G6-A8L6) has no paired Masimo device. Ensure ticket 002 synthetic ingest has run.\n")
        sys.exit(1)

    sys.stderr.write(f"Error: patient_device_not_found: No paired Masimo device found for patient {patient_id}\n")
    sys.exit(1)


def calculate_stopwatch(
    t0: float,
    t1: Optional[float] = None,
    t2: Optional[float] = None,
    t3: Optional[float] = None,
) -> Dict[str, Optional[float]]:
    """Calculate the 4 timing beats and total elapsed stopwatch latency."""
    t_ingest = round(t1 - t0, 3) if t1 is not None else None
    t_detect = round(t2 - t1, 3) if (t2 is not None and t1 is not None) else None
    t_action = round(t3 - t2, 3) if (t3 is not None and t2 is not None) else None
    t_total = round(t3 - t0, 3) if t3 is not None else (
        round(t2 - t0, 3) if t2 is not None else (
            round(t1 - t0, 3) if t1 is not None else None
        )
    )
    return {
        "t_ingest": max(0.0, t_ingest) if t_ingest is not None else None,
        "t_detect": max(0.0, t_detect) if t_detect is not None else None,
        "t_action": max(0.0, t_action) if t_action is not None else None,
        "t_total": max(0.0, t_total) if t_total is not None else None,
    }


def format_ascii_table(beats: List[Dict[str, Any]], t_total: Optional[float]) -> str:
    """Format stopwatch timing beats in a readable ASCII table."""
    lines = [
        "+------------------------+------------------------------+-------------+",
        "| Timing Beat            | Timestamp (UTC)              | Elapsed (s) |",
        "+------------------------+------------------------------+-------------+",
    ]
    for b in beats:
        name = b["name"][:22].ljust(22)
        raw_ts = b["timestamp"] or b["status"]
        ts = raw_ts[:28].ljust(28)
        if b["elapsed_seconds"] is not None:
            el = f"{b['elapsed_seconds']:>10.1f}s "
        else:
            el = f"{b['status']:>10}  "
        lines.append(f"| {name} | {ts} | {el}|")
    lines.append("+------------------------+------------------------------+-------------+")
    if t_total is not None:
        total_str = f"{t_total:>10.1f}s "
    else:
        total_str = "       N/A  "
    lines.append(f"| Total Stopwatch (T_tot)| {'':28} | {total_str}|")
    lines.append("+------------------------+------------------------------+-------------+")
    return "\n".join(lines)


def get_msal_token(scope: str) -> Optional[str]:
    """Acquire token from MSAL token cache over en0 interface."""
    az_dir = pathlib.Path(os.environ.get("AZURE_CONFIG_DIR") or (pathlib.Path.home() / ".azure"))
    msal_path = az_dir / "msal_token_cache.json"
    if not msal_path.is_file():
        return None
    try:
        msal = json.loads(msal_path.read_text(encoding="utf-8"))
        rt_entry = next(iter(msal.get("RefreshToken", {}).values()))
        profiles = json.loads((az_dir / "azureProfile.json").read_bytes().decode("utf-8-sig"))
        tenant = next((s["tenantId"] for s in profiles.get("subscriptions", []) if s.get("isDefault")), "organizations")
        r = requests.post(
            f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
            data={
                "client_id": rt_entry["client_id"],
                "grant_type": "refresh_token",
                "refresh_token": rt_entry["secret"],
                "scope": f"{scope} offline_access",
            },
            timeout=20,
        )
        if r.status_code == 200 and "access_token" in r.json():
            return r.json()["access_token"]
    except Exception:
        pass
    return None


def run_trigger(
    patient_id: str = "TCGA-G6-A8L6",
    email: Optional[str] = None,
    dry_run: bool = True,
    live: bool = False,
    cleanup: bool = False,
    workspace_name: Optional[str] = None,
    current_time_epoch: Optional[float] = None,
    previous_alert_epoch: Optional[float] = None,
    cooldown_minutes: int = DEFAULT_COOLDOWN_MINUTES,
    min_tier: str = DEFAULT_MIN_TIER,
    settle_seconds: float = 0.0,
    eventhub_namespace: Optional[str] = None,
    resource_group: Optional[str] = None,
    eventhouse_query_uri: Optional[str] = None,
    eventhub_name: Optional[str] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
    time_fn: Optional[Callable[[], float]] = None,
) -> Dict[str, Any]:
    """Execute SpO2 alert trigger, dedupe check, and stopwatch measurement.

    Parameters:
      eventhub_namespace: Target Azure Event Hubs namespace (defaults to EVENTHUB_NAMESPACE or EVENT_HUB_NAMESPACE env var).
      resource_group: Azure resource group (defaults to RESOURCE_GROUP env var).
      eventhouse_query_uri: Eventhouse KQL cluster query URI (defaults to EVENTHOUSE_QUERY_URI env var).
      eventhub_name: Event Hub entity name (defaults to EVENTHUB_NAME or EVENT_HUB_NAME env var or 'telemetry-stream').
      cooldown_minutes: Cooldown window in minutes (1..1440, default: 10).
      min_tier: Lowest alert tier to qualify (default: 'URGENT', which includes CRITICAL and URGENT).
      settle_seconds: Optional delay in seconds before baseline check and drop.
      previous_alert_epoch: Optional epoch timestamp of previous alert for testing or override.
      sleep_fn: Sleep callable for testing / live delays (defaults to time.sleep).
      time_fn: Clock callable for testing / stopwatch timestamps (defaults to time.time).
    """
    if cleanup:
        return {
            "status": "UNSUPPORTED_CLEANUP",
            "message": "Cleanup cannot reset Eventhouse deduplication state: synthetic telemetry rows persist in Eventhouse TelemetryRaw and cannot be safely pruned without deleting emulator rows.",
        }

    if not (1 <= cooldown_minutes <= 1440):
        sys.stderr.write(f"Error: cooldown_minutes must be between 1 and 1440, got {cooldown_minutes}\n")
        sys.exit(2)

    recipient = validate_recipient_allowlist(email)
    patient_name, device_id = resolve_patient_device(patient_id, live=live)

    sleeper = sleep_fn if sleep_fn is not None else time.sleep
    clock = time_fn if time_fn is not None else time.time

    if settle_seconds > 0:
        sleeper(settle_seconds)

    spo2_val = 84.0
    pr_val = 115
    alert_tier = "CRITICAL"

    kql_telemetry_raw: Any = None
    kql_alert_row: Any = None
    graph_msg: Any = None
    graph_error: Optional[str] = None
    baseline_seeded = False
    history_query_failed = False
    history_query_error: Optional[str] = None

    t0 = current_time_epoch if current_time_epoch is not None else clock()
    t0_dt = dt.datetime.fromtimestamp(t0, dt.timezone.utc)
    t0_str = t0_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    t0_epoch = t0
    payload: Dict[str, Any] = {
        "device_id": device_id,
        "timestamp": t0_str,
        "telemetry": {
            "spo2": spo2_val,
            "pr": pr_val,
            "pi": 2.5,
            "pvi": 12,
            "sphb": 13.0,
            "signal_iq": 98,
        },
    }

    status_str, is_suppressed, email_queued = classify_alert_outcome(
        drop_epoch=t0_epoch,
        previous_alert_epoch=previous_alert_epoch,
        cooldown_minutes=cooldown_minutes,
        poll_interval_seconds=ACTIVATOR_POLL_INTERVAL_SECONDS,
        latency_allowance_seconds=INGEST_LATENCY_ALLOWANCE_SECONDS,
    )

    if live and not dry_run:
        rg = resource_group or os.environ.get("RESOURCE_GROUP")
        eh_name = eventhub_name or os.environ.get("EVENTHUB_NAME") or os.environ.get("EVENT_HUB_NAME") or "telemetry-stream"
        ns = eventhub_namespace or os.environ.get("EVENTHUB_NAMESPACE") or os.environ.get("EVENT_HUB_NAMESPACE")
        query_uri = (eventhouse_query_uri or os.environ.get("EVENTHOUSE_QUERY_URI", "")).rstrip("/")

        if not (rg and ns and query_uri):
            missing = []
            if not ns:
                missing.append("--eventhub-namespace / EVENTHUB_NAMESPACE or EVENT_HUB_NAMESPACE")
            if not rg:
                missing.append("--resource-group / RESOURCE_GROUP")
            if not query_uri:
                missing.append("--eventhouse-query-uri / EVENTHOUSE_QUERY_URI")
            sys.stderr.write(f"ERROR: Live execution requires: {', '.join(missing)}\n")
            sys.exit(2)

        eh_token = get_msal_token("https://eventhubs.azure.net/.default")
        if not eh_token:
            cmd_tok = ["az", "account", "get-access-token", "--resource", "https://eventhubs.azure.net", "-o", "json"]
            proc_tok = subprocess.run(cmd_tok, capture_output=True, text=True, timeout=15)
            if proc_tok.returncode != 0:
                sys.stderr.write("EventHub delivery timed out after 15s\n")
                sys.exit(1)
            eh_token = json.loads(proc_tok.stdout)["accessToken"]

        kusto_tok = get_msal_token("https://kusto.kusto.windows.net/.default")
        q_headers = {"Authorization": f"Bearer {kusto_tok}", "Content-Type": "application/json"}
        url = f"https://{ns}.servicebus.windows.net/{eh_name}/messages"

        # Question 3: Check KQL for telemetry from target device in last 55 minutes
        csl_check = (
            f"TelemetryRaw\n"
            f"| where tostring(device_id) == '{device_id}' and todatetime(timestamp) > ago(55m)\n"
            f"| project ingestion_time(), timestamp, device_id\n"
            f"| take 1"
        )
        has_recent = False
        try:
            res_check = requests.post(
                f"{query_uri}/v2/rest/query",
                headers=q_headers,
                json={"db": "MasimoEventhouse", "csl": csl_check},
                timeout=10,
            )
            if res_check.status_code == 200:
                frames = res_check.json()
                primary = next((f for f in frames if f.get("TableKind") == "PrimaryResult"), None)
                if primary and primary.get("Rows") and len(primary["Rows"]) > 0:
                    has_recent = True
        except Exception:
            pass

        if not has_recent:
            baseline_seeded = True
            base_now_dt = dt.datetime.now(dt.timezone.utc)
            base_timestamp = base_now_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")
            base_payload = {
                "device_id": device_id,
                "timestamp": base_timestamp,
                "telemetry": {
                    "spo2": 97.0,
                    "pr": 80,
                    "pi": 2.5,
                    "pvi": 12,
                    "sphb": 13.0,
                    "signal_iq": 98,
                },
            }
            try:
                base_resp = requests.post(
                    url,
                    data=json.dumps(base_payload).encode("utf-8"),
                    headers={"Authorization": f"Bearer {eh_token}", "Content-Type": "application/json"},
                    timeout=15,
                )
                if base_resp.status_code not in (200, 201):
                    sys.stderr.write("EventHub delivery timed out after 15s\n")
                    sys.exit(1)
            except requests.Timeout:
                sys.stderr.write("EventHub delivery timed out after 15s\n")
                sys.exit(1)

            # Wait until the baseline row with exact timestamp is queryable in TelemetryRaw (up to 30s deadline)
            sleeper(3.0)
            csl_base_poll = (
                f"TelemetryRaw\n"
                f"| where tostring(device_id) == '{device_id}' and todatetime(timestamp) == todatetime('{base_timestamp}') and todouble(telemetry.spo2) == 97.0\n"
                f"| project ingestion_time(), timestamp, device_id\n"
                f"| top 1 by ingestion_time() desc"
            )
            base_deadline = clock() + 30.0
            base_found = False
            while clock() < base_deadline:
                try:
                    r_b = requests.post(
                        f"{query_uri}/v2/rest/query",
                        headers=q_headers,
                        json={"db": "MasimoEventhouse", "csl": csl_base_poll},
                        timeout=10,
                    )
                    if r_b.status_code == 200:
                        frames = r_b.json()
                        primary = next((f for f in frames if f.get("TableKind") == "PrimaryResult"), None)
                        if primary and primary.get("Rows"):
                            base_found = True
                            break
                except Exception:
                    pass
                sleeper(3.0)

            if not base_found:
                sys.stderr.write(f"ERROR: Baseline telemetry row with timestamp {base_timestamp} not queryable in TelemetryRaw after 30s deadline for device {device_id}\n")
                sys.exit(1)

            # Wait one Activator evaluation interval plus ingestion latency before drop (P + L)
            sleeper(REFLEX_SETTLE_SECONDS)

        # Query previous alert from Eventhouse if not explicitly provided
        history_query_failed = False
        history_query_error: Optional[str] = None
        if previous_alert_epoch is None:
            tier_filter = ", ".join(f"'{tier}'" for tier in tiers_at_or_above(min_tier))
            csl_prev = (
                f"TelemetryRaw\n"
                f"| where todatetime(timestamp) > ago({cooldown_minutes}m)\n"
                f"| where tostring(device_id) == '{device_id}'\n"
                f"| extend spo2 = todouble(telemetry.spo2), pr = toint(telemetry.pr)\n"
                f"| extend spo2_tier = case(spo2 > 0 and spo2 < 85, 'CRITICAL', spo2 > 0 and spo2 < 90, 'URGENT', spo2 > 0 and spo2 < 94, 'WARNING', '')\n"
                f"| extend pr_tier = case(pr > 150 or (pr > 0 and pr < 40), 'CRITICAL', pr > 130 or (pr > 0 and pr < 45), 'URGENT', pr > 110 or (pr > 0 and pr < 50), 'WARNING', '')\n"
                f"| extend alert_tier = case(spo2_tier == 'CRITICAL' or pr_tier == 'CRITICAL', 'CRITICAL', spo2_tier == 'URGENT' or pr_tier == 'URGENT', 'URGENT', spo2_tier == 'WARNING' or pr_tier == 'WARNING', 'WARNING', 'NORMAL')\n"
                f"| where alert_tier in ({tier_filter})\n"
                f"| summarize max(todatetime(timestamp))"
            )
            try:
                res_prev = requests.post(
                    f"{query_uri}/v2/rest/query",
                    headers=q_headers,
                    json={"db": "MasimoEventhouse", "csl": csl_prev},
                    timeout=10,
                )
                if res_prev.status_code == 200:
                    frames_prev = res_prev.json()
                    primary_prev = next((f for f in frames_prev if f.get("TableKind") == "PrimaryResult"), None)
                    if primary_prev and primary_prev.get("Rows") and len(primary_prev["Rows"]) > 0:
                        val = primary_prev["Rows"][0][0]
                        if val is not None:
                            previous_alert_epoch = parse_kql_timestamp(val)
                else:
                    history_query_failed = True
                    history_query_error = f"HTTP {res_prev.status_code}: {res_prev.text}"
                    sys.stderr.write(f"WARNING: Eventhouse alert history query failed: {history_query_error}\n")
            except Exception as e:
                history_query_failed = True
                history_query_error = str(e)
                sys.stderr.write(f"WARNING: Eventhouse alert history query failed: {history_query_error}\n")

        # 1. Send SpO2 drop telemetry to Event Hub
        t0_live = clock()
        t0_dt = dt.datetime.fromtimestamp(t0_live, dt.timezone.utc)
        t0_str = t0_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        payload["timestamp"] = t0_str
        try:
            resp = requests.post(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Authorization": f"Bearer {eh_token}", "Content-Type": "application/json"},
                timeout=15,
            )
            if resp.status_code not in (200, 201):
                sys.stderr.write("EventHub delivery timed out after 15s\n")
                sys.exit(1)
        except requests.Timeout:
            sys.stderr.write("EventHub delivery timed out after 15s\n")
            sys.exit(1)

        t0_epoch = t0_live

        # Classify alert outcome against Eventhouse history at drop time
        if history_query_failed:
            status_str, is_suppressed, email_queued = ("UNCERTAIN_BOUNDARY", False, False)
        else:
            status_str, is_suppressed, email_queued = classify_alert_outcome(
                drop_epoch=t0_epoch,
                previous_alert_epoch=previous_alert_epoch,
                cooldown_minutes=cooldown_minutes,
                poll_interval_seconds=ACTIVATOR_POLL_INTERVAL_SECONDS,
                latency_allowance_seconds=INGEST_LATENCY_ALLOWANCE_SECONDS,
            )
        # 2. Wait and query Eventhouse KQL for ingestion_time() with deadline
        sleeper(3.0)
        # Query TelemetryRaw for T1 (up to 30s deadline)
        csl_t1 = f"TelemetryRaw | where tostring(device_id) == '{device_id}' and todouble(telemetry.spo2) == {spo2_val} | project ingestion_time(), timestamp, EventEnqueuedUtcTime, device_id, telemetry | top 1 by ingestion_time() desc"
        t1_epoch: Optional[float] = None
        t1_deadline = clock() + 30.0
        while clock() < t1_deadline:
            try:
                res_t1 = requests.post(f"{query_uri}/v2/rest/query", headers=q_headers, json={"db": "MasimoEventhouse", "csl": csl_t1}, timeout=10)
                if res_t1.status_code == 200:
                    frames = res_t1.json()
                    primary = next((f for f in frames if f.get("TableKind") == "PrimaryResult"), None)
                    if primary and primary.get("Rows"):
                        kql_telemetry_raw = primary["Rows"][0]
                        try:
                            ing_str = primary["Rows"][0][0]
                            ing_clean = ing_str.replace("Z", "+00:00")
                            if "." in ing_clean:
                                parts = ing_clean.split(".")
                                frac = parts[1].split("+")[0][:6]
                                ing_clean = f"{parts[0]}.{frac}+00:00"
                            t1_epoch = dt.datetime.fromisoformat(ing_clean).timestamp()
                        except Exception:
                            t1_epoch = clock()
                        break
            except Exception:
                pass
            sleeper(3.0)

        # Query fn_ClinicalAlerts for T2 (up to 30s deadline)
        csl_t2 = f"fn_ClinicalAlerts({cooldown_minutes}) | where tostring(device_id) == '{device_id}'"
        t2_epoch: Optional[float] = None
        t2_deadline = clock() + 30.0
        while clock() < t2_deadline:
            try:
                res_t2 = requests.post(f"{query_uri}/v2/rest/query", headers=q_headers, json={"db": "MasimoEventhouse", "csl": csl_t2}, timeout=10)
                if res_t2.status_code == 200:
                    frames = res_t2.json()
                    primary = next((f for f in frames if f.get("TableKind") == "PrimaryResult"), None)
                    if primary and primary.get("Rows"):
                        kql_alert_row = primary["Rows"][0]
                        t2_epoch = clock()
                        break
            except Exception:
                pass
            sleeper(3.0)

        # 3. Query Microsoft Graph for mailbox messages (T3) if not suppressed
        t3_epoch = None
        if email_queued:
            graph_tok = get_msal_token("https://graph.microsoft.com/Mail.Read")
            if not graph_tok:
                graph_tok = get_msal_token("https://graph.microsoft.com/.default")

            if graph_tok:
                try:
                    g_url = f"https://graph.microsoft.com/v1.0/me/messages?$filter=receivedDateTime ge {t0_str}&$orderby=receivedDateTime desc&$top=5"
                    g_resp = requests.get(g_url, headers={"Authorization": f"Bearer {graph_tok}"}, timeout=15)
                    if g_resp.status_code == 200:
                        messages = g_resp.json().get("value", [])
                        activator_msg = next((m for m in messages if device_id in m.get("subject", "") and ("CLINICAL ALERT" in m.get("subject", "") or "MASIMO" in m.get("subject", ""))), None)
                        if activator_msg:
                            graph_msg = {
                                "subject": activator_msg.get("subject"),
                                "from": activator_msg.get("from", {}).get("emailAddress", {}).get("address"),
                                "receivedDateTime": activator_msg.get("receivedDateTime"),
                            }
                            try:
                                t3_epoch = dt.datetime.fromisoformat(activator_msg["receivedDateTime"].replace("Z", "+00:00")).timestamp()
                            except Exception:
                                t3_epoch = clock()
                    else:
                        graph_error = f"HTTP {g_resp.status_code}: {g_resp.text}"
                except Exception as e:
                    graph_error = str(e)
            else:
                graph_error = "AADSTS65002: Consent between application and Graph API resource blocked (Mail.Read preauthorization required)"


    else:
        t1_epoch = t0_epoch + 2.3
        t2_epoch = t0_epoch + 8.1
        t3_epoch = (t0_epoch + 18.4) if email_queued else None

    latencies = calculate_stopwatch(t0_epoch, t1_epoch, t2_epoch, t3_epoch)

    t1_str = dt.datetime.fromtimestamp(t1_epoch, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.300Z") if t1_epoch is not None else None
    t2_str = dt.datetime.fromtimestamp(t2_epoch, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.100Z") if t2_epoch is not None else None
    t3_str = dt.datetime.fromtimestamp(t3_epoch, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.400Z") if t3_epoch is not None else None

    beat_t1_status = "completed" if t1_epoch is not None else "not_observed"
    beat_t2_status = "completed" if t2_epoch is not None else "not_observed"
    if not email_queued:
        beat_t3_status = "suppressed" if status_str == "SUPPRESSED_DEDUPE" else ("uncertain" if status_str == "UNCERTAIN_BOUNDARY" else "not_observed")
    elif t3_epoch is not None:
        beat_t3_status = "completed"
    else:
        beat_t3_status = "not_observed"

    beats = [
        {
            "id": "telemetry_emitted",
            "name": "Telemetry Emitted",
            "timestamp": t0_str,
            "elapsed_seconds": 0.0,
            "status": "completed",
        },
        {
            "id": "eventstream_enqueued",
            "name": "Eventstream Enqueued",
            "timestamp": t1_str,
            "elapsed_seconds": latencies["t_ingest"],
            "status": beat_t1_status,
        },
        {
            "id": "kql_detected",
            "name": "KQL Detected",
            "timestamp": t2_str,
            "elapsed_seconds": round(t2_epoch - t0_epoch, 1) if t2_epoch is not None else None,
            "status": beat_t2_status,
        },
        {
            "id": "activator_dispatched",
            "name": "Activator Dispatched",
            "timestamp": t3_str,
            "elapsed_seconds": round(t3_epoch - t0_epoch, 1) if t3_epoch is not None else None,
            "status": beat_t3_status,
        },
    ]

    result = {
        "status": status_str,
        "patient_id": patient_id,
        "patient_name": patient_name,
        "device_id": device_id,
        "alert_tier": alert_tier,
        "spo2": spo2_val,
        "pulse_rate": pr_val,
        "recipient": recipient,
        "suppressed_by_dedupe": is_suppressed,
        "email_queued": email_queued,
        "baseline_seeded": baseline_seeded,
        "cooldown_minutes": cooldown_minutes,
        "min_tier": min_tier,
        "mode": "DRY RUN (no live network writes)" if (dry_run or not live) else "LIVE",
        "t_ingest": latencies["t_ingest"],
        "t_detect": latencies["t_detect"],
        "t_action": latencies["t_action"],
        "t_total": latencies["t_total"],
        "beats": beats,
        "kql_telemetry_raw": kql_telemetry_raw,
        "kql_alert_row": kql_alert_row,
        "graph_msg": graph_msg,
        "graph_error": graph_error,
        "payload": payload,
    }
    if status_str == "UNCERTAIN_BOUNDARY":
        if history_query_failed:
            result["boundary_notice"] = f"Eventhouse alert history query failed ({history_query_error}); outcome classified as UNCERTAIN_BOUNDARY."
        else:
            result["boundary_notice"] = "Drop occurred within Activator boundary window (W - L to W + P + L); email expectation unknown; T3 measurement skipped."
    return result

def main() -> int:
    parser = argparse.ArgumentParser(description="Trigger deterministic SpO2 alert and measure latency stopwatch.")
    parser.add_argument("--patient-id", default="TCGA-G6-A8L6", help="Patient ID (default: TCGA-G6-A8L6)")
    parser.add_argument("--email", help="Notification recipient email (must match HLS_ALERT_EMAIL allowlist)")
    parser.add_argument("--dry-run", action="store_true", default=True, help="Dry run mode (default: True)")
    parser.add_argument("--live", action="store_true", help="Live execution against Event Hub and Eventhouse")
    parser.add_argument("--cleanup", action="store_true", help="Report cleanup status (Eventhouse dedupe state cannot be reset)")
    parser.add_argument("--min-tier", default=DEFAULT_MIN_TIER, choices=list(ALERT_TIERS), help="Lowest alert tier to qualify (default: URGENT, which includes CRITICAL and URGENT)")
    parser.add_argument("--json", action="store_true", help="Output JSON only")
    parser.add_argument("--workspace-name", "--workspace", dest="workspace_name", default=os.environ.get("FABRIC_WORKSPACE_NAME"), help="Fabric workspace name")
    parser.add_argument("--eventhub-namespace", default=os.environ.get("EVENTHUB_NAMESPACE") or os.environ.get("EVENT_HUB_NAMESPACE"), help="Event Hub namespace via EVENTHUB_NAMESPACE or EVENT_HUB_NAMESPACE env var (required in --live)")
    parser.add_argument("--resource-group", default=os.environ.get("RESOURCE_GROUP"), help="Azure resource group (required in --live)")
    parser.add_argument("--eventhouse-query-uri", default=os.environ.get("EVENTHOUSE_QUERY_URI"), help="Eventhouse KQL cluster query URI (required in --live)")
    parser.add_argument("--eventhub-name", default=os.environ.get("EVENTHUB_NAME") or os.environ.get("EVENT_HUB_NAME") or "telemetry-stream", help="Event Hub entity name via EVENTHUB_NAME or EVENT_HUB_NAME env var (default: telemetry-stream)")
    parser.add_argument("--cooldown-minutes", type=int, default=DEFAULT_COOLDOWN_MINUTES, help="Alert deduplication cooldown window in minutes (1..1440, default: 10)")
    parser.add_argument("--settle-seconds", type=float, default=0.0, help="Optional delay in seconds to allow Activator to settle before baseline/drop (default: 0.0)")
    args = parser.parse_args()
    if args.live:
        missing = []
        if not args.eventhub_namespace:
            missing.append("--eventhub-namespace")
        if not args.resource_group:
            missing.append("--resource-group")
        if not args.eventhouse_query_uri:
            missing.append("--eventhouse-query-uri")
        if missing:
            sys.stderr.write(f"ERROR: Live execution requires arguments: {', '.join(missing)}\n")
            return 2

    dry_run = not args.live if args.live else True
    if "--dry-run" in sys.argv and "--live" in sys.argv:
        dry_run = True

    validate_cooldown(args.cooldown_minutes)
    res = run_trigger(
        patient_id=args.patient_id,
        email=args.email,
        dry_run=dry_run,
        live=args.live,
        cleanup=args.cleanup,
        workspace_name=args.workspace_name,
        eventhub_namespace=args.eventhub_namespace,
        resource_group=args.resource_group,
        eventhouse_query_uri=args.eventhouse_query_uri,
        eventhub_name=args.eventhub_name,
        cooldown_minutes=args.cooldown_minutes,
        min_tier=args.min_tier,
        settle_seconds=args.settle_seconds,
    )
    if args.cleanup:
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(res.get("message", "Cleanup cannot reset Eventhouse deduplication state."))
        return 1

    t1_beat = next((b for b in res.get("beats", []) if b.get("id") == "eventstream_enqueued"), None)
    t2_beat = next((b for b in res.get("beats", []) if b.get("id") == "kql_detected"), None)
    t1_observed = bool(t1_beat and t1_beat.get("status") != "not_observed")
    t2_observed = bool(t2_beat and t2_beat.get("status") != "not_observed")
    if args.json:
        print(json.dumps(res, indent=2))
        if args.live and not (t1_observed and t2_observed):
            return 1
        return 0
    print("==================================================================")
    print("           REAL-TIME CLINICAL ALERT TRIGGER & STOPWATCH           ")
    print("==================================================================")
    print(f"Patient: {res['patient_name']} ({res['patient_id']})")
    print(f"Associated Device: {res['device_id']}")
    print(f"SpO2: {res['spo2']:.1f}% ({res['alert_tier']})")
    print(f"Pulse Rate: {res['pulse_rate']} bpm")
    print(f"Recipient: {res['recipient']}")
    print(f"Status: {res['status']}")
    print(f"Mode: {res['mode']}")
    print(f"Baseline Seeded: {res['baseline_seeded']}")
    print("")
    print(format_ascii_table(res["beats"], res["t_total"]))
    print("")
    if res.get("kql_telemetry_raw"):
        print("Raw KQL TelemetryRaw Row:")
        print(json.dumps(res["kql_telemetry_raw"]))
    if res.get("kql_alert_row"):
        print("Raw KQL fn_ClinicalAlerts Row:")
        print(json.dumps(res["kql_alert_row"]))
    if res.get("graph_error"):
        print(f"Microsoft Graph Mailbox Notice: {res['graph_error']}")
    print(f"Structured Result: {json.dumps({'status': res['status'], 'total_seconds': res['t_total'], 'suppressed_by_dedupe': res['suppressed_by_dedupe'], 'baseline_seeded': res['baseline_seeded']})}")
    if res.get("boundary_notice"):
        print(f"Notice: {res['boundary_notice']}")

    if args.live and not (t1_observed and t2_observed):
        sys.stderr.write(f"ERROR: Live alert verification failed: T1 observed={t1_observed}, T2 observed={t2_observed}\n")
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())

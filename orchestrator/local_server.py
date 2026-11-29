"""FastAPI deployment orchestrator for local use and private hosted sandboxes.

Calls activity modules directly, preserving deployment state and streaming logs.

Usage:
    cd orchestrator
    .venv\\Scripts\\activate
    python local_server.py
"""

import atexit
import faulthandler
import os
import signal
import traceback
import asyncio
import json
import logging
import subprocess
import sys
import re
import time
import threading
import uuid
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, model_validator
import uvicorn

# Add orchestrator to path so activity imports work
sys.path.insert(0, str(Path(__file__).parent))
from shared.policy_tags import normalize_policy_tags
from shared.teardown_scan import live_fabric_workspaces_for_teardown
from shared.runtime_paths import DATA_DIR, state_dir
from shared.hosted import HOSTED, install_hosted_routes, shutdown_auth, restore_azure_auth_cache, seal_azure_auth_cache, touch_hosted_activity, sweep_legacy_azure_auth_seals

LOG_DIR = DATA_DIR
LOG_SESSION_ID = re.sub(r"[^A-Za-z0-9_.-]", "_", os.environ.get("ORCHESTRATOR_LOG_SESSION", "").strip() or (datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") if HOSTED else ""))
SESSION_LOG_FILE = LOG_DIR / f"orchestrator-session-{LOG_SESSION_ID}.log" if LOG_SESSION_ID else None
LOG_HANDLERS: list[logging.Handler] = [
    logging.StreamHandler(),
    logging.FileHandler(LOG_DIR / "orchestrator.log", encoding="utf-8"),
]
if SESSION_LOG_FILE is not None:
    LOG_HANDLERS.append(logging.FileHandler(SESSION_LOG_FILE, encoding="utf-8"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=LOG_HANDLERS,
)
logger = logging.getLogger("local_server")

# ── Crash diagnostics — preserve evidence before process exit ──────────
CRASH_DUMP_FILE = DATA_DIR / "backend-crash-dump.log"
_CRASH_DUMP_HANDLE = None
_PREVIOUS_SIGNAL_HANDLERS: dict[int, object] = {}


def _log_thread_stacks(reason: str) -> None:
    frames = sys._current_frames()
    for thread in threading.enumerate():
        frame = frames.get(thread.ident)
        if frame is None:
            logger.critical(
                "STACK SNAPSHOT [%s] thread=%s ident=%s unavailable",
                reason,
                thread.name,
                thread.ident,
            )
            continue
        logger.critical(
            "STACK SNAPSHOT [%s] thread=%s ident=%s\n%s",
            reason,
            thread.name,
            thread.ident,
            "".join(traceback.format_stack(frame)),
        )


def _unhandled_exception(exc_type, exc_value, exc_tb):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_tb)
        return
    logger.critical(
        "UNHANDLED EXCEPTION — server crashing",
        exc_info=(exc_type, exc_value, exc_tb),
    )
    _log_thread_stacks("unhandled exception")


def _unhandled_thread_exception(args: threading.ExceptHookArgs) -> None:
    logger.critical(
        "UNHANDLED THREAD EXCEPTION — thread=%s",
        args.thread.name if args.thread else "unknown",
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
    )
    _log_thread_stacks("unhandled thread exception")


def _handle_process_signal(signum, frame):
    try:
        signal_name = signal.Signals(signum).name
    except ValueError:
        signal_name = f"signal {signum}"
    logger.critical("BACKEND RECEIVED %s (%s); dumping stacks before exit", signal_name, signum)
    _log_thread_stacks(signal_name)
    _terminate_active_processes()
    database = sys.modules.get("shared.database")
    if database and hasattr(database, "backup_database"):
        database.backup_database()
    logging.shutdown()

    previous = _PREVIOUS_SIGNAL_HANDLERS.get(signum, signal.SIG_DFL)
    if previous == signal.SIG_IGN:
        return
    if callable(previous):
        previous(signum, frame)
        return
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)


def _install_process_crash_diagnostics() -> None:
    global _CRASH_DUMP_HANDLE
    sys.excepthook = _unhandled_exception
    threading.excepthook = _unhandled_thread_exception

    if _CRASH_DUMP_HANDLE is None:
        _CRASH_DUMP_HANDLE = CRASH_DUMP_FILE.open("a", encoding="utf-8", buffering=1)
        _CRASH_DUMP_HANDLE.write(f"\n--- backend crash diagnostics armed pid={os.getpid()} ---\n")
        faulthandler.enable(file=_CRASH_DUMP_HANDLE, all_threads=True)
        sigusr1 = getattr(signal, "SIGUSR1", None)
        if sigusr1 is not None:
            faulthandler.register(sigusr1, file=_CRASH_DUMP_HANDLE, all_threads=True, chain=False)
        atexit.register(_CRASH_DUMP_HANDLE.close)

    handled_signals = tuple(
        sig for sig in (
            getattr(signal, "SIGTERM", None),
            getattr(signal, "SIGINT", None),
            getattr(signal, "SIGHUP", None),
            getattr(signal, "SIGQUIT", None),
        )
        if sig is not None
    )
    for sig in handled_signals:
        if sig not in _PREVIOUS_SIGNAL_HANDLERS:
            _PREVIOUS_SIGNAL_HANDLERS[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle_process_signal)


def _install_asyncio_crash_diagnostics() -> None:
    loop = asyncio.get_running_loop()

    def handle_asyncio_exception(active_loop, context):
        message = context.get("message", "Unhandled asyncio exception")
        exception = context.get("exception")
        if exception is not None:
            logger.critical(
                "UNHANDLED ASYNCIO EXCEPTION — %s",
                message,
                exc_info=(type(exception), exception, exception.__traceback__),
            )
        else:
            logger.critical("UNHANDLED ASYNCIO ERROR — %s; context=%r", message, context)
        _log_thread_stacks("unhandled asyncio exception")

    loop.set_exception_handler(handle_asyncio_exception)
    logger.info("Crash diagnostics armed: faulthandler=%s asyncio_loop=%s", CRASH_DUMP_FILE, id(loop))



def _create_logged_task(coro, *, name: str) -> asyncio.Task:
    """Create a background task that logs exceptions immediately with stack context."""
    task = asyncio.create_task(coro, name=name)

    def log_task_result(completed: asyncio.Task) -> None:
        if completed.cancelled():
            logger.warning("BACKGROUND TASK CANCELLED — %s", completed.get_name())
            return
        try:
            completed.result()
        except BaseException:
            logger.critical("BACKGROUND TASK FAILED — %s", completed.get_name(), exc_info=True)
            _log_thread_stacks(f"background task failed: {completed.get_name()}")

    task.add_done_callback(log_task_result)
    return task

_install_process_crash_diagnostics()

STATE_FILE = DATA_DIR / ".orchestrator-state.json"

# ── Encoding-safe subprocess helper ────────────────────────────────────
# All az CLI calls must use UTF-8 encoding to avoid Windows cp1252 charmap crashes.
_UTF8_ENV = {**__import__("os").environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}

def _az_run(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    """Run a subprocess with UTF-8 encoding and Windows shell support."""
    defaults = dict(
        capture_output=True, text=True,
        shell=(sys.platform == "win32"),
        encoding="utf-8", errors="replace",
        env=_UTF8_ENV,
    )
    defaults.update(kwargs)
    return subprocess.run(args, **defaults)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """FastAPI lifespan hook for startup background tasks."""
    global _MAIN_LOOP
    _MAIN_LOOP = asyncio.get_running_loop()
    _install_asyncio_crash_diagnostics()
    if SESSION_LOG_FILE is not None:
        logger.info("Session scoped log active: %s", SESSION_LOG_FILE)

    async def run_reconciliation():
        try:
            await asyncio.to_thread(reconcile_interrupted_teardowns)
        except Exception:
            logger.exception("Interrupted teardown reconciliation failed")

    _create_logged_task(run_reconciliation(), name="startup-interrupted-teardown-reconciliation")
    try:
        yield
    finally:
        _terminate_active_processes()
        await shutdown_auth()
        from shared.database import shutdown_database
        await asyncio.to_thread(shutdown_database)


app = FastAPI(title="HLS Data Accelerator — Local Dev", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Global exception handler — log unhandled route errors ──────────────
from fastapi import Request
from fastapi.responses import JSONResponse


@app.exception_handler(Exception)
async def _global_exception_handler(request: Request, exc: Exception):
    logger.critical(
        "UNHANDLED ROUTE EXCEPTION — %s %s",
        request.method,
        request.url.path,
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    _log_thread_stacks(f"route exception: {request.method} {request.url.path}")
    return JSONResponse(
        status_code=500,
        content={"error": "Internal server error. Check backend logs for details."},
    )


# ── Database ───────────────────────────────────────────────────────────

from shared.database import (
    save_deployment, get_deployment, list_deployments as db_list_deployments,
    delete_deployment as db_delete_deployment, clear_all_deployments as db_clear_all,
    mark_stale_as_terminated, migrate_from_json, get_db,
    get_locks, set_lock, remove_lock,
    get_form_history, add_form_history,
    get_dismissed_teardowns, dismiss_teardown,
    record_deployment_form_history, backfill_form_history_from_deployments,
    reconcile_from_state_tracking_dir, import_target_history_from_shared_storage,
)
from shared.deployment_validation import effective_validation_config, feature_presence_checks, runtime_feature_checks

# Migrate from old JSON state file if it exists
migrate_from_json(STATE_FILE)
mark_stale_as_terminated()
reconcile_from_state_tracking_dir(state_dir(Path(__file__).resolve().parent.parent))
backfill_form_history_from_deployments()
if HOSTED:
    sweep_legacy_azure_auth_seals()
    restore_azure_auth_cache()
CACHE_FILE = DATA_DIR / ".orchestrator-cache.json"

# Cache for resource scan results to avoid redundant Azure/Fabric API calls
# Used by both teardown scanner and deployment check-existing endpoint
_scan_cache: dict[str, dict] = {}  # key → {result, timestamp}
_SCAN_CACHE_TTL = 120  # seconds

# General short-lived backend cache for expensive CLI/tooling reads.
_timed_cache: dict[str, dict] = {}  # key → {result, timestamp}
_CACHE_LOCK = threading.RLock()


def _load_persistent_cache():
    global _scan_cache, _timed_cache
    if CACHE_FILE.exists():
        try:
            with open(CACHE_FILE, "r") as f:
                data = json.load(f)
                _scan_cache = data.get("scan_cache", {})
                _timed_cache = data.get("timed_cache", {})
                if HOSTED:
                    _timed_cache.pop("auth_context", None)
                logger.info("Loaded persistent cache from %s", CACHE_FILE)
        except Exception as e:
            logger.warning("Failed to load persistent cache: %s", e)
            _scan_cache = {}
            _timed_cache = {}


def _save_persistent_cache():
    try:
        with _CACHE_LOCK:
            temp_file = CACHE_FILE.with_suffix(".tmp")
            payload = {
                "scan_cache": dict(_scan_cache),
                "timed_cache": dict(_timed_cache),
            }
            with open(temp_file, "w") as f:
                json.dump(payload, f, indent=2)
            temp_file.replace(CACHE_FILE)
    except Exception as e:
        logger.warning("Failed to save persistent cache: %s", e)


_load_persistent_cache()

# In-memory cache for active deployments (for real-time log streaming)
deployments: dict[str, dict] = {}
for dep in db_list_deployments():
    deployments[dep["instanceId"]] = dep
logger.info("Loaded %d deployments from database", len(deployments))

def _mark_teardown_phase(phases: list[dict], phase_name: str, status: str) -> None:
    for phase in phases:
        if phase.get("phase") == phase_name:
            phase["status"] = status
            return
    phases.append({"phase": phase_name, "status": status})


def _reconcile_teardown(dep: dict) -> bool:
    """Refresh interrupted teardown state from live resources in the teardown's pinned subscription.

    Only worker-less records are reconciled. Reconciliation keeps a record Running only while Azure reports its
    resource group deleting (an unreachable Azure leaves the record unchanged); once that deletion has ended
    without finishing the teardown the record becomes Failed, so the estate is free for the advised re-run.
    """
    cs = dep.get("customStatus") or {}
    if cs.get("runType") != "teardown":
        return False
    if dep.get("runtimeStatus") not in {"Running", "Failed", "Terminated"}:
        return False
    if _teardown_worker_live(dep.get("instanceId")):
        return False  # a live worker owns the record and reports the outcome itself
    subscription_id = cs.get("subscriptionId") or ""
    if not subscription_id:
        return False  # unpinned legacy record: never check it against the Azure CLI default subscription
    from shared.full_teardown import ARM, FABRIC, PHASE_IDENTITY, PHASE_MAIN_GROUP, PHASE_WORKSPACE, AzureCliTokens, Rest

    rg_name = cs.get("resourceGroupName") or ""
    ws_name = cs.get("workspaceName") or ""
    output = dep.get("output") or {"status": "running", "phases": [], "resources": {}}
    phases = output.setdefault("phases", [])
    logs = cs.setdefault("logs", [])
    changed = False
    rest = Rest(AzureCliTokens(subscription_id))

    def add_log(level: str, message: str) -> None:
        logs.append({"timestamp": datetime.now(timezone.utc).isoformat(), "level": level, "message": message})
        cs["logs"] = logs[-200:]

    def fail(detail: str) -> None:
        dep["runtimeStatus"] = "Failed"
        cs.update(status="failed", cloudStatus="needs_attention", currentPhase="Teardown Failed", detail=detail)
        output["status"] = "failed"

    if ws_name:
        try:
            if not any(w["displayName"] == ws_name for w in rest.pages(f"{FABRIC}/v1/workspaces", FABRIC, fields=("id", "displayName"))):
                _mark_teardown_phase(phases, PHASE_IDENTITY, "succeeded")
                _mark_teardown_phase(phases, PHASE_WORKSPACE, "succeeded")
                changed = True
        except Exception as ex:
            add_log("warn", f"Workspace reconciliation skipped: {ex}")
            changed = True

    if rg_name:
        status: int | None = None
        group: Any = None
        try:
            status, group = rest.call("GET", f"{ARM}/subscriptions/{subscription_id}/resourcegroups/{rg_name}?api-version=2021-04-01", ARM)
        except Exception as ex:
            add_log("warn", f"Resource group reconciliation skipped: {ex}")
            changed = True
        if status == 404:
            _mark_teardown_phase(phases, PHASE_MAIN_GROUP, "succeeded")
            if all(phase.get("status") in {"succeeded", "skipped"} for phase in phases):
                dep["runtimeStatus"] = "Completed"
                cs["status"] = "succeeded"
                cs["currentPhase"] = "Teardown Complete"
                cs["cloudStatus"] = "deleted"
                cs["detail"] = f"✓ Azure RG '{rg_name}' fully deleted"
                output["status"] = "succeeded"
            else:
                fail(f"Azure RG '{rg_name}' is gone, but other teardown phases did not finish; run the teardown again")
            changed = True
        elif status == 200:
            state = ((group or {}).get("properties") or {}).get("provisioningState") or "Unknown"
            if state.lower() == "deleting":
                _mark_teardown_phase(phases, PHASE_MAIN_GROUP, "running")
                dep["runtimeStatus"] = "Running"
                cs["status"] = "deleting"
                cs["cloudStatus"] = "deleting"
                cs["currentPhase"] = PHASE_MAIN_GROUP
                cs["detail"] = f"Azure RG '{rg_name}' is still deleting in Azure"
                output["status"] = "running"
                changed = True
            elif dep.get("runtimeStatus") == "Running":
                _mark_teardown_phase(phases, PHASE_MAIN_GROUP, "failed")
                fail(f"Azure RG '{rg_name}' is no longer deleting (state {state}); run the teardown again")
                changed = True
    elif dep.get("runtimeStatus") == "Running":
        # Without a resource group no Azure deletion runs on after the worker; the interrupted run is over.
        fail("The teardown was interrupted before it finished; run the teardown again")
        changed = True

    completed = sum(1 for phase in phases if phase.get("status") in {"succeeded", "skipped"})
    cs["completedPhases"] = completed
    cs["totalPhases"] = max(cs.get("totalPhases") or 0, len(phases))
    dep["output"] = output
    dep["lastUpdatedTime"] = datetime.now(timezone.utc).isoformat()
    if changed:
        add_log("info", "Teardown state reconciled from live cloud resources")
    return changed


def reconcile_interrupted_teardowns() -> int:
    count = 0
    for dep in deployments.values():
        if _reconcile_teardown(dep):
            count += 1
    if count:
        save_state()
        logger.info("Reconciled %d interrupted teardown(s)", count)
    return count



# Track active subprocess PIDs for cancellation
active_processes: dict[str, int] = {}  # instance_id → PID


def _is_process_group_alive(pgid: int, pid: int) -> bool:
    try:
        wpid, _ = os.waitpid(pid, os.WNOHANG)
    except (ChildProcessError, OSError):
        pass

    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError as e:
        if getattr(e, "errno", None) == 1:
            return True
        return False


def _kill_process_group(pid: int, grace_seconds: float = 1.0) -> None:
    """Terminate a process and its entire process group on POSIX, or process tree on Windows."""
    if sys.platform == "win32":
        try:
            os.system(f"taskkill /F /T /PID {pid}")
        except Exception as e:
            logger.warning("Failed to taskkill PID %d: %s", pid, e)
        return

    try:
        pgid = os.getpgid(pid)
    except (ProcessLookupError, OSError):
        return
    if pgid == os.getpgrp() or pgid != pid:
        logger.warning(
            "Refusing to kill process group %d for PID %d (server pgid: %d, expected session leader pgid == pid)",
            pgid, pid, os.getpgrp(),
        )
        return

    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, OSError):
        return

    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline:
        time.sleep(0.05)
        if not _is_process_group_alive(pgid, pid):
            return

    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, OSError):
        pass


def _terminate_active_processes() -> None:
    """Terminate all active deployment subprocesses and their process groups on shutdown."""
    pids = list(active_processes.values())
    active_processes.clear()
    for pid in pids:
        try:
            _kill_process_group(pid, grace_seconds=0.5)
            logger.info("Terminated active subprocess PID %d on shutdown", pid)
        except Exception as e:
            logger.warning("Failed to terminate subprocess PID %d on shutdown: %s", pid, e)


atexit.register(_terminate_active_processes)
# Track active teardown scans for incremental UI updates
scan_jobs: dict[str, dict] = {}


def _get_timed_cached(key: str, ttl_seconds: int):
    entry = _timed_cache.get(key)
    if entry and (datetime.now(timezone.utc).timestamp() - entry["timestamp"]) < ttl_seconds:
        return entry["result"]
    return None



def _get_stale_timed_cached(key: str):
    entry = _timed_cache.get(key)
    return entry.get("result") if entry else None

def _set_timed_cached(key: str, result):
    with _CACHE_LOCK:
        _timed_cache[key] = {"result": result, "timestamp": datetime.now(timezone.utc).timestamp()}
    _save_persistent_cache()


def _get_cached(key: str) -> dict | None:
    entry = _scan_cache.get(key)
    if entry and (datetime.now(timezone.utc).timestamp() - entry["timestamp"]) < _SCAN_CACHE_TTL:
        return entry["result"]
    return None


def _set_cached(key: str, result: dict):
    with _CACHE_LOCK:
        _scan_cache[key] = {"result": result, "timestamp": datetime.now(timezone.utc).timestamp()}
    _save_persistent_cache()


def _scan_counts(candidates: list[dict]) -> dict[str, int]:
    return {
        "fabric": sum(1 for candidate in candidates if candidate.get("type") == "fabric"),
        "azure": sum(1 for candidate in candidates if candidate.get("type") == "azure"),
        "spn": sum(1 for candidate in candidates if candidate.get("type") == "spn"),
    }


async def _run_scan_job(scan_id: str, subscription_id: str):
    job = scan_jobs[scan_id]

    def update_status(phase: str, message: str):
        current = scan_jobs.get(scan_id)
        if not current:
            return
        current["phase"] = phase
        current["message"] = message

    def update_candidates(current_candidates: list[dict], phase: str, message: str):
        current = scan_jobs.get(scan_id)
        if not current:
            return
        current["candidates"] = list(current_candidates)
        current["counts"] = _scan_counts(current_candidates)
        current["phase"] = phase
        current["message"] = message

    try:
        candidates = await asyncio.to_thread(
            _scan_resources_sync,
            subscription_id,
            update_candidates,
            update_status,
        )
        job["status"] = "completed"
        job["phase"] = "complete"
        job["message"] = f"Scan complete — {len(candidates)} candidates discovered"
        job["candidates"] = list(candidates)
        job["counts"] = _scan_counts(candidates)
        job["completedAt"] = datetime.now(timezone.utc).isoformat()
    except Exception as e:
        logger.exception("Scan job %s failed", scan_id)
        job["status"] = "failed"
        job["phase"] = "failed"
        job["message"] = f"Scan failed: {e}"
        job["error"] = str(e)
        job["completedAt"] = datetime.now(timezone.utc).isoformat()


def save_state():
    """Persist current deployment to database."""
    for inst_id, dep in deployments.items():
        save_deployment(inst_id, dep)



def _get_auth_context_sync() -> dict:
    """Inspect local Azure CLI and Az PowerShell auth/tooling context."""
    from concurrent.futures import ThreadPoolExecutor

    def get_cli():
        cli = {
            "installed": False,
            "loggedIn": False,
            "user": "",
            "subscriptionName": "",
            "subscriptionId": "",
            "tenantId": "",
            "error": "",
        }
        try:
            ver = _az_run(["az", "version", "-o", "json"])
            cli["installed"] = ver.returncode == 0
            if ver.returncode == 0:
                acct = _az_run([
                    "az", "account", "show",
                    "--query", "{user:user.name, subscriptionName:name, subscriptionId:id, tenantId:tenantId}",
                    "-o", "json",
                ])
                if acct.returncode == 0 and acct.stdout.strip():
                    data = json.loads(acct.stdout)
                    cli["loggedIn"] = bool(data.get("subscriptionId"))
                    cli["user"] = data.get("user", "") or ""
                    cli["subscriptionName"] = data.get("subscriptionName", "") or ""
                    cli["subscriptionId"] = data.get("subscriptionId", "") or ""
                    cli["tenantId"] = data.get("tenantId", "") or ""
                else:
                    cli["error"] = (acct.stderr or "Not logged in to Azure CLI").strip()[:400]
            else:
                cli["error"] = (ver.stderr or "Azure CLI not installed").strip()[:400]
        except Exception as e:
            cli["error"] = str(e)[:400]
        return cli

    def get_pwsh():
        pwsh = {
            "installed": False,
            "loggedIn": False,
            "user": "",
            "subscriptionName": "",
            "subscriptionId": "",
            "tenantId": "",
            "error": "",
        }
        ps_cmd = (
            "$ErrorActionPreference='Stop'; "
            "if (-not (Get-Module -ListAvailable -Name Az.Accounts)) { "
            "  [PSCustomObject]@{installed=$false;loggedIn=$false;user='';subscriptionName='';subscriptionId='';tenantId='';error='Az.Accounts module not installed'} | ConvertTo-Json -Compress; exit 0 "
            "}; "
            "try { "
            "  if ($env:HLS_HOSTED -ne '1' -and $env:AZURE_CONFIG_DIR) { "
            "    $isolatedContext = Join-Path $env:AZURE_CONFIG_DIR 'azps-context.json'; "
            "    if (Test-Path $isolatedContext) { Import-AzContext -Path $isolatedContext -ErrorAction Stop | Out-Null } "
            "  }; "
            "  $ctx = Get-AzContext -ErrorAction Stop; "
            "  if ($null -eq $ctx -or $null -eq $ctx.Subscription) { throw 'No active Az context' }; "
            "  [PSCustomObject]@{installed=$true;loggedIn=$true;user=$ctx.Account.Id;subscriptionName=$ctx.Subscription.Name;subscriptionId=$ctx.Subscription.Id;tenantId=$ctx.Tenant.Id;error=''} | ConvertTo-Json -Compress "
            "} catch { "
            "  [PSCustomObject]@{installed=$true;loggedIn=$false;user='';subscriptionName='';subscriptionId='';tenantId='';error=$_.Exception.Message} | ConvertTo-Json -Compress "
            "}"
        )
        try:
            ps = _az_run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", ps_cmd])
            if ps.returncode == 0 and ps.stdout.strip():
                json_lines = [ln.strip() for ln in ps.stdout.splitlines() if ln.strip().startswith("{") and ln.strip().endswith("}")]
                data = json.loads(json_lines[-1] if json_lines else ps.stdout.strip())
                pwsh["installed"] = bool(data.get("installed", False))
                pwsh["loggedIn"] = bool(data.get("loggedIn", False))
                pwsh["user"] = data.get("user", "") or ""
                pwsh["subscriptionName"] = data.get("subscriptionName", "") or ""
                pwsh["subscriptionId"] = data.get("subscriptionId", "") or ""
                pwsh["tenantId"] = data.get("tenantId", "") or ""
                pwsh["error"] = data.get("error", "") or ""
            else:
                pwsh["error"] = (ps.stderr or "Unable to inspect Az PowerShell context").strip()[:400]
        except Exception as e:
            pwsh["error"] = str(e)[:400]
        return pwsh

    with ThreadPoolExecutor(max_workers=2) as executor:
        cli_future = executor.submit(get_cli)
        pwsh_future = executor.submit(get_pwsh)
        cli = cli_future.result()
        pwsh = pwsh_future.result()

    if cli["loggedIn"] and pwsh[" installed" if False else "installed"] and not pwsh["loggedIn"]:
        pwsh["loggedIn"] = True
        pwsh["user"] = cli["user"]
        pwsh["subscriptionName"] = cli["subscriptionName"]
        pwsh["subscriptionId"] = cli["subscriptionId"]
        pwsh["tenantId"] = cli["tenantId"]
        pwsh["error"] = ""
        pwsh["delegatedToCli"] = True

    sub_aligned = False
    tenant_aligned = False
    if cli["loggedIn"] and pwsh["loggedIn"]:
        sub_aligned = cli["subscriptionId"].strip().lower() == pwsh["subscriptionId"].strip().lower()
        tenant_aligned = cli["tenantId"].strip().lower() == pwsh["tenantId"].strip().lower()

    issues: list[str] = []
    if not cli["installed"]:
        issues.append("Azure CLI is not installed.")
    elif not cli["loggedIn"]:
        issues.append("Azure CLI is not logged in. Use the sandbox sign-in panel." if HOSTED else "Azure CLI is not logged in. Run: az login --use-device-code --tenant <tenant-id> --allow-no-subscriptions")
    if not pwsh["installed"]:
        issues.append("Az PowerShell module is not installed. Run: Install-Module Az -Scope CurrentUser")
    elif not pwsh["loggedIn"]:
        issues.append("Azure PowerShell is not logged in. Run: Connect-AzAccount")
    if cli["loggedIn"] and pwsh["loggedIn"] and (not sub_aligned or not tenant_aligned):
        issues.append("Azure CLI and Az PowerShell are using different subscription/tenant contexts.")
    result = {
        "ready": len(issues) == 0,
        "cli": cli,
        "pwsh": pwsh,
        "aligned": {
            "subscription": sub_aligned,
            "tenant": tenant_aligned,
        },
        "issues": issues,
    }
    auth_tid = (cli["tenantId"] if cli["loggedIn"] else pwsh["tenantId"] if pwsh["loggedIn"] else "").strip()
    auth_sub = (cli["subscriptionId"] if cli["loggedIn"] else pwsh["subscriptionId"] if pwsh["loggedIn"] else "").strip()
    if auth_tid or auth_sub:
        _sync_authenticated_target_history(auth_tid, auth_sub)
        if HOSTED and cli["loggedIn"]:
            seal_azure_auth_cache()
    return result

class TeardownRequest(BaseModel):
    fabric_workspace_name: str = ""
    resource_group_name: str = ""
    delete_workspace: bool = False
    delete_azure_rg: bool = True
    # Required: every teardown call is pinned to this subscription, never the Azure CLI default.
    subscription_id: str = ""
    expected_tenant_id: str = ""
    front_end_resource_groups: list[str] = []
    discover_front_ends: bool = True


class TeardownBatchRequest(BaseModel):
    jobs: list[TeardownRequest]


class Phase7ContinuationRequest(BaseModel):
    alert_email: str = ""
    payer_ops_email: str = ""
    claim_event_rate_per_minute: int = 60


import re as _re

def _validate_safe_name(v: str, field_name: str) -> str:
    """Reject shell metacharacters in names passed to PowerShell subprocesses."""
    if v and not _re.match(r'^[a-zA-Z0-9_.\-]{0,128}$', v):
        raise ValueError(f"{field_name} contains invalid characters (allowed: a-z, 0-9, -, _, .)")
    return v

class DeployRequest(BaseModel):
    resource_group_name: str = ""
    location: str = "eastus"
    admin_security_group: str = ""
    fabric_workspace_name: str = ""

    expected_tenant_id: str
    expected_subscription_id: str

    @__import__('pydantic').field_validator('expected_tenant_id', 'expected_subscription_id')
    @classmethod
    def _validate_context_id(cls, value: str) -> str:
        parsed = uuid.UUID(value)
        if parsed.int == 0:
            raise ValueError("Azure tenant and subscription IDs must not be empty UUIDs")
        return str(parsed)

    @staticmethod
    def _check_name(v: str, info) -> str:
        return _validate_safe_name(v, info.field_name) if v else v

    _v_rg = __import__('pydantic').field_validator('resource_group_name', mode='after')(_check_name)
    _v_ws = __import__('pydantic').field_validator('fabric_workspace_name', mode='after')(_check_name)
    _v_sg = __import__('pydantic').field_validator('admin_security_group', mode='after')(_check_name)
    _v_cap = __import__('pydantic').field_validator('capacity_name', mode='after')(_check_name)
    _v_source_rg = __import__('pydantic').field_validator('source_resource_group', mode='after')(_check_name)
    patient_count: int = 100
    tags: dict[str, str] = {}
    scaffolding_only: bool = False
    skip_base_infra: bool = False
    skip_fhir: bool = False
    skip_dicom: bool = False
    skip_fabric: bool = False
    reuse_fabric_rti: bool = False
    alert_email: str = ""
    capacity_subscription_id: str = ""
    capacity_resource_group: str = ""
    capacity_name: str = ""
    pause_capacity_after_deploy: bool = False
    reuse_patients: bool = False
    reseed_data: bool = False
    source_resource_group: str = ""
    use_cached_synthea: bool = False
    # Granular component toggles
    skip_synthea: bool = False
    skip_device_assoc: bool = False
    skip_fhir_export: bool = False
    skip_rti_phase2: bool = False
    skip_hds_pipelines: bool = False
    skip_hds_source: bool = False
    skip_data_agents: bool = False
    skip_imaging: bool = False
    skip_ontology: bool = False
    skip_activator: bool = False
    skip_quality_measures: bool = False
    require_bronze_clinical_fhir: bool = False
    require_bronze_imaging_dicom: bool = False
    skip_phase7: bool = False
    skip_payer_rti: bool = False
    skip_payer_activator: bool = False
    skip_ops_agent: bool = False
    skip_graph_agent: bool = False
    payer_ops_email: str = ""
    claim_event_rate_per_minute: int = 60
    dicom_toolkit_path: str = ""
    phase7_only: bool = False
    phase2_only: bool = False
    phase3_only: bool = False
    phase4_only: bool = False
    continue_from_instance_id: str = ""

    @model_validator(mode="after")
    def validate_patient_data_mode(self) -> "DeployRequest":
        if self.reuse_patients and self.reseed_data:
            raise ValueError("reuse_patients and reseed_data are mutually exclusive")
        if self.use_cached_synthea:
            self.patient_count = 100
        return self

    # Appended to preserve the existing request contract and saved configurations.
    deploy_databricks: bool = False
    databricks_environment: str = "dev"
    databricks_admin_group: str = ""
    deploy_rayfin_apps: bool = False
    deploy_cardiology: bool = False
    cardiology_location: str = "eastus2"
    cardiology_prefix: str = ""
    cardiology_app_users: list[str] = []
    cardiology_reviewer_users: list[str] = []
    cardiology_chat_model: str = ""
    cardiology_chat_model_version: str = ""
    researcher_persona_nurse_upn: str = ""
    @model_validator(mode="after")
    def validate_addons(self) -> "DeployRequest":
        if self.databricks_environment not in {"dev", "test", "prod"}:
            raise ValueError("databricks_environment must be dev, test or prod")
        for field in ("databricks_admin_group", "cardiology_prefix", "cardiology_chat_model", "cardiology_chat_model_version", "researcher_persona_nurse_upn"):
            value = getattr(self, field)
            if value and not re.fullmatch(r"[A-Za-z0-9_. @-]{1,128}", value):
                raise ValueError(f"{field} contains unsupported characters")
        if not re.fullmatch(r"[a-z][a-z0-9]{1,30}", self.cardiology_location):
            raise ValueError("cardiology_location must be an Azure region name")
        if self.cardiology_prefix and not re.fullmatch(r"[a-z][a-z0-9]{2,11}", self.cardiology_prefix):
            raise ValueError("cardiology_prefix must be 3–12 lowercase letters/digits, starting with a letter")
        if bool(self.cardiology_chat_model) != bool(self.cardiology_chat_model_version):
            raise ValueError("cardiology_chat_model and cardiology_chat_model_version must be supplied together")
        for field in ("cardiology_app_users", "cardiology_reviewer_users"):
            users = list(dict.fromkeys(u.strip() for u in getattr(self, field)))
            if any(not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", u) for u in users):
                raise ValueError(f"{field} must contain sign-in UPNs")
            setattr(self, field, users)
        if not {u.lower() for u in self.cardiology_reviewer_users}.issubset({u.lower() for u in self.cardiology_app_users}):
            raise ValueError("Cardiology reviewers must also be included in cardiology_app_users")
        if self.scaffolding_only and (self.deploy_databricks or self.deploy_cardiology or self.deploy_rayfin_apps):
            raise ValueError("Add-ons require a populated deployment, not scaffolding-only mode")
        if self.deploy_databricks and any((self.phase2_only, self.phase3_only, self.phase4_only, self.phase7_only)):
            raise ValueError("Databricks must be selected for a full deployment or added after completion")
        return self


def _apply_scaffolding_only(req: DeployRequest) -> None:
    """Disable every producer and data-dependent extension while retaining deployable infrastructure."""
    if not req.scaffolding_only:
        return
    req.reuse_patients = False
    req.reseed_data = False
    req.use_cached_synthea = False
    req.skip_synthea = True
    req.skip_device_assoc = True
    req.skip_dicom = True
    req.skip_fhir_export = True
    req.skip_rti_phase2 = True
    req.skip_hds_pipelines = True
    req.skip_hds_source = False
    req.skip_data_agents = True
    req.skip_imaging = True
    req.skip_ontology = True
    req.skip_activator = True
    req.skip_quality_measures = True
    req.skip_payer_activator = True


def _apply_reseed_data(req: DeployRequest) -> None:
    """Force every producer required for an authoritative FHIR replacement."""
    if not req.reseed_data:
        return
    req.reuse_patients = False
    req.skip_fhir = False
    req.skip_synthea = False
    req.skip_device_assoc = False
    req.skip_fhir_export = False
    req.skip_hds_pipelines = False


def _ensure_deployment_policy_tags(req: DeployRequest) -> None:
    """Mutate a deploy request so stored config and launched process carry required policy tags."""
    req.tags = normalize_policy_tags(req.tags)


def now_iso():
    return datetime.now(timezone.utc).isoformat()

def _merge_substep_state(existing: dict, incoming: dict) -> bool:
    """Merge a node update while rejecting stale progress after a terminal event."""
    prior_status = str(existing.get("status") or "")
    incoming_status = str(incoming.get("status") or "")
    is_terminal = prior_status in {"failed", "warning", "succeeded", "skipped"}
    is_non_terminal_update = incoming_status in {"running", "pending"}
    prior_attempt = int(existing.get("attempt") or 1)
    incoming_attempt = int(incoming.get("attempt") or prior_attempt)
    is_new_attempt = incoming_attempt > prior_attempt
    if is_terminal and is_non_terminal_update and not is_new_attempt:
        return False
    if is_new_attempt:
        existing.pop("finishedAt", None)
        existing.pop("duration", None)
    for key, value in incoming.items():
        if key in {"status", "updatedAt", "durationSeconds", "attempt"} or value not in (None, ""):
            existing[key] = value
    return True

def _workspace_id_from_url(value: str) -> str:
    if not value:
        return ""
    match = _re.search(r"app\.fabric\.microsoft\.com/groups/([0-9a-fA-F-]{36})", value)
    return match.group(1) if match else ""


def _record_names_subscription(dep: dict, subscription_id: str) -> bool:
    """Whether a run record names exactly ``subscription_id``.

    At least one recorded subscription (``customStatus.subscriptionId``, ``customStatus.deployConfig`` or the root
    ``config``) must be present and every recorded one must equal it after trim/lowercase. A record rebuilt from a
    state-tracking ledger inferred its IDs from a sign-in, so it never names a subscription.
    """
    target = str(subscription_id or "").strip().lower()
    cs = dep.get("customStatus")
    if not target or not isinstance(cs, dict) or cs.get("reconciledFrom") == "state-tracking":
        return False
    recorded = set()
    for source, key in ((cs, "subscriptionId"), (cs.get("deployConfig"), "expected_subscription_id"),
                        (dep.get("config"), "expected_subscription_id")):
        if isinstance(source, dict):
            value = str(source.get(key) or "").strip().lower()
            if value:
                recorded.add(value)
    return recorded == {target}


def _record_names_target(dep: dict, tenant_id: str, subscription_id: str) -> bool:
    """Whether a run record was recorded for exactly this tenant and subscription.

    The strict pair contract of ``shared.database._deployment_matches_target``: ``customStatus`` (``expectedTenantId``/
    ``subscriptionId``), ``customStatus.deployConfig`` and the root ``config`` (``expected_tenant_id``/
    ``expected_subscription_id``) must each be a mapping when present, with string or missing IDs; every recorded ID must
    equal the target after trim/lowercase, and one source must hold both. A pair is never assembled from two sources, and a
    record rebuilt from a state-tracking ledger never matches.
    """
    tenant = str(tenant_id or "").strip().lower()
    subscription = str(subscription_id or "").strip().lower()
    cs = dep.get("customStatus")
    if not tenant or not subscription or not isinstance(cs, dict) or cs.get("reconciledFrom") == "state-tracking":
        return False
    sources = [(cs, "expectedTenantId", "subscriptionId")]
    for owner, key in ((cs, "deployConfig"), (dep, "config")):
        if key in owner:
            sources.append((owner[key], "expected_tenant_id", "expected_subscription_id"))
    complete_pair = False
    for source, tenant_key, subscription_key in sources:
        if not isinstance(source, dict):
            return False
        recorded = []
        for key in (tenant_key, subscription_key):
            value = source.get(key)
            if value is not None and not isinstance(value, str):
                return False
            recorded.append((value or "").strip().lower())
        recorded_tenant, recorded_subscription = recorded
        if (recorded_tenant and recorded_tenant != tenant) or (recorded_subscription and recorded_subscription != subscription):
            return False
        complete_pair = complete_pair or bool(recorded_tenant and recorded_subscription)
    return complete_pair


def _persisted_workspace_id(subscription_id: str, ws_name: str) -> str:
    """Recover a Fabric workspace id from persisted run links/logs when live Fabric API is blocked.

    Only runs that recorded ``subscription_id`` are read: a same-named workspace of another subscription, or of a
    run with no or disagreeing recorded subscriptions, is never reported for this one.
    """
    if not ws_name or not subscription_id:
        return ""

    workspace_id_pattern = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

    def extract_workspace_id(value: object) -> str:
        text = str(value or "")
        from_url = _workspace_id_from_url(text)
        if from_url:
            return from_url
        if ws_name not in text:
            return ""
        match = workspace_id_pattern.search(text)
        return match.group(0) if match else ""

    matching = []
    for dep in deployments.values():
        cs = dep.get("customStatus") or {}
        if cs.get("workspaceName") == ws_name and _record_names_subscription(dep, subscription_id):
            matching.append(dep)
    matching.sort(key=lambda dep: dep.get("lastUpdatedTime") or dep.get("createdTime") or "", reverse=True)

    for dep in matching:
        cs = dep.get("customStatus") or {}
        for source in (cs.get("links") or {}, cs.get("resources") or {}):
            if not isinstance(source, dict):
                continue
            for value in source.values():
                workspace_id = extract_workspace_id(value)
                if workspace_id:
                    return workspace_id
        output = dep.get("output") or {}
        resources = output.get("resources") if isinstance(output, dict) else None
        if isinstance(resources, dict):
            for value in resources.values():
                workspace_id = extract_workspace_id(value)
                if workspace_id:
                    return workspace_id

    log_dir = DATA_DIR / "logs"
    for dep in matching:
        instance_id = dep.get("instanceId") or dep.get("id") or ""
        log_file = log_dir / f"{instance_id}.jsonl"
        if not log_file.exists():
            continue
        try:
            with log_file.open("r", encoding="utf-8") as f:
                for line in f:
                    workspace_id = extract_workspace_id(line)
                    if workspace_id:
                        return workspace_id
        except Exception as ex:
            logger.debug("Could not scan deployment log %s for workspace id: %s", log_file, ex)

    return ""


def _workspace_state_from_persisted_link(subscription_id: str, ws_name: str) -> dict | None:
    workspace_id = _persisted_workspace_id(subscription_id, ws_name)
    if not workspace_id:
        return None
    return {
        "name": ws_name,
        "exists": True,
        "id": workspace_id,
        "status": "exists_cached",
        "url": f"https://app.fabric.microsoft.com/groups/{workspace_id}",
        "warning": "Live Fabric workspace query blocked; using persisted deployment link.",
    }

def _record_subscription(cs: dict) -> str:
    """The subscription a run record's cloud reads are pinned to: the teardown's ``subscriptionId`` or the
    deployment's validated ``expected_subscription_id``. Empty for legacy records that recorded neither."""
    return str(cs.get("subscriptionId") or (cs.get("deployConfig") or {}).get("expected_subscription_id") or "").strip()


def _record_read_target(cs: dict) -> tuple[str, str, str]:
    """Return (subscription, workspace, resource group) a run record's cloud reads are pinned to.

    A record that names a target but has no subscription is refused (409): reading it through the
    Azure CLI default could report another subscription's estate or a false deletion.
    """
    workspace = cs.get("workspaceName") or ""
    group = cs.get("resourceGroupName") or ""
    subscription_id = _record_subscription(cs)
    if (workspace or group) and not subscription_id:
        raise HTTPException(409, "This legacy run has no pinned subscription; its cloud state is never read from the Azure CLI default subscription")
    return subscription_id, workspace, group


def _pinned_fabric_client(subscription_id: str):
    """Fabric client whose tokens come from ``az account get-access-token --subscription``, never the ambient account."""
    from azure.identity import AzureCliCredential
    from shared.fabric_client import FabricClient
    if not subscription_id:
        raise ValueError("a subscription is required: Fabric is never read with the ambient credential")
    return FabricClient(credential=AzureCliCredential(subscription=subscription_id))


def _require_read_subscription(subscription_id: str, ws_name: str, rg_name: str) -> None:
    if (ws_name or rg_name) and not subscription_id:
        raise ValueError("a subscription is required: cloud state is never read from the Azure CLI default subscription")


def _cloud_state_sync(subscription_id: str, ws_name: str = "", rg_name: str = "") -> dict:
    _require_read_subscription(subscription_id, ws_name, rg_name)
    state = {
        "workspace": {"name": ws_name, "exists": None, "id": "", "status": "unknown"},
        "resourceGroup": {"name": rg_name, "exists": None, "provisioningState": "unknown", "status": "unknown"},
        "checkedAt": now_iso(),
    }
    if ws_name:
        try:
            ws = _pinned_fabric_client(subscription_id).find_workspace(ws_name, max_retries=1)
            state["workspace"].update({"exists": ws is not None, "id": ws.get("id", "") if ws else "", "status": "exists" if ws else "deleted"})
        except Exception as ex:
            persisted = _workspace_state_from_persisted_link(subscription_id, ws_name)
            if persisted:
                state["workspace"].update(persisted)
                logger.info("Fabric workspace '%s' live query blocked; using persisted workspace id %s", ws_name, persisted["id"])
            else:
                state["workspace"].update({"status": "unreachable", "error": str(ex)[:300]})
    if rg_name:
        try:
            exists_proc = _az_run(["az", "group", "exists", "--name", rg_name, "--subscription", subscription_id])
            answer = (exists_proc.stdout or "").strip().lower()
            if exists_proc.returncode != 0 or answer not in {"true", "false"}:
                # Only a successful boolean probe proves presence or absence.
                raise RuntimeError((exists_proc.stderr or exists_proc.stdout or "az group exists failed").strip())
            exists = answer == "true"
            state["resourceGroup"]["exists"] = exists
            if exists:
                show = _az_run(["az", "group", "show", "--name", rg_name, "--subscription", subscription_id,
                                "--query", "properties.provisioningState", "-o", "tsv"])
                provisioning = (show.stdout or "").strip() or "Unknown"
                state["resourceGroup"].update({"provisioningState": provisioning, "status": provisioning.lower()})
            else:
                state["resourceGroup"].update({"provisioningState": "Deleted", "status": "deleted"})
        except Exception as ex:
            state["resourceGroup"].update({"status": "unreachable", "error": str(ex)[:300]})
    return state


def _validation_from_resources(
    resources: dict,
    is_teardown: bool = False,
    deploy_config: dict | None = None,
    runtime_checks: list[dict] | None = None,
) -> dict:
    azure_count = len(resources.get("azure") or [])
    fabric_count = len(resources.get("fabric") or [])
    workspace_exists = bool(resources.get("workspace"))
    unverified = resources.get("unverified") or {}
    if is_teardown:
        # Deletion is proven only by a successful read that found nothing; an unreadable inventory is never "deleted".
        if workspace_exists:
            workspace_check = ("fail", "Workspace still exists")
        elif "fabric" in unverified:
            workspace_check = ("fail", f"Unverified: Fabric inventory could not be read ({unverified['fabric']})")
        else:
            workspace_check = ("pass", "Workspace absent")
        if "azure" in unverified:
            group_check = ("fail", f"Unverified: Azure resource group could not be read ({unverified['azure']})")
        else:
            group_check = ("pass" if azure_count == 0 else "fail", f"{azure_count} Azure resource(s) found")
        checks = [
            {"name": "Fabric workspace deleted", "status": workspace_check[0], "detail": workspace_check[1]},
            {"name": "Azure resource group empty/deleted", "status": group_check[0], "detail": group_check[1]},
        ]
    else:
        checks = [
            {"name": "Fabric workspace exists", "status": "pass" if workspace_exists else "fail", "detail": "Workspace found" if workspace_exists else (
                f"Unverified: Fabric inventory could not be read ({unverified['fabric']})" if "fabric" in unverified else "Workspace missing")},
            {"name": "Fabric items discovered", "status": "pass" if fabric_count > 0 else "warning", "detail": f"{fabric_count} Fabric item(s)"},
            {"name": "Azure resources discovered", "status": "pass" if azure_count > 0 else "warning", "detail": (
                f"Unverified: Azure resource group could not be read ({unverified['azure']})" if "azure" in unverified else f"{azure_count} Azure resource(s)")},
        ]
        if deploy_config:
            checks.extend(feature_presence_checks(resources, deploy_config))
        if runtime_checks:
            checks.extend(runtime_checks)
    return {"passed": all(c["status"] != "fail" for c in checks), "checks": checks, "resources": resources, "checkedAt": now_iso()}


def _reconcile_deployment_completion_from_validation(instance_id: str, dep: dict, validation: dict) -> bool:
    """Persist a completed run state when post-deployment validation has no required failures."""
    runtime_status = dep.get("runtimeStatus")
    if runtime_status not in {"Completed", "Failed", "Terminated"}:
        return False
    cs = dep.get("customStatus") or {}
    if cs.get("runType") == "teardown":
        return False
    if not validation.get("passed"):
        return False

    checks = validation.get("checks") or []
    failed_checks = [check for check in checks if check.get("status") == "fail"]
    if failed_checks:
        return False

    checked_at = validation.get("checkedAt") or now_iso()
    if runtime_status == "Completed":
        output = dep.get("output") if isinstance(dep.get("output"), dict) else {}
        phases = output.get("phases") if isinstance(output.get("phases"), list) else []
        stale_phase_state = any(
            phase.get("status") in {"failed", "warning"}
            or any(step.get("status") in {"failed", "warning", "running"} for step in phase.get("subSteps") or [])
            for phase in phases
        )
        if not str(cs.get("detail") or "").startswith("Live validation attempt") and not stale_phase_state:
            return False
        cs["validatedAt"] = checked_at
        cs["detail"] = f"Post-deployment validation passed: {len(checks)} checks."
        output["status"] = "succeeded"
        for phase in phases:
            if phase.get("status") in {"failed", "warning"}:
                phase["reconciledFrom"] = phase.get("reconciledFrom") or phase.get("status")
                phase["status"] = "succeeded"
                phase["detail"] = "Post-deployment validation passed after repair."
            for step in phase.get("subSteps") or []:
                if step.get("status") in {"failed", "warning", "running"}:
                    step["status"] = "succeeded"
                    step["detail"] = "Post-deployment validation passed after repair."
        dep["output"] = output
        dep["lastUpdatedTime"] = checked_at
        logger.info("Deployment %s stale validation failure state cleared", instance_id)
        return True

    resources = validation.get("resources") or {}
    azure_count = len(resources.get("azure") or [])
    workspace = resources.get("workspace") or {}
    if not workspace:
        return False

    checked_at = validation.get("checkedAt") or now_iso()
    original_status = dep.get("runtimeStatus")
    original_detail = cs.get("detail") or ""
    if not cs.get("validationReconciled"):
        cs["originalRuntimeStatus"] = original_status
        cs["originalFailureDetail"] = original_detail
    cs["validationReconciled"] = True
    cs["validatedAt"] = checked_at
    cs["status"] = "succeeded"
    cs["currentPhase"] = "Deployment Complete"
    cs["detail"] = "Post-deployment validation passed; the prior failed run state was reconciled. Resource discovery warnings remain non-fatal and are preserved in validation details."
    cs["validationSummary"] = {
        "azureResources": azure_count,
        "fabricItems": len(resources.get("fabric") or []),
        "workspaceStatus": workspace.get("status") or "exists",
    }
    total = cs.get("totalPhases") or 0
    if total:
        cs["completedPhases"] = total

    output = dep.get("output") if isinstance(dep.get("output"), dict) else {}
    output["status"] = "succeeded"
    phases = output.get("phases") if isinstance(output.get("phases"), list) else []
    for phase in phases:
        if phase.get("status") in {"failed", "warning"}:
            phase["reconciledFrom"] = phase.get("reconciledFrom") or phase.get("status")
            phase["status"] = "succeeded"
            phase["detail"] = "Post-deployment validation passed after repair."
        for step in phase.get("subSteps") or []:
            if step.get("status") in {"failed", "warning", "running"}:
                step["status"] = "succeeded"
                step["detail"] = "Post-deployment validation passed after repair."
    dep["output"] = output
    dep["runtimeStatus"] = "Completed"
    dep["lastUpdatedTime"] = checked_at
    logger.info("Deployment %s reconciled to Completed from post-deployment validation", instance_id)
    return True


def _normalize_url(raw: str) -> str:
    """Trim common trailing punctuation from captured URLs."""
    return raw.strip().rstrip(",.;)\"]'")


def _extract_deployment_links(message: str) -> dict[str, str]:
    """Extract well-known deployment URLs from log lines."""
    links: dict[str, str] = {}

    report_match = _re.search(r"Report URL:\s*(https?://\S+)", message, flags=_re.IGNORECASE)
    if report_match:
        links["imagingReport"] = _normalize_url(report_match.group(1))

    settings_match = _re.search(r"Settings:\s*(https?://\S+)", message, flags=_re.IGNORECASE)
    if settings_match:
        links["imagingReportSettings"] = _normalize_url(settings_match.group(1))

    viewer_match = _re.search(r"OHIF Viewer(?: \(from Azure\))?\s*:\s*(https?://\S+)", message, flags=_re.IGNORECASE)
    if viewer_match:
        links["ohifViewer"] = _normalize_url(viewer_match.group(1))

    if "azurestaticapps.net" in message.lower() and "ohifViewer" not in links:
        swa_match = _re.search(r"(https?://[^\s]*azurestaticapps\.net\S*)", message, flags=_re.IGNORECASE)
        if swa_match:
            links["ohifViewer"] = _normalize_url(swa_match.group(1))

    return links


def _require_teardown_subscription(jobs: list[TeardownRequest]) -> None:
    missing = [i for i, job in enumerate(jobs) if not job.subscription_id.strip()]
    if missing:
        raise HTTPException(400, f"subscription_id is required for teardown job(s) {missing}: "
                                 "teardown never targets the Azure CLI default subscription")


_ACTIVE_ESTATE_RUN = "Another deployment or teardown is active for this estate"

# Live teardown worker per record. Cancel cannot interrupt a deletion, so liveness comes from the worker, not the status.
_teardown_tasks: dict[str, asyncio.Task] = {}


def _teardown_worker_live(instance_id: str | None) -> bool:
    task = _teardown_tasks.get(instance_id or "")
    return task is not None and not task.done()


def _has_live_worker(instance_id: str) -> bool:
    """True while a teardown or add-on worker of the record still runs, whatever the record's status says."""
    return _teardown_worker_live(instance_id) or any(not task.done() for task in _addon_tasks.get(instance_id, ()))


def _holds_local_work(instance_id: str, record: dict | None) -> bool:
    """True while history must keep the record: a live worker, or a local Running/Pending run.

    Removing such a record would hide the work from ``_require_estate_idle`` and admit a conflicting run.
    """
    if _has_live_worker(instance_id):
        return True
    if record is None:
        return False
    return record.get("runtimeStatus") in {"Running", "Pending"} and not (record.get("customStatus") or {}).get("importedFrom")


def _estate_key(name: str | None) -> str:
    return (name or "").strip().casefold()


def _require_estate_idle(workspace_name: str | None, resource_group_name: str | None, exclude: dict | None = None) -> None:
    """Refuse (409) a new run while another local run targets the same estate.

    A run is active while ``_holds_local_work`` says so: its record is a local Running/Pending run, or it has a
    live teardown or add-on worker whatever the record's status or provenance says (add-ons run under a
    Completed base record; a teardown worker keeps deleting whatever the record says).
    The estate is the Fabric workspace name or the resource group name; names compare case-insensitively and
    empty names never match. Imported peer-sandbox history without local work and teardown-batch parent
    records never block.
    Callers must not ``await`` between this check and inserting their record into ``deployments``, so the
    check and the reservation are atomic on the event loop.
    """
    workspace, group = _estate_key(workspace_name), _estate_key(resource_group_name)
    if not (workspace or group):
        return
    for instance_id, other in deployments.items():
        if other is exclude or not _holds_local_work(instance_id, other):
            continue
        other_cs = other.get("customStatus") or {}
        if other_cs.get("runType") == "teardownBatch":
            continue
        if (workspace and _estate_key(other_cs.get("workspaceName")) == workspace) or (
            group and _estate_key(other_cs.get("resourceGroupName")) == group
        ):
            raise HTTPException(409, _ACTIVE_ESTATE_RUN)


@app.post("/api/teardown/start")
async def start_teardown(req: TeardownRequest):
    _require_teardown_subscription([req])
    _require_estate_idle(req.fabric_workspace_name, req.resource_group_name)
    now_local = datetime.now()
    timestamp = now_local.strftime("%Y%m%d-%H%M%S")
    import random
    suffix = random.randint(1000, 9999)
    teardown_mode = "teardownFull" if (req.delete_workspace and req.delete_azure_rg) else "teardownPartial"
    instance_id = f"{teardown_mode}-{timestamp}-{suffix}"

    teardown_targets = []
    if req.fabric_workspace_name:
        teardown_targets.append(req.fabric_workspace_name)
    if req.resource_group_name:
        teardown_targets.append(req.resource_group_name)
    teardown_display_name = " + ".join(teardown_targets) if teardown_targets else "Teardown"

    deployment = {
        "instanceId": instance_id,
        "name": "teardown_orchestrator",
        "runtimeStatus": "Running",
        "createdTime": now_iso(),
        "lastUpdatedTime": now_iso(),
        "customStatus": {
            "currentPhase": "Starting Teardown",
            "status": "running",
            "cloudStatus": "submitted",
            "detail": "",
            "completedPhases": 0,
            "totalPhases": 4,
            "resources": {},
            "workspaceName": req.fabric_workspace_name,
            "resourceGroupName": req.resource_group_name,
            "subscriptionId": req.subscription_id,
            "expectedTenantId": req.expected_tenant_id,
            "frontEndResourceGroups": req.front_end_resource_groups,
            "runType": "teardown",
            "teardownMode": teardown_mode,
            "displayName": teardown_display_name,
            "logs": [],
        },
        "output": None,
    }
    deployments[instance_id] = deployment
    save_state()

    # Run teardown in background; the estate stays reserved until this worker exits.
    _teardown_tasks[instance_id] = _create_logged_task(_run_teardown(instance_id, req), name=f"teardown:{instance_id}")

    logger.info("Teardown started: %s (workspace=%s, rg=%s)",
                instance_id, req.fabric_workspace_name, req.resource_group_name)
    return {"instanceId": instance_id, "statusUrl": f"/api/deploy/{instance_id}/status"}


@app.post("/api/teardown/batch/start")
async def start_teardown_batch(req: TeardownBatchRequest):
    batch_id = f"teardownBatch-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"
    _require_teardown_subscription(req.jobs)  # reject the whole batch before any job starts
    workspaces: set[str] = set()
    groups: set[str] = set()
    for job in req.jobs:
        _require_estate_idle(job.fabric_workspace_name, job.resource_group_name)
        workspace, group = _estate_key(job.fabric_workspace_name), _estate_key(job.resource_group_name)
        if (workspace and workspace in workspaces) or (group and group in groups):
            raise HTTPException(409, "Teardown batch jobs must target different workspaces and resource groups")
        workspaces.add(workspace)
        groups.add(group)
    # start_teardown never awaits, so no other request can start a run between these checks and the jobs.
    children = []
    for job in req.jobs:
        result = await start_teardown(job)
        children.append(result["instanceId"])
    display = f"{len(children)} teardown job(s)"
    deployments[batch_id] = {
        "instanceId": batch_id,
        "name": "teardown_batch",
        "runtimeStatus": "Running",
        "createdTime": now_iso(),
        "lastUpdatedTime": now_iso(),
        "customStatus": {
            "currentPhase": "Batch Teardown",
            "status": "running",
            "detail": display,
            "completedPhases": 0,
            "totalPhases": len(children),
            "resources": {},
            "runType": "teardownBatch",
            "displayName": display,
            "childInstanceIds": children,
            "logs": [],
        },
        "output": {"status": "running", "phases": [], "resources": {}},
    }
    save_state()
    return {"batchId": batch_id, "instanceIds": children, "statusUrl": f"/api/teardown/batch/{batch_id}"}


@app.get("/api/teardown/batch/{batch_id}")
async def get_teardown_batch(batch_id: str):
    batch = deployments.get(batch_id)
    if not batch:
        raise HTTPException(404, "Batch not found")
    child_ids = (batch.get("customStatus") or {}).get("childInstanceIds") or []
    children = [deployments[i] for i in child_ids if i in deployments]
    completed = sum(1 for child in children if child.get("runtimeStatus") == "Completed")
    failed = sum(1 for child in children if child.get("runtimeStatus") in {"Failed", "Terminated"})
    running = len(children) - completed - failed
    cs = batch["customStatus"]
    cs["completedPhases"] = completed
    cs["totalPhases"] = len(children)
    if running == 0:
        batch["runtimeStatus"] = "Completed" if failed == 0 else "Failed"
        cs["status"] = "succeeded" if failed == 0 else "failed"
    batch["lastUpdatedTime"] = now_iso()
    save_state()
    return {"batch": batch, "children": children, "summary": {"completed": completed, "failed": failed, "running": running, "total": len(children)}}


def _remove_deployment_state(workspace_name: str, log) -> None:
    """Drop a torn-down workspace's Deploy-All ledger so a redeploy under that name starts fresh
    (the ledger marks steps as already done). Mirrors Teardown-All.ps1."""
    if not workspace_name or Path(workspace_name).name != workspace_name:
        return
    repo = Path(__file__).resolve().parent.parent
    name = f".deployment-state-{workspace_name}.json"
    for path in (state_dir(repo) / name, repo / name):
        if path.is_file():
            path.unlink()
            log("info", f"Removed deployment state {path}")


async def _run_teardown(instance_id: str, req: TeardownRequest):
    """Run the shared ownership-aware teardown (``shared.full_teardown``) as an independent task.

    Every Azure, Graph, Fabric and Databricks token is pinned to ``req.subscription_id``. The module
    runs on a worker thread; its phase and log reports are applied to the deployment record on the
    event loop, so concurrent teardowns never mutate shared state from another thread.
    """
    from shared.full_teardown import (PHASE_FRONT_END_GROUPS, PHASE_MAIN_GROUP, AzureCliTokens,
                                      DeploymentTeardown, TeardownRefused, TeardownSpec)

    deployment = deployments[instance_id]
    cs = deployment["customStatus"]
    logs: list[dict] = []
    phases: list[dict] = []
    loop = asyncio.get_running_loop()
    start = time.time()

    def apply_log(level: str, message: str) -> None:
        logs.append({"timestamp": datetime.now(timezone.utc).isoformat(), "level": level, "message": message})
        cs["logs"] = logs[-200:]
        cs["detail"] = message
        deployment["lastUpdatedTime"] = now_iso()
        logger.info("[%s] %s", instance_id, message)

    def apply_phase(name: str, status: str) -> None:
        phase = next((p for p in phases if p["phase"] == name), None)
        if phase is None:
            phases.append({"phase": name, "status": status})
        else:
            phase["status"] = status
        if status == "running":
            cs["currentPhase"] = name
            if name in (PHASE_FRONT_END_GROUPS, PHASE_MAIN_GROUP):
                cs["cloudStatus"] = "deleting"
        cs["totalPhases"] = len(phases)
        cs["completedPhases"] = sum(1 for p in phases if p["status"] == "succeeded")
        deployment["output"] = {"status": "running", "phases": phases, "resources": {}}
        deployment["lastUpdatedTime"] = now_iso()
        save_state()

    class _LoopReport:
        def log(self, level: str, message: str) -> None:
            loop.call_soon_threadsafe(apply_log, level, message)

        def phase(self, name: str, status: str) -> None:
            loop.call_soon_threadsafe(apply_phase, name, status)

    spec = TeardownSpec(
        workspace_name=req.fabric_workspace_name, resource_group_name=req.resource_group_name,
        delete_workspace=req.delete_workspace, delete_azure_rg=req.delete_azure_rg,
        subscription_id=req.subscription_id, expected_tenant_id=req.expected_tenant_id,
        front_end_resource_groups=[g.strip() for g in req.front_end_resource_groups if g.strip()],
        discover_front_ends=req.discover_front_ends)
    apply_log("info", f"Starting teardown (workspace='{spec.workspace_name}', rg='{spec.resource_group_name}', "
                      f"subscription={spec.subscription_id})")
    result: dict[str, Any] | None = None
    refused = error = ""
    # Reports reach the loop through call_soon_threadsafe; the coroutine can resume before they
    # are applied, so a late "running" report overwrote the final status. The worker queues a
    # sentinel behind its own reports, and the final status waits for it.
    reports_applied = loop.create_future()

    def run_teardown() -> dict[str, Any]:
        try:
            return DeploymentTeardown(spec, AzureCliTokens(spec.subscription_id), _LoopReport()).run()
        finally:
            loop.call_soon_threadsafe(reports_applied.set_result, None)

    try:
        result = await loop.run_in_executor(None, run_teardown)
    except TeardownRefused as exc:
        refused = str(exc)
    except Exception as exc:
        logger.error("Teardown %s failed: %s", instance_id, exc, exc_info=True)
        error = str(exc)
    await reports_applied

    duration = time.time() - start
    succeeded = result is not None and result.get("status") == "succeeded"
    if succeeded:
        deployment["runtimeStatus"] = "Completed"
        cs.update(status="succeeded", cloudStatus="deleted", currentPhase="Teardown Complete")
        apply_log("success", f"Teardown complete and verified in {duration:.0f}s")
        _remove_deployment_state(spec.workspace_name, apply_log)
    else:
        deployment["runtimeStatus"] = "Failed"
        if refused:
            cs.update(status="failed", cloudStatus="none", currentPhase="Teardown Refused")
            apply_log("error", f"Teardown refused; nothing was deleted: {refused}")
        else:
            cs.update(status="failed", cloudStatus="needs_attention", currentPhase="Teardown Failed")
            failures = (result or {}).get("failures") or [error]
            apply_log("error", f"Teardown finished with {len(failures)} failure(s): {'; '.join(failures)[:500]}")
    cs["completedPhases"] = sum(1 for p in phases if p["status"] == "succeeded")
    cs["totalPhases"] = len(phases)
    deployment["output"] = {
        "status": "succeeded" if succeeded else "failed",
        "phases": phases,
        "resources": {},
        "duration": duration,
        "teardown": result if result is not None else {"status": "refused" if refused else "failed",
                                                        "reason": refused or error},
    }
    deployment["lastUpdatedTime"] = now_iso()
    save_state()
    logger.info("Teardown %s finished (status=%s, %.1fs)", instance_id, cs["status"], duration)
    _teardown_tasks.pop(instance_id, None)


@app.post("/api/deploy/preflight")
async def run_preflight(req: DeployRequest):
    """Run prerequisite checks without starting a deployment."""
    from activities.invoke_powershell import run_preflight as _run_preflight
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(None, _run_preflight, req.model_dump())
    from activities.addons import preflight as addon_preflight
    checks = await asyncio.to_thread(addon_preflight, req.model_dump())
    result["checks"].extend(checks)
    failures = [c["message"] for c in checks if c["status"] == "fail"]
    result["failures"].extend(failures)
    result["passed"] = result["passed"] and not failures
    status_code = 200 if result["passed"] else 422
    return func_response(result, status_code)


# Every live add-on task per deployment: a run started while Databricks is paused runs beside it.
_addon_tasks: dict[str, set[asyncio.Task]] = {}


def _track_addon_task(instance_id: str, task: asyncio.Task) -> None:
    _addon_tasks.setdefault(instance_id, set()).add(task)


def _release_addon_task(instance_id: str, task: asyncio.Task | None) -> bool:
    """Forget ``task``; return True when no other add-on task for the deployment is still live."""
    tasks = _addon_tasks.get(instance_id)
    if tasks is None:
        return True
    tasks.discard(task)
    tasks.difference_update({other for other in tasks if other.done()})
    if tasks:
        return False
    _addon_tasks.pop(instance_id, None)
    return True


_ADDON_OPTIONS = {
    "deploy_databricks", "databricks_environment", "databricks_admin_group", "deploy_rayfin_apps",
    "deploy_cardiology", "cardiology_location", "cardiology_prefix", "cardiology_app_users",
    "cardiology_reviewer_users", "cardiology_chat_model", "cardiology_chat_model_version",
    "researcher_persona_nurse_upn",
}


async def _run_later_addons(
    instance_id: str, config: dict, names: list[str], fresh_export: bool = True,
    pause_capacity: tuple[str, str, str] | None = None,
) -> None:
    """Run add-ons after the base deployment is already Completed.

    Add-ons never gate the base deployment: Databricks identity and metastore propagation can take
    minutes to hours, so the base estate is reported complete first and add-on state is tracked in
    ``customStatus.addons``. ``pause_capacity`` is applied last because Rayfin and cardiology need an
    active Fabric capacity.
    """
    from activities.addons import AddonRunner
    deployment = deployments[instance_id]
    cs = deployment["customStatus"]
    try:
        await AddonRunner(instance_id, config, deployment, save_state, active_processes).run(names, fresh_export=fresh_export)
        cs["detail"] = "Requested add-ons completed."
    except Exception as exc:
        cs["detail"] = f"Add-on failed: {exc}. The completed base deployment is retained."
        for name in names:
            state = cs["addons"][name]
            if state.get("status") in {"pending", "running", "paused"}:
                state.update(status="failed", detail=str(exc))
    finally:
        # Only the last live add-on task of this deployment settles it; a sibling (e.g. a paused
        # Databricks run) may still be working.
        last = _release_addon_task(instance_id, asyncio.current_task())
        if last and deployment.get("runtimeStatus") != "Terminated":
            deployment["runtimeStatus"] = "Completed"
            cs["status"] = "succeeded"
            cs["currentPhase"] = "Deployment Complete"
        if last and pause_capacity and deployment.get("runtimeStatus") == "Completed":
            try:
                await asyncio.get_running_loop().run_in_executor(None, _pause_capacity_sync, *pause_capacity)
                cs["capacityPaused"] = True
            except Exception as exc:
                logger.warning("Failed to auto-pause capacity '%s' after add-ons: %s", pause_capacity[2], exc)
                cs["capacityPauseError"] = str(exc)
        deployment["lastUpdatedTime"] = now_iso()
        save_state()
        try:
            from shared.hosted import touch_hosted_activity
            touch_hosted_activity()
        except Exception:
            pass


@app.post("/api/deploy/{instance_id}/addons")
async def start_addons(instance_id: str, body: dict):
    from activities.addons import ADDON_FLAGS, preflight as addon_preflight
    from pydantic import ValidationError
    deployment = deployments.get(instance_id)
    if not deployment:
        raise HTTPException(404, "Deployment not found")
    names = body.get("addons")
    if not isinstance(names, list) or not names or any(not isinstance(n, str) or n not in ADDON_FLAGS for n in names) or len(set(names)) != len(names):
        raise HTTPException(422, "addons must be a nonempty, unique list of databricks, rayfin or cardiology")
    cs = deployment.get("customStatus") or {}
    addons_map = cs.get("addons") or {}
    dbx_paused_only = (
        instance_id in _addon_tasks
        and deployment.get("runtimeStatus") == "Running"
        and "databricks" not in names
        and (addons_map.get("databricks") or {}).get("status") == "paused"
        and all((addons_map.get(n) or {}).get("status") not in {"running", "pending"} for n in names)
    )
    idle_completed = deployment.get("runtimeStatus") == "Completed" and instance_id not in _addon_tasks
    if not (idle_completed or dbx_paused_only):
        raise HTTPException(409, "Add-ons require a completed deployment with no active run")
    names = [name for name in ADDON_FLAGS if name in names]
    if set(body) - _ADDON_OPTIONS - {"addons"}:
        raise HTTPException(422, "Only add-on options can be changed by this endpoint")
    cs = deployment.get("customStatus") or {}
    config = dict(cs.get("deployConfig") or {})
    if not config.get("expected_subscription_id") or not config.get("expected_tenant_id"):
        raise HTTPException(409, "This legacy deployment has no pinned tenant/subscription configuration")
    _require_estate_idle(cs.get("workspaceName"), cs.get("resourceGroupName"), exclude=deployment)
    if _estate_reserved(_estate_names(cs)):
        raise HTTPException(409, "A continuation for this estate is already starting")
    config.update({key: value for key, value in body.items() if key in _ADDON_OPTIONS})
    config.update({flag: name in names for name, flag in ADDON_FLAGS.items()})
    # Base-run phase filters do not constrain add-later execution.
    config.update(phase2_only=False, phase3_only=False, phase4_only=False, phase7_only=False)
    try:
        config = DeployRequest(**config).model_dump()
    except ValidationError as exc:
        raise HTTPException(422, str(exc)) from exc
    # Reserve before awaiting preflight so simultaneous clicks cannot start twice.
    cs["addonRunBaseCompleted"] = True
    # A paused Databricks sibling keeps the run Running; it may finish (and settle Completed) meanwhile.
    status_before = deployment["runtimeStatus"]
    # Running local add-ons adopts imported peer history: this sandbox now owns the run, so the estate guard,
    # history deletion and peer re-imports must treat it as local from the Pending reservation onward.
    imported_from = cs.pop("importedFrom", None)
    deployment["runtimeStatus"] = "Pending"
    save_state()
    try:
        checks = await asyncio.to_thread(addon_preflight, config)
        failures = [c["message"] for c in checks if c["status"] == "fail"]
        if failures:
            raise HTTPException(422, "; ".join(failures))
    except BaseException:
        deployment["runtimeStatus"] = status_before if instance_id in _addon_tasks else "Completed"
        if imported_from and instance_id not in _addon_tasks:
            cs["importedFrom"] = imported_from  # Nothing ran locally: the record stays the peer's history.
        save_state()
        raise
    cs.setdefault("addons", {}).update({name: {**({} if not isinstance(cs.get("addons", {}).get(name), dict) else {k: v for k, v in cs["addons"][name].items() if k == "resources" and v}), "status": "pending"} for name in names})
    cs["deployConfig"] = {**cs.get("deployConfig", {}), **{key: config[key] for key in _ADDON_OPTIONS}}
    cs["status"] = "running"
    cs["totalPhases"] = cs.get("totalPhases", 0) + len(names)
    deployment["runtimeStatus"] = "Running"
    deployment["lastUpdatedTime"] = now_iso()
    save_state()
    record_deployment_form_history(deployment)
    task = asyncio.create_task(_run_later_addons(instance_id, config, names, fresh_export=("databricks" in names)))
    _track_addon_task(instance_id, task)
    return {"instanceId": instance_id, "addons": names}


@app.post("/api/deploy/{instance_id}/addons/databricks/continue")
async def continue_databricks_addon(instance_id: str):
    from shared.continuations import CONTINUATIONS
    deployment = deployments.get(instance_id)
    if not deployment:
        raise HTTPException(404, "Deployment not found")
    state = (deployment.get("customStatus") or {}).get("addons", {}).get("databricks", {})
    event = CONTINUATIONS.get(instance_id)
    if state.get("status") != "paused" or event is None:
        raise HTTPException(409, "No live Databricks metastore pause exists; restart the add-on if the sandbox restarted")
    event.set()
    return {"instanceId": instance_id, "status": "checking"}


def func_response(data, status_code=200):
    """Helper to return JSON with custom status code."""
    from fastapi.responses import JSONResponse
    return JSONResponse(content=data, status_code=status_code)


def _phase_has_blocking_logs(deployment: dict, phase_name: str) -> bool:
    """Return True when a nominally-successful phase logged errors.

    Some PowerShell sub-scripts print recoverable-looking summaries even after
    native tools failed. Auto-resume must not skip those phases, or repair runs
    can bypass incomplete Fabric RTI/Eventstream/KQL work.
    """
    if not phase_name:
        return False

    instance_id = deployment.get("instanceId", "")
    log_file = DATA_DIR / "logs" / f"{instance_id}.jsonl"
    if not log_file.exists():
        return False

    target_phase = phase_name.upper()
    blocking_markers = (
        "FAILED TO CREATE CLOUD CONNECTION",
        "SKIPPING EVENTSTREAM TOPOLOGY",
        "ERROR: HEALTHCARE DATA SOLUTIONS NOT FOUND",
        "IMAGE NOT FOUND IN ACR",
    )
    from activities.invoke_powershell import tagged_log_severity as _tagged_log_severity

    try:
        with log_file.open("r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if str(entry.get("phase", "")).upper() != target_phase:
                    continue
                message = str(entry.get("message", ""))
                message_upper = message.upper()
                transient_fabric_retry = (
                    ("REQUESTDENIEDBYINBOUNDPOLICY" in message_upper and "RETRY" in message_upper)
                    or ("SHORTCUT AUTH FAILED" in message_upper and "WAITING" in message_upper)
                )
                if transient_fabric_retry:
                    continue
                # Logs written before invoke_powershell honoured Write-Log tags stored
                # "[INFO] ... status: Failed" polls and "[WARN] ... retrying" lines as errors.
                if entry.get("level") == "error" and _tagged_log_severity(message) not in ("info", "warning"):
                    return True
                ratio = _re.search(r"(?:KQL Deployment|Phase 2 Results):\s*(\d+)\s*/\s*(\d+)\s+succeeded", message, flags=_re.IGNORECASE)
                if ratio and int(ratio.group(1)) < int(ratio.group(2)):
                    return True
                if any(marker in message_upper for marker in blocking_markers):
                    return True
    except OSError as ex:
        logger.warning("Could not inspect deployment log %s: %s", log_file, ex)
    return False



def _live_resume_prerequisites(req: DeployRequest, cloud_state: dict) -> dict:
    """Collect live evidence used to decide whether a prior phase can be skipped."""
    evidence: dict = {
        "cloud": cloud_state,
        "azureTypes": set(),
        "azureNames": set(),
        "fabricItems": [],
        "fhirCounts": {"patients": 0, "devices": 0, "exportedFiles": 0, "dicomStudies": 0},
    }
    try:
        resources = _get_deployed_resources_sync(req.expected_subscription_id, req.fabric_workspace_name, req.resource_group_name)
        evidence["azureTypes"] = {str(r.get("fullType") or r.get("type") or "").lower() for r in resources.get("azure") or []}
        evidence["azureNames"] = {str(r.get("name") or "").lower() for r in resources.get("azure") or []}
        evidence["fabricItems"] = resources.get("fabric") or []
    except Exception as ex:
        logger.warning("Resume prerequisite resource query failed: %s", ex)
    if req.resource_group_name and bool((cloud_state.get("resourceGroup") or {}).get("exists")):
        evidence["fhirCounts"] = _query_fhir_counts(req.expected_subscription_id, req.resource_group_name)
    return evidence


def _has_azure_type(evidence: dict, expected: str) -> bool:
    expected = expected.lower()
    return any(expected in resource_type for resource_type in evidence.get("azureTypes", set()))


def _fabric_item_matches(evidence: dict, *needles: str) -> bool:
    haystacks = []
    for item in evidence.get("fabricItems") or []:
        haystacks.append(f"{item.get('name', '')} {item.get('type', '')}".lower())
    return any(any(needle.lower() in value for needle in needles) for value in haystacks)
def _fabric_item_type_matches(evidence: dict, item_type: str, *name_needles: str) -> bool:
    item_type = item_type.lower()
    needles = tuple(needle.lower() for needle in name_needles)
    for item in evidence.get("fabricItems") or []:
        current_type = str(item.get("type") or "").lower()
        current_name = str(item.get("name") or "").lower()
        if current_type == item_type and (not needles or any(needle in current_name for needle in needles)):
            return True
    return False



def _phase_live_prerequisites_ok(req: DeployRequest, phase_name: str, evidence: dict) -> tuple[bool, str]:
    phase_name = phase_name.upper()
    cloud = evidence.get("cloud") or {}
    rg_exists = bool((cloud.get("resourceGroup") or {}).get("exists"))
    workspace_exists = bool((cloud.get("workspace") or {}).get("exists")) or bool(evidence.get("fabricItems"))

    if "FABRIC WORKSPACE" in phase_name:
        return (workspace_exists, "Fabric workspace exists" if workspace_exists else "Fabric workspace not verified")

    if "BASE AZURE INFRASTRUCTURE" in phase_name or "SHARED HDS INFRASTRUCTURE" in phase_name:
        required = (
            "microsoft.containerregistry/registries",
            "microsoft.keyvault/vaults",
            "microsoft.storage/storageaccounts",
            "microsoft.healthcareapis/workspaces",
        )
        missing = [resource_type for resource_type in required if not _has_azure_type(evidence, resource_type)]
        if missing:
            return (False, f"Azure prerequisite resources missing: {', '.join(missing)}")
        return (rg_exists, "Azure prerequisite resources exist" if rg_exists else "Resource group not verified")

    if "FHIR SERVICE + SYNTHEA" in phase_name:
        counts = evidence.get("fhirCounts") or {}
        patients = int(counts.get("patients") or 0)
        devices = int(counts.get("devices") or 0)
        exported = int(counts.get("exportedFiles") or 0)
        if patients <= 0 or devices <= 0 or exported <= 0:
            return (False, f"FHIR prerequisites incomplete: patients={patients}, devices={devices}, exportedFiles={exported}")
        return (True, f"FHIR data/export verified: patients={patients}, devices={devices}, exportedFiles={exported}")

    if "DICOM LOADER" in phase_name or "DICOM SERVICE + LOADER" in phase_name:
        dicom_studies = int((evidence.get("fhirCounts") or {}).get("dicomStudies") or 0)
        if dicom_studies <= 0:
            return (False, "DICOM output container has no studies")
        return (True, f"DICOM output verified: studies={dicom_studies}")

    if "FABRIC RTI" in phase_name:
        if not workspace_exists:
            return (False, "Fabric workspace not verified")
        has_eventstream = _fabric_item_type_matches(evidence, "Eventstream", "masimo", "telemetry")
        has_eventhouse = _fabric_item_type_matches(evidence, "Eventhouse", "masimo") or _fabric_item_type_matches(evidence, "KQLDatabase", "masimo")
        has_dashboard = _fabric_item_type_matches(evidence, "Dashboard", "masimo", "telemetry", "clinical", "alerts") or _fabric_item_type_matches(evidence, "KQLDashboard", "masimo", "telemetry", "clinical", "alerts")
        if has_eventstream and has_eventhouse and has_dashboard:
            return (True, "Fabric RTI Eventstream, Eventhouse/KQL, and dashboard items verified")
        missing = []
        if not has_eventstream:
            missing.append("Masimo Eventstream")
        if not has_eventhouse:
            missing.append("Masimo Eventhouse/KQL database")
        if not has_dashboard:
            missing.append("Masimo dashboard")
        return (False, f"Fabric RTI incomplete: missing {', '.join(missing)}")

    return (True, "No extra live prerequisite check required")



def _apply_success_skips_from_deployment(req: DeployRequest, prior_deploy: dict, mode: str = "Auto-resume") -> bool:
    """Skip only phases that safely succeeded in a specific failed deployment."""
    cloud_state = _cloud_state_sync(req.expected_subscription_id, req.fabric_workspace_name, req.resource_group_name)
    workspace_exists = bool((cloud_state.get("workspace") or {}).get("exists"))
    rg_exists = bool((cloud_state.get("resourceGroup") or {}).get("exists"))
    if not workspace_exists and not rg_exists:
        logger.info(
            "%s disabled for workspace=%s rg=%s because neither target exists in live cloud state",
            mode,
            req.fabric_workspace_name,
            req.resource_group_name,
        )
        return False

    chain: list[dict] = []
    seen_ids: set[str] = set()
    cursor: dict | None = prior_deploy
    while cursor:
        cid = str(cursor.get("instanceId") or "")
        if cid and cid in seen_ids:
            break
        if cid:
            seen_ids.add(cid)
        chain.append(cursor)
        parent_id = str(
            ((cursor.get("customStatus") or {}).get("continuedFrom") or "")
            or (((cursor.get("customStatus") or {}).get("deployConfig") or {}).get("continue_from_instance_id") or "")
        ).strip()
        cursor = deployments.get(parent_id) if parent_id else None
        # The caller vouches for ``prior_deploy``; an ancestor recorded for another (or no) target ends the chain.
        if cursor is not None and not _record_names_target(cursor, req.expected_tenant_id, req.expected_subscription_id):
            logger.info("%s not inheriting phases from %s: it was not recorded for this tenant and subscription", mode, parent_id)
            cursor = None

    # Keep only the latest entry per phase name across the continuation chain: an earlier attempt's
    # failure does not block a phase that a newer attempt completed, and an earlier attempt's success
    # does not hide a re-run that failed.
    latest_by_phase: dict[str, tuple[dict, dict]] = {}
    for dep_item in chain:
        for ph in reversed((dep_item.get("output") or {}).get("phases") or []):
            key = str(ph.get("phase") or "").strip().upper()
            if key and key not in latest_by_phase:
                latest_by_phase[key] = (dep_item, ph)
    phase_entries: list[tuple[dict, dict]] = list(reversed(list(latest_by_phase.values())))
    if not phase_entries:
        return False
    live_evidence = _live_resume_prerequisites(req, cloud_state)

    def safely_succeeded(dep_item: dict, phase: dict) -> bool:
        return (
            phase.get("status") == "succeeded"
            and not phase.get("warnings")
            and not _phase_has_blocking_logs(dep_item, phase.get("phase", ""))
        )

    # -SkipOntology skips every Phase 4 ontology step and Phase 6's DevicePayerOntology, and makes
    # Deploy-All deploy the clinical agents without an ontology. A run that failed at "Ontology-Aware
    # Data Agents" still lists "Phase 4: Ontology" and "Phase 4: Ontology Deployment" as succeeded,
    # so the skip applies only when every one of those steps succeeded.
    ontology_steps = [(d, p) for d, p in phase_entries if "ONTOLOGY" in p.get("phase", "").upper()]
    payer_ontology_done = req.skip_quality_measures or any(
        "CMS QUALITY" in p.get("phase", "").upper() and safely_succeeded(d, p) for d, p in phase_entries
    )
    ontology_complete = bool(ontology_steps) and payer_ontology_done and all(safely_succeeded(d, p) for d, p in ontology_steps)

    applied = False
    # Check each successful phase and enable corresponding skip flags.
    # A phase with error-level logs is not safe to skip: the PowerShell wrapper
    # can otherwise mark a step succeeded after a native sub-command failed.
    for dep_item, p in phase_entries:
        if p.get("status") != "succeeded":
            continue
        if p.get("warnings") or _phase_has_blocking_logs(dep_item, p.get("phase", "")):
            logger.info("%s not skipping phase '%s' from %s because it logged warnings/errors", mode, p.get("phase", ""), dep_item.get("instanceId"))
            continue
        phase_name = p.get("phase", "").upper()
        prereq_ok, prereq_detail = _phase_live_prerequisites_ok(req, phase_name, live_evidence)
        if not prereq_ok:
            if "FHIR SERVICE + SYNTHEA" in phase_name:
                counts = live_evidence.get("fhirCounts") or {}
                patients = int(counts.get("patients") or 0)
                devices = int(counts.get("devices") or 0)
                exported = int(counts.get("exportedFiles") or 0)
                if patients > 0 and devices > 0 and exported <= 0:
                    req.reuse_patients = True
                    req.skip_synthea = True
                    req.skip_device_assoc = True
                    req.skip_fhir_export = False
                    applied = True
                    logger.info(
                        "%s preserving existing FHIR data from phase '%s' in %s but rerunning the catch-up FHIR export: patients=%s, devices=%s, exportedFiles=%s",
                        mode,
                        p.get("phase", ""),
                        dep_item.get("instanceId"),
                        patients,
                        devices,
                        exported,
                    )
                    continue
            logger.info(
                "%s not skipping phase '%s' from %s because live prerequisite validation failed: %s",
                mode,
                p.get("phase", ""),
                dep_item.get("instanceId"),
                prereq_detail,
            )
            continue
        logger.info(
            "%s skipping phase '%s' from %s after live prerequisite validation: %s",
            mode,
            p.get("phase", ""),
            dep_item.get("instanceId"),
            prereq_detail,
        )


        if "BASE AZURE INFRASTRUCTURE" in phase_name:
            req.skip_base_infra = True
        elif "FHIR SERVICE + SYNTHEA" in phase_name:
            req.skip_fhir = True
            req.skip_synthea = True
            req.skip_device_assoc = True
            req.reuse_patients = True
            req.skip_fhir_export = True
        elif "DICOM LOADER" in phase_name or "DICOM SERVICE + LOADER" in phase_name:
            req.skip_dicom = True
        elif "FABRIC RTI ENRICHMENT" in phase_name or "FABRIC RTI (AUTO)" in phase_name or "RTI PHASE 2" in phase_name:
            req.skip_rti_phase2 = True
        elif "FABRIC RTI" in phase_name:
            req.reuse_fabric_rti = True
        elif "HDS SOURCE DEPLOYMENT" in phase_name:
            req.skip_hds_source = True
        elif "HDS PIPELINES" in phase_name:
            req.skip_hds_source = True
            req.skip_hds_pipelines = True
            req.skip_dicom = True
        elif "DATA AGENTS" in phase_name:
            req.skip_data_agents = True
        elif "IMAGING & REPORTING" in phase_name:
            req.skip_imaging = True
        elif "ONTOLOGY" in phase_name:
            if not ontology_complete:
                logger.info("%s not skipping phase '%s' from %s because not every ontology step succeeded", mode, p.get("phase", ""), dep_item.get("instanceId"))
                continue
            req.skip_ontology = True
        elif "DATA ACTIVATOR" in phase_name:
            req.skip_activator = True
        elif "CMS QUALITY" in phase_name:
            req.skip_quality_measures = True
        else:
            continue
        applied = True

    logger.info("%s activated: loaded successful phases from %s. Applied skips: base_infra=%s, fhir=%s, dicom=%s, fabric=%s, reuse_rti=%s, rti2=%s, hds=%s, agents=%s, imaging=%s, ontology=%s, activator=%s, quality=%s",
                mode, prior_deploy["instanceId"], req.skip_base_infra, req.skip_fhir, req.skip_dicom, req.skip_fabric, req.reuse_fabric_rti, req.skip_rti_phase2, req.skip_hds_pipelines, req.skip_data_agents, req.skip_imaging, req.skip_ontology, req.skip_activator, req.skip_quality_measures)
    return applied


def _apply_live_continuation_skips(req: DeployRequest, prior_deploy: dict, mode: str = "Continue-from-failure") -> bool:
    """Derive safe continuation skips from live cloud state when old run output is missing."""
    cloud_state = _cloud_state_sync(req.expected_subscription_id, req.fabric_workspace_name, req.resource_group_name)
    for label, name, state in (
        ("Fabric workspace", req.fabric_workspace_name, cloud_state.get("workspace") or {}),
        ("resource group", req.resource_group_name, cloud_state.get("resourceGroup") or {}),
    ):
        if name and state.get("exists") is None:
            raise HTTPException(503, f"{mode}: could not verify {label} '{name}' ({state.get('error') or state.get('status')}); existing data cannot be confirmed, so nothing was started. Retry.")
    workspace_exists = bool((cloud_state.get("workspace") or {}).get("exists"))
    rg_exists = bool((cloud_state.get("resourceGroup") or {}).get("exists"))
    if not workspace_exists and not rg_exists:
        logger.info(
            "%s live fallback disabled for %s because neither workspace nor resource group is verified",
            mode,
            prior_deploy.get("instanceId"),
        )
        return False

    evidence = _live_resume_prerequisites(req, cloud_state)
    applied = False
    if rg_exists:
        required_types = (
            "microsoft.containerregistry/registries",
            "microsoft.keyvault/vaults",
            "microsoft.storage/storageaccounts",
            "microsoft.healthcareapis/workspaces",
        )
        if all(_has_azure_type(evidence, resource_type) for resource_type in required_types):
            req.skip_base_infra = True
            applied = True

    counts = evidence.get("fhirCounts") or {}
    if rg_exists and not counts.get("countsVerified"):
        raise HTTPException(503, f"{mode}: could not verify FHIR patient/device counts in '{req.resource_group_name}'; existing data cannot be confirmed, so nothing was started. Retry.")
    patients = int(counts.get("patients") or 0)
    devices = int(counts.get("devices") or 0)
    exported = int(counts.get("exportedFiles") or 0)
    dicom_studies = int(counts.get("dicomStudies") or 0)

    if patients > 0 and devices > 0:
        req.reuse_patients = True
        req.skip_synthea = True
        req.skip_device_assoc = True
        applied = True
        if exported > 0 or req.skip_hds_pipelines:
            req.skip_fhir = True
            req.skip_fhir_export = True
        elif not req.skip_fhir_export:
            # Keep -SkipFhir false so Deploy-All runs its catch-up FHIR $export
            # without regenerating Synthea or reloading existing patients.
            req.skip_fhir = False
            req.skip_fhir_export = False
    if dicom_studies > 0:
        req.skip_dicom = True
        applied = True

    logger.info(
        "%s live fallback for %s applied=%s: base_infra=%s, reuse_patients=%s, skip_synthea=%s, skip_fhir=%s, skip_dicom=%s, patients=%s, devices=%s, exportedFiles=%s, dicomStudies=%s",
        mode,
        prior_deploy.get("instanceId"),
        applied,
        req.skip_base_infra,
        req.reuse_patients,
        req.skip_synthea,
        req.skip_fhir,
        req.skip_dicom,
        patients,
        devices,
        exported,
        dicom_studies,
    )
    return applied



def _apply_prior_success_skips(req: DeployRequest):
    """Resume the most recent deployment of this tenant and subscription with the same workspace or RG when it
    failed, skipping the phases that completed successfully in it. A newer completed run means the estate is whole,
    so an older failure must not shape a new start. A same-named run recorded for another (or no) target is ignored.
    """
    for dep in sorted(deployments.values(), key=lambda d: d.get("createdTime", ""), reverse=True):
        cs = dep.get("customStatus") or {}
        if not _record_names_target(dep, req.expected_tenant_id, req.expected_subscription_id):
            continue
        if cs.get("workspaceName") == req.fabric_workspace_name or cs.get("resourceGroupName") == req.resource_group_name:
            if dep.get("runtimeStatus") in ["Failed", "Terminated"]:
                _apply_success_skips_from_deployment(req, dep)
            return


@app.post("/api/deploy/start")
async def start_deploy(req: DeployRequest):
    from activities.addons import preflight as addon_preflight
    _require_estate_idle(req.fabric_workspace_name, req.resource_group_name)  # fail fast before slow preflight
    source_deploy = None
    if req.continue_from_instance_id:
        source_deploy = deployments.get(req.continue_from_instance_id)
        if not source_deploy:
            raise HTTPException(404, "Continuation source deployment not found")
        if not _record_names_target(source_deploy, req.expected_tenant_id, req.expected_subscription_id):
            raise HTTPException(409, "Continuation source deployment was not recorded for this tenant and subscription")
        if source_deploy.get("runtimeStatus") not in ["Failed", "Terminated"]:
            raise HTTPException(409, "Continuation source deployment is not failed or terminated")
    checks = await asyncio.to_thread(addon_preflight, req.model_dump())
    failures = [c["message"] for c in checks if c["status"] == "fail"]
    if failures:
        raise HTTPException(422, "; ".join(failures))
    _apply_scaffolding_only(req)
    _apply_reseed_data(req)
    # Continue-from-failure uses the exact failed source run. Default starts keep
    # the older auto-resume behavior: skip safe successes from the latest failed
    # deployment with the same workspace or resource group.
    if not req.phase7_only:
        if source_deploy is not None:
            _apply_success_skips_from_deployment(req, source_deploy, "Continue-from-failure")
            _apply_live_continuation_skips(req, source_deploy, "Continue-from-failure")
        else:
            _apply_prior_success_skips(req)

    # Auto-resume may update reuse/skip fields; explicit zero-data or reseed mode wins.
    _apply_scaffolding_only(req)
    _apply_reseed_data(req)
    _ensure_deployment_policy_tags(req)
    if req.skip_fhir and not req.skip_dicom:
        req.skip_dicom = True
        logger.warning("SkipFhir implies SkipDicom because DICOM loading requires a FHIR endpoint")

    selected_synth_clinical = not req.skip_hds_pipelines and not req.skip_fhir and not req.skip_synthea
    selected_synth_imaging = not req.skip_hds_pipelines and not req.skip_dicom
    req.require_bronze_clinical_fhir = selected_synth_clinical or req.require_bronze_clinical_fhir
    req.require_bronze_imaging_dicom = selected_synth_imaging or req.require_bronze_imaging_dicom

    # Hard gate on local auth/tooling readiness before launch.
    auth_context = await asyncio.get_event_loop().run_in_executor(None, _get_auth_context_sync)
    if not auth_context.get("ready", False):
        issues = auth_context.get("issues", [])
        return func_response(
            {
                "error": "Deployment blocked: local Azure auth context is not ready.",
                "issues": issues,
                "authContext": auth_context,
            },
            status_code=422,
        )

    # Build descriptive instance ID: P<milestones>-<datetime>
    # Milestone numbers encode which progress-bar milestones are active:
    #   1 = Data Fabric Foundation, 2 = Active Patient Telemetry,
    #   3 = Multimodal Cohorting & Imaging, 4 = Connected Semantic Intelligence,
    #   5 = Bedside Alerting & Action, 6 = CMS Quality & Performance, 7 = Payer RTI & Ops
    now_local = datetime.now()
    timestamp = now_local.strftime("%Y%m%d-%H%M%S")

    # Determine active milestones from config flags
    if req.phase7_only:
        milestones = [7]
    else:
        milestones = [1]  # Milestone 1: Data Fabric Foundation (always active)
        if not req.skip_fabric:
            milestones.append(2)  # Milestone 2: Active Patient Telemetry
        if not (req.skip_dicom and req.skip_imaging and req.skip_hds_pipelines):
            milestones.append(3)  # Milestone 3: Multimodal Cohorting & Imaging
        if not (req.skip_data_agents and req.skip_ontology):
            milestones.append(4)  # Milestone 4: Connected Semantic Intelligence
        if not req.skip_activator:
            milestones.append(5)  # Milestone 5: Bedside Alerting & Action
        if not req.skip_quality_measures:
            milestones.append(6)  # Milestone 6: Population Health & Quality
        if not req.skip_phase7:
            milestones.append(7)  # Milestone 7: Payer RTI & Ops

    phase_label = "P" + "".join(str(m) for m in milestones)

    instance_id = f"{phase_label}-{timestamp}"
    deployment = {
        "instanceId": instance_id,
        "name": "deploy_all_orchestrator",
        "runtimeStatus": "Running",
        "createdTime": now_iso(),
        "lastUpdatedTime": now_iso(),
        "customStatus": {
            "currentPhase": "Starting",
            "status": "running",
            "detail": "",
            "completedPhases": 0,
            "totalPhases": 16,
            "resources": {},
            "logs": [],
            "subStepsByPhase": {},
            "workspaceName": req.fabric_workspace_name,
            "resourceGroupName": req.resource_group_name,
            "capacityName": req.capacity_name,
            "capacityResourceGroup": req.capacity_resource_group,
            "capacitySubscriptionId": req.capacity_subscription_id,
            "pauseCapacityAfterDeploy": req.pause_capacity_after_deploy,
            "continuedFrom": req.continue_from_instance_id,
            "links": {
                "azurePortal": f"https://portal.azure.com/#@/resource/subscriptions//resourceGroups/{req.resource_group_name}" if req.resource_group_name else "",
                "fabricWorkspace": f"https://app.fabric.microsoft.com/groups?experience=fabric-developer&name={req.fabric_workspace_name}" if req.fabric_workspace_name else "",
                "imagingReport": "",
                "imagingReportSettings": "",
                "ohifViewer": "",
            },
            "deployConfig": req.model_dump(),
        },
        "output": None,
    }
    # Re-check after the last await: no await follows until the record is inserted.
    _require_estate_idle(req.fabric_workspace_name, req.resource_group_name)
    deployments[instance_id] = deployment
    save_state()
    record_deployment_form_history(deployment)
    # Run deployment in background
    _create_logged_task(_run_deploy(instance_id, req), name=f"deploy:{instance_id}")

    logger.info("Deployment started: %s (workspace=%s, rg=%s)",
                instance_id, req.fabric_workspace_name, req.resource_group_name)
    return {"instanceId": instance_id, "statusUrl": f"/api/deploy/{instance_id}/status"}


@app.post("/api/deploy/{instance_id}/continue-phase7")
async def continue_phase7(instance_id: str, req: Phase7ContinuationRequest | None = None):
    dep = deployments.get(instance_id)
    if not dep:
        raise HTTPException(404, "Instance not found")
    prior_config = ((dep.get("customStatus") or {}).get("deployConfig") or {}).copy()
    if not prior_config:
        raise HTTPException(422, "No deployment configuration is stored for this run")
    prior_config.update({
        "phase7_only": True,
        "skip_phase7": False,
        "skip_payer_rti": False,
        "skip_payer_activator": False,
        "skip_ops_agent": False,
        "skip_graph_agent": False,
    })
    if req:
        if req.alert_email:
            prior_config["alert_email"] = req.alert_email
        if req.payer_ops_email:
            prior_config["payer_ops_email"] = req.payer_ops_email
        prior_config["claim_event_rate_per_minute"] = req.claim_event_rate_per_minute
    return await start_deploy(DeployRequest(**prior_config))

class ContinueFailedRequest(BaseModel):
    expected_tenant_id: str = ""
    expected_subscription_id: str = ""

# Estates (lower-cased workspace and resource group names) whose continuation is starting, keyed by the failed run.
# start_deploy awaits preflight before it registers the new run, so the estate stays reserved until then.
_continuing_failed: dict[str, set[str]] = {}


def _estate_names(custom_status: dict) -> set[str]:
    return {
        str(custom_status.get(key) or "").strip().lower()
        for key in ("workspaceName", "resourceGroupName")
    } - {""}


def _estate_reserved(estate: set[str]) -> bool:
    return any(estate & reserved for reserved in _continuing_failed.values())


@app.post("/api/deploy/{instance_id}/continue-failed")
async def continue_failed_deployment(instance_id: str, req: ContinueFailedRequest | None = None):
    dep = deployments.get(instance_id)
    if not dep:
        raise HTTPException(404, "Instance not found")
    if dep.get("runtimeStatus") not in {"Failed", "Terminated"}:
        raise HTTPException(409, "Only failed or terminated deployments can be continued from the last failed step")

    prior_config = ((dep.get("customStatus") or {}).get("deployConfig") or {}).copy()
    if not prior_config:
        raise HTTPException(422, "No deployment configuration is stored for this run")
    if req:
        for field in ("expected_tenant_id", "expected_subscription_id"):
            requested = getattr(req, field).strip().lower()
            if requested and requested != str(prior_config.get(field) or "").strip().lower():
                raise HTTPException(409, "The selected tenant and subscription do not match the deployment being continued")
    if ((dep.get("customStatus") or {}).get("reconciledFrom")) == "state-tracking":
        raise HTTPException(422, "This run was rebuilt from state files and has no complete deployment configuration to reuse")
    cs = dep.get("customStatus") or {}
    estate = _estate_names(cs)
    for other_id, other in deployments.items():
        if other_id != instance_id and _holds_local_work(other_id, other) and (
            (other.get("customStatus") or {}).get("continuedFrom") == instance_id
        ):
            raise HTTPException(409, _ACTIVE_ESTATE_RUN)
    _require_estate_idle(cs.get("workspaceName"), cs.get("resourceGroupName"), exclude=dep)
    if instance_id in _continuing_failed or _estate_reserved(estate):
        raise HTTPException(409, "A continuation for this estate is already starting")
    phases = ((dep.get("output") or {}).get("phases") or [])
    if any(
        phase.get("status") == "succeeded"
        and "HDS SOURCE DEPLOYMENT" in str(phase.get("phase", "")).upper()
        for phase in phases
    ):
        prior_config["skip_hds_source"] = True
    prior_config["continue_from_instance_id"] = instance_id
    _continuing_failed[instance_id] = estate
    try:
        return await start_deploy(DeployRequest(**prior_config))
    finally:
        _continuing_failed.pop(instance_id, None)


@app.get("/api/auth/context")
async def get_auth_context(force: bool = False):
    """Return local Azure CLI + Az PowerShell authentication context.

    PowerShell startup is materially slower than Azure CLI context reads, so the
    default UI path uses a short TTL cache. Pass force=1 from Preflight Refresh
    or deployment start gates when a fresh two-tool validation is required.
    """
    cache_key = "auth_context"
    if not force:
      cached = _get_timed_cached(cache_key, 45)
      if cached is not None:
          return cached
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(None, _get_auth_context_sync)
    _set_timed_cached(cache_key, result)
    return result


@app.get("/api/auth/live")
async def get_live_credentials(subscription_id: str = ""):
    """Mint a real token per deployment audience through Azure CLI and Az PowerShell and call each service once.

    Unlike ``/api/auth/context`` this never trusts cached login state. Tokens are never returned.
    """
    from shared.live_credentials import LiveCredentialProbe
    return await asyncio.get_event_loop().run_in_executor(None, LiveCredentialProbe().probe, subscription_id)


def _get_live_status() -> dict:
    database_status = "ok"
    try:
        get_db().execute("SELECT 1").fetchone()
    except Exception as exc:
        database_status = "error"
        logger.warning("Backend liveness database check failed: %s", exc)

    return {
        "status": "ok" if database_status == "ok" else "warning",
        "backend": "online",
        "database": database_status,
        "deployments": len(deployments),
        "checkedAt": now_iso(),
    }


@app.get("/api/live")
async def get_live():
    """Cheap liveness probe: no Azure auth, Fabric calls, or capacity scans."""
    return _get_live_status()


@app.get("/api/health")
async def get_health(deep: bool = False):
    if not deep or HOSTED:
        return _get_live_status()

    live = _get_live_status()
    auth = await asyncio.get_event_loop().run_in_executor(None, _get_auth_context_sync)
    capacities = await list_capacities(force=True)
    active_caps = [cap for cap in capacities if cap.get("state") == "Active"] if isinstance(capacities, list) else []
    healthy = auth.get("ready") and live.get("database") == "ok"
    return {
        "status": "ok" if healthy else "warning",
        "backend": live["backend"],
        "database": live["database"],
        "auth": auth,
        "capacities": {"total": len(capacities) if isinstance(capacities, list) else 0, "active": len(active_caps), "items": capacities},
        "deployments": live["deployments"],
        "checkedAt": now_iso(),
    }


async def _run_deploy(instance_id: str, req: DeployRequest):
    """Run Deploy-All.ps1 via subprocess, streaming output to deployment status."""
    import logging as _logging

    deployment = deployments[instance_id]
    deploy_logs: list[dict] = []

    # Per-deployment log file for on-demand phase log retrieval
    deploy_log_dir = DATA_DIR / "logs"
    deploy_log_dir.mkdir(exist_ok=True)
    deploy_log_file = deploy_log_dir / f"{instance_id}.jsonl"
    current_phase_name: list[str] = [""]  # mutable container for closure

    class DeploymentCorrelationFilter(_logging.Filter):
        """Keep this handler isolated from other concurrent deployment runs."""

        def filter(self, record: _logging.LogRecord) -> bool:
            return getattr(record, "instance_id", "") == instance_id



    class StatusLogHandler(_logging.Handler):
        def emit(self, record: _logging.LogRecord):
            msg = self.format(record)
            level = ("success" if any(w in msg.lower() for w in ["succeeded", "deployed", "created", "completed", "ready", "provisioned", "built", "✓"])
                    else "error" if record.levelno >= _logging.ERROR
                    else "warn" if record.levelno >= _logging.WARNING
                    else "info")
            entry = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "level": level,
                "message": msg,
                "phase": current_phase_name[0],
            }
            deploy_logs.append(entry)
            deployment["customStatus"]["logs"] = deploy_logs[-100:]
            deployment["customStatus"]["detail"] = msg
            parsed_links = _extract_deployment_links(msg)
            if parsed_links:
                link_map = deployment["customStatus"].setdefault("links", {})
                for key, value in parsed_links.items():
                    link_map[key] = value
                resource_map = deployment["customStatus"].setdefault("resources", {})
                if parsed_links.get("imagingReport"):
                    resource_map["imaging_report_url"] = parsed_links["imagingReport"]
                if parsed_links.get("ohifViewer"):
                    resource_map["ohif_viewer_url"] = parsed_links["ohifViewer"]
            deployment["lastUpdatedTime"] = now_iso()
            # Debounce save_state: only persist every 50th log or on level changes
            if len(deploy_logs) % 50 == 0 or record.levelno >= _logging.WARNING:
                save_state()
            # Append to per-deployment log file (JSONL)
            try:
                with open(deploy_log_file, "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry) + "\n")
            except Exception as e:
                logger.warning("Failed to write deployment log file: %s", e)

    handler = StatusLogHandler()
    handler.setLevel(_logging.INFO)
    handler.setFormatter(_logging.Formatter("%(message)s"))
    handler.addFilter(DeploymentCorrelationFilter())

    _logging.getLogger("activities.invoke_powershell").addHandler(handler)

    phases: list[dict] = []

    def _substep_warning_message(name: str, substep_detail: str) -> str:
        return f"{name}: {substep_detail}" if substep_detail else name

    def _find_phase_for_substeps(phase_name: str) -> dict:
        for phase in reversed(phases):
            if phase.get("phase") == phase_name:
                return phase
        for phase in reversed(phases):
            if phase.get("status") in {"running", "succeeded"}:
                return phase
        phase = {"phase": phase_name or "Deploy-All", "status": "running"}
        phases.append(phase)
        return phase

    def _upsert_substep(step_name: str, detail: str, duration: str) -> None:
        try:
            payload = json.loads(detail) if detail else {}
            if not isinstance(payload, dict):
                payload = {"detail": detail}
        except json.JSONDecodeError:
            payload = {"detail": detail}

        phase_name = current_phase_name[0] or deployment["customStatus"].get("currentPhase") or "Deploy-All"
        status = str(payload.get("status") or "running")
        substep_detail = str(payload.get("detail") or "")
        emitted_at = str(payload.get("emittedAt") or now_iso())
        substep = {
            "name": step_name,
            "status": status,
            "detail": substep_detail,
            "updatedAt": emitted_at,
        }
        if duration:
            substep["duration"] = duration
        for source_key, target_key in (
            ("emittedAt", "emittedAt"),
            ("startedAt", "startedAt"),
            ("finishedAt", "finishedAt"),
            ("attempt", "attempt"),
            ("jobId", "jobId"),
        ):
            if payload.get(source_key) not in (None, ""):
                substep[target_key] = payload[source_key]
        if payload.get("elapsedSeconds") is not None:
            elapsed_seconds = round(float(payload["elapsedSeconds"]), 3)
            substep["durationSeconds"] = elapsed_seconds
            if status in {"blocked", "failed", "skipped", "succeeded"} and not duration:
                substep["duration"] = f"{elapsed_seconds:.1f} sec"
        if payload.get("runId"):
            substep["runId"] = str(payload["runId"])
        if payload.get("url"):
            substep["url"] = str(payload["url"])

        phase_map = deployment["customStatus"].setdefault("subStepsByPhase", {})
        phase_substeps = phase_map.setdefault(phase_name, [])
        existing = next((item for item in phase_substeps if item.get("name") == step_name), None)
        if existing:
            _merge_substep_state(existing, substep)
        else:
            phase_substeps.append(substep)
            existing = substep

        phase = _find_phase_for_substeps(phase_name)
        phase["subSteps"] = phase_substeps

        if existing.get("status") in {"failed", "warning"}:
            warnings = phase.setdefault("warnings", [])
            msg = _substep_warning_message(step_name, str(existing.get("detail") or ""))
            if msg not in warnings:
                warnings.append(msg)


    def _complete_running_substeps_for_phase(phase_name: str, duration: str = "") -> None:
        phase_map = deployment["customStatus"].setdefault("subStepsByPhase", {})
        for substep in phase_map.get(phase_name, []):
            if substep.get("status") == "running":
                substep["status"] = "succeeded"
                if duration and not substep.get("duration"):
                    substep["duration"] = duration
        for phase in phases:
            if phase.get("phase") == phase_name and isinstance(phase.get("subSteps"), list):
                for substep in phase["subSteps"]:
                    if substep.get("status") == "running":
                        substep["status"] = "succeeded"
                        if duration and not substep.get("duration"):
                            substep["duration"] = duration
    step_start_monotonic: dict[str, float] = {}

    def step_callback(event: str, step_name: str, detail: str, duration: str):
        """Handle step events from PowerShell output parser."""
        if event == "step_start":
            # Track current phase for log tagging
            current_phase_name[0] = step_name
            # Mark any previously running phase as succeeded (the result line
            # for the previous step may not have been parsed yet)
            for p in phases:
                if p["status"] == "running":
                    p["status"] = "succeeded"
                    _complete_running_substeps_for_phase(p["phase"])
                    step_start_monotonic.pop(p["phase"], None)
            step_start_monotonic[step_name] = time.monotonic()
            phase = {"phase": step_name, "status": "running"}
            existing_substeps = deployment["customStatus"].setdefault("subStepsByPhase", {}).get(step_name)
            if existing_substeps:
                phase["subSteps"] = existing_substeps
            phases.append(phase)
            deployment["customStatus"]["currentPhase"] = step_name
            deployment["customStatus"]["status"] = "running"
        elif event == "step_succeeded":
            # Find the last running phase and mark it
            for p in reversed(phases):
                if p["status"] == "running":
                    p["status"] = "succeeded"
                    p["duration"] = duration
                    _complete_running_substeps_for_phase(p["phase"], duration)
                    phase_start = step_start_monotonic.pop(p["phase"], None) or step_start_monotonic.pop(step_name, None)
                    if phase_start is not None:
                        elapsed_sec = time.monotonic() - phase_start
                        if elapsed_sec > 0:
                            try:
                                from shared.stage_eta import record_stage_sample
                                record_stage_sample(p["phase"], elapsed_sec)
                            except Exception as ex:
                                logger.warning("Could not record stage sample for %s: %s", p["phase"], ex)
                    break
        elif event == "step_failed":
            step_start_monotonic.pop(step_name, None)
            for p in reversed(phases):
                if p["status"] == "running":
                    step_start_monotonic.pop(p["phase"], None)
                    p["status"] = "failed"
                    p["detail"] = detail
                    p["duration"] = duration
                    break
        elif event == "step_skipped":
            step_start_monotonic.pop(step_name, None)
        elif event == "substep_update":
            _upsert_substep(step_name, detail, duration)
        elif event == "step_warning":
            # HDS pipeline sub-step warnings: attach to current phase without failing it
            for p in reversed(phases):
                if p["status"] == "running" or p["status"] == "succeeded":
                    warnings = p.setdefault("warnings", [])
                    msg = f"{step_name}: {detail}" if detail else step_name
                    if msg not in warnings:
                        warnings.append(msg)
                    break

        succeeded = [p for p in phases if p["status"] == "succeeded"]
        deployment["customStatus"]["completedPhases"] = len(succeeded)
        # Always update output.phases for the UI
        deployment["output"] = {
            "status": "running",
            "phases": phases,
            "resources": {"fabric_workspace_name": req.fabric_workspace_name, "resource_group_name": req.resource_group_name},
        }
        # Keep totalPhases fixed; do not shrink to len(phases)
        deployment["lastUpdatedTime"] = now_iso()
        save_state()

    try:
        from activities.invoke_powershell import run_deploy

        config = req.model_dump()
        config["instance_id"] = instance_id
        deploy_start = datetime.now(timezone.utc)
        deployment["customStatus"]["currentPhase"] = "Starting Deploy-All.ps1"
        deployment["customStatus"]["status"] = "running"
        save_state()
        logger.info("Starting Deploy-All.ps1 for workspace='%s', rg='%s'",
                     req.fabric_workspace_name, req.resource_group_name)

        def pid_callback(pid: int):
            active_processes[instance_id] = pid
            logger.info("Deploy subprocess PID: %d", pid)

        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(None, run_deploy, config, step_callback, pid_callback)

        # Clean up PID tracking
        active_processes.pop(instance_id, None)

        if deployment.get("runtimeStatus") == "Terminated" or deployment.get("customStatus", {}).get("status") == "cancelled":
            logger.info("Deployment %s finished after cancellation; preserving terminated status", instance_id)
            return

        deployment["customStatus"]["currentPhase"] = "Validating Deployment"
        deployment["customStatus"]["detail"] = "Running live Azure, Fabric, pipeline, and data-flow checks before completion."
        save_state()
        validation = None
        for validation_attempt in range(1, 4):
            resources = await loop.run_in_executor(
                None,
                _get_deployed_resources_sync,
                req.expected_subscription_id,
                req.fabric_workspace_name,
                req.resource_group_name,
            )

            def collect_completion_checks() -> list[dict]:
                return runtime_feature_checks(
                    resources,
                    effective_validation_config(config),
                    _az_run,
                    lambda: _pinned_fabric_client(req.expected_subscription_id),
                )

            runtime_checks = await loop.run_in_executor(None, collect_completion_checks)
            validation = _validation_from_resources(
                resources,
                is_teardown=False,
                deploy_config=effective_validation_config(config),
                runtime_checks=runtime_checks,
            )
            if validation.get("passed"):
                break
            failures = [
                f"{check.get('name')}: {check.get('detail')}"
                for check in validation.get("checks", [])
                if check.get("status") == "fail"
            ]
            deployment["customStatus"]["detail"] = (
                f"Live validation attempt {validation_attempt}/3 failed: " + "; ".join(failures)
            )
            save_state()
            if validation_attempt < 3:
                await asyncio.sleep(60)
        if not validation or not validation.get("passed"):
            failures = [
                f"{check.get('name')}: {check.get('detail')}"
                for check in (validation or {}).get("checks", [])
                if check.get("status") == "fail"
            ]
            raise RuntimeError("Post-deployment live validation failed: " + "; ".join(failures))
        deployment["customStatus"]["validatedAt"] = validation.get("checkedAt")
        deployment["customStatus"]["detail"] = f"Live validation passed: {len(validation.get('checks') or [])} checks."
        from activities.addons import selected
        requested_addons = selected(config)
        if requested_addons:
            deployment["customStatus"]["addons"] = {name: {"status": "pending"} for name in requested_addons}
            deployment["customStatus"]["detail"] += " Requested add-ons run next without gating this deployment."
            deployment["output"] = {"status": "running", "phases": phases, "resources": result.get("resources", {})}
        deployment["runtimeStatus"] = "Completed"
        deployment["customStatus"]["status"] = "succeeded"
        deployment["customStatus"]["currentPhase"] = "Deployment Complete"
        completed = [p for p in phases if p["status"] == "succeeded"]
        deployment["customStatus"]["completedPhases"] = len(completed)
        deployment["customStatus"]["resources"] = result.get("resources", {})
        # Compute duration from sum of phase durations (excludes HDS manual wait)
        phase_duration_sum = 0.0
        for p in phases:
            d = p.get("duration")
            if isinstance(d, str) and "min" in d:
                try:
                    phase_duration_sum += float(d.replace("min", "").strip()) * 60
                except ValueError:
                    pass
            elif isinstance(d, (int, float)):
                phase_duration_sum += d
        if phase_duration_sum > 0:
            duration = phase_duration_sum
        else:
            duration = result.get("duration_seconds", (datetime.now(timezone.utc) - deploy_start).total_seconds())
        deployment["customStatus"]["durationSeconds"] = round(duration, 1)
        deployment["output"] = {
            "status": "succeeded",
            "phases": phases,
            "resources": result.get("resources", {}),
        }
        final_links = deployment.get("customStatus", {}).get("links", {})
        if isinstance(final_links, dict):
            if final_links.get("imagingReport"):
                deployment["output"]["resources"]["imaging_report_url"] = final_links["imagingReport"]
            if final_links.get("ohifViewer"):
                deployment["output"]["resources"]["ohif_viewer_url"] = final_links["ohifViewer"]
        logger.info("Deployment %s completed (%.1fs)", instance_id, duration)

        if requested_addons:
            # Add-ons start after the base is Completed; they pause the capacity when they finish.
            _track_addon_task(instance_id, asyncio.create_task(_run_later_addons(
                instance_id, config, requested_addons, fresh_export=False,
                pause_capacity=(req.capacity_subscription_id, req.capacity_resource_group, req.capacity_name)
                if req.pause_capacity_after_deploy and req.capacity_name else None)))
        elif req.pause_capacity_after_deploy and req.capacity_name:
            try:
                _pause_capacity_sync(
                    req.capacity_subscription_id,
                    req.capacity_resource_group,
                    req.capacity_name,
                )
                deployment["customStatus"]["capacityPaused"] = True
                logger.info("Auto-paused capacity '%s' after deployment", req.capacity_name)
            except Exception as e:
                logger.warning("Failed to auto-pause capacity '%s': %s", req.capacity_name, e)
                deployment["customStatus"]["capacityPauseError"] = str(e)

    except Exception as e:
        logger.error("Deployment %s failed: %s", instance_id, e)
        duration = (datetime.now(timezone.utc) - deploy_start).total_seconds()
        deployment["runtimeStatus"] = "Failed"
        deployment["customStatus"]["status"] = "failed"
        deployment["customStatus"]["detail"] = str(e)
        deployment["customStatus"]["durationSeconds"] = round(duration, 1)
        deployment["output"] = {
            "status": "failed",
            "phases": phases if phases else [{"phase": "Deploy-All", "status": "failed", "detail": str(e)}],
            "resources": {},
        }

    finally:
        active_processes.pop(instance_id, None)
        touch_hosted_activity()
        _logging.getLogger("activities.invoke_powershell").removeHandler(handler)
        deployment["lastUpdatedTime"] = now_iso()
        save_state()


@app.get("/api/deploy/{instance_id}/status")
async def get_status(instance_id: str):
    if instance_id not in deployments:
        raise HTTPException(404, "Instance not found")
    _backfill_links_from_logs(instance_id, deployments[instance_id])
    _backfill_successful_steps_from_state_tracking(instance_id, deployments[instance_id])
    if _normalize_successful_deployment_progress(instance_id, deployments[instance_id]):
        save_state()
    _normalize_completed_phase_substeps(deployments[instance_id])
    return deployments[instance_id]


def _normalize_phase_label_for_logs(value: str) -> str:
    normalized = (value or "").strip().lower()
    normalized = _re.sub(r"^(phase\s*\d+:|\d+[a-z]?\.\s*[^:]+:)", "", normalized).strip()
    normalized = _re.sub(r"\s*\((auto|manual|resume)\)\s*", " ", normalized).strip()
    normalized = _re.sub(r"[^a-z0-9]+", " ", normalized).strip()
    return normalized


def _phase_log_matches(entry_phase: str, requested_phase: str) -> bool:
    if not requested_phase:
        return True
    if (entry_phase or "") == requested_phase:
        return True

    entry = _normalize_phase_label_for_logs(entry_phase)
    requested = _normalize_phase_label_for_logs(requested_phase)
    if not entry or not requested:
        return False
    if entry == requested:
        return True
    if entry in requested or requested in entry:
        return True

    aliases = {
        "fabric rti enrichment": ("fabric rti auto", "fabric rti phase 2", "rti phase 2"),
        "hds source deployment": ("hds source", "microsoft hds", "hds v1 4"),
        "dicom shortcut hds pipelines": ("hds pipeline", "pipeline triggers", "row gates"),
    }
    for canonical, variants in aliases.items():
        labels = (canonical, *variants)
        if any(label in entry for label in labels) and any(label in requested for label in labels):
            return True
    return False


@app.get("/api/deploy/{instance_id}/logs")
async def get_phase_logs(instance_id: str, phase: str = ""):
    """Return logs for a specific phase from the per-deployment log file.

    Query params:
      phase — phase name to filter. Canonical UI card names and backend
              PowerShell step names are both accepted.
    """
    log_file = DATA_DIR / "logs" / f"{instance_id}.jsonl"
    if not log_file.exists():
        return []

    logs = []
    try:
        with open(log_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                entry = json.loads(line)
                if _phase_log_matches(str(entry.get("phase", "")), phase):
                    logs.append(entry)
    except Exception:
        pass
    return logs


from fastapi.responses import StreamingResponse


@app.get("/api/deploy/{instance_id}/cloud-state")
async def get_deploy_cloud_state(instance_id: str):
    if instance_id not in deployments:
        raise HTTPException(404, "Instance not found")
    target = _record_read_target(deployments[instance_id].get("customStatus") or {})
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _cloud_state_sync, *target)


@app.get("/api/teardown/{instance_id}/cloud-state")
async def get_teardown_cloud_state(instance_id: str):
    return await get_deploy_cloud_state(instance_id)


@app.post("/api/deploy/{instance_id}/validate")
async def validate_deployment(instance_id: str):
    if instance_id not in deployments:
        raise HTTPException(404, "Instance not found")
    cs = deployments[instance_id].get("customStatus", {})
    target = _record_read_target(cs)
    deploy_config = effective_validation_config(cs.get("deployConfig") or {})
    loop = asyncio.get_event_loop()
    resources = await loop.run_in_executor(None, _get_deployed_resources_sync, *target)

    def collect_runtime_checks() -> list[dict]:
        return runtime_feature_checks(resources, deploy_config, _az_run, lambda: _pinned_fabric_client(target[0]))

    runtime_checks = await loop.run_in_executor(None, collect_runtime_checks)
    validation = _validation_from_resources(resources, is_teardown=False, deploy_config=deploy_config, runtime_checks=runtime_checks)
    if _reconcile_deployment_completion_from_validation(instance_id, deployments[instance_id], validation):
        save_state()
    return validation


@app.post("/api/teardown/{instance_id}/validate")
async def validate_teardown(instance_id: str):
    if instance_id not in deployments:
        raise HTTPException(404, "Instance not found")
    target = _record_read_target(deployments[instance_id].get("customStatus") or {})
    loop = asyncio.get_event_loop()
    resources = await loop.run_in_executor(None, _get_deployed_resources_sync, *target)
    return _validation_from_resources(resources, is_teardown=True)


@app.get("/api/deploy/{instance_id}/logs/stream")
async def stream_phase_logs(instance_id: str, phase: str = ""):
    """Stream logs for a deployment in real-time using SSE (EventSource)."""
    if instance_id not in deployments:
        raise HTTPException(404, "Instance not found")

    async def log_generator():
        log_file = DATA_DIR / "logs" / f"{instance_id}.jsonl"

        # Wait for log file to be created up to 10 seconds
        for _ in range(20):
            if log_file.exists():
                break
            await asyncio.sleep(0.5)

        if not log_file.exists():
            yield "data: {\"message\": \"Log file not found yet.\", \"level\": \"info\"}\n\n"
            return

        # Keep track of file read position
        position = 0
        while True:
            # Check deployment current status
            deployment = deployments.get(instance_id)
            is_finished = deployment and deployment.get("runtimeStatus") in ["Completed", "Failed", "Terminated"]

            try:
                with open(log_file, "r", encoding="utf-8") as f:
                    f.seek(position)
                    lines = f.readlines()
                    position = f.tell()

                for line in lines:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                        if _phase_log_matches(str(entry.get("phase", "")), phase):
                            yield f"data: {json.dumps(entry)}\n\n"
                    except Exception:
                        pass
            except Exception as e:
                yield f"data: {json.dumps({'message': f'Error reading logs: {e}', 'level': 'error'})}\n\n"
                break

            if is_finished:
                # One last check for any trailing lines written after our last check
                try:
                    with open(log_file, "r", encoding="utf-8") as f:
                        f.seek(position)
                        lines = f.readlines()
                    for line in lines:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            entry = json.loads(line)
                            if _phase_log_matches(str(entry.get("phase", "")), phase):
                                yield f"data: {json.dumps(entry)}\n\n"
                        except Exception:
                            pass
                except Exception:
                    pass
                break

            await asyncio.sleep(0.5)

    return StreamingResponse(log_generator(), media_type="text/event-stream")


def _backfill_links_from_logs(instance_id: str, deployment: dict) -> None:
    """Populate typed links for historical runs by scanning persisted log lines once."""
    custom_status = deployment.get("customStatus", {})
    if not isinstance(custom_status, dict):
        return

    links = custom_status.setdefault("links", {})
    if not isinstance(links, dict):
        return

    # Skip if we've already backfilled or links already exist.
    if custom_status.get("linksBackfilled"):
        return
    if links.get("imagingReport") and links.get("ohifViewer"):
        custom_status["linksBackfilled"] = True
        return

    log_file = DATA_DIR / "logs" / f"{instance_id}.jsonl"
    if not log_file.exists():
        return

    try:
        with open(log_file, "r", encoding="utf-8") as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    entry = json.loads(raw)
                except Exception:
                    continue
                msg = entry.get("message", "")
                if not isinstance(msg, str):
                    continue
                parsed = _extract_deployment_links(msg)
                if not parsed:
                    continue
                for key, value in parsed.items():
                    links[key] = value

        resources = custom_status.setdefault("resources", {})
        if isinstance(resources, dict):
            if links.get("imagingReport"):
                resources["imaging_report_url"] = links["imagingReport"]
            if links.get("ohifViewer"):
                resources["ohif_viewer_url"] = links["ohifViewer"]

        custom_status["linksBackfilled"] = True
        deployment["lastUpdatedTime"] = now_iso()
        save_state()
    except Exception:
        # Non-fatal: status endpoint should still return deployment details.
        pass


def _parse_state_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:
        return None



def _normalize_successful_deployment_progress(instance_id: str, deployment: dict) -> bool:
    """Show successful completed deployment plans as fully complete.

    Deploy-All streams only steps that actually ran. Resumed/repair runs skip
    already-completed components, so persisted completedPhases can be lower than
    totalPhases even though the plan finished successfully. History uses these
    counters directly; normalize successful deployment runs so skipped plan
    components do not look like missed phases.
    """
    if instance_id.lower().startswith("teardown"):
        return False
    if deployment.get("runtimeStatus") != "Completed":
        return False
    custom_status = deployment.get("customStatus")
    if not isinstance(custom_status, dict):
        return False
    output = deployment.get("output") if isinstance(deployment.get("output"), dict) else {}
    if custom_status.get("status") != "succeeded" and output.get("status") != "succeeded":
        return False
    total = custom_status.get("totalPhases")
    if not isinstance(total, int) or total <= 0:
        return False
    if custom_status.get("completedPhases") == total:
        return False
    custom_status["completedPhases"] = total
    deployment["lastUpdatedTime"] = now_iso()
    return True

def _normalize_completed_phase_substeps(deployment: dict) -> None:
    """Do not show stale running substeps under completed phases."""
    output = deployment.get("output")
    custom_status = deployment.get("customStatus", {})
    if not isinstance(output, dict) or not isinstance(custom_status, dict):
        return
    phases = output.get("phases")
    phase_map = custom_status.get("subStepsByPhase")
    if not isinstance(phases, list) or not isinstance(phase_map, dict):
        return
    changed = False
    completed_names = {phase.get("phase") for phase in phases if isinstance(phase, dict) and phase.get("status") in {"succeeded", "skipped"}}
    for phase_name in completed_names:
        substeps = phase_map.get(phase_name)
        if isinstance(substeps, list):
            for substep in substeps:
                if isinstance(substep, dict) and substep.get("status") == "running":
                    substep["status"] = "succeeded"
                    changed = True
    for phase in phases:
        if not isinstance(phase, dict) or phase.get("status") not in {"succeeded", "skipped"}:
            continue
        substeps = phase.get("subSteps")
        if isinstance(substeps, list):
            for substep in substeps:
                if isinstance(substep, dict) and substep.get("status") == "running":
                    substep["status"] = "succeeded"
                    changed = True
    if changed:
        deployment["lastUpdatedTime"] = now_iso()
        save_state()


def _backfill_successful_steps_from_state_tracking(instance_id: str, deployment: dict) -> None:
    """Add successful state-tracking steps that belong to this workspace.

    Deploy-All state tracking is the cross-run ledger for a workspace. A
    resumed or repair run may intentionally skip work that succeeded in an
    earlier attempt, and a targeted repair can run directly from PowerShell
    after orchestration completes. The monitor should show those real completed
    steps as succeeded instead of rendering selected milestones as skipped or
    pending just because the final orchestrated process did not stream them.
    """
    custom_status = deployment.get("customStatus", {})
    if not isinstance(custom_status, dict):
        return
    if custom_status.get("runType") in {"teardown", "teardownBatch"}:
        return  # the workspace's deploy ledger never describes a teardown's progress
    workspace_name = custom_status.get("workspaceName")
    if not workspace_name:
        return
    output = deployment.get("output")
    if not isinstance(output, dict):
        return
    phases = output.setdefault("phases", [])
    if not isinstance(phases, list):
        return

    state_file = state_dir(Path(__file__).resolve().parent.parent) / f".deployment-state-{workspace_name}.json"
    if not state_file.exists():
        return

    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except Exception:
        return

    existing_names = {str(phase.get("phase", "")).casefold() for phase in phases if isinstance(phase, dict)}
    added = False
    for phase_entry in state.get("phases") or []:
        if not isinstance(phase_entry, dict):
            continue
        resources = phase_entry.get("resources") if isinstance(phase_entry.get("resources"), dict) else {}
        if resources.get("FabricWorkspaceName") and resources.get("FabricWorkspaceName") != workspace_name:
            continue
        for step in phase_entry.get("steps") or []:
            if not isinstance(step, dict) or not step.get("success"):
                continue
            step_name = str(step.get("name") or "").strip()
            if not step_name or step_name.casefold() in existing_names:
                continue
            phases.append({
                "phase": step_name,
                "status": "succeeded",
                "duration": step.get("duration"),
                "reconciledFrom": "state-tracking",
                "reconciledAt": phase_entry.get("timestamp"),
            })
            existing_names.add(step_name.casefold())
            added = True

    if added:
        completed = sum(1 for phase in phases if isinstance(phase, dict) and phase.get("status") in {"succeeded", "skipped"})
        custom_status["completedPhases"] = completed
        deployment["lastUpdatedTime"] = now_iso()
        save_state()


@app.get("/api/deploy/{instance_id}/deployed-resources")
async def get_deployed_resources(instance_id: str):
    """Query Azure & Fabric APIs to list resources that actually exist for this deployment."""
    if instance_id not in deployments:
        raise HTTPException(404, "Instance not found")

    target = _record_read_target(deployments[instance_id].get("customStatus") or {})
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(None, _get_deployed_resources_sync, *target)
    return result


@app.get("/api/deploy/{instance_id}/after-action-report")
async def get_after_action_report(instance_id: str):
    """Compile and return the After Action Security & Resources Report metadata."""
    if instance_id not in deployments:
        raise HTTPException(404, "Instance not found")

    dep = deployments[instance_id]
    custom_status = dep.get("customStatus", {})
    subscription_id, ws_name, rg_name = _record_read_target(custom_status)
    cfg = custom_status.get("deployConfig", {})
    admin_group = cfg.get("admin_security_group", "") or "sg-msft-hds-dicom-project"

    # Call the existing sync function to get actual resources
    loop = asyncio.get_event_loop()
    resources = await loop.run_in_executor(None, _get_deployed_resources_sync, subscription_id, ws_name, rg_name)

    # Derive appNamePrefix
    app_name_prefix = "masimo"
    if ws_name:
        import re
        sanitized = "".join(c.lower() for c in ws_name if c.isalnum())
        if sanitized and sanitized[0].isdigit():
            sanitized = "m" + sanitized
        sanitized = sanitized[:8]
        while len(sanitized) < 3:
            sanitized += "m"
        if re.match(r"^[a-z][a-z0-9]{2,7}$", sanitized):
            app_name_prefix = sanitized

    # Compile the After Action security schema mappings
    # Map each resource type to its identity strategy and vault secrets
    security_report = {
        "adminGroup": admin_group,
        "keyVaultName": next((r["name"] for r in resources["azure"] if r["type"].lower() == "vaults"), f"{app_name_prefix}-kv"),
        "azurePortalUrl": custom_status.get("links", {}).get("azurePortal", ""),
        "fabricWorkspaceUrl": custom_status.get("links", {}).get("fabricWorkspace", ""),
        "resources": []
    }

    # 1. Map Azure Resources
    for r in resources["azure"]:
        name = r["name"]
        rtype = r["type"].lower()
        identity = "System-Assigned Managed Identity"
        credentials = "None (Entra ID RBAC / Service-to-Service)"
        details = "Service-to-service communication is handled securely via Azure Managed Identity without stored secrets."

        if rtype == "vaults":
            identity = "System-Assigned Managed Identity"
            credentials = "SpnClientId, SpnClientSecret, SpnTenantId, EventHubConnStr (Secure Secrets)"
            details = f"Securely stores connection strings and SPN secrets. Fully governed by RBAC roles assigned to Admin Security Group '{admin_group}'."
        elif rtype == "namespaces" or "eventhub" in rtype:
            identity = "System-Assigned Managed Identity / SAS Rule"
            credentials = "EventHubConnStr (Key Vault Secret)"
            details = "Uses Managed Identity for device emulator stream ingestion. SAS authorization rule fallback is stored in Key Vault."
        elif rtype == "registries":
            identity = "System-Assigned Managed Identity"
            credentials = "None (AcrPull/AcrPush RBAC Roles)"
            details = "Container build and image retrieval utilize Managed Identity, with pushes/pulls secured via RBAC roles."
        elif rtype == "containergroups":
            identity = "System-Assigned Managed Identity"
            credentials = "EventHubConnStr (Key Vault secret reference)"
            details = "Active device emulator container group accesses Event Hub using a System-Assigned Managed Identity."

        security_report["resources"].append({
            "name": name,
            "category": "Azure",
            "type": r["type"],
            "identity": identity,
            "credentialLocation": "Azure Key Vault" if rtype == "vaults" or rtype == "namespaces" else "None",
            "credentialDetails": credentials,
            "accessControlDetails": details
        })

    # 2. Map Fabric Resources
    for r in resources["fabric"]:
        name = r["name"]
        rtype = r["type"].lower()
        identity = "Workspace Identity / Owner Context"
        credentials = "None (Entra ID SSO / Service-to-Service)"
        details = "Microsoft Fabric Workspace Identity allows notebooks, Eventstreams, and KQL databases to interoperate securely without connection strings."

        if rtype == "semanticmodel":
            identity = "Service Principal (SPN) Fixed Identity"
            credentials = "SpnClientSecret (Azure Key Vault Secret)"
            details = "Automated Direct Lake data connections utilize the SPN secrets retrieved from Key Vault to query OneLake securely."
        elif rtype == "reflex":
            identity = "Workspace Identity"
            credentials = "None (Fabric Native Integration)"
            details = "Data Activator alerts operate entirely within the workspace security boundary to route care team notifications."

        security_report["resources"].append({
            "name": name,
            "category": "Fabric",
            "type": r["type"],
            "identity": identity,
            "credentialLocation": "Azure Key Vault (Secret)" if rtype == "semanticmodel" else "Workspace Boundary",
            "credentialDetails": credentials,
            "accessControlDetails": details
        })

    return security_report


def _get_deployed_resources_sync(subscription_id: str, ws_name: str, rg_name: str) -> dict:
    """Check Azure + Fabric in ``subscription_id`` (and its tenant) for resources that actually exist.

    ``unverified`` maps ``"azure"``/``"fabric"`` to the error of an inventory that could not be read. Empty ``azure``,
    empty ``fabric`` or a null ``workspace`` prove absence only when that side is not listed there.
    """
    _require_read_subscription(subscription_id, ws_name, rg_name)
    result: dict = {"azure": [], "fabric": [], "workspace": None, "unverified": {}}

    # ── Azure resources in the resource group ──
    if rg_name:
        try:
            exists_proc = _az_run(["az", "group", "exists", "--name", rg_name, "--subscription", subscription_id])
            answer = (exists_proc.stdout or "").strip().lower()
            if exists_proc.returncode != 0 or answer not in {"true", "false"}:
                # A failed or unreadable probe is unknown, not "deleted".
                raise RuntimeError((exists_proc.stderr or exists_proc.stdout or "az group exists failed").strip())
            if answer == "true":
                res_proc = _az_run(
                    ["az", "resource", "list", "-g", rg_name, "--subscription", subscription_id,
                     "--query", "[].{name:name, type:type, location:location, id:id}",
                     "-o", "json"], check=True,
                )
                resources = json.loads(res_proc.stdout)
                for r in resources:
                    short_type = r["type"].split("/")[-1]
                    result["azure"].append({
                        "name": r["name"],
                        "type": short_type,
                        "fullType": r["type"],
                        "location": r.get("location", ""),
                        "id": r.get("id", ""),
                    })
                logger.info("Found %d Azure resources in RG '%s'", len(resources), rg_name)
        except Exception as e:
            result["azure"] = []
            result["unverified"]["azure"] = (str(getattr(e, "stderr", "") or "").strip() or str(e))[:300]
            logger.warning("Failed to query Azure RG '%s': %s", rg_name, e)

    # ── Fabric workspace + items ──
    if ws_name:
        try:
            fabric = _pinned_fabric_client(subscription_id)

            ws_match = fabric.find_workspace(ws_name, max_retries=1)

            if ws_match:
                ws_id = ws_match["id"]
                result["workspace"] = {
                    "name": ws_name,
                    "id": ws_id,
                    "url": f"https://app.fabric.microsoft.com/groups/{ws_id}",
                }
                items = fabric.list_items(ws_id, max_retries=1)
                for item in items:
                    result["fabric"].append({
                        "name": item.get("displayName", ""),
                        "type": item.get("type", "Unknown"),
                        "id": item.get("id", ""),
                    })
                logger.info("Found %d Fabric items in workspace '%s'", len(items), ws_name)
        except Exception as e:
            result["unverified"]["fabric"] = str(e)[:300]
            persisted = _workspace_state_from_persisted_link(subscription_id, ws_name)
            if persisted:
                result["workspace"] = {
                    "name": ws_name,
                    "id": persisted["id"],
                    "url": persisted["url"],
                    "status": persisted["status"],
                    "warning": persisted["warning"],
                }
                logger.info("Fabric resources for '%s' live query blocked; using persisted workspace id %s", ws_name, persisted["id"])
            else:
                logger.warning("Failed to query Fabric workspace '%s': %s", ws_name, e)

    return result




@app.post("/api/deploy/{instance_id}/cancel")
async def cancel(instance_id: str):
    if instance_id in deployments:
        dep = deployments[instance_id]
        cs = dep.get("customStatus") or {}
        # Teardown deletion cannot be interrupted: claiming a cancel would free the estate while it still deletes.
        if cs.get("runType") == "teardown" and (_teardown_worker_live(instance_id) or (
                dep.get("runtimeStatus") == "Running" and cs.get("cloudStatus") == "deleting")):
            raise HTTPException(409, "A teardown cannot be cancelled: its resource deletion keeps running until it finishes")
        dep["runtimeStatus"] = "Terminated"
        dep["customStatus"]["status"] = "cancelled"
        dep["customStatus"]["detail"] = "Cancelled by user"
        # Compute duration from createdTime
        if dep.get("createdTime"):
            created = datetime.fromisoformat(dep["createdTime"])
            duration = (datetime.now(timezone.utc) - created).total_seconds()
            dep["customStatus"]["durationSeconds"] = round(duration, 1)
        save_state()
        logger.info("Deployment %s cancelled by user", instance_id)

        # Kill the subprocess if it's still running
        pid = active_processes.pop(instance_id, None)
        if pid:
            try:
                _kill_process_group(pid, grace_seconds=1.0)
                logger.info("Killed subprocess PID %d for %s", pid, instance_id)
            except Exception as e:
                logger.warning("Failed to kill PID %d: %s", pid, e)
    return {"message": "Cancelled"}


@app.get("/api/deployments")
async def list_deployments_api():
    changed = False
    for instance_id, deployment in deployments.items():
        if _normalize_successful_deployment_progress(instance_id, deployment):
            changed = True
    if changed:
        save_state()
    return sorted(
        deployments.values(),
        key=lambda dep: dep.get("createdTime") or dep.get("lastUpdatedTime") or "",
        reverse=True,
    )


@app.post("/api/teardown/reconcile")
async def reconcile_teardowns_endpoint():
    count = reconcile_interrupted_teardowns()
    return {"reconciled": count}


@app.delete("/api/deploy/{instance_id}")
async def delete_deployment_endpoint(instance_id: str):
    """Remove a deployment from history; refuse (409) while it still has active work."""
    # No await from this check to the removal: a worker cannot start between them on the event loop.
    if _holds_local_work(instance_id, deployments.get(instance_id) or get_deployment(instance_id)):
        raise HTTPException(409, "Deployment still has active work; wait for it to finish before removing it from history")
    deployments.pop(instance_id, None)
    if db_delete_deployment(instance_id):
        logger.info("Deployment %s removed from history", instance_id)
        return {"message": "Deleted"}
    raise HTTPException(404, "Instance not found")


@app.post("/api/deployments/clear")
async def clear_all_deployments_endpoint():
    """Clear deployment history, retaining records that still have active work."""
    # No await from the liveness check to the removal, so no worker can start or end unseen between them.
    records = {record["instanceId"]: record for record in db_list_deployments()}
    records.update(deployments)
    retained = {instance_id for instance_id, record in records.items() if _holds_local_work(instance_id, record)}
    if retained:
        count = sum(1 for instance_id in records if instance_id not in retained and db_delete_deployment(instance_id))
        logger.info("Retained %d deployment(s) with active work in history", len(retained))
    else:
        count = db_clear_all()
    for instance_id in [i for i in deployments if i not in retained]:
        del deployments[instance_id]
    logger.info("Cleared %d deployments from history", count)
    return {"message": f"Cleared {count} deployments"}


# ── Lock API (persisted in SQLite) ─────────────────────────────────────

@app.get("/api/locks")
async def get_locks_endpoint():
    return get_locks()


@app.post("/api/locks/{resource_id:path}")
async def set_lock_endpoint(resource_id: str, name: str = "", resource_type: str = ""):
    set_lock(resource_id, name, resource_type)
    return {"message": "Locked"}


@app.delete("/api/locks/{resource_id:path}")
async def remove_lock_endpoint(resource_id: str):
    remove_lock(resource_id)
    return {"message": "Unlocked"}


# ── Form History API ───────────────────────────────────────────────────

@app.get("/api/form-history/{field}")
async def get_form_history_endpoint(field: str):
    return get_form_history(field)


@app.post("/api/form-history/{field}")
async def add_form_history_endpoint(field: str, value: str):
    add_form_history(field, value)
    return {"message": "Saved"}



# ── Stage ETA Memory API ──────────────────────────────────────────────

@app.get("/api/stage-etas")
async def get_stage_etas_endpoint():
    """Return per-stage median minutes and sample counts learned across runs."""
    from shared.stage_eta import get_stage_etas
    return get_stage_etas()

# ── Dismissed Teardowns API ────────────────────────────────────────────

@app.get("/api/dismissed-teardowns")
async def get_dismissed_endpoint():
    return get_dismissed_teardowns()


@app.post("/api/dismissed-teardowns/{instance_id}")
async def dismiss_teardown_endpoint(instance_id: str):
    dismiss_teardown(instance_id)
    return {"message": "Dismissed"}


@app.get("/api/scan/subscriptions")
async def list_subscriptions(force: bool = False):
    """List Azure subscriptions available to the current user."""
    try:
        cache_key = "subscriptions"
        if not force:
            cached = _get_timed_cached(cache_key, 180)
            if cached is not None:
                return cached
        subs = _list_subscriptions_sync(force=force)
        # Sort so default subscription comes first
        subs.sort(key=lambda s: not s.get("isDefault", False))
        result = [{"id": s["id"], "name": s["name"], "tenantId": s.get("tenantId", "")} for s in subs]
        _set_timed_cached(cache_key, result)
        return result
    except Exception as e:
        logger.error("Failed to list subscriptions: %s", e)
        return []


def _list_subscriptions_sync(force: bool = False) -> list[dict]:
    if not force:
        cached = _get_timed_cached("subscriptions_raw", 180)
        if cached is not None:
            return cached
    result = _az_run(
        ["az", "account", "list", "--query", "[].{id:id, name:name, tenantId:tenantId, isDefault:isDefault}", "-o", "json"],
        check=True,
    )
    subs = json.loads(result.stdout)
    subs.sort(key=lambda s: not s.get("isDefault", False))
    _set_timed_cached("subscriptions_raw", subs)
    return subs


@app.get("/api/scan/resources")
async def scan_resources(subscription_id: str = ""):
    """Scan for teardown candidates across Fabric and Azure."""
    loop = asyncio.get_event_loop()
    candidates = await loop.run_in_executor(None, _scan_resources_sync, subscription_id)
    return candidates


@app.post("/api/scan/resources/start")
async def start_scan_resources(subscription_id: str = ""):
    """Start an incremental teardown scan and return a scan id for polling."""
    scan_id = str(uuid.uuid4())
    scan_jobs[scan_id] = {
        "scanId": scan_id,
        "status": "running",
        "phase": "starting",
        "message": "Starting teardown scan...",
        "subscriptionId": subscription_id,
        "candidates": [],
        "counts": {"fabric": 0, "azure": 0, "spn": 0},
        "startedAt": datetime.now(timezone.utc).isoformat(),
        "completedAt": None,
        "error": "",
    }
    _create_logged_task(_run_scan_job(scan_id, subscription_id), name=f"resource-scan:{scan_id}")
    return {"scanId": scan_id}


@app.get("/api/scan/resources/{scan_id}")
async def get_scan_resources(scan_id: str):
    """Get incremental teardown scan state."""
    job = scan_jobs.get(scan_id)
    if not job:
        return {
            "scanId": scan_id,
            "status": "missing",
            "phase": "missing",
            "message": "Scan job not found. It may have expired after a backend restart.",
            "subscriptionId": "",
            "candidates": [],
            "counts": {"fabric": 0, "azure": 0, "spn": 0},
            "startedAt": None,
            "completedAt": datetime.now(timezone.utc).isoformat(),
            "error": "Scan job not found",
        }
    return job


def _scan_resources_sync(subscription_id: str, progress_callback=None, status_callback=None) -> list:
    candidates = []

    def emit_status(phase: str, message: str):
        if status_callback:
            status_callback(phase, message)

    def emit_candidate(candidate: dict, phase: str, message: str):
        existing_index = next(
            (index for index, existing in enumerate(candidates) if existing.get("id") == candidate.get("id")),
            None,
        )
        if existing_index is None:
            candidates.append(candidate)
        else:
            candidates[existing_index] = candidate
        if progress_callback:
            progress_callback(candidates, phase, message)

    # ── Collect previously deployed workspace names from DB ────────
    # An explicit scan qualifies a workspace (and seeds its Entra identity lookup) only from runs recorded in that
    # subscription; an unscoped discovery of the ambient tenant keeps every run's names.
    previously_deployed_ws_names: set[str] = set()
    for dep in deployments.values():
        cs = dep.get("customStatus", {})
        ws_name = cs.get("workspaceName", "")
        if ws_name and cs.get("runType") != "teardown" and (
                not subscription_id or _record_names_subscription(dep, subscription_id)):
            previously_deployed_ws_names.add(ws_name)
    if previously_deployed_ws_names:
        logger.info("Previously deployed workspaces from DB: %s", previously_deployed_ws_names)

    from concurrent.futures import ThreadPoolExecutor

    # Helper for Fabric scanning
    def scan_fabric_workspaces():
        fabric_results = []
        try:
            emit_status("fabric", "Scanning Fabric workspaces...")
            from shared.fabric_client import FabricClient
            # An explicit subscription scopes Fabric to that subscription's tenant like the ARG query below;
            # only an unscoped discovery scan uses the ambient credential.
            fabric = _pinned_fabric_client(subscription_id) if subscription_id else FabricClient()

            live_workspace_query_blocked = False
            stale_workspace_cache_used = False
            try:
                ws_result = {"value": fabric.list_workspaces(max_retries=1)}
                _set_timed_cached("fabric:workspaces", ws_result)
            except Exception as ex:
                live_workspace_query_blocked = True
                logger.warning(
                    "Fabric workspace scan live query failed; not using deployment history or stale workspace cache as teardown candidates: %s",
                    ex,
                )
                ws_result = {"value": []}

            workspaces = live_fabric_workspaces_for_teardown(
                ws_result.get("value", []) if ws_result else [],
                previously_deployed_ws_names,
            )

            def check_workspace(ws):
                name = ws.get("displayName", "")
                ws_id = ws.get("id", "")
                persisted_only = bool(ws.get("_persistedOnly"))
                try:
                    items_cache_key = f"fabric:items:{ws_id}"
                    items = _get_timed_cached(items_cache_key, 120)
                    item_scan_blocked = False
                    stale_items_used = False
                    if items is None:
                        try:
                            if persisted_only or live_workspace_query_blocked:
                                raise RuntimeError("live Fabric item query skipped because workspace enumeration is unavailable")
                            items = fabric.list_items(ws_id, max_retries=1)
                            _set_timed_cached(items_cache_key, items)
                        except Exception as item_ex:
                            items = _get_stale_timed_cached(items_cache_key)
                            if items is not None:
                                stale_items_used = True
                                logger.warning("Fabric item scan for '%s' failed; using stale item cache: %s", name, item_ex)
                            else:
                                item_scan_blocked = True
                                items = []
                                logger.warning("Fabric item scan for '%s' unavailable: %s", name, item_ex)

                    item_count = len(items)
                    item_types: dict[str, int] = {}
                    for item in items:
                        t = item.get("type", "Unknown")
                        item_types[t] = item_types.get(t, 0) + 1

                    source_contract_names = {
                        "healthcare1_msft_admin",
                        "healthcare1_msft_bronze",
                        "healthcare1_msft_silver",
                        "healthcare1_msft_gold_omop",
                        "healthcare1_msft_clinical_data_foundation_ingestion",
                        "healthcare1_msft_imaging_with_clinical_foundation_ingestion",
                        "healthcare1_msft_omop_analytics",
                    }
                    live_names = {str(item.get("displayName", "")) for item in items}
                    has_hds = source_contract_names.issubset(live_names)
                    is_previously_deployed = name in previously_deployed_ws_names

                    if not has_hds and not is_previously_deployed:
                        return None

                    eventhouse_item = next(
                        (i for i in items
                         if i.get("type") == "Eventhouse" and "masimo" in i.get("displayName", "").lower()),
                        None,
                    )
                    has_eventhouse = eventhouse_item is not None

                    artifact_list = []
                    for t in sorted(item_types.keys()):
                        count = item_types[t]
                        if count > 3:
                            artifact_list.append(f"{t}: (×{count})")
                        else:
                            matching_names = [i.get("displayName", "") for i in items if i.get("type") == t]
                            artifact_list.append(f"{t}: {', '.join(matching_names)}")

                    scan_notes = []
                    if live_workspace_query_blocked:
                        scan_notes.append("live Fabric workspace API blocked")
                    if stale_workspace_cache_used:
                        scan_notes.append("workspace list from stale cache")
                    if stale_items_used:
                        scan_notes.append("item list from stale cache")
                    if item_scan_blocked:
                        scan_notes.append("item inventory unavailable")
                    if persisted_only:
                        scan_notes.append("workspace recovered from deployment history")
                    if scan_notes:
                        artifact_list.append(f"Scan note: {'; '.join(scan_notes)}")

                    has_fn_clinical_alerts = False
                    if has_eventhouse and eventhouse_item:
                        try:
                            kql_db_item = next(
                                (i for i in items if i.get("type") == "KQLDatabase"),
                                None,
                            )
                            if kql_db_item:
                                kql_cache_key = f"fabric:kqlfn:{ws_id}:{kql_db_item.get('id', '')}"
                                cached_fn_check = _get_timed_cached(kql_cache_key, 120)
                                if cached_fn_check is None:
                                    cached_fn_check = _get_stale_timed_cached(kql_cache_key)
                                if cached_fn_check is not None:
                                    has_fn_clinical_alerts = bool(cached_fn_check)
                                elif not live_workspace_query_blocked:
                                    db_detail = fabric.call(
                                        "GET",
                                        f"/workspaces/{ws_id}/kqlDatabases/{kql_db_item['id']}",
                                    )
                                    kusto_uri = ""
                                    if db_detail:
                                        props = db_detail.get("properties", {})
                                        kusto_uri = props.get("queryServiceUri", "") or props.get("kustoUri", "")
                                    if kusto_uri:
                                        from shared.kusto_client import KustoClient
                                        kusto = KustoClient(kusto_uri, kql_db_item.get("displayName", "MasimoKQLDB"), credential=fabric.credential)
                                        rows = kusto.execute_query(".show functions | where Name == 'fn_ClinicalAlerts'")
                                        has_fn_clinical_alerts = len(rows) > 0
                                        _set_timed_cached(kql_cache_key, has_fn_clinical_alerts)
                        except Exception as kql_e:
                            logger.warning("Could not check fn_ClinicalAlerts in '%s': %s", name, kql_e)

                    detection_qualified = has_hds and has_eventhouse and has_fn_clinical_alerts
                    qualified = detection_qualified or is_previously_deployed

                    missing = []
                    if not has_eventhouse:
                        missing.append("MasimoEventhouse")
                    if not has_fn_clinical_alerts:
                        missing.append("fn_ClinicalAlerts")
                    if not has_hds:
                        missing.append("HDS")

                    if detection_qualified:
                        detail = f"Full deployment — {item_count} Fabric items"
                    elif is_previously_deployed and not detection_qualified:
                        detail = f"Previously deployed workspace — {item_count} Fabric items"
                        if missing and not item_scan_blocked:
                            detail += f" (missing: {', '.join(missing)})"
                        if item_scan_blocked:
                            detail += " (live Fabric inventory unavailable)"
                    else:
                        detail = f"Partial deployment — missing: {', '.join(missing)}"

                    status = "full" if detection_qualified else "partial"

                    return {
                        "type": "fabric",
                        "name": name,
                        "id": ws_id,
                        "status": status,
                        "detail": detail,
                        "resourceCount": item_count,
                        "expectedCount": item_count,
                        "matchedArtifacts": artifact_list,
                        "qualified": qualified,
                        "previouslyDeployed": is_previously_deployed,
                        "detectedArtifacts": {
                            "hasHDS": has_hds,
                            "hasEventhouse": has_eventhouse,
                            "hasFnClinicalAlerts": has_fn_clinical_alerts,
                        },
                    }
                except Exception as ex:
                    logger.warning("Failed to check workspace '%s': %s", name, ex)
                    return None

            with ThreadPoolExecutor(max_workers=6) as ws_executor:
                fabric_results = [r for r in ws_executor.map(check_workspace, workspaces) if r is not None]
        except Exception as e:
            logger.error("Fabric scan failed: %s", e)
        return fabric_results

    # Helper for Azure RG scanning
    def scan_azure_rgs():
        azure_results = []
        try:
            emit_status("azure", "Scanning Azure resource groups with Azure Resource Graph...")
            safe_subscription = subscription_id.replace("'", "''")
            query = (
                "Resources "
                "| where resourceGroup startswith 'rg-med' or resourceGroup startswith 'rg-medtech' "
            )
            if safe_subscription:
                query += f"| where subscriptionId =~ '{safe_subscription}' "
            query += (
                "| summarize resourceCount=count(), artifacts=make_list(pack('name', name, 'type', type), 200) "
                "  by resourceGroup, subscriptionId "
                "| order by resourceGroup asc"
            )

            graph_args = ["az", "graph", "query", "-q", query, "--first", "1000", "-o", "json"]
            if subscription_id:
                graph_args += ["--subscriptions", subscription_id]
            result = _az_run(graph_args, check=True, timeout=30)
            rows = json.loads(result.stdout or "{}").get("data", [])

            for row in rows:
                rg_name = row.get("resourceGroup", "")
                sub_id = row.get("subscriptionId", subscription_id)
                resources = row.get("artifacts", []) or []
                res_count = int(row.get("resourceCount", len(resources)) or 0)
                artifact_list = [f"{str(r.get('type', '')).split('/')[-1]}: {r.get('name', '')}" for r in resources]
                status = "full" if res_count >= 10 else "partial"
                azure_results.append({
                    "type": "azure",
                    "name": rg_name,
                    "id": f"/subscriptions/{sub_id}/resourceGroups/{rg_name}",
                    "status": status,
                    "detail": f"{'Full' if status == 'full' else 'Partial'} Azure deployment — {res_count} resources",
                    "resourceCount": res_count,
                    "expectedCount": 12,
                    "matchedArtifacts": artifact_list,
                    "subscription": sub_id,
                })
        except Exception as e:
            logger.error("Azure Resource Graph scan failed: %s", e)
        return azure_results

    # Run Fabric and Azure scans concurrently!
    with ThreadPoolExecutor(max_workers=2) as main_executor:
        fabric_future = main_executor.submit(scan_fabric_workspaces)
        azure_future = main_executor.submit(scan_azure_rgs)
        fabric_candidates = fabric_future.result()
        azure_candidates = azure_future.result()

    # Emit all results sequentially to keep callback and candidates array clean and thread-safe
    for fc in fabric_candidates:
        emit_candidate(fc, "fabric", f"Discovered Fabric workspace: {fc['name']}")

    for ac in azure_candidates:
        emit_candidate(ac, "azure", f"Discovered Azure resource group: {ac['name']}")

    # ── Scan for SPNs matching workspace names ─────────────────────
    emit_status("spn", "Scanning Entra workspace identities...")
    fabric_names = {c["name"] for c in candidates if c["type"] == "fabric"}
    spn_workspace_names = fabric_names | previously_deployed_ws_names
    seen_spn_ids = set()

    # `az ad` has no --subscription, so an explicitly scoped scan reads Entra through Graph with a token pinned to
    # that subscription's tenant. The token is fetched once here, before the worker threads share it.
    graph = graph_error = None
    if subscription_id and spn_workspace_names:
        import urllib.parse
        from shared.full_teardown import GRAPH, AzureCliTokens, Rest
        graph = Rest(AzureCliTokens(subscription_id, runner=_az_run))
        try:
            graph.tokens.token(GRAPH)
        except Exception as ex:
            graph_error = ex
            emit_status("spn", f"Entra identities unavailable for subscription {subscription_id}; not read from the Azure CLI default tenant: {str(ex)[:300]}")

    def list_identities(ws_name: str) -> list[dict]:
        if graph is None:
            identities = []
            app_result = _az_run(
                ["az", "ad", "app", "list", "--display-name", ws_name,
                 "--query", "[].{appId:appId, displayName:displayName, id:id}", "-o", "json"],
                check=True,
            )
            for app in json.loads(app_result.stdout or "[]"):
                app["objectType"] = "appRegistration"
                identities.append(app)

            sp_result = _az_run(
                ["az", "ad", "sp", "list", "--display-name", ws_name,
                 "--query", "[].{appId:appId, displayName:displayName, id:id}", "-o", "json"],
                check=True,
            )
            for sp in json.loads(sp_result.stdout or "[]"):
                sp["objectType"] = "servicePrincipal"
                identities.append(sp)
            return identities
        if graph_error is not None:
            raise RuntimeError(f"no Graph token for subscription {subscription_id}: {graph_error}")
        # Same match as `az ad app/sp list --display-name`: a displayName prefix filter.
        name_filter = urllib.parse.quote(f"startswith(displayName,'{ws_name.replace(chr(39), chr(39) * 2)}')")
        return [
            {"appId": entry.get("appId"), "displayName": entry.get("displayName"), "id": entry.get("id"), "objectType": object_type}
            for object_type, collection in (("appRegistration", "applications"), ("servicePrincipal", "servicePrincipals"))
            for entry in graph.pages(f"{GRAPH}/v1.0/{collection}?$filter={name_filter}&$select=appId,displayName,id", GRAPH,
                                     fields=("id", "appId", "displayName"))
        ]

    def check_spn(ws_name):
        spn_cache_key = f"spn:{subscription_id.lower()}:{ws_name.lower()}" if subscription_id else f"spn:{ws_name.lower()}"
        cached = _get_timed_cached(spn_cache_key, 600)
        if cached is not None:
            return cached

        try:
            identities = list_identities(ws_name)
            _set_timed_cached(spn_cache_key, identities)
            return identities
        except Exception as ex:
            stale = _get_stale_timed_cached(spn_cache_key)
            if stale is not None:
                logger.warning("Entra identity scan for '%s' failed; using stale identity cache: %s", ws_name, ex)
                return stale
            logger.warning("Entra identity scan for '%s' failed: %s", ws_name, ex)
            return []

    with ThreadPoolExecutor(max_workers=4) as spn_executor:
        spn_map_results = list(spn_executor.map(check_spn, sorted(spn_workspace_names)))

    for spns in spn_map_results:
        for spn in spns:
            spn_id = spn.get("id", "")
            if spn_id in seen_spn_ids:
                continue
            seen_spn_ids.add(spn_id)

            ws_exists = spn.get("displayName", "") in fabric_names
            status = "active" if ws_exists else "orphaned"

            candidate = {
                "type": "spn",
                "name": spn.get("displayName", "Unknown"),
                "id": spn_id,
                "status": status,
                "detail": f"Workspace identity {('app registration' if spn.get('objectType') == 'appRegistration' else 'service principal')} ({'workspace exists' if ws_exists else 'workspace deleted'}) — appId: {spn.get('appId', 'unknown')}",
                "matchedArtifacts": [f"{('App Registration' if spn.get('objectType') == 'appRegistration' else 'Service Principal')}: {spn.get('displayName', '')} (appId: {spn.get('appId', '')})"],
            }
            emit_candidate(candidate, "spn", f"Discovered Entra identity: {candidate['name']}")

    emit_status("complete", f"Scan complete — {len(candidates)} candidates discovered")
    return candidates


# ── Azure Health Data Services FHIR region validation ──────────────────

FHIR_REGION_CACHE_KEY = "fhir_regions"
FHIR_REGION_PROVIDER_QUERY = "resourceTypes[?resourceType=='workspaces/fhirservices'].locations[]"
FHIR_FALLBACK_REGIONS = [
    "australiaeast", "canadacentral", "centralindia", "eastus", "eastus2",
    "francecentral", "germanywestcentral", "japaneast", "koreacentral",
    "northcentralus", "northeurope", "qatarcentral", "southcentralus",
    "southeastasia", "swedencentral", "switzerlandnorth", "uksouth",
    "westcentralus", "westeurope", "westus2", "westus3",
]


def _normalize_azure_location(location: str) -> str:
    """Convert an Azure display location ("East US") to ARM form ("eastus")."""
    return re.sub(r"\s+", "", location).lower()


@app.get("/api/scan/fhir-regions")
@app.get("/api/scan/ahds-regions")
async def list_fhir_regions(force: bool = False):
    """Return Azure regions where AHDS FHIR services are deployable."""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _list_fhir_regions_sync, force)


def _list_fhir_regions_sync(force: bool = False) -> list[str]:
    """Query ARM for AHDS FHIR service locations, with stale/offline fallback."""
    if not force:
        cached = _get_timed_cached(FHIR_REGION_CACHE_KEY, 86400)
        if cached is not None:
            return cached

    try:
        proc = _az_run(
            [
                "az", "provider", "show", "--namespace", "Microsoft.HealthcareApis",
                "--query", FHIR_REGION_PROVIDER_QUERY,
                "-o", "json",
            ],
            check=True,
        )
        regions = json.loads(proc.stdout or "[]")
        result = sorted({_normalize_azure_location(region) for region in regions if region})
        if not result:
            raise ValueError("Azure provider returned no AHDS FHIR regions")
        _set_timed_cached(FHIR_REGION_CACHE_KEY, result)
        return result
    except Exception as e:
        stale = _get_stale_timed_cached(FHIR_REGION_CACHE_KEY)
        if stale:
            logger.warning("Failed to query AHDS FHIR regions; using stale cache: %s", e)
            return stale
        logger.warning("Failed to query AHDS FHIR regions; using fallback list: %s", e)
        return FHIR_FALLBACK_REGIONS.copy()


# ── Fabric Capacity API ────────────────────────────────────────────────

@app.get("/api/scan/capacities")
async def list_capacities(subscription_id: str = "", force: bool = False):
    """List Fabric capacities in the requested or all accessible subscriptions."""
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(None, _list_capacities_sync, subscription_id, force)
    return result


def _list_capacities_sync(subscription_id: str, force: bool = False) -> list:
    """Query Fabric capacities across all accessible subscriptions or a specific one."""
    cache_key = f"capacities:{subscription_id or 'all'}"
    if not force:
        cached = _get_timed_cached(cache_key, 120)
        if cached is not None:
            return cached
    try:
        subscriptions = _list_subscriptions_sync()
        subscription_names = {sub.get("id", ""): sub.get("name", "") for sub in subscriptions}

        query = (
            "Resources "
            "| where type =~ 'microsoft.fabric/capacities' "
            "| project name, id, resourceGroup, location, subscriptionId, "
            "sku=tostring(sku.name), state=tostring(properties.state)"
        )
        if subscription_id:
            safe_subscription_id = subscription_id.replace("'", "''")
            query += f" | where subscriptionId =~ '{safe_subscription_id}'"

        proc = _az_run(
            ["az", "graph", "query", "-q", query, "--first", "1000", "-o", "json"],
            timeout=30,
        )

        capacities: list[dict] = []
        if proc.returncode == 0:
            graph_result = json.loads(proc.stdout or "{}")
            for capacity in graph_result.get("data", []):
                sub_id = capacity.get("subscriptionId", "")
                capacities.append(
                    {
                        "name": capacity.get("name", ""),
                        "id": capacity.get("id", ""),
                        "state": capacity.get("state", "Unknown") or "Unknown",
                        "sku": capacity.get("sku", ""),
                        "resourceGroup": capacity.get("resourceGroup", ""),
                        "location": capacity.get("location", ""),
                        "subscription": sub_id,
                        "subscriptionName": subscription_names.get(sub_id, sub_id),
                    }
                )
        else:
            logger.warning(
                "Azure Resource Graph capacity query failed, falling back to az fabric capacity list: %s",
                (proc.stderr or "unknown error").strip()[:400],
            )
            fallback_subscriptions = [
                next(
                    (sub for sub in subscriptions if sub.get("id") == subscription_id),
                    {"id": subscription_id, "name": subscription_id, "isDefault": False},
                )
            ] if subscription_id else subscriptions[:12]

            seen_capacity_ids: set[str] = set()
            for sub in fallback_subscriptions:
                sub_id = sub.get("id", "")
                sub_name = sub.get("name", sub_id)
                if not sub_id:
                    continue

                sub_proc = _az_run(
                    [
                        "az", "fabric", "capacity", "list",
                        "--subscription", sub_id,
                        "--query", "[].{name:name, id:id, state:state, sku:sku.name, resourceGroup:resourceGroup, location:location}",
                        "-o", "json",
                    ],
                    timeout=15,
                )
                if sub_proc.returncode != 0:
                    logger.info(
                        "Skipping fallback Fabric capacity scan for subscription '%s' (%s): %s",
                        sub_name,
                        sub_id,
                        (sub_proc.stderr or "access unavailable").strip()[:300],
                    )
                    continue

                sub_capacities = json.loads(sub_proc.stdout or "[]")
                for capacity in sub_capacities:
                    capacity_id = capacity.get("id", "")
                    dedupe_key = capacity_id or f"{sub_id}:{capacity.get('resourceGroup', '')}:{capacity.get('name', '')}"
                    if dedupe_key in seen_capacity_ids:
                        continue
                    seen_capacity_ids.add(dedupe_key)
                    capacities.append(
                        {
                            "name": capacity["name"],
                            "id": capacity_id,
                            "state": capacity.get("state", "Unknown"),
                            "sku": capacity.get("sku", ""),
                            "resourceGroup": capacity.get("resourceGroup", ""),
                            "location": capacity.get("location", ""),
                            "subscription": sub_id,
                            "subscriptionName": sub_name,
                        }
                    )

        capacities.sort(
            key=lambda capacity: (
                capacity.get("state") != "Active",
                capacity.get("subscriptionName", "").lower(),
                capacity.get("name", "").lower(),
            )
        )
        _set_timed_cached(cache_key, capacities)
        return capacities
    except Exception as e:
        logger.warning("Failed to list Fabric capacities across subscriptions: %s", e)
        return []


@app.post("/api/capacity/pause")
async def pause_capacity(subscription_id: str, resource_group: str, name: str):
    """Pause a Fabric capacity."""
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, _pause_capacity_sync, subscription_id, resource_group, name)
    return {"message": f"Capacity '{name}' paused"}


def _pause_capacity_sync(subscription_id: str, resource_group: str, name: str):
    """Suspend a Fabric capacity via az CLI (async — returns immediately)."""
    sub_arg = ["--subscription", subscription_id] if subscription_id else []
    proc = _az_run(
        ["az", "fabric", "capacity", "suspend",
         "--resource-group", resource_group,
         "--capacity-name", name,
         "--no-wait"] + sub_arg,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"az fabric capacity suspend failed: {proc.stderr.strip()}")
    logger.info("Pause initiated for capacity '%s' in RG '%s' (async)", name, resource_group)


@app.post("/api/capacity/resume")
async def resume_capacity(subscription_id: str, resource_group: str, name: str):
    """Resume a paused Fabric capacity."""
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, _resume_capacity_sync, subscription_id, resource_group, name)
    return {"message": f"Capacity '{name}' resumed"}


def _resume_capacity_sync(subscription_id: str, resource_group: str, name: str):
    """Resume a Fabric capacity via az CLI (async — returns immediately)."""
    sub_arg = ["--subscription", subscription_id] if subscription_id else []
    proc = _az_run(
        ["az", "fabric", "capacity", "resume",
         "--resource-group", resource_group,
         "--capacity-name", name,
         "--no-wait"] + sub_arg,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"az fabric capacity resume failed: {proc.stderr.strip()}")
    logger.info("Resume initiated for capacity '%s' in RG '%s' (async)", name, resource_group)


# ── Deployment-to-Capacity mapping lookup ──────────────────────────────

@app.get("/api/deployment-capacity/{rg_name}")
async def get_deployment_capacity(rg_name: str):
    """Look up which Fabric capacity was used for a given resource group."""
    for dep in deployments.values():
        cs = dep.get("customStatus", {})
        if cs.get("resourceGroupName") == rg_name and cs.get("capacityName"):
            return {
                "capacityName": cs["capacityName"],
                "capacityResourceGroup": cs.get("capacityResourceGroup", ""),
                "capacitySubscriptionId": cs.get("capacitySubscriptionId", ""),
                "workspaceName": cs.get("workspaceName", ""),
            }
    return None


@app.get("/api/deploy/check-existing")
async def check_existing_deployment(workspace_name: str = "", resource_group: str = "", deep: bool = False):
    """Check if a deployment already exists.

    The default path is intentionally cheap for keystroke/debounce UI checks and
    only reads local deployment history. Pass deep=1 to run live Azure/FHIR/
    storage inspections before final review/deploy.
    """
    if not workspace_name and not resource_group:
        return None

    # Check deployment history for a successful run with this workspace/RG
    prior_deploy = None
    for dep in deployments.values():
        cs = dep.get("customStatus", {})
        if dep.get("runtimeStatus") != "Completed":
            continue
        if cs.get("status") != "succeeded":
            continue
        if dep.get("name") == "teardown_orchestrator":
            continue
        ws = cs.get("workspaceName", "")
        rg = cs.get("resourceGroupName", "")
        if (workspace_name and ws == workspace_name) or (resource_group and rg == resource_group):
            prior_deploy = dep
            # Don't break — keep looking for the most recent one

    if not prior_deploy:
        return None

    prior_cs = prior_deploy.get("customStatus", {})
    prior_config = prior_cs.get("deployConfig", {})
    result = {
        "found": True,
        "instanceId": prior_deploy.get("instanceId", ""),
        "createdTime": prior_deploy.get("createdTime", ""),
        "workspaceName": prior_cs.get("workspaceName", ""),
        "resourceGroupName": prior_cs.get("resourceGroupName", ""),
        "configuredPatientCount": prior_config.get("patient_count", 0),
        "fhirPatientCount": 0,
        "fhirDeviceCount": 0,
        "emulatorRunning": False,
        "azureRgExists": False,
        "priorConfig": prior_config,
        "liveValidated": False,
    }

    if not deep:
        result["liveValidated"] = False
        return result

    # Check Azure RG existence and live resource counts only when explicitly requested. Every live read is
    # pinned to the matched run's recorded subscription, so its estate is never mixed with a same-named one
    # in the Azure CLI default subscription.
    rg_name = prior_cs.get("resourceGroupName", "")
    if rg_name:
        subscription_id = _record_subscription(prior_cs)
        if not subscription_id:
            logger.warning("Live check of prior run '%s' skipped: it recorded no subscription", result["instanceId"])
            result["liveValidated"] = False
            return result
        loop = asyncio.get_event_loop()
        rg_exists = await loop.run_in_executor(None, _check_rg_exists, subscription_id, rg_name)
        if rg_exists is None:
            result["liveValidated"] = False
            return result
        result["azureRgExists"] = rg_exists

        if rg_exists:
            # Check emulator status
            emu_state = await loop.run_in_executor(None, _check_emulator_status, subscription_id, rg_name)
            result["emulatorRunning"] = emu_state.get("running", False)
            result["emulatorDeviceCount"] = emu_state.get("deviceCount", 0)

            # Query FHIR for actual patient + device counts, and storage stats
            fhir_counts = await loop.run_in_executor(None, _query_fhir_counts, subscription_id, rg_name)
            result["fhirPatientCount"] = fhir_counts.get("patients", 0)
            result["fhirDeviceCount"] = fhir_counts.get("devices", 0)
            result["exportedFiles"] = fhir_counts.get("exportedFiles", 0)
            result["dicomStudies"] = fhir_counts.get("dicomStudies", 0)
        result["liveValidated"] = True
    return result


def _check_rg_exists(subscription_id: str, rg_name: str) -> bool | None:
    """Whether ``rg_name`` exists in ``subscription_id``; ``None`` when the probe fails (unknown, not absent)."""
    _require_read_subscription(subscription_id, "", rg_name)
    cache_key = f"rg_exists:{subscription_id.lower()}:{rg_name}"
    cached = _get_cached(cache_key)
    if cached is not None:
        return cached
    try:
        proc = _az_run(["az", "group", "exists", "--name", rg_name, "--subscription", subscription_id])
    except Exception as e:
        logger.warning("Resource group probe for '%s' failed: %s", rg_name, e)
        return None
    answer = (proc.stdout or "").strip().lower()
    if proc.returncode != 0 or answer not in {"true", "false"}:
        logger.warning("Resource group probe for '%s' was unreadable (exit=%d): %s", rg_name, proc.returncode, (proc.stderr or proc.stdout or "").strip()[:200])
        return None
    result = answer == "true"
    _set_cached(cache_key, result)
    return result


def _check_emulator_status(subscription_id: str, rg_name: str) -> dict:
    _require_read_subscription(subscription_id, "", rg_name)
    cache_key = f"emulator:{subscription_id.lower()}:{rg_name}"
    cached = _get_cached(cache_key)
    if cached is not None:
        return cached
    try:
        proc = _az_run([
            "az", "container", "show",
            "--resource-group", rg_name,
            "--name", "masimo-emulator-grp",
            "--subscription", subscription_id,
            "--query", "{state:instanceView.state, deviceCount:containers[0].environmentVariables[?name=='DEVICE_COUNT'].value | [0]}",
            "-o", "json",
        ])
        if proc.returncode == 0 and proc.stdout.strip():
            data = json.loads(proc.stdout)
            result = {
                "running": data.get("state") == "Running",
                "deviceCount": int(data.get("deviceCount", 100)),
            }
            _set_cached(cache_key, result)
            return result
    except Exception as e:
        logger.warning("Emulator status check failed: %s", e)
    return {"running": False, "deviceCount": 0}


def _query_fhir_counts(subscription_id: str, rg_name: str) -> dict:
    """Query FHIR service in ``subscription_id`` for actual patient and device counts, plus storage stats.

    Without a subscription nothing is queried and the counts stay unverified: they are never read from the
    Azure CLI default subscription.
    """
    result = {"patients": 0, "devices": 0, "exportedFiles": 0, "dicomStudies": 0, "countsVerified": False}
    patients_ok = devices_ok = False
    if not subscription_id:
        logger.warning("FHIR counts for RG '%s' skipped: no pinned subscription", rg_name)
        return result
    sub_arg = ["--subscription", subscription_id]
    try:
        # Find FHIR service from the RG using resource list (more reliable)
        proc = _az_run([
            "az", "resource", "list", "-g", rg_name, *sub_arg,
            "--resource-type", "Microsoft.HealthcareApis/workspaces/fhirservices",
            "--query", "[0].name", "-o", "tsv",
        ])
        if proc.returncode != 0:
            logger.warning("FHIR resource query failed in RG '%s' (exit=%d)", rg_name, proc.returncode)
            return result
        if not proc.stdout.strip():
            logger.info("No FHIR service in RG '%s'", rg_name)
            result["countsVerified"] = True
            return result
        fhir_name = proc.stdout.strip()  # e.g. "hdwsXXX/fhirXXX"
        logger.info("FHIR resource name: '%s'", fhir_name)
        parts = fhir_name.split("/")
        if len(parts) != 2:
            logger.warning("FHIR resource name '%s' doesn't match expected format 'workspace/service'", fhir_name)
            return result
        fhir_url = f"https://{parts[0]}-{parts[1]}.fhir.azurehealthcareapis.com"
        logger.info("FHIR URL: %s", fhir_url)

        # Get FHIR token using the service URL as the resource
        token_proc = _az_run([
            "az", "account", "get-access-token",
            "--resource", fhir_url, *sub_arg,
            "--query", "accessToken", "-o", "tsv",
        ])
        if token_proc.returncode != 0 or not token_proc.stdout.strip():
            logger.warning("Failed to get FHIR token (exit=%d, stderr='%s')", token_proc.returncode, token_proc.stderr[:200] if token_proc.stderr else "")
            return result
        token = token_proc.stdout.strip()

        import requests as _requests
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/fhir+json"}

        # Count patients
        try:
            patient_resp = _requests.get(f"{fhir_url}/Patient?_summary=count", headers=headers, timeout=30)
            if patient_resp.ok:
                result["patients"] = patient_resp.json().get("total", 0)
                patients_ok = True
                logger.info("FHIR patients: %d", result["patients"])
            else:
                logger.warning("FHIR Patient query failed: %d %s", patient_resp.status_code, patient_resp.text[:200])
        except Exception as e:
            logger.warning("FHIR Patient query exception: %s", e)

        # Count devices
        try:
            device_resp = _requests.get(f"{fhir_url}/Device?_summary=count", headers=headers, timeout=30)
            if device_resp.ok:
                result["devices"] = device_resp.json().get("total", 0)
                devices_ok = True
                logger.info("FHIR devices: %d", result["devices"])
            else:
                logger.warning("FHIR Device query failed: %d %s", device_resp.status_code, device_resp.text[:200])
        except Exception as e:
            logger.warning("FHIR Device query exception: %s", e)
        result["countsVerified"] = patients_ok and devices_ok

        # Count FHIR export files and DICOM studies in storage
        try:
            st_proc = _az_run([
                "az", "storage", "account", "list", "-g", rg_name, *sub_arg,
                "--query", "[?kind=='StorageV2'].name | [0]", "-o", "tsv",
            ])
            if st_proc.returncode == 0 and st_proc.stdout.strip():
                st_name = st_proc.stdout.strip()
                logger.info("Storage account: %s", st_name)

                # Count fhir-export blobs
                export_proc = _az_run([
                    "az", "storage", "blob", "list",
                    "--container-name", "fhir-export",
                    "--account-name", st_name, *sub_arg,
                    "--auth-mode", "login",
                    "--query", "length(@)", "-o", "tsv",
                ])
                if export_proc.returncode == 0 and export_proc.stdout.strip():
                    result["exportedFiles"] = int(export_proc.stdout.strip())

                # Count dicom-output blobs
                dicom_proc = _az_run([
                    "az", "storage", "blob", "list",
                    "--container-name", "dicom-output",
                    "--account-name", st_name, *sub_arg,
                    "--auth-mode", "login",
                    "--query", "length(@)", "-o", "tsv",
                ])
                if dicom_proc.returncode == 0 and dicom_proc.stdout.strip():
                    result["dicomStudies"] = int(dicom_proc.stdout.strip())

                logger.info("Storage counts — exported: %d, DICOM: %d", result["exportedFiles"], result["dicomStudies"])
        except Exception as e:
            logger.warning("Storage count query failed: %s", e)

    except Exception as e:
        logger.warning("FHIR count query failed: %s", e)
    return result


def _active_hosted_runs() -> int:
    # Peer-sandbox runs imported as history are read-only here and never block this sandbox.
    return sum(dep.get("runtimeStatus") in {"Running", "Pending"}
               for dep in deployments.values()
               if (dep.get("customStatus") or {}).get("runType") != "teardownBatch"
               and not (dep.get("customStatus") or {}).get("importedFrom")) + sum(
        not task.done() for tasks in _addon_tasks.values() for task in tasks)


# The server's event loop; history imports finishing on worker threads hand their results to it.
_MAIN_LOOP: asyncio.AbstractEventLoop | None = None


def _merge_imported_deployments(records: list[dict]) -> int:
    """Add imported history to the live registry on the event loop thread.

    Only unknown IDs, or entries that are themselves imported read-only history with no live local worker,
    are (re)placed: a run this process owns is a live object other coroutines mutate and must never be
    swapped out.
    """
    merged = 0
    for dep in records:
        current = deployments.get(dep["instanceId"])
        if current is not None and (not (current.get("customStatus") or {}).get("importedFrom")
                                    or _has_live_worker(dep["instanceId"])):
            continue
        deployments[dep["instanceId"]] = dep
        merged += 1
    return merged


def _sync_authenticated_target_history(tenant_id: str, subscription_id: str) -> dict[str, int]:
    """Import prior runs and their form_history for a verified authenticated target.

    Runs on a worker thread (blocking SQLite and share I/O); the registry mutation is scheduled onto the
    event loop so it never races coroutines that hold the live deployment objects.
    """
    outcome = import_target_history_from_shared_storage(tenant_id, subscription_id)
    if outcome.get("importedDeployments"):
        records = db_list_deployments()
        loop = _MAIN_LOOP
        try:
            on_loop = asyncio.get_running_loop() is loop
        except RuntimeError:
            on_loop = False
        if loop is not None and loop.is_running() and not on_loop:
            loop.call_soon_threadsafe(_merge_imported_deployments, records)
        else:
            _merge_imported_deployments(records)
    return outcome


def _invalidate_auth_caches() -> None:
    with _CACHE_LOCK:
        _timed_cache.clear()
        _scan_cache.clear()
        _save_persistent_cache()


install_hosted_routes(app, _active_hosted_runs, _invalidate_auth_caches, _sync_authenticated_target_history)
# Register last so every API route has precedence over the SPA fallback.
_UI_DIST = Path(__file__).resolve().parent.parent / "orchestrator-ui" / "dist"
if _UI_DIST.is_dir():
    from fastapi.staticfiles import StaticFiles
    from starlette.exceptions import HTTPException as StarletteHTTPException

    class _SPAStaticFiles(StaticFiles):
        async def get_response(self, path, scope):
            if path == "api" or path.startswith("api/"):
                raise StarletteHTTPException(404)
            try:
                return await super().get_response(path, scope)
            except StarletteHTTPException as exc:
                if exc.status_code != 404 or Path(path).suffix:
                    raise
                return await super().get_response("index.html", scope)

    app.mount("/", _SPAStaticFiles(directory=str(_UI_DIST), html=True), name="ui")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "7071"))
    logger.info("Starting local dev server on http://localhost:%d", port)
    logger.info("This calls real Azure/Fabric APIs using your current az login credentials")
    try:
        uvicorn.run(app, host="0.0.0.0", port=port, log_level="info", timeout_graceful_shutdown=3)
    except KeyboardInterrupt:
        logger.info("Server stopped by user (Ctrl+C)")
    except SystemExit:
        logger.critical("SERVER EXITED VIA SystemExit — see traceback below", exc_info=True)
        _log_thread_stacks("SystemExit")
        raise
    except BaseException:
        logger.critical("SERVER CRASHED — see traceback below", exc_info=True)
        _log_thread_stacks("BaseException")
        raise
    finally:
        logger.info("Server process exiting")

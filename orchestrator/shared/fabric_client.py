"""Fabric REST API client.

Replaces the PowerShell Invoke-FabricApi helper with a Python equivalent.
Handles 429 rate-limiting, 202 long-running operations, and token refresh.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any, Callable
from urllib.parse import unquote, urlsplit
from uuid import UUID

import requests
from azure.identity import DefaultAzureCredential

from .onelake_client import private_workspace_id, require_private_fabric_dns

logger = logging.getLogger(__name__)

FABRIC_RESOURCE = "https://api.fabric.microsoft.com"
FABRIC_API_BASE = "https://api.fabric.microsoft.com/v1"

_READ_ONLY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_TRANSIENT_NETWORK_ERRORS = (
    requests.exceptions.ConnectionError,
    requests.exceptions.ChunkedEncodingError,
    requests.exceptions.Timeout,
)


def _retry_network_error(
    method: str,
    endpoint: str,
    error: requests.exceptions.RequestException,
    attempt: int,
    max_retries: int,
    deadline: float | None = None,
) -> bool:
    # ConnectTimeout means the request was not sent. Other transport failures
    # can lose a response after a mutation committed, so only retry reads.
    retryable = not isinstance(error, requests.exceptions.SSLError) and (
        method.upper() in _READ_ONLY_METHODS
        or isinstance(error, requests.exceptions.ConnectTimeout)
    )
    if not retryable or attempt >= max_retries:
        logger.warning(
            "Network failure on %s %s (%s, attempt %d/%d); not replaying request.",
            method, endpoint, type(error).__name__, attempt, max_retries,
        )
        return False
    delay = min(20, 5 * attempt)
    if deadline is not None:
        delay = min(delay, max(0, deadline - time.monotonic()))
    logger.warning(
        "Network failure on %s %s (%s, attempt %d/%d); retrying in %.1fs.",
        method, endpoint, type(error).__name__, attempt, max_retries, delay,
    )
    time.sleep(delay)
    return True


class FabricClient:
    """Wrapper for Fabric REST API calls with retry and LRO support."""

    _private_base = ""

    def __init__(self, api_base: str = FABRIC_API_BASE) -> None:
        self.api_base = api_base
        self._data = private_workspace_id()
        if self._data:
            reporting = UUID(os.getenv("HLS_REPORTING_WORKSPACE_ID", ""))
            self._reporting = str(reporting)
            if api_base != FABRIC_API_BASE or self._reporting == self._data or not reporting.int:
                raise ValueError("Private deployment requires distinct data and reporting workspaces and the standard API base")
            prefix = self._data.replace("-", "")
            host = f"{prefix}.z{prefix[:2]}.w.api.fabric.microsoft.com"
            require_private_fabric_dns(host)
            self._private_base = f"https://{host}/v1"
        self.credential = DefaultAzureCredential(exclude_managed_identity_credential=True)
        self._token: str | None = None
        self._token_expires: float = 0

    # ── Auth ───────────────────────────────────────────────────────────

    def _get_token(self) -> str:
        """Get or refresh the Fabric access token."""
        now = time.time()
        if self._token and now < self._token_expires - 60:
            return self._token

        token = self.credential.get_token(f"{FABRIC_RESOURCE}/.default")
        self._token = token.token
        self._token_expires = token.expires_on
        return self._token

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._get_token()}",
            "Content-Type": "application/json",
            "x-ms-fabric-skill": "e2e-medallion-architecture",
        }

    # ── Core API call ──────────────────────────────────────────────────

    def _url(self, endpoint: str, origin: str = "") -> str:
        """Route data workspace paths and their operation URLs through the private link only."""
        if not self._private_base:
            return endpoint if endpoint.startswith("http") else self.api_base + endpoint
        url = urlsplit(endpoint)
        if url.scheme or url.netloc:
            regional_poll = origin and url.scheme == "https" and url.netloc.endswith(".analysis.windows.net")
            if not url.path.startswith("/v1/") or (
                not regional_poll and f"{url.scheme}://{url.netloc}/v1" not in (self.api_base, self._private_base)
            ):
                raise ValueError("Unexpected Fabric endpoint")
        path = url.path.removeprefix("/v1/")
        if path == url.path:
            path = path.removeprefix("/")
        if any(part in (".", "..") or "/" in part or "\\" in part for part in map(unquote, path.split("/"))):
            raise ValueError("Invalid Fabric operation path")
        scope, _, relative = path.partition("/")
        if scope == "workspaces":
            workspace = relative.partition("/")[0].lower()
            if workspace not in (self._data, self._reporting):
                raise ValueError("Unexpected workspace in private Fabric operation")
            base = self._private_base if workspace == self._data else self.api_base
        elif scope == "operations" and (origin or endpoint).startswith(self._private_base + "/"):
            base = self._private_base
        elif scope in ("connections", "operations"):
            base = self.api_base
        else:
            raise ValueError("Unexpected private Fabric operation")
        if origin and not origin.startswith(base + "/"):
            raise ValueError("Fabric operation changed workspace scope")
        return f"{base}/{path}" + ("?" + url.query if url.query else "")

    def _accept_response(self, response: requests.Response, url: str) -> None:
        if not self._private_base:
            return
        if 300 <= response.status_code < 400:
            raise RuntimeError("Unexpected redirect in private Fabric deployment")
        if response.status_code == 202:
            location = response.headers.get("Location")
            if not location and response.headers.get("x-ms-operation-id"):
                location = f"/operations/{UUID(response.headers['x-ms-operation-id'])}"
            if location:
                response.headers["Location"] = self._url(location, origin=url)

    def call(
        self,
        method: str,
        endpoint: str,
        body: dict[str, Any] | None = None,
        max_retries: int = 3,
    ) -> dict[str, Any] | list | None:
        """Make a Fabric API call with retry and LRO handling.

        Args:
            method: HTTP method (GET, POST, PUT, PATCH, DELETE).
            endpoint: API path (e.g. /workspaces/{id}/items).
            body: JSON body for POST/PUT/PATCH.
            max_retries: Max retry attempts for 429/transient errors.

        Returns:
            Parsed JSON response, or None for 204 No Content.
        """
        url = self._url(endpoint)

        for attempt in range(1, max_retries + 1):
            try:
                resp = requests.request(
                    method,
                    url,
                    headers=self._headers(),
                    json=body if body and method != "GET" else None,
                    timeout=120,
                    allow_redirects=not self._private_base,
                )
                self._accept_response(resp, url)
            except _TRANSIENT_NETWORK_ERRORS as exc:
                if not _retry_network_error(method, endpoint, exc, attempt, max_retries):
                    raise
                continue

            # Success
            if resp.status_code in (200, 201):
                return resp.json() if resp.content else None
            if resp.status_code == 204:
                return None

            # Keep polling outside the request retry handler: an accepted POST
            # must never be submitted again because its status poll failed.
            if resp.status_code == 202:
                return self._poll_lro(resp)

            retryable_inbound_policy = (
                resp.status_code == 403
                and "RequestDeniedByInboundPolicy" in resp.text
            )
            retryable_status = (
                resp.status_code == 429
                or (resp.status_code >= 500 and method.upper() in _READ_ONLY_METHODS)
                or retryable_inbound_policy
            )
            if retryable_status and attempt < max_retries:
                retry_after = int(resp.headers.get("Retry-After", "0") or "0")
                if retry_after <= 0:
                    retry_after = min(20, 5 * attempt)
                logger.warning(
                    "HTTP %s on %s. Waiting %ds (attempt %d/%d): %s",
                    resp.status_code,
                    endpoint,
                    retry_after,
                    attempt,
                    max_retries,
                    resp.text[:500],
                )
                time.sleep(retry_after)
                continue

            # Deterministic HTTP failures are not transport errors.
            resp.raise_for_status()

        return None

    def _poll_lro(
        self, initial_response: requests.Response, timeout_seconds: int = 600
    ) -> dict[str, Any] | None:
        """Poll a long-running operation until complete."""
        location = initial_response.headers.get("Location")
        operation_id = initial_response.headers.get("x-ms-operation-id")
        retry_after = int(initial_response.headers.get("Retry-After", "5"))

        if not location and not operation_id:
            if self._private_base:
                raise RuntimeError("Missing Fabric operation location")
            return initial_response.json() if initial_response.content else None

        poll_url = self._url(location or f"/operations/{operation_id}", origin=initial_response.url)
        deadline = time.monotonic() + timeout_seconds

        while time.monotonic() < deadline:
            time.sleep(min(max(0, retry_after), max(0, deadline - time.monotonic())))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                resp = requests.get(
                    poll_url, headers=self._headers(), timeout=min(60, remaining),
                    allow_redirects=not self._private_base,
                )
                self._accept_response(resp, poll_url)
            except _TRANSIENT_NETWORK_ERRORS as exc:
                if isinstance(exc, requests.exceptions.SSLError):
                    raise
                logger.warning(
                    "Network failure polling LRO %s (%s); retrying within deadline.",
                    poll_url, type(exc).__name__,
                )
                retry_after = max(1, retry_after)
                continue

            if time.monotonic() >= deadline:
                break

            if resp.status_code == 200:
                data = resp.json() if resp.content else {}
                status = data.get("status", "").lower()
                if status in ("succeeded", "completed"):
                    return data
                if status in ("failed", "cancelled"):
                    raise RuntimeError(
                        f"LRO failed: {data.get('error', data)}"
                    )
                retry_after = int(resp.headers.get("Retry-After", "5"))
            elif resp.status_code == 202:
                retry_after = int(resp.headers.get("Retry-After", "5"))
            else:
                resp.raise_for_status()

        raise TimeoutError(f"LRO timed out after {timeout_seconds}s: {poll_url}")

    def request_raw(
        self,
        method: str,
        endpoint: str,
        body: dict[str, Any] | None = None,
        max_retries: int = 3,
        *,
        timeout_seconds: float | None = None,
    ) -> requests.Response:
        """Preserve the response, optionally bounding all attempts by one budget."""
        url = self._url(endpoint)
        deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds
        for attempt in range(1, max_retries + 1):
            remaining = 120 if deadline is None else deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Fabric request timed out: {method} {endpoint}")
            try:
                response = requests.request(
                    method,
                    url,
                    headers=self._headers(),
                    json=body if body is not None else None,
                    timeout=min(120, remaining),
                    allow_redirects=not self._private_base,
                )
                self._accept_response(response, url)
            except _TRANSIENT_NETWORK_ERRORS as exc:
                if not _retry_network_error(method, endpoint, exc, attempt, max_retries, deadline):
                    raise
                continue
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError(f"Fabric request timed out: {method} {endpoint}")
            retryable = (
                response.status_code == 429
                or (response.status_code >= 500 and method.upper() in _READ_ONLY_METHODS)
                or (
                    response.status_code == 403
                    and "RequestDeniedByInboundPolicy" in response.text
                )
            )
            if retryable and attempt < max_retries:
                delay = int(response.headers.get("Retry-After", "0") or "0")
                delay = delay if delay > 0 else min(20, 5 * attempt)
                if deadline is not None:
                    delay = min(delay, max(0, deadline - time.monotonic()))
                time.sleep(delay)
                continue
            response.raise_for_status()
            return response
        raise RuntimeError(f"Fabric request exhausted retries: {method} {endpoint}")

    def request_content(
        self,
        method: str,
        endpoint: str,
        content: bytes | str,
        content_type: str = "application/octet-stream",
        max_retries: int = 3,
    ) -> requests.Response:
        """Issue a Fabric request with an opaque payload instead of JSON."""
        url = self._url(endpoint)
        for attempt in range(1, max_retries + 1):
            headers = self._headers()
            headers["Content-Type"] = content_type
            try:
                response = requests.request(
                    method,
                    url,
                    headers=headers,
                    data=content,
                    timeout=120,
                    allow_redirects=not self._private_base,
                )
                self._accept_response(response, url)
            except _TRANSIENT_NETWORK_ERRORS as exc:
                if not _retry_network_error(method, endpoint, exc, attempt, max_retries):
                    raise
                continue
            retryable = (
                response.status_code in {404, 429}
                or (response.status_code >= 500 and method.upper() in _READ_ONLY_METHODS)
                or (
                    response.status_code == 403
                    and "RequestDeniedByInboundPolicy" in response.text
                )
            )
            if retryable and attempt < max_retries:
                delay = int(response.headers.get("Retry-After", "0") or "0")
                time.sleep(delay if delay > 0 else min(20, 5 * attempt))
                continue
            response.raise_for_status()
            return response
        raise RuntimeError(f"Fabric content request exhausted retries: {method} {endpoint}")

    def run_notebook_job(
        self,
        workspace_id: str,
        item_id: str,
        parameters: dict[str, Any] | None = None,
    ) -> str:
        """Start a notebook job and return its instance URL or identifier."""
        endpoint = (
            f"/workspaces/{workspace_id}/items/{item_id}"
            "/jobs/instances?jobType=RunNotebook"
        )
        body: dict[str, Any] = {}
        if parameters:
            encoded_parameters: dict[str, dict[str, Any]] = {}
            for name, value in parameters.items():
                if isinstance(value, bool):
                    parameter_type = "bool"
                elif isinstance(value, int):
                    parameter_type = "int"
                elif isinstance(value, float):
                    parameter_type = "float"
                else:
                    parameter_type = "string"
                encoded_parameters[name] = {
                    "value": value,
                    "type": parameter_type,
                }
            body["executionData"] = {"parameters": encoded_parameters}
        response = self.request_raw("POST", endpoint, body)
        location = response.headers.get("Location")
        if location:
            return location
        payload = response.json() if response.content else {}
        instance_id = payload.get("id")
        if not instance_id:
            raise RuntimeError("RunNotebook response omitted Location and job id")
        return self._url(
            f"/workspaces/{workspace_id}/items/{item_id}/jobs/instances/{instance_id}"
        )

    def wait_for_item_job(
        self,
        job_url: str,
        timeout_seconds: int = 5400,
        poll_seconds: int = 15,
        progress_callback: Callable[[dict[str, Any], int], None] | None = None,
    ) -> dict[str, Any]:
        """Wait for a Fabric item job and raise on failure or timeout."""
        started_at = time.monotonic()
        deadline = started_at + timeout_seconds
        while time.monotonic() < deadline:
            response = self.request_raw(
                "GET", job_url, timeout_seconds=max(0, deadline - time.monotonic())
            )
            payload = response.json() if response.content else {}
            elapsed_seconds = int(time.monotonic() - started_at)
            if progress_callback:
                progress_callback(payload, elapsed_seconds)
            status = str(payload.get("status", "")).lower()
            if status in {"completed", "succeeded"}:
                return payload
            if status in {"failed", "cancelled", "canceled", "deduped"}:
                raise RuntimeError(f"Fabric item job failed: {payload}")
            delay = int(response.headers.get("Retry-After", "0") or "0")
            delay = delay if delay > 0 else poll_seconds
            time.sleep(min(delay, max(0, deadline - time.monotonic())))
        raise TimeoutError(f"Fabric item job timed out after {timeout_seconds}s: {job_url}")

    # ── Workspace Operations ───────────────────────────────────────────

    def find_workspace(self, name: str, max_retries: int = 3) -> dict[str, Any] | None:
        """Find a workspace by display name."""
        result = self.call("GET", "/workspaces", max_retries=max_retries)
        if result and "value" in result:
            for ws in result["value"]:
                if ws.get("displayName") == name:
                    return ws
        return None

    def provision_workspace_identity(self, workspace_id: str) -> dict[str, Any] | None:
        """Provision a managed identity for the workspace."""
        return self.call(
            "POST", f"/workspaces/{workspace_id}/provisionIdentity"
        )

    def deprovision_workspace_identity(self, workspace_id: str) -> None:
        """Remove the workspace managed identity."""
        self.call("POST", f"/workspaces/{workspace_id}/deprovisionIdentity")

    # ── Item Discovery ─────────────────────────────────────────────────

    def list_items(
        self, workspace_id: str, item_type: str | None = None, max_retries: int = 3
    ) -> list[dict[str, Any]]:
        """List items in a workspace, optionally filtered by type."""
        endpoint = f"/workspaces/{workspace_id}/items"
        if item_type:
            endpoint += f"?type={item_type}"
        result = self.call("GET", endpoint, max_retries=max_retries)
        return result.get("value", []) if result else []

    def find_item(
        self, workspace_id: str, display_name: str, item_type: str | None = None
    ) -> dict[str, Any] | None:
        """Find an item by display name (and optional type)."""
        items = self.list_items(workspace_id, item_type)
        for item in items:
            if item.get("displayName") == display_name:
                return item
        return None

    # ── Item CRUD ──────────────────────────────────────────────────────

    def create_item(
        self,
        workspace_id: str,
        display_name: str,
        item_type: str,
        definition: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Create a new item in a workspace."""
        body: dict[str, Any] = {
            "displayName": display_name,
            "type": item_type,
        }
        if definition:
            body["definition"] = definition
        return self.call("POST", f"/workspaces/{workspace_id}/items", body)

    def update_item_definition(
        self,
        workspace_id: str,
        item_id: str,
        definition: dict[str, Any],
        update_metadata: bool = False,
    ) -> dict[str, Any] | None:
        """Update an item's definition."""
        endpoint = f"/workspaces/{workspace_id}/items/{item_id}/updateDefinition"
        if update_metadata:
            endpoint += "?updateMetadata=true"
        return self.call("POST", endpoint, definition)

    def get_item_definition(
        self,
        workspace_id: str,
        item_id: str,
    ) -> dict[str, Any]:
        """Fetch a Fabric item definition, including getDefinition LRO result payloads."""
        endpoint = f"/workspaces/{workspace_id}/items/{item_id}/getDefinition"
        resp = self.request_raw("POST", endpoint, {}, max_retries=1)
        if resp.status_code == 200:
            data = resp.json() if resp.content else {}
            return data["definition"]
        if resp.status_code == 202:
            self._poll_lro(resp)
            result_url = f"{resp.headers['Location']}/result"
            result_resp = self.request_raw("GET", result_url, max_retries=1)
            return result_resp.json()["definition"]

        resp.raise_for_status()
        raise RuntimeError(f"Unexpected getDefinition response for item {item_id}")

    def delete_item(self, workspace_id: str, item_id: str) -> None:
        """Delete an item."""
        self.call("DELETE", f"/workspaces/{workspace_id}/items/{item_id}")

    # ── Lakehouse ──────────────────────────────────────────────────────

    def find_lakehouse(
        self, workspace_id: str, name_pattern: str
    ) -> dict[str, Any] | None:
        """Find a lakehouse whose name contains name_pattern (case-insensitive)."""
        items = self.list_items(workspace_id, "Lakehouse")
        for item in items:
            if name_pattern.lower() in item.get("displayName", "").lower():
                return item
        return None

    # ── KQL Database / Eventhouse ──────────────────────────────────────

    def find_kql_database(
        self, workspace_id: str, name: str
    ) -> dict[str, Any] | None:
        """Find a KQL database by name."""
        return self.find_item(workspace_id, name, "KQLDatabase")

    def find_eventhouse(
        self, workspace_id: str, name: str
    ) -> dict[str, Any] | None:
        """Find an eventhouse by name."""
        return self.find_item(workspace_id, name, "Eventhouse")

    # ── Data Agents ────────────────────────────────────────────────────

    def create_data_agent(
        self,
        workspace_id: str,
        display_name: str,
        description: str,
        instructions: str,
        datasources: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Create a Data Agent (AI Skill) with datasources."""
        body = {
            "displayName": display_name,
            "description": description,
            "instructions": instructions,
            "datasources": datasources,
        }
        return self.call(
            "POST", f"/workspaces/{workspace_id}/dataAgents", body
        )

    # ── Shortcuts ──────────────────────────────────────────────────────

    def create_adls_shortcut(
        self,
        workspace_id: str,
        item_id: str,
        shortcut_name: str,
        shortcut_path: str,
        connection_id: str,
        adls_location: str,
        adls_subpath: str,
    ) -> dict[str, Any] | None:
        """Create an ADLS Gen2 shortcut in a lakehouse."""
        body = {
            "path": shortcut_path,
            "name": shortcut_name,
            "target": {
                "adlsGen2": {
                    "location": adls_location,
                    "subpath": adls_subpath,
                    "connectionId": connection_id,
                }
            },
        }
        return self.call(
            "POST",
            f"/workspaces/{workspace_id}/items/{item_id}/shortcuts",
            body,
        )

    # ── Connections ────────────────────────────────────────────────────

    def list_connections(self) -> list[dict[str, Any]]:
        """List all connections."""
        result = self.call("GET", "/connections")
        return result.get("value", []) if result else []

    def delete_connection(self, connection_id: str) -> None:
        """Delete a connection."""
        self.call("DELETE", f"/connections/{connection_id}")

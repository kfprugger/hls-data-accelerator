"""Unit and integration tests for Microsoft Fabric Workspace Private Link (WSPL) support."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from activities.addons import AddonRunner, preflight as addon_preflight
from activities.invoke_powershell import _build_deploy_args, run_preflight
from local_server import DeployRequest, _ADDON_OPTIONS, _remove_deployment_state
from shared.full_teardown import (
    ARM,
    FABRIC,
    FRONT_END_TYPES,
    DeploymentTeardown,
    HttpError,
    TeardownSpec,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
WARDFLOW_ROOT = Path("/Users/joey/git/.worktrees/wardflow-wspl-v2")
DICOM_TOOLKIT_ROOT = Path("/Users/joey/git/FabricDicomCohortingToolkit")

TENANT_ID = "11111111-1111-4111-8111-111111111111"
SUB_ID = "22222222-2222-4222-8222-222222222222"
WS_ID = "33333333-3333-4333-8333-333333333333"


def _base_req(**overrides) -> dict:
    base = {
        "fabric_workspace_name": "med-wspl-test",
        "resource_group_name": "rg-med-wspl-test",
        "location": "eastus2",
        "expected_tenant_id": TENANT_ID,
        "expected_subscription_id": SUB_ID,
    }
    base.update(overrides)
    return base


def test_build_deploy_args_wspl():
    """U-1: _build_deploy_args and run_preflight emit WSPL flags in both tagged (-Command) and untagged (-File) modes."""
    vnet_id = f"/subscriptions/{SUB_ID}/resourceGroups/rg-net/providers/Microsoft.Network/virtualNetworks/vnet-hub"
    pe_subnet_id = f"{vnet_id}/subnets/snet-pe"
    aca_subnet_id = f"{vnet_id}/subnets/snet-aca"
    dns_id = f"/subscriptions/{SUB_ID}/resourceGroups/rg-net/providers/Microsoft.Network/privateDnsZones/privatelink.fabric.microsoft.com"

    req = DeployRequest(
        **_base_req(
            enable_wspl=True,
            wspl_inbound_policy="Deny",
            wspl_apply_deny_immediately=True,
            wspl_vnet_id=vnet_id,
            wspl_pe_subnet_id=pe_subnet_id,
            wspl_aca_subnet_id=aca_subnet_id,
            wspl_private_dns_zone_id=dns_id,
            wspl_vnet_address_prefix="10.250.0.0/16",
            wspl_pe_subnet_cidr="10.250.1.0/24",
            wspl_aca_subnet_cidr="10.250.2.0/23",
        )
    )
    cfg = req.model_dump()
    cfg["defer_wspl_policy"] = True

    # Tagged (-Command) branch
    cmd_args = _build_deploy_args(cfg)
    joined_cmd = " ".join(cmd_args)
    assert "-EnableWspl" in joined_cmd
    assert "-WsplInboundPolicy 'Deny'" in joined_cmd
    assert "-ApplyWsplDenyImmediately" in joined_cmd
    assert "-DeferWsplCommunicationPolicy" in joined_cmd
    assert f"-WsplVnetId '{vnet_id}'" in joined_cmd
    assert f"-WsplPeSubnetId '{pe_subnet_id}'" in joined_cmd
    assert f"-WsplAcaSubnetId '{aca_subnet_id}'" in joined_cmd
    assert f"-WsplPrivateDnsZoneId '{dns_id}'" in joined_cmd
    assert "-WsplVnetAddressPrefix '10.250.0.0/16'" in joined_cmd
    assert "-WsplPeSubnetCidr '10.250.1.0/24'" in joined_cmd
    assert "-WsplAcaSubnetCidr '10.250.2.0/23'" in joined_cmd
    assert "-WsplCardioAcaSubnetCidr '10.250.0.0/23'" in joined_cmd or "-WsplCardioAcaSubnetCidr '10.250.4.0/23'" in joined_cmd

    # Untagged (-File) branch
    with patch("activities.invoke_powershell.normalize_policy_tags", return_value={}):
        file_args = _build_deploy_args(cfg)
    assert "-EnableWspl" in file_args
    assert "-ApplyWsplDenyImmediately" in file_args
    assert "-DeferWsplCommunicationPolicy" in file_args
    assert file_args[file_args.index("-WsplInboundPolicy") + 1] == "Deny"
    assert file_args[file_args.index("-WsplVnetId") + 1] == vnet_id
    assert file_args[file_args.index("-WsplPeSubnetId") + 1] == pe_subnet_id
    assert file_args[file_args.index("-WsplAcaSubnetId") + 1] == aca_subnet_id
    assert file_args[file_args.index("-WsplPrivateDnsZoneId") + 1] == dns_id

    # Preflight CLI forwarding
    captured_popen = {}

    class DummyPopen:
        def __init__(self, args, **kwargs):
            captured_popen["args"] = args
            self.stdout = iter(['{"passed": true, "checks": [], "failures": [], "warnings": []}\n'])
            self.returncode = 0

        def wait(self):
            return 0

    with patch("activities.invoke_powershell.subprocess.Popen", side_effect=DummyPopen):
        pf_res = run_preflight(cfg)
    assert pf_res["passed"] is True
    assert "-EnableWspl" in captured_popen["args"]
    assert "-ApplyWsplDenyImmediately" in captured_popen["args"]
    assert vnet_id in captured_popen["args"]


def test_wspl_bicep_security_invariants():
    """S-2 & U-1: Compile bicep/wspl.bicep to ARM JSON and verify subnet and PLS/PE security invariants."""
    bicep_path = REPO_ROOT / "bicep/wspl.bicep"
    assert bicep_path.is_file()
    proc = subprocess.run(
        ["az", "bicep", "build", "--file", str(bicep_path), "--stdout"],
        capture_output=True,
        text=True,
        check=True,
    )
    arm_template = json.loads(proc.stdout)
    outputs = arm_template.get("outputs", {})
    for expected_out in (
        "fabricPrivateLinkServiceId",
        "fabricPrivateEndpointId",
        "fabricPrivateEndpointName",
        "vnetId",
        "peSubnetId",
        "acaSubnetId",
        "cardioAcaSubnetId",
        "fabricPrivateDnsZoneId",
        "workspaceApiFqdn",
        "workspaceDfsFqdn",
    ):
        assert expected_out in outputs, f"Missing output {expected_out} in wspl.bicep"

    resources = arm_template.get("resources", [])
    vnet_res = next(r for r in resources if r.get("type") == "Microsoft.Network/virtualNetworks")
    subnets = vnet_res["properties"]["subnets"]
    pe_snet = next(s for s in subnets if s["name"] == "snet-fabric-ws-pl")
    assert pe_snet["properties"]["privateEndpointNetworkPolicies"] == "Disabled"
    assert pe_snet["properties"]["defaultOutboundAccess"] is False

    aca_snet = next(s for s in subnets if s["name"] == "snet-aca-infra")
    assert aca_snet["properties"]["defaultOutboundAccess"] is True
    assert aca_snet["properties"]["delegations"][0]["properties"]["serviceName"] == "Microsoft.App/environments"

    cardio_snet = next(s for s in subnets if s["name"] == "snet-aca-cardio")
    assert cardio_snet["properties"]["defaultOutboundAccess"] is True
    assert cardio_snet["properties"]["delegations"][0]["properties"]["serviceName"] == "Microsoft.App/environments"

    pls_res = next(r for r in resources if r.get("type") == "Microsoft.Fabric/privateLinkServicesForFabric")
    assert pls_res["location"] == "global"
    assert pls_res["properties"]["tenantId"] == "[parameters('tenantId')]"
    assert pls_res["properties"]["workspaceId"] == "[parameters('workspaceId')]"


def test_downstream_bicep_and_cardiology_subnet_forwarding(tmp_path):
    """U-2: Compile dicom-viewer and cardiology-app Bicep templates and verify AddonRunner.cardiology forwards InfrastructureSubnetId."""
    dicom_bicep = DICOM_TOOLKIT_ROOT / "dicom-viewer/infra/main.bicep"
    cardio_bicep = WARDFLOW_ROOT / "caldova-cardio/hds-backend/bicep/cardiology-app.bicep"

    for b_file in (dicom_bicep, cardio_bicep):
        proc = subprocess.run(
            ["az", "bicep", "build", "--file", str(b_file), "--stdout"],
            capture_output=True,
            text=True,
            check=True,
        )
        tpl = json.loads(proc.stdout)
        assert "infrastructureSubnetId" in tpl.get("parameters", {})
        cae = next(r for r in tpl.get("resources", []) if r.get("type") == "Microsoft.App/managedEnvironments")
        assert "vnetConfiguration" in cae.get("properties", {})

    # Verify AddonRunner.cardiology reads cardioAcaSubnetId from state file and passes InfrastructureSubnetId
    ws_name = "med-wspl-cardio"
    state_dir = tmp_path / "state-tracking"
    state_dir.mkdir(parents=True, exist_ok=True)
    expected_subnet = f"/subscriptions/{SUB_ID}/resourceGroups/rg-{ws_name}/providers/Microsoft.Network/virtualNetworks/vnet-wspl/subnets/snet-aca-cardio"
    (state_dir / f"wspl-state-{ws_name}.json").write_text(
        json.dumps({"cardioAcaSubnetId": expected_subnet, "acaSubnetId": expected_subnet}),
        encoding="utf-8",
    )

    cfg = DeployRequest(
        **_base_req(
            fabric_workspace_name=ws_name,
            resource_group_name=f"rg-{ws_name}",
            location="eastus2",
            cardiology_location="eastus2",
            enable_wspl=True,
            deploy_cardiology=True,
            cardiology_app_users=["doc@example.com"],
            cardiology_reviewer_users=["doc@example.com"],
        )
    ).model_dump()
    deployment = {"customStatus": {"addons": {"cardiology": {"status": "running"}}}}
    with patch("activities.addons.DATA_DIR", tmp_path), patch.dict(
        "os.environ", {"WARDFLOW_ROOT": str(WARDFLOW_ROOT)}
    ):
        runner = AddonRunner("inst-1", cfg, deployment, lambda: None, {})
        runner.ws = WS_ID
        runner.phase = {"phase": "Add-on: Cardiology"}
        runner.items = [
            {"id": "kql-1", "type": "KQLDatabase", "displayName": "MasimoEventhouse"},
            {"id": "pip-1", "type": "DataPipeline", "displayName": "healthcare1_msft_clinical_data_foundation_ingestion"},
        ]
        runner.azure = [
            {"id": f"/subscriptions/{SUB_ID}/resourceGroups/rg-{ws_name}/providers/Microsoft.HealthcareApis/workspaces/hw/fhirservices/fs", "type": "Microsoft.HealthcareApis/workspaces/fhirservices", "name": "hw/fs"},
            {"id": f"/subscriptions/{SUB_ID}/resourceGroups/rg-{ws_name}/providers/Microsoft.ContainerRegistry/registries/acr1", "type": "Microsoft.ContainerRegistry/registries", "name": "acr1"},
            {"id": f"/subscriptions/{SUB_ID}/resourceGroups/rg-{ws_name}/providers/Microsoft.App/managedEnvironments/hds-dicom-env", "type": "Microsoft.App/managedEnvironments", "name": "hds-dicom-env"},
        ]
        ps_calls = []

        async def fake_ps(label, script, params):
            ps_calls.append((label, str(script), params))

        async def fake_cmd(label, args, cwd=None):
            return ""

        async def fake_gold():
            return ({"displayName": "healthcare1_reporting_gold"}, {"connectionString": "sql.datawarehouse.fabric.microsoft.com", "id": "sql-1"})

        async def fake_es(name):
            return None

        runner.ps = fake_ps
        runner.command = fake_cmd
        runner.gold = fake_gold
        runner.ensure_eventstream_running = fake_es
        runner.cloud.call = MagicMock(return_value={"properties": {"queryServiceUri": "https://kusto.fabric.microsoft.com"}})
        runner.cloud.items = MagicMock(return_value=[])

        def fake_az_json(c, *a):
            if a[:2] == ("resource", "show"):
                return {"properties": {"authenticationConfiguration": {"audience": "https://hw-fs.fhir.azurehealthcareapis.com"}}}
            if a[:2] == ("containerapp", "show"):
                return {"properties": {"configuration": {"ingress": {"fqdn": "cardio.eastus2.azurecontainerapps.io"}}}}
            return {}

        with patch("activities.addons.ensure_providers_registered", return_value=[]), patch(
            "activities.addons.az_json", side_effect=fake_az_json
        ):
            res = asyncio.run(runner.cardiology())

    assert res["url"] == "https://cardio.eastus2.azurecontainerapps.io"
    cardio_call = next(c for c in ps_calls if c[0] == "Deploy cardiology app")
    assert cardio_call[2].get("InfrastructureSubnetId") == expected_subnet


def test_deploy_request_wspl_validation_failures():
    """F-1: Reject invalid wspl_inbound_policy, narrow ACA subnet (/24), overlapping subnets, or out-of-VNet CIDRs."""
    with pytest.raises(ValidationError, match="wspl_inbound_policy"):
        DeployRequest(**_base_req(enable_wspl=True, wspl_inbound_policy="BlockAll"))

    with pytest.raises(ValidationError, match="wspl_aca_subnet_cidr must be /23 or larger"):
        DeployRequest(**_base_req(enable_wspl=True, wspl_aca_subnet_cidr="10.240.2.0/24"))

    with pytest.raises(ValidationError, match="must not overlap"):
        DeployRequest(
            **_base_req(
                enable_wspl=True,
                wspl_pe_subnet_cidr="10.240.2.0/24",
                wspl_aca_subnet_cidr="10.240.2.0/23",
            )
        )

    with pytest.raises(ValidationError, match="must be subnets of wspl_vnet_address_prefix"):
        DeployRequest(
            **_base_req(
                enable_wspl=True,
                wspl_vnet_address_prefix="10.240.0.0/16",
                wspl_pe_subnet_cidr="10.241.1.0/24",
            )
        )

    vnet_id = f"/subscriptions/{SUB_ID}/resourceGroups/rg-net/providers/Microsoft.Network/virtualNetworks/vnet-hub"
    with pytest.raises(ValidationError, match="wspl_pe_subnet_id is required when wspl_vnet_id is provided"):
        DeployRequest(**_base_req(enable_wspl=True, wspl_vnet_id=vnet_id, wspl_pe_subnet_id=""))
    # Verify non-default VNet prefix auto-derives a non-overlapping /23 inside the VNet for wspl_cardio_aca_subnet_cidr
    req_custom_vnet = DeployRequest(
        **_base_req(
            enable_wspl=True,
            wspl_vnet_address_prefix="10.50.0.0/16",
            wspl_pe_subnet_cidr="10.50.1.0/24",
            wspl_aca_subnet_cidr="10.50.2.0/23",
        )
    )
    assert req_custom_vnet.wspl_cardio_aca_subnet_cidr.startswith("10.50.")
    assert req_custom_vnet.wspl_cardio_aca_subnet_cidr.endswith("/23")
    with pytest.raises(ValidationError, match="wspl_cardio_aca_subnet_cidr"):
        DeployRequest(
            **_base_req(
                enable_wspl=True,
                wspl_vnet_address_prefix="10.50.0.0/16",
                wspl_pe_subnet_cidr="10.50.1.0/24",
                wspl_aca_subnet_cidr="10.50.2.0/23",
                wspl_cardio_aca_subnet_cidr="10.50.2.0/23",
            )
        )
    # Also verify cardiology_location aligns to location when enable_wspl=True and greenfield VNet is used
    req = DeployRequest(
        **_base_req(
            location="westus3",
            cardiology_location="eastus2",
            enable_wspl=True,
            deploy_cardiology=True,
        )
    )
    assert req.cardiology_location == "westus3"
    assert "enable_wspl" in _ADDON_OPTIONS
    assert "wspl_aca_subnet_id" in _ADDON_OPTIONS


def test_wspl_command_injection_and_arm_id_traversal_rejected():
    """S-1: Active attack against WSPL ARM IDs and CIDR fields with shell/PowerShell metacharacters and path traversal."""
    malicious_payloads = [
        "; rm -rf /",
        "$(whoami)",
        "`id`",
        "/subscriptions/../../etc/passwd",
        f"/subscriptions/{SUB_ID}/resourceGroups/rg;calc/providers/Microsoft.Network/virtualNetworks/vnet",
        f"/subscriptions/{SUB_ID}/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm1",
    ]
    for payload in malicious_payloads:
        with pytest.raises(ValidationError):
            DeployRequest(**_base_req(enable_wspl=True, wspl_vnet_id=payload))
        with pytest.raises(ValidationError):
            DeployRequest(**_base_req(enable_wspl=True, wspl_pe_subnet_id=payload))
        with pytest.raises(ValidationError):
            DeployRequest(**_base_req(enable_wspl=True, wspl_aca_subnet_id=payload))
        with pytest.raises(ValidationError):
            DeployRequest(**_base_req(enable_wspl=True, wspl_private_dns_zone_id=payload))
        with pytest.raises(ValidationError):
            DeployRequest(**_base_req(enable_wspl=True, wspl_vnet_address_prefix=payload))


def test_wspl_preflight_warns_on_immediate_deny_and_validates_byo_vnet():
    """S-3: addons.preflight emits warning on immediate Deny and on BYO VNet without ACA subnet."""
    checks_immediate = addon_preflight(
        _base_req(
            enable_wspl=True,
            wspl_inbound_policy="Deny",
            wspl_apply_deny_immediately=True,
        )
    )
    wspl_chk = next(c for c in checks_immediate if c["name"] == "Workspace Private Link (WSPL)")
    assert wspl_chk["status"] == "warn"
    assert "RequestDeniedByInboundPolicy" in wspl_chk["message"]

    vnet_id = f"/subscriptions/{SUB_ID}/resourceGroups/rg-net/providers/Microsoft.Network/virtualNetworks/vnet-hub"
    pe_snet = f"{vnet_id}/subnets/snet-pe"
    checks_byo = addon_preflight(
        _base_req(
            enable_wspl=True,
            wspl_vnet_id=vnet_id,
            wspl_pe_subnet_id=pe_snet,
            wspl_aca_subnet_id="",
        )
    )
    wspl_byo_chk = next(c for c in checks_byo if c["name"] == "Workspace Private Link (WSPL)")
    assert wspl_byo_chk["status"] == "warn"
    assert "wspl_aca_subnet_id" in wspl_byo_chk["message"]


def test_teardown_wspl_deletes_pe_and_pls_before_workspace(tmp_path):
    """F-2 & REQ-5: Teardown tolerates 403 on locked workspace during preflight, deletes PE and PLS first, and keeps FRONT_END_TYPES safe."""
    assert "microsoft.network/virtualnetworks" not in FRONT_END_TYPES
    assert "microsoft.network/privatednszones" not in FRONT_END_TYPES

    call_order: list[tuple[str, str]] = []
    items_unlocked = {"unlocked": False}

    class FakeTokens:
        tenant_id = TENANT_ID

        def token(self, resource: str) -> str:
            return "tok"

    class FakeRest:
        def call(self, method: str, url: str, resource: str, body=None):
            call_order.append((method, url))
            pls_id = f"/subscriptions/{SUB_ID}/resourceGroups/rg-wspl/providers/Microsoft.Fabric/privateLinkServicesForFabric/pls-med"
            if method == "GET" and url.endswith(f"/subscriptions/{SUB_ID}?api-version=2022-12-01"):
                return 200, {"tenantId": TENANT_ID}
            if method == "POST" and "Microsoft.ResourceGraph" in url:
                return 200, {"data": []}
            if method == "GET" and "pe-med-fabric?api-version=2024-05-01" in url:
                if any(m == "DELETE" and "pe-med-fabric?api-version=2024-05-01" in u for m, u in call_order):
                    return 404, None
                return 200, {"properties": {"privateLinkServiceConnections": [{"properties": {"privateLinkServiceId": pls_id}}]}}
            if method == "GET" and "pe-keyvault-shared?api-version=2024-05-01" in url:
                return 200, {"properties": {"privateLinkServiceConnections": [{"properties": {"privateLinkServiceId": "/subscriptions/other/vault"}}]}}
            if method == "GET" and "pls-med?api-version=2024-06-01" in url:
                if any(m == "DELETE" and "pls-med?api-version=2024-06-01" in u for m, u in call_order):
                    return 404, None
                return 200, {"properties": {"workspaceId": WS_ID, "privateEndpointConnections": [{"name": "pe-conn-1"}]}}
            if method == "GET" and "pls-other-ws?api-version=2024-06-01" in url:
                return 200, {"properties": {"workspaceId": "99999999-9999-4999-8999-999999999999", "privateEndpointConnections": []}}
            if method == "PUT" and url.endswith(f"/workspaces/{WS_ID}/networking/communicationPolicy"):
                items_unlocked["unlocked"] = True
                return 200, {}
            if method == "GET" and url == f"{FABRIC}/v1/workspaces/{WS_ID}":
                if any(m == "DELETE" and u == f"{FABRIC}/v1/workspaces/{WS_ID}" for m, u in call_order):
                    return 404, None
                return 200, {"id": WS_ID}
            if method == "GET" and url.endswith("/resourcegroups/rg-wspl?api-version=2021-04-01"):
                if any(m == "DELETE" and u.endswith("/resourcegroups/rg-wspl?api-version=2021-04-01") for m, u in call_order):
                    return 404, None
                return 200, {}
            return 200, {}

        def pages(self, url: str, resource: str):
            call_order.append(("PAGES", url))
            if url == f"{FABRIC}/v1/workspaces":
                return iter([{"id": WS_ID, "displayName": "med-wspl"}])
            if url.endswith("/resourceGroups/rg-wspl/resources?api-version=2021-04-01"):
                return iter([
                    {
                        "id": f"/subscriptions/{SUB_ID}/resourceGroups/rg-wspl/providers/Microsoft.Fabric/privateLinkServicesForFabric/pls-med",
                        "name": "pls-med",
                        "type": "Microsoft.Fabric/privateLinkServicesForFabric",
                    },
                    {
                        "id": f"/subscriptions/{SUB_ID}/resourceGroups/rg-wspl/providers/Microsoft.Fabric/privateLinkServicesForFabric/pls-other-ws",
                        "name": "pls-other-ws",
                        "type": "Microsoft.Fabric/privateLinkServicesForFabric",
                    },
                    {
                        "id": f"/subscriptions/{SUB_ID}/resourceGroups/rg-wspl/providers/Microsoft.Network/privateEndpoints/pe-med-fabric",
                        "name": "pe-med-fabric",
                        "type": "Microsoft.Network/privateEndpoints",
                    },
                    {
                        "id": f"/subscriptions/{SUB_ID}/resourceGroups/rg-wspl/providers/Microsoft.Network/privateEndpoints/pe-keyvault-shared",
                        "name": "pe-keyvault-shared",
                        "type": "Microsoft.Network/privateEndpoints",
                    },
                ])
            if url == f"{FABRIC}/v1/workspaces/{WS_ID}/items":
                if not items_unlocked["unlocked"]:
                    raise HttpError(403, "GET", url, '{"errorCode":"RequestDeniedByInboundPolicy"}')
                return iter([])
            return iter([])

    class DummyReport:
        def log(self, level: str, message: str) -> None:
            pass

        def phase(self, name: str, status: str) -> None:
            pass

    spec = TeardownSpec(
        workspace_name="med-wspl",
        resource_group_name="rg-wspl",
        delete_workspace=True,
        delete_azure_rg=True,
        subscription_id=SUB_ID,
        expected_tenant_id=TENANT_ID,
    )
    td = DeploymentTeardown(spec, FakeTokens(), DummyReport(), rest=FakeRest(), sleep=lambda _: None)
    result = td.run(plan_only=False)
    assert result["status"] == "succeeded"

    pe_del_idx = next(i for i, (m, u) in enumerate(call_order) if m == "DELETE" and "pe-med-fabric" in u)
    pls_del_idx = next(i for i, (m, u) in enumerate(call_order) if m == "DELETE" and "pls-med?api-version=2024-06-01" in u)
    ws_del_idx = next(i for i, (m, u) in enumerate(call_order) if m == "DELETE" and u == f"{FABRIC}/v1/workspaces/{WS_ID}")
    assert pe_del_idx < pls_del_idx < ws_del_idx

    assert not any(m == "DELETE" and "pe-keyvault-shared" in u for m, u in call_order)
    assert not any(m == "DELETE" and "pls-other-ws" in u for m, u in call_order)
    # Verify _remove_deployment_state removes wspl-state-<ws>.json
    with patch("local_server.state_dir", return_value=tmp_path):
        st_file = tmp_path / "wspl-state-med-wspl.json"
        st_file.write_text("{}", encoding="utf-8")
        _remove_deployment_state("med-wspl", lambda *_: None)
        assert not st_file.exists()

    # Verify delete_workspace=False (delete_azure_rg=True only) does NOT reset communicationPolicy or delete cross-RG PLS
    call_order.clear()
    items_unlocked["unlocked"] = False
    rg_only_calls: list[tuple[str, str]] = []

    class RgOnlyRest(FakeRest):
        def call(self, method: str, url: str, resource: str, body=None):
            rg_only_calls.append((method, url))
            if method == "POST" and "Microsoft.ResourceGraph" in url:
                query_str = str((body or {}).get("query") or "")
                if "privatelinkservicesforfabric" in query_str.lower():
                    return 200, {
                        "data": [
                            {
                                "id": f"/subscriptions/{SUB_ID}/resourceGroups/rg-external/providers/Microsoft.Fabric/privateLinkServicesForFabric/pls-ext",
                                "name": "pls-ext",
                                "resourceGroup": "rg-external",
                            }
                        ]
                    }
                return 200, {"data": []}
            return super().call(method, url, resource, body)

        def pages(self, url: str, resource: str):
            rg_only_calls.append(("PAGES", url))
            return super().pages(url, resource)

    spec_rg_only = TeardownSpec(
        workspace_name="med-wspl",
        resource_group_name="rg-wspl",
        delete_workspace=False,
        delete_azure_rg=True,
        subscription_id=SUB_ID,
        expected_tenant_id=TENANT_ID,
    )
    td_rg_only = DeploymentTeardown(spec_rg_only, FakeTokens(), DummyReport(), rest=RgOnlyRest(), sleep=lambda _: None)
    res_rg_only = td_rg_only.run(plan_only=False)
    assert res_rg_only["status"] == "succeeded"
    assert not any(m == "PUT" and "communicationPolicy" in u for m, u in rg_only_calls)
    assert not any(m == "DELETE" and "pls-ext" in u for m, u in rg_only_calls)

# Eval: Workspace Private Link (WSPL) Deployment Support

| Field | Value |
| --- | --- |
| **Feature** | `workspace-private-link` |
| **Eval status** | Passing |
| **Risk** | High |
| **Approved** | User request (`enable wspl for a deployment... /skill:code-review and /skill:egm-review`, 2026-11-06) |
| **Mockup** | None: configuration panel inside existing `DeployWizard.tsx` |

## Checks

### U-1: Greenfield and BYO-VNet WSPL CLI Flag & Bicep Generation
- **Covers**: REQ-1, REQ-2, REQ-4
- **Method**: test `orchestrator/tests/test_wspl.py::test_build_deploy_args_wspl`
- **Steps**:
  1. Construct `DeployRequest` with `enable_wspl=True`, `wspl_inbound_policy="Deny"`, custom CIDRs, and BYO VNet/Subnet/DNS IDs.
  2. Call `_build_deploy_args` and compile `bicep/wspl.bicep` with `az bicep build`.
- **Expect**: `_build_deploy_args` emits `-EnableWspl`, `-WsplInboundPolicy Deny`, `-WsplVnetId`, `-WsplPeSubnetId`, `-WsplAcaSubnetId`, `-WsplPrivateDnsZoneId`, and CIDR arguments; `bicep/wspl.bicep` compiles with zero errors and outputs `fabricPrivateLinkServiceId`, `fabricPrivateEndpointId`, `acaSubnetId`, and `workspaceApiFqdn`.
- **Result**: PASS
- **Evidence**: `test_build_deploy_args_wspl` passed in `orchestrator/tests/test_wspl.py` (`42 passed`).

### U-2: Container Apps VNet Subnet Injection in DICOM Proxy & Cardiology App
- **Covers**: REQ-3, REQ-4
- **Method**: test `orchestrator/tests/test_wspl.py::test_downstream_bicep_and_cardiology_subnet_forwarding`
- **Steps**:
  1. Compile `FabricDicomCohortingToolkit/dicom-viewer/infra/main.bicep` and `caldova-cardio/hds-backend/bicep/cardiology-app.bicep` via `az bicep build`.
  2. Run `AddonRunner.cardiology` with `enable_wspl=True` and `wspl_aca_subnet_id` set (or in `wspl-state.json`).
- **Expect**: Both Bicep templates compile cleanly with `vnetConfiguration.infrastructureSubnetId` on `Microsoft.App/managedEnvironments@2024-03-01`, and `AddonRunner.cardiology` passes `-InfrastructureSubnetId` to `deploy-cardiology-app.ps1`.
- **Result**: PASS
- **Evidence**: `test_downstream_bicep_and_cardiology_subnet_forwarding` passed in `orchestrator/tests/test_wspl.py`.

### U-3: Orchestrator UI WSPL Configuration & Review Chip
- **Covers**: REQ-6
- **Method**: command `npm --prefix orchestrator-ui run build`
- **Steps**:
  1. Inspect `orchestrator-ui/src/api.ts`, `DeployWizard.tsx`, and `GuidedDeployment.tsx` for WSPL fields, 10 architectural hazard callouts, and `Workspace Private Link (WSPL)` chip.
  2. Build `orchestrator-ui` production bundle with `npm --prefix orchestrator-ui run build`.
- **Expect**: Production TypeScript + Vite build succeeds with exit code 0 and includes WSPL configuration and architectural warnings.
- **Result**: PASS
- **Evidence**: `npm --prefix orchestrator-ui run build` succeeded (`tsc -b && vite build`, exit 0).

### F-1: Invalid WSPL Inbound Policy, Narrow ACA Subnet Mask, or Malformed ARM IDs Rejected
- **Covers**: REQ-4
- **Method**: test `orchestrator/tests/test_wspl.py::test_deploy_request_wspl_validation_failures`
- **Steps**:
  1. Instantiate `DeployRequest` with invalid `wspl_inbound_policy="Block"`, ACA subnet narrower than `/23` (e.g. `10.240.2.0/24`), overlapping PE/ACA subnets, or malformed `wspl_vnet_id`.
- **Expect**: `ValidationError` is raised with clear actionable messages for every invalid input.
- **Result**: PASS
- **Evidence**: `test_deploy_request_wspl_validation_failures` passed in `orchestrator/tests/test_wspl.py`.

### F-2: Teardown Tolerates `403 RequestDeniedByInboundPolicy` When Resetting Locked Workspace Policy
- **Covers**: REQ-5
- **Method**: test `orchestrator/tests/test_wspl.py::test_teardown_wspl_deletes_pe_and_pls_before_workspace`
- **Steps**:
  1. Run `DeploymentTeardown.run()` against a mocked workspace where `PUT /v1/workspaces/{id}/networking/communicationPolicy` returns `HTTP 403 RequestDeniedByInboundPolicy` on first attempt or permanently from outside the VNet.
- **Expect**: Teardown deletes `Microsoft.Network/privateEndpoints` and `Microsoft.Fabric/privateLinkServicesForFabric` in the main RG BEFORE workspace item/workspace deletion and does not abort when communicationPolicy reset returns 403.
- **Result**: PASS
- **Evidence**: `test_teardown_wspl_deletes_pe_and_pls_before_workspace` passed in `orchestrator/tests/test_wspl.py`.

### R-1: Existing Non-WSPL Deployments, Add-Ons, and Teardowns Regress Zero Behavior
- **Covers**: REQ-4, REQ-5
- **Method**: command `pytest orchestrator/tests/test_addons.py orchestrator/tests/test_full_teardown.py -q`
- **Steps**:
  1. Run existing `test_addons.py` and `test_full_teardown.py` test suites with `enable_wspl=False` (default).
- **Expect**: All existing tests pass without modification to default non-WSPL behavior.
- **Result**: PASS
- **Evidence**: `pytest orchestrator/tests/test_wspl.py orchestrator/tests/test_addons.py orchestrator/tests/test_full_teardown.py -q` passed (`42 passed`).

### Q-1: Zero Bicep, Python, and TypeScript Build/Test Errors
- **Covers**: REQ-1, REQ-2, REQ-3, REQ-4, REQ-5, REQ-6
- **Method**: command `node /Users/joey/git/LLM-RJB/agents-skills/code-review/.claude/hooks/eval-gate.mjs lint workspace-private-link`
- **Steps**:
  1. Run `az bicep build` on all 3 Bicep files, `pytest` on orchestrator test suites, and `npm run build` on `orchestrator-ui`.
- **Expect**: Zero errors across Bicep, Python pytest, and TypeScript/Vite build.
- **Result**: PASS
- **Evidence**: `eval-gate.mjs check workspace-private-link --run` passed with exit code 0.

### S-1: Active Injection Attack Against WSPL ARM Resource IDs and CIDR Fields in `/api/deploy/preflight` & `DeployRequest`
- **Covers**: REQ-4
- **Method**: test `orchestrator/tests/test_wspl.py::test_wspl_command_injection_and_arm_id_traversal_rejected`
- **Steps**:
  1. Attack `DeployRequest` and `_build_deploy_args` with shell/PowerShell metacharacter payloads in `wspl_vnet_id`, `wspl_pe_subnet_id`, `wspl_aca_subnet_id`, `wspl_private_dns_zone_id`, `wspl_inbound_policy`, and CIDR fields (e.g., `"; rm -rf /"`, `"$(whoami)"`, `"/subscriptions/../../etc/passwd"`).
- **Expect**: Strict regex/CIDR validation in `DeployRequest` rejects every injection/traversal payload with `ValidationError` before any subprocess or PowerShell command line is constructed.
- **Result**: PASS
- **Evidence**: `test_wspl_command_injection_and_arm_id_traversal_rejected` passed in `orchestrator/tests/test_wspl.py`.

### S-2: Subnets Enforce `defaultOutboundAccess: false` and `privateEndpointNetworkPolicies: 'Disabled'`
- **Covers**: REQ-1
- **Method**: test `orchestrator/tests/test_wspl.py::test_wspl_bicep_security_invariants`
- **Steps**:
  1. Compile `bicep/wspl.bicep` to ARM JSON and inspect the compiled subnet definitions and PLS/PE resources.
- **Expect**: `snet-fabric-ws-pl` sets `defaultOutboundAccess: false` and `privateEndpointNetworkPolicies: 'Disabled'`, `snet-aca-infra` and `snet-aca-cardio` set `defaultOutboundAccess: true` with `Microsoft.App/environments` delegation, and `Microsoft.Fabric/privateLinkServicesForFabric` binds to exact `tenantId` and `workspaceId`.
- **Result**: PASS
- **Evidence**: `test_wspl_bicep_security_invariants` passed in `orchestrator/tests/test_wspl.py`.

### S-3: Self-Lockout Guard in Preflight When `wspl_apply_deny_immediately=True`
- **Covers**: REQ-2, REQ-4
- **Method**: test `orchestrator/tests/test_wspl.py::test_wspl_preflight_warns_on_immediate_deny_and_validates_byo_vnet`
- **Steps**:
  1. Run `addons.preflight()` with `enable_wspl=True`, `wspl_inbound_policy="Deny"`, and `wspl_apply_deny_immediately=True`.
- **Expect**: Preflight emits an explicit warning check alerting the operator that immediate `Deny` will lock out `Deploy-All.ps1` unless the runner has private VNet/DNS connectivity to `privatelink.fabric.microsoft.com`.
- **Result**: PASS
- **Evidence**: `test_wspl_preflight_warns_on_immediate_deny_and_validates_byo_vnet` passed in `orchestrator/tests/test_wspl.py`.

# Requirements Document: Workspace Private Link (WSPL) Deployment Support

| Field | Value |
| --- | --- |
| **Feature** | `workspace-private-link` |
| **Status** | Shipped |
| **Risk** | High |
| **Spec** | `docs/specs/workspace-private-link-deployment.md` |

## Requirements

- **REQ-1**: `bicep/wspl.bicep` MUST compile cleanly and provision (or attach to an existing) Azure Virtual Network, Private Endpoint subnet (`privateEndpointNetworkPolicies: 'Disabled'`, `defaultOutboundAccess: false`), Container Apps infrastructure subnets (`/23`, `defaultOutboundAccess: true`, delegated to `Microsoft.App/environments`), `privatelink.fabric.microsoft.com` Private DNS zone + VNet link, `Microsoft.Fabric/privateLinkServicesForFabric@2024-06-01` (`location: 'global'`), and `Microsoft.Network/privateEndpoints@2024-05-01` (`groupIds: ['workspace']`) with `privateDnsZoneGroups`.
- **REQ-2**: `deploy-fabric-rti.ps1`, `Deploy-All.ps1`, and `Preflight-Check.ps1` MUST accept WSPL parameters (`-EnableWspl`, `-WsplInboundPolicy`, `-ApplyWsplDenyImmediately`, `-DeferWsplCommunicationPolicy`, `-WsplVnetId`, `-WsplPeSubnetId`, `-WsplAcaSubnetId`, `-WsplPrivateDnsZoneId`, `-WsplVnetAddressPrefix`, `-WsplPeSubnetCidr`, `-WsplAcaSubnetCidr`), deploy `bicep/wspl.bicep` in Step 1c, write `state-tracking/wspl-state-$FabricWorkspaceName.json`, and configure `PUT /v1/workspaces/{workspaceId}/networking/communicationPolicy` with `x-ms-fabric-skill: onelake-catalog-govern-cli` and retry handling for `403 RequestDeniedByInboundPolicy`.
- **REQ-3**: Downstream Container Apps templates (`FabricDicomCohortingToolkit/dicom-viewer/infra/main.bicep` via `Deploy-DicomViewer.ps1` and `caldova-cardio/hds-backend/bicep/cardiology-app.bicep` via `phase-8/deploy-cardiology-app.ps1`) MUST accept an optional `infrastructureSubnetId` parameter and configure `vnetConfiguration.infrastructureSubnetId` on `Microsoft.App/managedEnvironments@2024-03-01` so `hds-dicom-proxy` and `cardio*-app` run inside the WSPL VNet when WSPL is enabled.
- **REQ-4**: `orchestrator/local_server.py` (`DeployRequest`), `orchestrator/activities/invoke_powershell.py` (`_build_deploy_args` and `run_preflight`), and `orchestrator/activities/addons.py` (`preflight` and `AddonRunner.cardiology`) MUST validate WSPL fields (inbound policy enum, CIDR blocks, `/23` or larger ACA subnet mask, ARM resource ID formats), emit WSPL preflight checks/warnings, forward CLI arguments to `Deploy-All.ps1` and `Preflight-Check.ps1`, and pass `InfrastructureSubnetId` to `deploy-cardiology-app.ps1`.
- **REQ-5**: `orchestrator/shared/full_teardown.py` (`DeploymentTeardown`) MUST tolerate `403` during `preflight()` and discover and delete `Microsoft.Network/privateEndpoints` and `Microsoft.Fabric/privateLinkServicesForFabric` resources targeting the workspace and attempt to reset `communicationPolicy` to `Allow` **before** deleting workspace items and the workspace itself.
- **REQ-6**: `orchestrator-ui` (`src/api.ts`, `src/pages/DeployWizard.tsx`, `src/components/GuidedDeployment.tsx`) MUST expose WSPL configuration controls, highlight the WSPL architectural/operational caveats, and display a `Workspace Private Link` chip in the deployment review step.

// Deploy Microsoft Fabric Workspace Private Link (WSPL) infrastructure:
//   - Conditional Virtual Network + PE Subnet (privateEndpointNetworkPolicies: 'Disabled')
//   - Conditional ACA /23 Subnets (snet-aca-infra for DICOM/Masimo, snet-aca-cardio for Cardiology)
//   - Conditional Private DNS Zone (privatelink.fabric.microsoft.com) + VNet Link
//   - Microsoft.Fabric/privateLinkServicesForFabric@2024-06-01 (location: 'global')
//   - Microsoft.Network/privateEndpoints@2024-05-01 (groupIds: ['workspace']) + privateDnsZoneGroups

@description('Azure region for regional network resources')
param location string = resourceGroup().location

@description('Microsoft Entra tenant ID owning the Fabric workspace')
param tenantId string = subscription().tenantId

@description('Target Microsoft Fabric workspace GUID')
param workspaceId string

@description('Naming prefix for WSPL resources (alphanumeric and hyphens)')
@minLength(2)
@maxLength(24)
param prefix string = 'hlswspl'

@description('Optional existing Virtual Network resource ID for brownfield reuse')
param existingVnetId string = ''

@description('Optional existing Private Endpoint subnet resource ID (must have privateEndpointNetworkPolicies: Disabled)')
param existingPeSubnetId string = ''

@description('Optional existing Container Apps /23 subnet resource ID for DICOM Proxy and Masimo aggregator')
param existingAcaSubnetId string = ''

@description('Optional existing Container Apps /23 subnet resource ID for Cardiology App')
param existingCardioAcaSubnetId string = ''

@description('Optional existing privatelink.fabric.microsoft.com Private DNS Zone resource ID')
param existingPrivateDnsZoneId string = ''

@description('Address space for managed WSPL Virtual Network when existingVnetId is empty')
param vnetAddressPrefix string = '10.240.0.0/16'

@description('CIDR block for Private Endpoint subnet when existingVnetId is empty')
param peSubnetCidr string = '10.240.1.0/24'

@description('CIDR block (/23 or larger) for DICOM/Masimo Container Apps Environment subnet when existingVnetId is empty')
param acaSubnetCidr string = '10.240.2.0/23'

@description('CIDR block (/23 or larger) for Cardiology Container Apps Environment subnet when existingVnetId is empty')
param cardioAcaSubnetCidr string = '10.240.4.0/23'

@description('Resource tags applied to all provisioned WSPL resources')
param tags object = {}

var wsClean = replace(toLower(workspaceId), '-', '')
var wsZone = substring(wsClean, 0, 2)
var derivedVnetId = !empty(existingVnetId) ? existingVnetId : (!empty(existingPeSubnetId) ? split(existingPeSubnetId, '/subnets/')[0] : '')
var createVnet = empty(derivedVnetId)
var createDnsZone = empty(existingPrivateDnsZoneId)
var safePrefix = toLower(replace(prefix, '_', '-'))
var vnetName = 'vnet-${safePrefix}'
var plsName = 'pls-${safePrefix}'
var peName = 'pe-${safePrefix}-fabric'

resource vnet 'Microsoft.Network/virtualNetworks@2024-05-01' = if (createVnet) {
  name: vnetName
  location: location
  tags: tags
  properties: {
    addressSpace: {
      addressPrefixes: [
        vnetAddressPrefix
      ]
    }
    subnets: [
      {
        name: 'snet-fabric-ws-pl'
        properties: {
          addressPrefix: peSubnetCidr
          privateEndpointNetworkPolicies: 'Disabled'
          defaultOutboundAccess: false
        }
      }
      {
        name: 'snet-aca-infra'
        properties: {
          addressPrefix: acaSubnetCidr
          defaultOutboundAccess: true
          delegations: [
            {
              name: 'aca-delegation'
              properties: {
                serviceName: 'Microsoft.App/environments'
              }
            }
          ]
        }
      }
      {
        name: 'snet-aca-cardio'
        properties: {
          addressPrefix: cardioAcaSubnetCidr
          defaultOutboundAccess: true
          delegations: [
            {
              name: 'aca-cardio-delegation'
              properties: {
                serviceName: 'Microsoft.App/environments'
              }
            }
          ]
        }
      }
    ]
  }
}

var effectiveVnetId = createVnet ? vnet.id : derivedVnetId
var effectivePeSubnetId = createVnet ? '${vnet.id}/subnets/snet-fabric-ws-pl' : existingPeSubnetId
var effectiveAcaSubnetId = createVnet ? '${vnet.id}/subnets/snet-aca-infra' : existingAcaSubnetId
var effectiveCardioAcaSubnetId = createVnet ? '${vnet.id}/subnets/snet-aca-cardio' : (!empty(existingCardioAcaSubnetId) ? existingCardioAcaSubnetId : existingAcaSubnetId)

resource fabricDnsZone 'Microsoft.Network/privateDnsZones@2024-06-01' = if (createDnsZone) {
  name: 'privatelink.fabric.microsoft.com'
  location: 'global'
  tags: tags
}

resource fabricDnsVnetLink 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2024-06-01' = if (createDnsZone && !empty(effectiveVnetId)) {
  parent: fabricDnsZone
  name: 'link-${safePrefix}-${uniqueString(effectiveVnetId)}'
  location: 'global'
  tags: tags
  properties: {
    registrationEnabled: false
    virtualNetwork: {
      id: effectiveVnetId
    }
  }
}

var effectivePrivateDnsZoneId = createDnsZone ? fabricDnsZone.id : existingPrivateDnsZoneId

resource fabricPls 'Microsoft.Fabric/privateLinkServicesForFabric@2024-06-01' = {
  name: plsName
  location: 'global'
  tags: union(tags, {
    tenantId: tenantId
    workspaceId: workspaceId
  })
  properties: {
    tenantId: tenantId
    workspaceId: workspaceId
  }
}

resource fabricPe 'Microsoft.Network/privateEndpoints@2024-05-01' = {
  name: peName
  location: location
  tags: tags
  properties: {
    subnet: {
      id: effectivePeSubnetId
    }
    privateLinkServiceConnections: [
      {
        name: 'workspace'
        properties: {
          privateLinkServiceId: fabricPls.id
          groupIds: [
            'workspace'
          ]
        }
      }
    ]
  }
}

resource fabricPeDnsGroup 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-05-01' = {
  parent: fabricPe
  name: 'default'
  properties: {
    privateDnsZoneConfigs: [
      {
        name: 'privatelink-fabric-microsoft-com'
        properties: {
          privateDnsZoneId: effectivePrivateDnsZoneId
        }
      }
    ]
  }
}

output fabricPrivateLinkServiceId string = fabricPls.id
output fabricPrivateEndpointId string = fabricPe.id
output fabricPrivateEndpointName string = fabricPe.name
output vnetId string = effectiveVnetId
output peSubnetId string = effectivePeSubnetId
output acaSubnetId string = effectiveAcaSubnetId
output cardioAcaSubnetId string = effectiveCardioAcaSubnetId
output fabricPrivateDnsZoneId string = effectivePrivateDnsZoneId
output workspaceApiFqdn string = '${wsClean}.z${wsZone}.w.api.fabric.microsoft.com'
output workspaceDfsFqdn string = '${wsClean}.z${wsZone}.dfs.fabric.microsoft.com'

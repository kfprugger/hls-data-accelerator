// The private runner already has a dedicated VNet. Never redeploy its subnets.
param vnetId string
param workspaceId string
param location string
param tags object = {}

var name = 'hls-fabric-${replace(toLower(workspaceId), '-', '')}'

resource zone 'Microsoft.Network/privateDnsZones@2024-06-01' = {
  name: 'privatelink.fabric.microsoft.com'
  location: 'global'
  tags: tags
}

resource link 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2024-06-01' = {
  parent: zone
  name: 'link-${uniqueString(vnetId)}'
  location: 'global'
  tags: tags
  properties: {
    registrationEnabled: false
    virtualNetwork: { id: vnetId }
  }
}

resource service 'Microsoft.Fabric/privateLinkServicesForFabric@2024-06-01' = {
  name: name
  location: 'global'
  tags: union(tags, { tenantId: subscription().tenantId, workspaceId: workspaceId })
  properties: {
    tenantId: subscription().tenantId
    workspaceId: workspaceId
  }
}

resource endpoint 'Microsoft.Network/privateEndpoints@2024-05-01' = {
  name: name
  location: location
  tags: tags
  properties: {
    subnet: { id: '${vnetId}/subnets/snet-pe' }
    privateLinkServiceConnections: [
      {
        name: 'workspace'
        properties: {
          privateLinkServiceId: service.id
          groupIds: [ 'workspace' ]
        }
      }
    ]
  }
}

resource dnsGroup 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-05-01' = {
  parent: endpoint
  name: 'default'
  properties: {
    privateDnsZoneConfigs: [
      {
        name: 'privatelink-fabric-microsoft-com'
        properties: { privateDnsZoneId: zone.id }
      }
    ]
  }
}

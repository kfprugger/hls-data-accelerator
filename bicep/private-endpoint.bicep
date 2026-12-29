param name string
param location string
param privateVnetId string
param targetId string
param groupId string
@minLength(1)
param zones string[]
param resourceTags object = {}

resource endpoint 'Microsoft.Network/privateEndpoints@2024-05-01' = {
  name: name
  location: location
  tags: resourceTags
  properties: {
    subnet: { id: '${privateVnetId}/subnets/snet-pe' }
    privateLinkServiceConnections: [
      {
        name: name
        properties: {
          privateLinkServiceId: targetId
          groupIds: [groupId]
        }
      }
    ]
  }
}

resource dns 'Microsoft.Network/privateDnsZones@2024-06-01' = [for zone in zones: {
  name: zone
  location: 'global'
  tags: resourceTags
}]

resource link 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2024-06-01' = [for (zone, i) in zones: {
  parent: dns[i]
  name: 'link-${uniqueString(privateVnetId)}'
  location: 'global'
  tags: resourceTags
  properties: {
    registrationEnabled: false
    virtualNetwork: { id: privateVnetId }
  }
}]

resource group 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-05-01' = {
  parent: endpoint
  name: 'default'
  properties: {
    privateDnsZoneConfigs: [for (zone, i) in zones: {
      name: replace(zone, '.', '-')
      properties: { privateDnsZoneId: dns[i].id }
    }]
  }
}

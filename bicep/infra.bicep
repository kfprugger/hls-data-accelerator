// infra.bicep
param location string = resourceGroup().location
param tenantId string = subscription().tenantId
param adminGroupObjectId string = ''
param deployEventHubs bool = true
param deployAcr bool = true

param resourceTags object = {}
param privateVnetId string = ''

var privateMode = !empty(privateVnetId)
var includeEventHubs = deployEventHubs && !privateMode

param appNamePrefix string = 'masimo'

@minLength(3) 
param appName string = '${appNamePrefix}${uniqueString(resourceGroup().id)}'

// 1. Event Hub Namespace & Hub
resource ehNamespace 'Microsoft.EventHub/namespaces@2021-11-01' = if (includeEventHubs) {
  name: '${appName}-eh-ns'
  location: location
  tags: resourceTags
  sku: { name: 'Standard', tier: 'Standard' }
  properties: {
    disableLocalAuth: false
  }
}

// NOTE: Microsoft.EventHub/namespaces/eventhubs (the hub entity) does NOT
// support tags and does not inherit them from the namespace. Tags live on the
// namespace (ehNamespace) above, which is the billable/governed resource.
resource eventHub 'Microsoft.EventHub/namespaces/eventhubs@2021-11-01' = if (includeEventHubs) {
  parent: ehNamespace
  name: 'telemetry-stream'
  properties: { messageRetentionInDays: 1, partitionCount: 2 }
}

resource claimEventHub 'Microsoft.EventHub/namespaces/eventhubs@2021-11-01' = if (includeEventHubs) {
  parent: ehNamespace
  name: 'claim-stream'
  properties: { messageRetentionInDays: 1, partitionCount: 2 }
}

// Use namespace-level auth rule for better compatibility
resource nsAuthRule 'Microsoft.EventHub/namespaces/authorizationRules@2021-11-01' = if (includeEventHubs) {
  parent: ehNamespace
  name: 'emulator-access'
  properties: { rights: ['Send', 'Listen'] }
}

// 2. Azure Container Registry
resource acr 'Microsoft.ContainerRegistry/registries@2023-01-01-preview' = if (deployAcr) {
  name: '${appName}acr'
  location: location
  tags: resourceTags
  sku: { name: privateMode ? 'Premium' : 'Basic' }
  properties: {
    adminUserEnabled: !privateMode
    publicNetworkAccess: privateMode ? 'Disabled' : null
    // ACI requires trusted services even with private endpoints and managed identity.
    networkRuleBypassOptions: privateMode ? 'AzureServices' : null
  }
}

// 3. Key Vault (Created Empty initially)
resource keyVault 'Microsoft.KeyVault/vaults@2023-02-01' = {
  name: '${appName}-kv'
  location: location
  tags: resourceTags
  properties: {
    sku: { family: 'A', name: 'standard' }
    tenantId: tenantId
    enableRbacAuthorization: true  // Use RBAC instead of access policies
    publicNetworkAccess: privateMode ? 'Disabled' : null
    accessPolicies: [] 
  }
}

// 4. Store the Secret
resource secret 'Microsoft.KeyVault/vaults/secrets@2023-02-01' = if (includeEventHubs) {
  parent: keyVault
  name: 'EventHubConnStr'
  properties: {
    value: includeEventHubs ? nsAuthRule!.listKeys().primaryConnectionString : ''
  }
}

module vaultEndpoint 'private-endpoint.bicep' = if (privateMode) {
  name: 'pe-vault'
  params: {
    name: 'pe-vault'
    location: location
    privateVnetId: privateVnetId
    targetId: keyVault.id
    groupId: 'vault'
    zones: ['privatelink.vaultcore.azure.net']
    resourceTags: resourceTags
  }
}

module acrEndpoint 'private-endpoint.bicep' = if (privateMode && deployAcr) {
  name: 'pe-acr'
  params: {
    name: 'pe-acr'
    location: location
    privateVnetId: privateVnetId
    targetId: acr.id
    groupId: 'registry'
    zones: ['privatelink.azurecr.io']
    resourceTags: resourceTags
  }
}

resource buildPool 'Microsoft.ContainerRegistry/registries/agentPools@2025-03-01-preview' = if (privateMode && deployAcr) {
  parent: acr
  name: 'hlsbuild'
  location: location
  tags: resourceTags
  properties: {
    count: 1
    os: 'Linux'
    tier: 'S1'
    virtualNetworkSubnetResourceId: '${privateVnetId}/subnets/snet-acr'
  }
  dependsOn: [acrEndpoint]
}

resource aciPullIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = if (privateMode && deployAcr) {
  name: 'id-aci-acr-pull'
  location: location
  tags: resourceTags
}

resource aciPullRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (privateMode && deployAcr) {
  name: guid(acr.id, aciPullIdentity.id, '7f951dda-4ed3-4680-a7ca-43fe172d538d')
  scope: acr
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '7f951dda-4ed3-4680-a7ca-43fe172d538d')
    principalId: aciPullIdentity!.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

// ============================================
// RBAC for Admin Security Group
// ============================================

// ACR Pull role for admin group (pull images)
resource acrPullRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(adminGroupObjectId) && deployAcr) {
  name: guid(acr.id, adminGroupObjectId, '7f951dda-4ed3-4680-a7ca-43fe172d538d')
  scope: acr
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '7f951dda-4ed3-4680-a7ca-43fe172d538d') // AcrPull
    principalId: adminGroupObjectId
    principalType: 'Group'
  }
}

// ACR Push role for admin group (push images)
resource acrPushRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(adminGroupObjectId) && deployAcr) {
  name: guid(acr.id, adminGroupObjectId, '8311e382-0749-4cb8-b61a-304f252e45ec')
  scope: acr
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '8311e382-0749-4cb8-b61a-304f252e45ec') // AcrPush
    principalId: adminGroupObjectId
    principalType: 'Group'
  }
}

// Key Vault Secrets User for admin group (read secrets)
resource kvSecretsUserRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(adminGroupObjectId)) {
  name: guid(keyVault.id, adminGroupObjectId, '4633458b-17de-408a-b874-0445c86b69e6')
  scope: keyVault
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '4633458b-17de-408a-b874-0445c86b69e6') // Key Vault Secrets User
    principalId: adminGroupObjectId
    principalType: 'Group'
  }
}

// Key Vault Administrator for admin group (full control)
resource kvAdminRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(adminGroupObjectId)) {
  name: guid(keyVault.id, adminGroupObjectId, '00482a5a-887f-4fb3-b363-3b7fe8e74483')
  scope: keyVault
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '00482a5a-887f-4fb3-b363-3b7fe8e74483') // Key Vault Administrator
    principalId: adminGroupObjectId
    principalType: 'Group'
  }
}

// Azure Event Hubs Data Owner for admin group
resource ehDataOwnerRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(adminGroupObjectId) && includeEventHubs) {
  name: guid(ehNamespace.id, adminGroupObjectId, 'f526a384-b230-433a-b45c-95f59c4a2dec')
  scope: ehNamespace
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'f526a384-b230-433a-b45c-95f59c4a2dec') // Azure Event Hubs Data Owner
    principalId: adminGroupObjectId
    principalType: 'Group'
  }
}

// --- OUTPUTS ---
output acrLoginServer string = deployAcr ? acr!.properties.loginServer : ''
output acrName string = deployAcr ? acr.name : ''
output eventHubName string = includeEventHubs ? eventHub.name : ''
output claimEventHubName string = includeEventHubs ? claimEventHub.name : ''
output eventHubNamespace string = includeEventHubs ? ehNamespace.name : ''
output keyVaultName string = keyVault.name
output privateVnetId string = privateVnetId

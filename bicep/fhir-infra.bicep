// fhir-infra.bicep
// Deploys Azure Health Data Services workspace with FHIR service

param location string = resourceGroup().location
param workspaceName string = 'hdws${uniqueString(resourceGroup().id)}'
param fhirServiceName string = 'fhir${uniqueString(resourceGroup().id)}'
@minLength(3)
@maxLength(24)
@description('Storage account name. Must be 3-24 chars, lowercase alphanumeric only.')
param storageAccountName string = 'stfhir${uniqueString(resourceGroup().id)}'
param adminGroupObjectId string = ''
param resourceTags object = {}
param deployFhirService bool = true
param privateVnetId string = ''
param fabricWorkspaceId string = ''
param fabricWorkspacePrincipalId string = ''

var privateMode = !empty(privateVnetId)

// Storage Account for Synthea output (ADLS Gen 2 with Hierarchical Namespace)
resource storageAccount 'Microsoft.Storage/storageAccounts@2023-01-01' = {
  name: storageAccountName
  location: location
  tags: resourceTags
  sku: {
    name: 'Standard_LRS'
  }
  kind: 'StorageV2'
  properties: {
    accessTier: 'Hot'
    supportsHttpsTrafficOnly: true
    minimumTlsVersion: 'TLS1_2'
    isHnsEnabled: true  // Enables ADLS Gen 2 (Hierarchical Namespace)
    allowSharedKeyAccess: !privateMode
    // AHDS $export requires selected networks with the trusted-service exception.
    publicNetworkAccess: privateMode ? 'Enabled' : null
    networkAcls: {
      defaultAction: privateMode ? 'Deny' : 'Allow'
      bypass: 'AzureServices'
      resourceAccessRules: privateMode ? [
        {
          tenantId: subscription().tenantId
          resourceId: '/subscriptions/00000000-0000-0000-0000-000000000000/resourcegroups/Fabric/providers/Microsoft.Fabric/workspaces/${fabricWorkspaceId}'
        }
      ] : null
    }
  }
}

// Blob service for Synthea FHIR output
resource blobServices 'Microsoft.Storage/storageAccounts/blobServices@2023-01-01' = {
  parent: storageAccount
  name: 'default'
}

// Blob container for Synthea output
resource syntheaContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-01-01' = {
  parent: blobServices
  name: 'synthea-output'
  properties: {
    publicAccess: 'None'
  }
}

// Blob container for FHIR $export output (NDJSON)
resource fhirExportContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-01-01' = {
  parent: blobServices
  name: 'fhir-export'
  properties: {
    publicAccess: 'None'
  }
}

// Blob container for re-tagged DICOM files (ready for Fabric import)
resource dicomOutputContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-01-01' = {
  parent: blobServices
  name: 'dicom-output'
  properties: {
    publicAccess: 'None'
  }
}

// Health Data Services Workspace
resource healthWorkspace 'Microsoft.HealthcareApis/workspaces@2023-11-01' = {
  name: workspaceName
  location: location
  tags: resourceTags
  properties: {
    publicNetworkAccess: privateMode ? 'Disabled' : null
  }
}

// FHIR Service (R4)
resource fhirService 'Microsoft.HealthcareApis/workspaces/fhirservices@2023-11-01' = if (deployFhirService) {
  parent: healthWorkspace
  name: fhirServiceName
  location: location
  tags: resourceTags
  kind: 'fhir-R4'
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    publicNetworkAccess: privateMode ? 'Disabled' : null
    authenticationConfiguration: {
      authority: '${environment().authentication.loginEndpoint}${subscription().tenantId}'
      audience: 'https://${workspaceName}-${fhirServiceName}.fhir.azurehealthcareapis.com'
      smartProxyEnabled: false
    }
    corsConfiguration: {
      origins: ['*']
      headers: ['*']
      methods: ['GET', 'POST', 'PUT', 'DELETE', 'PATCH']
      allowCredentials: false
    }
    exportConfiguration: {
      storageAccountName: storageAccountName
    }
  }
}

module storageEndpoints 'private-endpoint.bicep' = [for service in ['blob', 'dfs']: if (privateMode) {
  name: 'pe-fhir-${service}'
  params: {
    name: 'pe-fhir-${service}'
    location: location
    privateVnetId: privateVnetId
    targetId: storageAccount.id
    groupId: service
    zones: ['privatelink.${service}.core.windows.net']
    resourceTags: resourceTags
  }
}]

// Create the endpoint after the service so AHDS registers its DNS record.
module healthEndpoint 'private-endpoint.bicep' = if (privateMode) {
  name: 'pe-ahds'
  params: {
    name: 'pe-ahds'
    location: location
    privateVnetId: privateVnetId
    targetId: healthWorkspace.id
    groupId: 'healthcareworkspace'
    zones: [
      'privatelink.azurehealthcareapis.com'
      'privatelink.dicom.azurehealthcareapis.com'
    ]
    resourceTags: resourceTags
  }
  dependsOn: [fhirService]
}

// ============================================
// RBAC for Admin Security Group
// ============================================

// FHIR Data Contributor role for admin group (read/write FHIR data)
resource fhirDataContributorRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(adminGroupObjectId) && deployFhirService) {
  name: guid(deployFhirService ? fhirService.id : 'fhirServicePlaceholder', adminGroupObjectId, '5a1fc7df-4bf1-4951-a576-89034ee01acd')
  scope: fhirService
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '5a1fc7df-4bf1-4951-a576-89034ee01acd') // FHIR Data Contributor
    principalId: adminGroupObjectId
    principalType: 'Group'
  }
}

// FHIR Data Reader role for admin group (redundant with contributor but explicit)
resource fhirDataReaderRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(adminGroupObjectId) && deployFhirService) {
  name: guid(deployFhirService ? fhirService.id : 'fhirServicePlaceholder', adminGroupObjectId, '4c8d0bbc-75d3-4935-991f-5f3c56d81508')
  scope: fhirService
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '4c8d0bbc-75d3-4935-991f-5f3c56d81508') // FHIR Data Reader
    principalId: adminGroupObjectId
    principalType: 'Group'
  }
}

// Storage Blob Data Contributor for admin group (read/write blob data)
resource storageBlobContributorRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(adminGroupObjectId)) {
  name: guid(storageAccount.id, adminGroupObjectId, 'ba92f5b4-2d11-453d-a403-e96b0029c9fe')
  scope: storageAccount
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'ba92f5b4-2d11-453d-a403-e96b0029c9fe') // Storage Blob Data Contributor
    principalId: adminGroupObjectId
    principalType: 'Group'
  }
}

// Trusted workspace access grants a network path. The workspace identity also needs data-plane RBAC.
resource workspaceBlobContributor 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (privateMode) {
  name: guid(storageAccount.id, fabricWorkspacePrincipalId, 'ba92f5b4-2d11-453d-a403-e96b0029c9fe')
  scope: storageAccount
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'ba92f5b4-2d11-453d-a403-e96b0029c9fe')
    principalId: fabricWorkspacePrincipalId
    principalType: 'ServicePrincipal'
  }
}

// Storage Blob Data Reader for admin group (read blob data)
resource storageBlobReaderRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(adminGroupObjectId)) {
  name: guid(storageAccount.id, adminGroupObjectId, '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1')
  scope: storageAccount
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1') // Storage Blob Data Reader
    principalId: adminGroupObjectId
    principalType: 'Group'
  }
}

// Storage Account Contributor for admin group (manage storage account)
resource storageAccountContributorRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(adminGroupObjectId)) {
  name: guid(storageAccount.id, adminGroupObjectId, '17d1049b-9a84-46fb-8f53-869881c3d3ab')
  scope: storageAccount
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '17d1049b-9a84-46fb-8f53-869881c3d3ab') // Storage Account Contributor
    principalId: adminGroupObjectId
    principalType: 'Group'
  }
}

// Reader role on Health Data Services Workspace for admin group
resource healthWorkspaceReaderRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(adminGroupObjectId)) {
  name: guid(healthWorkspace.id, adminGroupObjectId, 'acdd72a7-3385-48ef-bd42-f606fba81ae7')
  scope: healthWorkspace
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'acdd72a7-3385-48ef-bd42-f606fba81ae7') // Reader
    principalId: adminGroupObjectId
    principalType: 'Group'
  }
}

// ============================================
// User-Assigned Managed Identity for ACI Jobs
// ============================================
// Shared identity for Synthea and FHIR Loader containers.
// RBAC is assigned once at infra time — no propagation delays on container runs.

resource aciIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-aci-fhir-jobs'
  location: location
  tags: resourceTags
}

// Storage Blob Data Contributor — Synthea needs to write, Loader needs to read
resource aciStorageBlobContributor 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(storageAccount.id, aciIdentity.id, 'ba92f5b4-2d11-453d-a403-e96b0029c9fe')
  scope: storageAccount
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'ba92f5b4-2d11-453d-a403-e96b0029c9fe')
    principalId: aciIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

// FHIR Data Contributor — Loader needs to write patients, devices, and associations
resource aciFhirDataContributor 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deployFhirService) {
  name: guid(deployFhirService ? fhirService.id : 'fhirServicePlaceholder', aciIdentity.id, '5a1fc7df-4bf1-4951-a576-89034ee01acd')
  scope: fhirService
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '5a1fc7df-4bf1-4951-a576-89034ee01acd')
    principalId: aciIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

// ============================================
// FHIR Service MI → Storage (for $export)
// ============================================
// The FHIR service uses its system-assigned MI to write NDJSON to the
// fhir-export container during $export operations.

resource fhirMiStorageBlobContributor 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deployFhirService) {
  name: guid(storageAccount.id, deployFhirService ? fhirService.id : 'fhirServicePlaceholder', 'ba92f5b4-2d11-453d-a403-e96b0029c9fe')
  scope: storageAccount
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'ba92f5b4-2d11-453d-a403-e96b0029c9fe') // Storage Blob Data Contributor
    principalId: deployFhirService ? fhirService!.identity.principalId : 'fhirServicePlaceholderPrincipal'
    principalType: 'ServicePrincipal'
  }
}

// Outputs
output workspaceName string = healthWorkspace.name
output fhirServiceName string = deployFhirService ? fhirService.name : ''
output fhirServiceUrl string = deployFhirService ? 'https://${workspaceName}-${fhirServiceName}.fhir.azurehealthcareapis.com' : ''
output storageAccountName string = storageAccount.name
output containerName string = syntheaContainer.name
output exportContainerName string = fhirExportContainer.name
output aciIdentityId string = aciIdentity.id
output aciIdentityPrincipalId string = aciIdentity.properties.principalId
output aciIdentityClientId string = aciIdentity.properties.clientId
output privateVnetId string = privateVnetId
output fabricWorkspaceId string = fabricWorkspaceId
output fabricWorkspacePrincipalId string = fabricWorkspacePrincipalId

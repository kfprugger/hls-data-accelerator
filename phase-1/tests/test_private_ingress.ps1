# Offline: Bicep snapshot evaluates the resource graph without deploying it.
param([string]$Bicep = $(if (Test-Path "$HOME/.azure/bin/bicep") { "$HOME/.azure/bin/bicep" } else { 'bicep' }))
$ErrorActionPreference = 'Stop'
$root = Join-Path $PSScriptRoot '../..'
$dir = [IO.Directory]::CreateTempSubdirectory('hls-ingress-').FullName
$sub = '11111111-1111-1111-1111-111111111111'
$tenant = '22222222-2222-2222-2222-222222222222'
$workspace = '33333333-3333-3333-3333-333333333333'
$principal = '44444444-4444-4444-4444-444444444444'
$scope = "/subscriptions/$sub/resourceGroups/rg-test/providers"
$vnet = "$scope/Microsoft.Network/virtualNetworks/batch"
$pull = "$scope/Microsoft.ManagedIdentity/userAssignedIdentities/id-aci-acr-pull"

function Get-Plan([string]$Template, [hashtable]$Parameters) {
    $file = Join-Path $dir 'test.bicepparam'
    $lines = @("using './$Template.bicep'")
    foreach ($p in $Parameters.GetEnumerator()) { $lines += "param $($p.Key) = '$($p.Value)'" }
    Set-Content -LiteralPath $file -Value $lines
    & $Bicep snapshot $file --mode overwrite --location westus2 --resource-group rg-test --subscription-id $sub --tenant-id $tenant | Out-Host
    if ($LASTEXITCODE) { throw "Cannot evaluate $Template" }
    $plan = Get-Content (Join-Path $dir 'test.snapshot.json') -Raw | ConvertFrom-Json -AsHashtable
    if ($plan.diagnostics) { throw "$Template planning error: $($plan.diagnostics | ConvertTo-Json)" }
    return $plan.predictedResources
}

try {
    foreach ($name in 'private-endpoint','infra','fhir-infra','synthea-job','fhir-loader-job','dicom-loader-job') {
        Copy-Item (Join-Path $root "bicep/$name.bicep") $dir
    }
    $public = Get-Plan infra @{}
    $registry = $public.Where({ $_.type -eq 'Microsoft.ContainerRegistry/registries' })[0]
    if ($registry.sku.name -ne 'Basic' -or !$registry.properties.adminUserEnabled -or
        !$public.Where({ $_.type -eq 'Microsoft.EventHub/namespaces' }) -or
        $public.Where({ $_.type -like 'Microsoft.Network/*' -or $_.type -like '*/agentPools' })) {
        throw 'Default infrastructure must retain the public registry and telemetry without private costs.'
    }
    $publicFhir = Get-Plan fhir-infra @{}
    $publicStorage = $publicFhir.Where({ $_.type -eq 'Microsoft.Storage/storageAccounts' })[0]
    if ($publicStorage.properties.networkAcls.defaultAction -ne 'Allow' -or $publicFhir.Where({ $_.type -like 'Microsoft.Network/*' })) {
        throw 'The default storage deployment unexpectedly requires a private network.'
    }

    $base = Get-Plan infra @{privateVnetId=$vnet}
    $fhir = Get-Plan fhir-infra @{privateVnetId=$vnet; fabricWorkspaceId=$workspace; fabricWorkspacePrincipalId=$principal}
    $all = $base + $fhir
    if ($base.Where({ $_.type -like 'Microsoft.EventHub/*' -or $_.type -like '*/secrets' })) { throw 'Private batch must omit telemetry.' }
    $registry = $base.Where({ $_.type -eq 'Microsoft.ContainerRegistry/registries' })[0]
    $pool = $base.Where({ $_.type -like '*/agentPools' })[0]
    if ($registry.sku.name -ne 'Premium' -or $registry.properties.adminUserEnabled -or
        $pool.properties.virtualNetworkSubnetResourceId -ne "$vnet/subnets/snet-acr") { throw 'Private registry or build pool is not isolated.' }
    foreach ($type in 'Microsoft.ContainerRegistry/registries','Microsoft.KeyVault/vaults','Microsoft.HealthcareApis/workspaces','Microsoft.HealthcareApis/workspaces/fhirservices') {
        if ($all.Where({ $_.type -eq $type })[0].properties.publicNetworkAccess -ne 'Disabled') { throw "Public ingress enabled for $type" }
    }
    $storage = $fhir.Where({ $_.type -eq 'Microsoft.Storage/storageAccounts' })[0]
    $acl = $storage.properties.networkAcls
    if ($storage.properties.allowSharedKeyAccess -or $acl.defaultAction -ne 'Deny' -or $acl.bypass -ne 'AzureServices' -or
        $acl.resourceAccessRules.Count -ne 1 -or $acl.resourceAccessRules[0].tenantId -ne $tenant -or
        $acl.resourceAccessRules[0].resourceId -notlike "*/Microsoft.Fabric/workspaces/$workspace" -or
        !$fhir.Where({ $_.properties.principalId -eq $principal -and $_.properties.roleDefinitionId -like '*/ba92f5b4-2d11-453d-a403-e96b0029c9fe' })) {
        throw 'The storage firewall and workspace identity grant must match.'
    }
    $endpoints = $all.Where({ $_.type -eq 'Microsoft.Network/privateEndpoints' })
    foreach ($group in 'vault','registry','blob','dfs','healthcareworkspace') {
        if (!$endpoints.Where({ $_.properties.subnet.id -eq "$vnet/subnets/snet-pe" -and $_.properties.privateLinkServiceConnections[0].properties.groupIds -contains $group })) {
            throw "Missing private endpoint: $group"
        }
    }
    $links = $all.Where({ $_.type -like '*/virtualNetworkLinks' -and $_.properties.virtualNetwork.id -eq $vnet })
    $groups = $all.Where({ $_.type -like '*/privateDnsZoneGroups' })
    foreach ($zone in 'azurecr.io','vaultcore.azure.net','blob.core.windows.net','dfs.core.windows.net','azurehealthcareapis.com','dicom.azurehealthcareapis.com') {
        if (!$links.Where({ $_.name -like "privatelink.$zone/*" }) -or
            !$groups.Where({ $_.properties.privateDnsZoneConfigs.properties.privateDnsZoneId -like "*/privatelink.$zone" })) {
            throw "Missing private DNS registration or VNet link for $zone"
        }
    }
    foreach ($job in 'synthea-job','fhir-loader-job','dicom-loader-job') {
        $params = @{acrName='acrtest'; imageName='acrtest.azurecr.io/sample:v1'; storageAccountName='sttest';
            aciIdentityId="$scope/Microsoft.ManagedIdentity/userAssignedIdentities/id-aci-fhir-jobs"; aciIdentityClientId=$principal}
        if ($job -ne 'dicom-loader-job') { $params.containerName = 'synthea-output' }
        if ($job -ne 'synthea-job') { $params.fhirServiceUrl = 'https://test.fhir.azurehealthcareapis.com' }
        $params.privateVnetId = $vnet
        $container = Get-Plan $job $params
        $creds = $container.properties.imageRegistryCredentials[0]
        if ($container.properties.subnetIds[0].id -ne "$vnet/subnets/snet-aci" -or $creds.identity -ne $pull -or $creds.password -or $creds.username -or
            !$container.identity.userAssignedIdentities.Contains($pull) -or !$container.identity.userAssignedIdentities.Contains($params.aciIdentityId)) {
            throw "$job needs an isolated subnet, identity-based image pull and its original data identity."
        }
    }
    Write-Output 'Offline private ingress and public default plans passed.'
} finally {
    Remove-Item -LiteralPath $dir -Recurse -Force
}

# Offline. Any Azure operation before authorization is a failure.
$ErrorActionPreference = 'Stop'
function az { throw "Unexpected Azure operation: $($args[0])" }
function Assert-Blocked([scriptblock]$Run, [string]$Reason) {
    try { & $Run } catch {
        if ($_.Exception.Message -notmatch $Reason) { throw }
        return
    }
    throw "Expected deployment rejection: $Reason"
}

$base = Join-Path $PSScriptRoot '../deploy.ps1'
$fhir = Join-Path $PSScriptRoot '../deploy-fhir.ps1'
$target = @{ExpectedTenantId='11111111-1111-1111-1111-111111111111'; ExpectedSubscriptionId='22222222-2222-2222-2222-222222222222'; ResourceGroupName='rg-test'}
$saved = @{}
foreach ($key in 'HLS_PRIVATE_DEPLOYMENT','HLS_PRIVATE_WORKSPACE_ID','HLS_PRIVATE_WORKSPACE_PRINCIPAL_ID','HLS_PRIVATE_VNET_ID','AZURE_TENANT_ID') {
    $saved[$key] = [Environment]::GetEnvironmentVariable($key)
}
try {
    $env:HLS_PRIVATE_DEPLOYMENT = '1'
    $env:AZURE_TENANT_ID = $target.ExpectedTenantId
    $env:HLS_PRIVATE_VNET_ID = "/subscriptions/$($target.ExpectedSubscriptionId)/resourceGroups/rg-test/providers/Microsoft.Network/virtualNetworks/vnet-hls-private"
    $env:HLS_PRIVATE_WORKSPACE_ID = '33333333-3333-3333-3333-333333333333'
    $env:HLS_PRIVATE_WORKSPACE_PRINCIPAL_ID = $null
    foreach ($script in $base, $fhir) {
        Assert-Blocked { & $script @target } 'explicit Private mode'
    }
    Assert-Blocked { & $base @target -NetworkMode private } 'SkipTelemetry'
    Assert-Blocked { & $fhir @target -NetworkMode private -InfraOnly } 'workspace identity'
    $env:HLS_PRIVATE_WORKSPACE_PRINCIPAL_ID = '44444444-4444-4444-4444-444444444444'
    Assert-Blocked { & $fhir @target -NetworkMode private -Tags @{SecurityControl='Ignore'} } 'bypass security policy'
    Assert-Blocked { & $base @target -NetworkMode private -SkipTelemetry -SkipEmulator -Tags @{securitycontrol='ignore'} } 'bypass security policy'
    $env:HLS_PRIVATE_VNET_ID += '/other'
    foreach ($script in $base, $fhir) {
        Assert-Blocked { & $script @target -NetworkMode private } 'matching tenant'
    }
    Write-Output 'Private batch authorization checks passed.'
} finally {
    foreach ($key in $saved.Keys) { [Environment]::SetEnvironmentVariable($key, $saved[$key]) }
}

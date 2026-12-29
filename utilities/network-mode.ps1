function Get-HlsDeploymentTags {
    param([hashtable]$Tags, [string]$ResolvedMode)
    $normalized = @{}
    foreach ($entry in $Tags.GetEnumerator()) {
        if ($entry.Key.Trim() -ne 'SecurityControl') { $normalized[$entry.Key] = $entry.Value }
    }
    if ($ResolvedMode -eq 'public') { $normalized['SecurityControl'] = 'Ignore' }
    return $normalized
}

# The API and direct PowerShell runs use the same subscription-pinned policy reader.
function Resolve-HlsNetworkMode {
    param(
        [ValidateSet('auto','public','private')][string]$NetworkMode,
        [string]$SubscriptionId,
        [string]$TenantId,
        [string]$ResourceGroupName,
        [string]$CardiologyResourceGroup,
        [switch]$Preflight
    )
    $mode = $NetworkMode.ToLowerInvariant()
    if ($env:HLS_PRIVATE_DEPLOYMENT -eq '1') {
        $expectedVnet = "/subscriptions/$SubscriptionId/resourceGroups/$ResourceGroupName/providers/Microsoft.Network/virtualNetworks/vnet-hls-private"
        if ($mode -ne 'private' -or -not $SubscriptionId -or -not $TenantId -or -not $ResourceGroupName -or
            $env:AZURE_TENANT_ID -ne $TenantId -or $env:HLS_PRIVATE_VNET_ID -ne $expectedVnet -or
            -not $env:HLS_PRIVATE_WORKSPACE_ID -or [guid]$env:HLS_PRIVATE_WORKSPACE_ID -eq [guid]::Empty) {
            throw "The private runner requires explicit Private mode and a matching tenant, subscription, resource group and workspace."
        }
        return [pscustomobject]@{ requested = 'private'; resolved = 'private'; allowed = $true
            reason = 'Dedicated private batch runner.' }
    }
    $orchestrator = Join-Path $PSScriptRoot '../orchestrator'
    $python = Join-Path $orchestrator $(if ($IsWindows) { '.venv/Scripts/python.exe' } else { '.venv/bin/python' })
    $decision = $null
    if (Test-Path -LiteralPath $python) {
        Push-Location $orchestrator
        try {
            $groups = @("--group=$ResourceGroupName")
            if ($CardiologyResourceGroup) { $groups += "--group=$CardiologyResourceGroup" }
            $raw = & $python -m shared.network_mode "--mode=$mode" "--subscription=$SubscriptionId" "--tenant=$TenantId" @groups
            if ($LASTEXITCODE -eq 0) { $decision = $raw | ConvertFrom-Json }
        } finally { Pop-Location }
    }
    if (-not $decision -or $decision.requested -cne $mode -or
        $decision.allowed -isnot [bool] -or
        ($decision.allowed -and ($mode -eq 'private' -or $decision.resolved -cne 'public'))) {
        $decision = [pscustomobject]@{ requested = $mode; resolved = 'private'; allowed = $false
            reason = 'Network policy reader unavailable. Run setup-prereqs.ps1 and check orchestrator/.venv. Deployment blocked.' }
    }
    $detail = "Network mode: $mode -> $($decision.resolved). $($decision.reason)"
    if (-not $Preflight -and ($decision.allowed -ne $true -or $decision.resolved -ne 'public')) { throw $detail }
    Write-Host "  $detail"
    return $decision
}

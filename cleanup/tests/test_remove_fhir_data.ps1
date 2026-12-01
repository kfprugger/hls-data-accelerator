#Requires -Version 7.2
# Remove-FhirData.ps1 -Wait must stop at -TimeoutMinutes, even when the status endpoint stops answering.
# No StrictMode here: the script runs without it, and StrictMode would carry into the script's scope.
$ErrorActionPreference = 'Stop'
$target = Join-Path (Split-Path -Parent $PSScriptRoot) 'Remove-FhirData.ps1'

# The script resolves commands through its caller's scopes, so these functions replace the real commands.
$clock = @{ Now = [datetime]'2026-01-01' }
function Get-Date { $clock.Now }
function Start-Sleep { param([double]$Seconds) $clock.Now = $clock.Now.AddSeconds($Seconds) }
function Write-Host { }
function az { 'token' }
function Invoke-RestMethod { [pscustomobject]@{ total = 0 } }
function Invoke-WebRequest {
    param([string]$Uri, [string]$Method = 'GET', [hashtable]$Headers, [int]$TimeoutSec, [int]$OperationTimeoutSeconds)
    if ($Method -eq 'DELETE') {
        return [pscustomobject]@{ StatusCode = 202; Headers = @{ 'Content-Location' = 'https://fhir.test/status/1' }; Content = '' }
    }
    # The status request stalls. -TimeoutSec ends a stall before the headers and -OperationTimeoutSeconds
    # (pwsh 7.4+) one after them; without both limits (0 = none) an hour passes.
    if ($TimeoutSec -le 0 -or $OperationTimeoutSeconds -le 0) {
        $clock.Now = $clock.Now.AddHours(1)
        return [pscustomobject]@{ StatusCode = 202; Content = '' }
    }
    $clock.Now = $clock.Now.AddSeconds([math]::Max($TimeoutSec, $OperationTimeoutSeconds))
    throw "The request was canceled due to the configured HttpClient.Timeout of $TimeoutSec seconds elapsing."
}

# A 120 s interval would sleep past the 60 s budget; a 20 s interval leaves 40 s for a stalled request.
foreach ($interval in 120, 20) {
    $start = $clock.Now
    $global:LASTEXITCODE = 0
    & $target -FhirUrl 'https://fhir.test' -SubscriptionId 'sub' -Force -Wait -TimeoutMinutes 1 -PollIntervalSeconds $interval
    $elapsed = ($clock.Now - $start).TotalSeconds
    if ($LASTEXITCODE -ne 1 -or $elapsed -gt 60) {
        throw "PollIntervalSeconds ${interval}: exit $LASTEXITCODE after ${elapsed}s; expected exit 1 within 60s."
    }
}
Microsoft.PowerShell.Utility\Write-Host 'Remove-FhirData deadline tests passed.'

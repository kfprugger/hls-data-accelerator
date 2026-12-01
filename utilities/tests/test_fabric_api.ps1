#Requires -Version 7.2
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)

function Assert-True($Value, [string]$Message) {
    if (-not $Value) { throw $Message }
}

# Deploy scripts load the shared helper instead of carrying their own copy.
foreach ($relative in @('deploy-fabric-rti.ps1', 'phase-2/deploy-data-agents.ps1', 'phase-4/deploy-ontology.ps1', 'phase-7/deploy-payer-rti.ps1')) {
    $parseErrors = $null
    $ast = [System.Management.Automation.Language.Parser]::ParseFile((Join-Path $repoRoot $relative), [ref]$null, [ref]$parseErrors)
    Assert-True (@($parseErrors).Count -eq 0) "$relative has parse errors."
    $copies = $ast.FindAll({ param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -in @('Invoke-FabricApi', 'Wait-FabricItem') }, $true)
    Assert-True (@($copies).Count -eq 0) "$relative must not define its own Invoke-FabricApi/Wait-FabricItem."
    Assert-True ($ast.Extent.Text -match "utilities/fabric-api\.ps1") "$relative must dot-source utilities/fabric-api.ps1."
}

. (Join-Path $repoRoot 'utilities/fabric-api.ps1')
$FabricApiBase = 'https://fabric.test/v1'
function Get-FabricAccessToken { 'token' }
function Write-Host { }
$script:sleeps = [System.Collections.Generic.List[int]]::new()
function Start-Sleep { param([int]$Seconds) $script:sleeps.Add($Seconds) }

function New-HttpError([int]$Status, [int]$RetryAfterSeconds = 0) {
    $response = [System.Net.Http.HttpResponseMessage]::new($Status)
    if ($RetryAfterSeconds) { $response.Headers.RetryAfter = [System.Net.Http.Headers.RetryConditionHeaderValue]::new([timespan]::FromSeconds($RetryAfterSeconds)) }
    return [Microsoft.PowerShell.Commands.HttpResponseException]::new("HTTP $Status", $response)
}
function Use-Responses([object[]]$Responses) {
    $script:responses = [System.Collections.Generic.Queue[object]]::new($Responses)
    $script:calls = 0
    $script:sleeps.Clear()
}
function Invoke-RestMethod {
    $script:calls++
    $next = $script:responses.Dequeue()
    if ($next -is [System.Exception]) { throw $next }
    return $next
}

# A mutation whose response was lost to a 5xx may have committed: fail without repeating it by default.
Use-Responses @((New-HttpError 500), 'ok')
try { $null = Invoke-FabricApi -Method POST -Endpoint '/items' -Body @{ a = 1 }; throw 'expected failure' } catch { Assert-True ($_.Exception.Message -eq 'HTTP 500') "Unexpected error: $($_.Exception.Message)" }
Assert-True ($script:calls -eq 1) 'POST must not be retried after a 5xx unless -RetryMutations is set.'

Use-Responses @((New-HttpError 500), 'ok')
Assert-True ((Invoke-FabricApi -RetryMutations -Method POST -Endpoint '/items') -eq 'ok') 'POST with -RetryMutations should retry a 5xx.'

Use-Responses @((New-HttpError 503), 'ok')
Assert-True ((Invoke-FabricApi -Endpoint '/items') -eq 'ok') 'GET should retry a 5xx.'

# Throttling is rejected before execution, so any method retries and Retry-After is honored.
Use-Responses @((New-HttpError 429 -RetryAfterSeconds 7), 'ok')
Assert-True ((Invoke-FabricApi -Method POST -Endpoint '/items') -eq 'ok') 'POST should retry a 429.'
Assert-True ($script:sleeps[0] -eq 7) "Retry-After should set the wait; slept $($script:sleeps[0])s."

Use-Responses @((New-HttpError 500), (New-HttpError 500))
try { $null = Invoke-FabricApi -Endpoint '/items' -MaxRetries 2; throw 'expected failure' } catch { Assert-True ($_.Exception.Message -eq 'HTTP 500') "Unexpected error: $($_.Exception.Message)" }
Assert-True ($script:calls -eq 2) 'MaxRetries must cap the attempts.'

# Transport failures carry no HTTP status. Most deploy scripts run without StrictMode, where the missing
# Response reads as status 0, so check both modes. A real 4xx still fails at once.
foreach ($strict in @($true, $false)) {
    Use-Responses @([System.Net.Http.HttpRequestException]::new('reset', [System.IO.IOException]::new('reset')), 'ok')
    $result = & { if (-not $strict) { Set-StrictMode -Off }; Invoke-FabricApi -Endpoint '/items' }
    Assert-True ($result -eq 'ok' -and $script:calls -eq 2) "GET should retry a transport failure (StrictMode on: $strict)."
    Use-Responses @((New-HttpError 404), 'ok')
    try { $null = & { if (-not $strict) { Set-StrictMode -Off }; Invoke-FabricApi -Endpoint '/items' }; throw 'expected failure' } catch { Assert-True ($_.Exception.Message -eq 'HTTP 404') "Unexpected error: $($_.Exception.Message)" }
    Assert-True ($script:calls -eq 1) "GET must not retry a 404 (StrictMode on: $strict)."
}

Use-Responses @([pscustomobject]@{ value = @([pscustomobject]@{ displayName = 'Other'; id = '1' }, [pscustomobject]@{ displayName = 'Target'; id = '2' }) })
Assert-True ((Wait-FabricItem -WorkspaceId 'ws' -ItemType 'KQLDatabase' -ItemName 'Target').id -eq '2') 'Wait-FabricItem should return the named item.'

Microsoft.PowerShell.Utility\Write-Host 'Fabric API helper tests passed.'

# Shared Fabric REST helpers. Dot-source from a deploy script that defines $FabricApiBase and
# Get-FabricAccessToken; each script keeps its own token source.

function Invoke-FabricApi {
    param (
        [string]$Method = "GET",
        [string]$Endpoint,
        [object]$Body = $null,
        [int]$MaxRetries = 8,
        # Also retry POST/PUT/PATCH/DELETE after 5xx or transport failures. The mutation may have
        # committed before the response was lost, so only callers whose mutations are safe to repeat opt in.
        [switch]$RetryMutations
    )
    $uri = "$FabricApiBase$Endpoint"
    $bodyJson = if ($Body) { $Body | ConvertTo-Json -Depth 30 -Compress } else { $null }
    $retryAnyFailure = $RetryMutations -or $Method -in @('GET', 'HEAD', 'OPTIONS')

    for ($attempt = 1; $attempt -le $MaxRetries; $attempt++) {
        $headers = @{ "Authorization" = "Bearer $(Get-FabricAccessToken)"; "Content-Type" = "application/json"; "x-ms-fabric-skill" = "e2e-medallion-architecture" }
        try {
            $params = @{ Method = $Method; Uri = $uri; Headers = $headers; TimeoutSec = 120 }
            if ($bodyJson -and $Method -ne "GET") { $params["Body"] = $bodyJson }
            return (Invoke-RestMethod @params)
        }
        catch {
            $statusCode = $null
            try { $statusCode = [int]$_.Exception.Response.StatusCode } catch {}
            $errorBody = if ($_.ErrorDetails) { [string]$_.ErrorDetails.Message } else { "" }
            $errorText = "$errorBody $($_.Exception.Message)"

            # Transport failures (TLS handshake, reset, DNS, timeout) carry no HTTP status. Without
            # StrictMode the missing Response reads as status 0 instead of $null.
            $isTransport = $false
            if (-not $statusCode) {
                $isTransport = $_.Exception.Message -match "SSL connection|connection could not be established|actively refused|connection was closed|timed out|Unable to (read|connect|write)|An error occurred while sending the request"
                for ($inner = $_.Exception; $inner; $inner = $inner.InnerException) {
                    if ($inner -is [System.Net.Http.HttpRequestException] -or $inner -is [System.IO.IOException] -or $inner -is [System.Net.Sockets.SocketException] -or $inner -is [System.TimeoutException] -or $inner -is [System.OperationCanceledException]) { $isTransport = $true }
                }
            }
            # Fabric rejected these before executing the request, so they are safe to retry for any method.
            $isInbound = $statusCode -eq 403 -and $errorText -match "RequestDeniedByInboundPolicy|inbound communication policy"
            $isRejected = $statusCode -eq 429 -or $isInbound -or ($statusCode -eq 409 -and $errorText -match "ItemDisplayNameNotAvailableYet")

            if (($isRejected -or ($retryAnyFailure -and ($statusCode -ge 500 -or $isTransport))) -and $attempt -lt $MaxRetries) {
                $retryAfter = [Math]::Min(120, 10 * [Math]::Pow(2, $attempt - 1))
                try {
                    $hint = $_.Exception.Response.Headers.RetryAfter.Delta
                    if ($hint -and $hint.TotalSeconds -gt 0) { $retryAfter = [Math]::Ceiling($hint.TotalSeconds) }
                } catch {}
                $reason = if ($isTransport) { "Fabric transient network/SSL error" } elseif ($isInbound) { "Fabric inbound policy denied request" } elseif ($statusCode -eq 429) { "Rate limited" } else { "Fabric transient HTTP $statusCode" }
                Write-Host "  $reason. Waiting ${retryAfter}s before retry $($attempt + 1)/$MaxRetries..." -ForegroundColor Yellow
                Start-Sleep -Seconds $retryAfter
                continue
            }
            throw $_
        }
    }
}

function Wait-FabricItem {
    <#
    .SYNOPSIS
        Polls until a Fabric item is visible in the workspace (after a 202 long-running create).
    #>
    param (
        [string]$WorkspaceId,
        [string]$ItemType,
        [string]$ItemName,
        [int]$TimeoutSeconds = 120
    )
    $elapsed = 0
    while ($elapsed -lt $TimeoutSeconds) {
        try {
            $items = Invoke-FabricApi -Endpoint "/workspaces/$WorkspaceId/items?type=$ItemType"
            $found = $items.value | Where-Object { $_.displayName -eq $ItemName } | Select-Object -First 1
            if ($found) { return $found }
        } catch {}
        Start-Sleep -Seconds 5
        $elapsed += 5
        Write-Host "  Waiting for $ItemType '$ItemName'... (${elapsed}s)" -ForegroundColor Gray
    }
    throw "Timed out waiting for $ItemType '$ItemName' after ${TimeoutSeconds}s"
}

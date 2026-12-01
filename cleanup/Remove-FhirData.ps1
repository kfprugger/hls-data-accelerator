# Remove-FhirData.ps1
# Purges all data from the FHIR server using $bulk-delete without destroying infrastructure.
# Useful when you want to re-run the loader with fresh data but keep the FHIR service.
#
# Usage:
#   .\cleanup\Remove-FhirData.ps1 -FhirUrl "https://hdws...-fhir....fhir.azurehealthcareapis.com"
#   .\cleanup\Remove-FhirData.ps1 -ResourceGroupName "rg-medtech-sys-identity"
#   .\cleanup\Remove-FhirData.ps1 -ResourceGroupName "rg-medtech-sys-identity" -ResourceType "Location"
#   .\cleanup\Remove-FhirData.ps1 -ResourceGroupName "rg-medtech-sys-identity" -SubscriptionId "<sub-id>" -Wait

param(
    [string]$FhirUrl = "",
    [string]$ResourceGroupName = "",
    [string]$SubscriptionId = "",            # Default: current az account
    [string]$ResourceType = "",              # Optional: delete only this resource type
    [switch]$Force,                          # Skip confirmation prompt
    [switch]$Wait,                           # Poll until deletion completes
    [int]$PollIntervalSeconds = 10,          # Polling interval when -Wait
    [int]$TimeoutMinutes = 60                # Fail if -Wait polling exceeds this
)

$ErrorActionPreference = "Stop"

Write-Host ""
Write-Host "+============================================================+" -ForegroundColor Red
Write-Host "|            FHIR DATA CLEANUP                               |" -ForegroundColor Red
Write-Host "+============================================================+" -ForegroundColor Red
Write-Host ""

# ── Resolve subscription ──
if (-not $SubscriptionId) {
    $SubscriptionId = az account show --query id -o tsv
    if ($LASTEXITCODE -ne 0 -or -not $SubscriptionId) {
        Write-Host "ERROR: Could not read the current az subscription. Run 'az login' or pass -SubscriptionId." -ForegroundColor Red
        exit 1
    }
}
Write-Host "Subscription: $SubscriptionId" -ForegroundColor Cyan

# ── Resolve FHIR URL ──
if (-not $FhirUrl -and $ResourceGroupName) {
    Write-Host "Discovering FHIR URL from resource group '$ResourceGroupName'..." -ForegroundColor Cyan
    $fhirJson = az resource list --subscription $SubscriptionId --resource-group $ResourceGroupName `
        --resource-type "Microsoft.HealthcareApis/workspaces/fhirservices" --query "[].name" -o json
    if ($LASTEXITCODE -ne 0) {
        Write-Host "ERROR: Could not list FHIR services in '$ResourceGroupName' (subscription $SubscriptionId)" -ForegroundColor Red
        exit 1
    }
    $fhirServices = @($fhirJson | ConvertFrom-Json)
    if ($fhirServices.Count -ne 1) {
        Write-Host "ERROR: Expected exactly 1 FHIR service in '$ResourceGroupName' (subscription $SubscriptionId), found $($fhirServices.Count): $($fhirServices -join ', ')" -ForegroundColor Red
        Write-Host "       Pass -FhirUrl to choose the server explicitly." -ForegroundColor Red
        exit 1
    }
    # fhirService name is "workspaceName/serviceName"; the workspace comes from the same resource
    $hdsWorkspace, $serviceName = $fhirServices[0].Split("/")
    $FhirUrl = "https://$hdsWorkspace-$serviceName.fhir.azurehealthcareapis.com"
    Write-Host "  Resolved: $FhirUrl" -ForegroundColor Cyan
} elseif (-not $FhirUrl) {
    Write-Host "ERROR: Provide either -FhirUrl or -ResourceGroupName" -ForegroundColor Red
    exit 1
}

# ── Get token ──
$token = az account get-access-token --subscription $SubscriptionId --resource $FhirUrl --query accessToken -o tsv
if (-not $token) {
    Write-Host "ERROR: Failed to get access token for $FhirUrl" -ForegroundColor Red
    exit 1
}

$headers = @{
    Authorization  = "Bearer $token"
    Accept         = "application/fhir+json"
    Prefer         = "respond-async"
}

# ── Show current counts ──
Write-Host ""
Write-Host "Current resource counts:" -ForegroundColor Yellow
$readHeaders = @{ Authorization = "Bearer $token"; Accept = "application/fhir+json" }
$types = @('Patient','Organization','Practitioner','Location','Encounter','Condition','Observation','Device','Basic','ImagingStudy')
foreach ($rt in $types) {
    try {
        $count = (Invoke-RestMethod -Uri "$FhirUrl/$rt`?_summary=count" -Headers $readHeaders).total
        Write-Host "  $($rt.PadRight(20)) $count" -ForegroundColor $(if ($count -gt 0) { "Cyan" } else { "DarkGray" })
    } catch {
        Write-Host "  $($rt.PadRight(20)) (error)" -ForegroundColor DarkGray
    }
}
Write-Host ""

# ── Build delete URL ──
if ($ResourceType) {
    $deleteUrl = "$FhirUrl/$ResourceType/`$bulk-delete"
    $scope = "all $ResourceType resources"
} else {
    $deleteUrl = "$FhirUrl/`$bulk-delete"
    $scope = "ALL resources"
}

# ── Confirmation ──
if (-not $Force) {
    $confirm = Read-Host "Delete $scope from FHIR server? (yes/no)"
    if ($confirm -ne "yes") {
        Write-Host "Aborted." -ForegroundColor Yellow
        exit 0
    }
}

# ── Execute bulk delete ──
Write-Host ""
Write-Host "Initiating bulk delete of $scope..." -ForegroundColor Yellow

$response = Invoke-WebRequest -Uri $deleteUrl -Method DELETE -Headers $headers
$statusCode = $response.StatusCode

if ($statusCode -eq 202) {
    $pollingUrl = $response.Headers['Content-Location']
    if ($pollingUrl -is [array]) { $pollingUrl = $pollingUrl[0] }
    Write-Host "  Accepted (202). Deletion in progress." -ForegroundColor Green
    
    if ($pollingUrl) {
        Write-Host "  Polling URL: $pollingUrl" -ForegroundColor DarkGray
        
        if ($Wait) {
            Write-Host ""
            Write-Host "Waiting for completion..." -ForegroundColor Cyan
            $pollHeaders = @{ Authorization = "Bearer $token" }
            
            $deadline = (Get-Date).AddMinutes($TimeoutMinutes)
            # On pwsh 7.4+ -TimeoutSec stops counting once headers arrive; -OperationTimeoutSeconds also bounds the body.
            $bodyTimeout = (Get-Command Invoke-WebRequest).Parameters.ContainsKey('OperationTimeoutSeconds')

            while ($true) {
                # Neither the sleep nor the poll request may run past the deadline.
                $remaining = ($deadline - (Get-Date)).TotalSeconds
                Start-Sleep -Seconds ([math]::Max(0, [math]::Min($PollIntervalSeconds, $remaining)))
                # Invoke-WebRequest reads -TimeoutSec 0 as no limit, so stop once less than a second is left.
                $remaining = [int][math]::Floor(($deadline - (Get-Date)).TotalSeconds)
                if ($remaining -lt 1) {
                    Write-Host "ERROR: Bulk delete did not finish within $TimeoutMinutes minutes. Poll manually: $pollingUrl" -ForegroundColor Red
                    exit 1
                }
                try {
                    $timeouts = @{ TimeoutSec = $remaining }
                    if ($bodyTimeout) { $timeouts.OperationTimeoutSeconds = $remaining }
                    $pollResponse = Invoke-WebRequest -Uri $pollingUrl -Headers $pollHeaders @timeouts
                    $pollStatus = [int]$pollResponse.StatusCode
                    $pollBody = $pollResponse.Content
                } catch {
                    $pollStatus = $_.Exception.Response.StatusCode.value__
                    $pollBody = if ($_.ErrorDetails.Message) { $_.ErrorDetails.Message } else { $_.Exception.Message }
                }
                if ($pollStatus -eq 200) {
                    Write-Host "  Bulk delete completed." -ForegroundColor Green
                    break
                }
                if ($pollStatus -eq 202) {
                    Write-Host "  Still deleting..." -ForegroundColor DarkGray
                    continue
                }
                Write-Host "ERROR: Bulk delete poll returned status '$pollStatus'" -ForegroundColor Red
                Write-Host "  $pollBody" -ForegroundColor Red
                exit 1
            }
        } else {
            Write-Host ""
            Write-Host "Run with -Wait to block until completion, or poll manually:" -ForegroundColor DarkGray
            Write-Host "  Invoke-RestMethod -Uri `"$pollingUrl`" -Headers @{Authorization=`"Bearer `$token`"}" -ForegroundColor DarkGray
        }
    } elseif ($Wait) {
        Write-Host "ERROR: 202 response had no Content-Location polling URL; cannot confirm completion." -ForegroundColor Red
        exit 1
    }
} else {
    Write-Host "ERROR: Bulk delete returned unexpected status $statusCode (expected 202)" -ForegroundColor Red
    Write-Host "  $($response.Content)" -ForegroundColor Red
    exit 1
}

Write-Host ""
Write-Host "Done." -ForegroundColor Green

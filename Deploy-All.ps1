# Deploy-All.ps1
# End-to-end orchestrator for the Masimo Medical Device + Fabric RTI pipeline.
#
# Sequence:
#   ── Phase 1: Data Fabric Foundation ──
#   Step 1   — Fabric workspace + identity
#   Step 1b  — Base Azure infrastructure (Event Hub, ACR, emulator container)
#   Step 2   — FHIR Service + Synthea patient generation + FHIR data load
#   Step 2b  — DICOM loader: TCIA download, re-tag, ADLS upload, ImagingStudy linkage
#   ── Phase 2: Active Patient Telemetry ──
#   Step 3   — Fabric RTI ingest (Eventhouse, KQL, Eventstream, FHIR $export)
#   Step 4   — Microsoft HDS/DTT v1.4.0 source deployment
#   Step 5   — Fabric RTI enrichment (Bronze shortcut, KQL shortcuts, enriched alerts)
#   ── Phase 3: HDS Bridge + Row Gates ──
#   Step 5b  — DICOM shortcut + HDS pipelines (clinical, imaging, OMOP, optional CMA) + row gates
#   ── Phase 4: Semantic Intelligence & UX ──
#   Step 7   — Cohorting Agent + DICOM Viewer + Imaging Report
#              (requires Gold OMOP pipeline to have completed)
#   Step 8   — Ontology (DeviceAssociation table + ClinicalDeviceOntology + agent binding)
#   Step 8d  — Ontology-aware Data Agents (Patient 360 + Clinical Triage)
#   ── Phase 5: Bedside Alerting & Action ──
#   Step 9   — Data Activator (ClinicalAlertActivator Reflex + email rule)
#   ── Phase 6: Population Health & Quality ──
#   CMS Quality & Claims analytics, Star Ratings, HCC, PDC, readmission, cost/utilization
#   ── Phase 7: Payer RTI & Ops ──
#   Claim stream, payer scoring, activator, operations agents, graph agent
#
# Usage:
#   .\Deploy-All.ps1                                                  # Full pipeline (all phases)
#   .\Deploy-All.ps1 -ResourceGroupName "my-rg" -PatientCount 100     # Custom RG and patient count
#   .\Deploy-All.ps1 -SkipBaseInfra                                   # Skip emulator infra (already deployed)
#   .\Deploy-All.ps1 -SkipFhir                                        # Skip FHIR + Synthea (already loaded)
#   .\Deploy-All.ps1 -Phase2                                          # Run Phase 2 only after HDS source deployment
#   .\Deploy-All.ps1 -Phase3                                          # Run Phase 3 only (imaging toolkit)
#   .\Deploy-All.ps1 -Phase4 -AlertEmail "nurse@hospital.com"          # Run Phase 4 only (ontology + activator)
#   .\Deploy-All.ps1 -RebuildContainers                                # Force ACR image rebuilds
#   .\Deploy-All.ps1 -Teardown -FabricWorkspaceName "my-workspace" -ResourceGroupName "my-rg" -Location eastus -ExpectedSubscriptionId "<subscription-id>"
#     Teardown previews then deletes without prompting, including owned front ends. Use
#     Teardown-All.ps1 -Plan for read-only discovery and -ExpectedTenantId for a tenant guard.

param (
    # ── Azure ──
    [string]$ResourceGroupName = "rg-medtech-rti-fhir",
    [Parameter(Mandatory)][string]$Location,
    [string]$AdminSecurityGroup = "sg-msft-hds-dicom-project",

    # ── FHIR / Synthea ──
    [int]$PatientCount = 100,

    # ── Fabric ──
    [Parameter(Mandatory)][string]$FabricWorkspaceName,
    [string]$CapacitySubscriptionId = "",
    [string]$CapacityResourceGroup = "",
    [string]$CapacityName = "",


    # ── Fabric Phase 2 (post-HDS) ──
    [string]$SilverLakehouseId = "",
    [string]$SilverLakehouseName = "",
    
    # ── Data Copying ──
    [string]$SourceResourceGroup = "",

    # ── Step control ──
    [switch]$ScaffoldingOnly,        # Deploy infrastructure and definitions without synthetic data or ingestion runs
    [switch]$SkipBaseInfra,          # Skip deploy.ps1 (emulator infra already exists)
    [switch]$SkipFhir,               # Skip deploy-fhir.ps1 (FHIR data already loaded)
    [switch]$SkipDicom,              # Skip TCIA DICOM download + ADLS/FHIR ImagingStudy load
    [switch]$SkipFabric,             # Skip deploy-fabric-rti.ps1 entirely
    [switch]$ReuseFabricRti,         # Reuse existing Eventhouse/Eventstream without disabling downstream Fabric phases
    [switch]$Phase2,             # Run only Fabric Phase 2
    [switch]$Phase3,             # Run only Phase 3 (Cohorting Agent + DICOM Viewer)
    [switch]$Phase4,             # Run only Phase 4 (Ontology + Agent binding)
    [switch]$Phase5,             # Run only Phase 5 (CMS Quality & Claims)
    [switch]$Phase7,                 # Run only Phase 7 (Payer RTI & Ops)
    [switch]$SkipPhase7,             # Skip Payer RTI & Ops entirely
    [switch]$SkipPayerRti,           # Skip claim-stream, payer KQL, claim emulator, Eventstream extension
    [switch]$SkipPayerActivator,     # Skip PayerOpsActivator Reflex
    [switch]$SkipOpsAgent,           # Skip HealthcareOpsAgent + Payer Ops Triage
    [switch]$SkipGraphAgent,         # Skip Healthcare Graph Agent shell/manual instructions
    [switch]$RebuildContainers,      # Force container image rebuilds
    [switch]$ReusePatients,          # Reuse existing patients — skip Synthea/Loader, keep emulator
    [switch]$ReseedData,            # Authoritatively replace FHIR data with a freshly loaded patient set
    [switch]$UseCachedSynthea,       # Generate the canonical 100-patient fixture locally
    [hashtable]$Tags = @{},            # Resource tags (e.g. @{SecurityControl='Ignore'})
    [Parameter(Mandatory)][ValidateNotNullOrEmpty()][guid]$ExpectedTenantId,
    [Parameter(Mandatory)][ValidateNotNullOrEmpty()][guid]$ExpectedSubscriptionId,
    [switch]$SkipFhirExport,         # Skip FHIR $export step in Fabric Phase 1
    [switch]$SnapshotFhirExportForDatabricks, # Preserve export before HDS moves source blobs

    # ── Granular component skips ──
    [switch]$SkipSynthea,            # Skip Synthea patient generation (implies SkipDeviceAssoc)
    [switch]$SkipDeviceAssoc,        # Skip Device resource creation / association
    [switch]$SkipRtiPhase2,          # Skip RTI Phase 2 (KQL shortcuts + enriched alerts)
    [switch]$SkipHdsPipelines,       # Skip DICOM shortcut + HDS pipeline triggers
    [switch]$SkipHdsSource,          # Skip Microsoft HDS source deployment but still run HDS pipelines
    [switch]$SkipDataAgents,         # Skip Patient 360 + Clinical Triage agents
    [switch]$SkipImaging,            # Skip Imaging Toolkit (Cohorting Agent, DICOM Viewer, PBI)
    [switch]$SkipOntology,           # Skip ClinicalDeviceOntology + agent binding
    [switch]$ReplaceOntology,        # Delete/recreate ClinicalDeviceOntology instead of preserving existing item
    [switch]$SkipActivator,          # Skip Data Activator (Reflex + email rule)
    [switch]$SkipQualityMeasures,    # Skip Population Health & Quality Dashboard (claims, measures, risk, utilization, report)
    [switch]$RequireBronzeClinicalFhir, # Require Bronze ClinicalFhir rows after synthesized clinical pipeline runs
    [switch]$RequireBronzeImagingDicom, # Require Bronze ImagingDicom rows after synthesized imaging pipeline runs
    [switch]$RunEval,                   # After deploy, run eval/deployment_eval_harness.py (reports/agents/RTI validation)

    # ── Phase 3 (FabricDicomCohortingToolkit) ──
    [string]$DicomToolkitPath = "",
    [string]$DicomViewerResourceGroup = "rg-hds-dicom-viewer",

    # ── Phase 4 (Activator) ──
    [string]$AlertEmail = "",               # Email for clinical alert notifications (e.g. joey@brakeat.com)
    [string]$AlertTierThreshold = "URGENT", # Minimum tier to send email: WARNING, URGENT, or CRITICAL
    [int]$AlertCooldownMinutes = 15,         # Suppress duplicate alerts per device within this window
    [string]$PayerOpsEmail = "",    # Email for payer operations alerts; falls back to -AlertEmail only when empty
    [int]$ClaimEventRatePerMinute = 60,

    # ── SPN Credentials ──
    [string]$SpnClientId = "",
    [string]$SpnClientSecret = "",
    [string]$SpnTenantId = "",
    # ── Workspace Private Link (WSPL) ──
    [switch]$EnableWspl,
    [ValidateSet("Allow", "Deny")][string]$WsplInboundPolicy = "Deny",
    [switch]$ApplyWsplDenyImmediately,
    [switch]$DeferWsplCommunicationPolicy,
    [string]$WsplVnetId = "",
    [string]$WsplPeSubnetId = "",
    [string]$WsplAcaSubnetId = "",
    [string]$WsplPrivateDnsZoneId = "",
    [string]$WsplVnetAddressPrefix = "10.240.0.0/16",
    [string]$WsplPeSubnetCidr = "10.240.1.0/24",
    [string]$WsplAcaSubnetCidr = "10.240.2.0/23",
    [string]$WsplCardioAcaSubnetCidr = "",


    # ── JSON Logging ──
    [switch]$JsonLogs,

    # ── Cleanup ──
    [switch]$Teardown                # Shared full teardown, pinned to ExpectedSubscriptionId or the Az context subscription
)

$ErrorActionPreference = "Stop"
# Bound individual REST calls so a transient DNS/network outage cannot leave the
# local orchestrator alive indefinitely with only quiet-heartbeat messages.
$global:PSDefaultParameterValues["Invoke-WebRequest:TimeoutSec"] = 120
$global:PSDefaultParameterValues["Invoke-RestMethod:TimeoutSec"] = 120
if ($ReusePatients -and $ReseedData) {
    throw "-ReusePatients and -ReseedData are mutually exclusive."
}
if ($UseCachedSynthea -and $PatientCount -ne 100) {
    Write-Host "  [MODE] Cached canonical fixture fixes PatientCount at 100." -ForegroundColor Cyan
    $PatientCount = 100
}
# Direct PowerShell runs must enforce the same Azure Policy exemption as the orchestrator.
$normalizedTags = @{}
foreach ($entry in $Tags.GetEnumerator()) { $normalizedTags[$entry.Key] = $entry.Value }
$normalizedTags["SecurityControl"] = "Ignore"
$Tags = $normalizedTags
$requestedSummaryTitle = if ($Phase7) { "PHASE 7 DEPLOYMENT SUMMARY" } elseif ($Phase5) { "PHASE 5 DEPLOYMENT SUMMARY" } elseif ($Phase4) { "PHASE 4 DEPLOYMENT SUMMARY" } elseif ($Phase3) { "PHASE 3 DEPLOYMENT SUMMARY" } elseif ($Phase2) { "PHASE 2 DEPLOYMENT SUMMARY" } else { "FULL DEPLOYMENT SUMMARY" }
$requestedSummaryPhase = if ($Phase7) { "Phase7" } elseif ($Phase5) { "Phase5" } elseif ($Phase4) { "Phase4" } elseif ($Phase3) { "Phase3" } elseif ($Phase2) { "Phase2" } else { "Phase1+2+3+4+5+6+7" }

# Prevent interactive `az` extension-install prompts from hanging the orchestrator.
# The orchestrator launches pwsh with -NonInteractive; any extension prompt would hang forever.
# See #fix-2.
$null = az config set extension.use_dynamic_install=yes_without_prompt --only-show-errors 2>$null

# When Az PowerShell is not separately logged in (single-auth Azure CLI mode),
# provide a process-scoped Get-AzAccessToken shim that falls back to `az account get-access-token`
# so external scripts (e.g., FabricDicomCohortingToolkit) work seamlessly without Connect-AzAccount.
$global:HlsExpectedSubscriptionId = $ExpectedSubscriptionId
function global:Get-AzAccessToken {
    [CmdletBinding()]
    param(
        [string]$ResourceUrl,
        [string]$ResourceTypeName,
        [string]$TenantId
    )
    try {
        $cmd = Microsoft.PowerShell.Core\Get-Command -Name Get-AzAccessToken -CommandType Cmdlet -Module Az.Accounts -ErrorAction Stop | Select-Object -First 1
        $resObj = & $cmd @PSBoundParameters -ErrorAction Stop
        if ($null -eq $resObj -or $null -eq $resObj.Token) { throw "Get-AzAccessToken returned null token." }
        return $resObj
    } catch {
        $res = if (-not [string]::IsNullOrWhiteSpace($ResourceUrl)) {
            $ResourceUrl
        } else {
            switch ($ResourceTypeName) {
                'Arm'               { 'https://management.azure.com' }
                'ResourceManager'   { 'https://management.azure.com' }
                'Storage'           { 'https://storage.azure.com' }
                'DataLake'          { 'https://datalake.azure.net' }
                'KeyVault'          { 'https://vault.azure.net' }
                'MSGraph'           { 'https://graph.microsoft.com' }
                'AadGraph'          { 'https://graph.windows.net' }
                'OperationalInsights' { 'https://api.loganalytics.io' }
                'OssRdbms'          { 'https://ossrdbms-aad.database.windows.net' }
                'Synapse'           { 'https://dev.azuresynapse.net' }
                'Batch'             { 'https://batch.core.windows.net' }
                'Media'             { 'https://rest.media.azure.net' }
                default {
                    if (-not [string]::IsNullOrWhiteSpace($ResourceTypeName)) {
                        throw "Unsupported ResourceTypeName '$ResourceTypeName' for Azure CLI token fallback."
                    }
                    'https://management.azure.com'
                }
            }
        }
        $expectedSubVar = Get-Variable -Name HlsExpectedSubscriptionId -Scope Global -ErrorAction SilentlyContinue
        $subId = if ($expectedSubVar -and $expectedSubVar.Value) { [string]$expectedSubVar.Value } else { '' }
        $subArgs = if (-not [string]::IsNullOrWhiteSpace($subId)) { @("--subscription", $subId) } else { @() }
        $tenantArgs = if (-not [string]::IsNullOrWhiteSpace($TenantId)) { @("--tenant", $TenantId) } else { @() }
        $global:LASTEXITCODE = 0
        $cliRaw = az account get-access-token --resource $res @subArgs @tenantArgs -o json 2>$null
        if ($global:LASTEXITCODE -ne 0 -or -not $cliRaw) { throw }
        $cliObj = $cliRaw | ConvertFrom-Json
        if (-not $cliObj -or -not $cliObj.accessToken) { throw }
        $expOn = [DateTimeOffset]::UtcNow.AddMinutes(50)
        try {
            if ($cliObj.PSObject.Properties['expires_on'] -and $cliObj.expires_on) {
                $expOn = [DateTimeOffset]::FromUnixTimeSeconds([int64]$cliObj.expires_on)
            } elseif ($cliObj.PSObject.Properties['expiresOn'] -and $cliObj.expiresOn) {
                $expOn = [DateTimeOffset]::Parse([string]$cliObj.expiresOn)
            }
        } catch {}
        return [PSCustomObject]@{
            Token     = $cliObj.accessToken
            ExpiresOn = $expOn
            TenantId  = $cliObj.tenant
            Type      = "Bearer"
        }
    }
}

$script:AccessTokenCache = @{}
function Get-CachedAccessToken {
    param([Parameter(Mandatory)][string]$ResourceUrl)
    $key = $ResourceUrl.ToLowerInvariant()
    $cached = $script:AccessTokenCache[$key]
    if ($cached -and $cached.ExpiresOn -gt (Get-Date).AddMinutes(5)) { return $cached.Token }
    $tokenObj = Get-AzAccessToken -ResourceUrl $ResourceUrl -ErrorAction Stop
    $token = $tokenObj.Token
    if ($token -is [System.Security.SecureString]) {
        $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($token)
        try { $token = [System.Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
        finally { [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
    }
    $script:AccessTokenCache[$key] = @{ Token = $token; ExpiresOn = $tokenObj.ExpiresOn }
    return $token
}

function Test-FabricPaidFsku {
    param([AllowNull()][string]$Sku)
    if ([string]::IsNullOrWhiteSpace($Sku)) { return $false }
    $normalized = $Sku.ToUpperInvariant()
    return $normalized.StartsWith("F") -and -not $normalized.StartsWith("FT") -and $normalized -ne "PP3"
}

function Resolve-SelectedFabricCapacity {
    param(
        [Parameter(Mandatory)]$Capacities,
        [Parameter(Mandatory)][string]$Name
    )

    $matches = @($Capacities.value | Where-Object { $_.displayName -eq $Name -or $_.name -eq $Name })
    if ($matches.Count -eq 0) {
        throw "Selected Fabric capacity '$Name' was not returned by Fabric. Refresh the UI capacity list and try again."
    }

    $activePaidMatches = @($matches | Where-Object { $_.state -eq "Active" -and (Test-FabricPaidFsku -Sku $_.sku) })
    if ($activePaidMatches.Count -eq 0) {
        $seen = ($matches | ForEach-Object { "$($_.displayName) [$($_.sku), $($_.state)]" }) -join ", "
        throw "Selected Fabric capacity '$Name' is not an active paid F-SKU. Seen: $seen"
    }

    if ($activePaidMatches.Count -gt 1) {
        Write-Host "  ⚠ Multiple active paid Fabric capacities named '$Name' were returned by Fabric; using the first match." -ForegroundColor Yellow
    }

    return $activePaidMatches | Select-Object -First 1
}

# Validate conditionally-required parameters
if (-not $Teardown -and -not $Phase2 -and -not $Phase3 -and -not $Phase4 -and -not $Phase5 -and -not $Phase7 -and -not $AdminSecurityGroup) {
    throw "Parameter '-AdminSecurityGroup' is required for deployment. Only -Teardown, -Phase2, -Phase3, -Phase4, -Phase5, and -Phase7 can omit it."
}

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
. (Join-Path $ScriptDir "utilities/python-runtime.ps1")
$deploymentPython = $null
Push-Location $ScriptDir

$DicomToolkitRepoUrl = "https://github.com/kfprugger/FabricDicomCohortingToolkit.git"

function Resolve-DicomToolkitPath {
    param([string]$RequestedPath)
    if (-not [string]::IsNullOrWhiteSpace($RequestedPath)) { return $RequestedPath }
    return Join-Path (Split-Path -Parent $ScriptDir) "FabricDicomCohortingToolkit"
}

function Initialize-ToolkitStateDirectory {
    param([Parameter(Mandatory)][string]$Path)
    if (-not $env:HLS_DATA_DIR) { return }
    $target = Join-Path $env:HLS_DATA_DIR "state-tracking/dicom-viewer"
    $link = Join-Path $Path "dicom-viewer/state-tracking"
    if (Test-Path -LiteralPath $link) {
        $existing = Get-Item -LiteralPath $link -Force
        if ($existing.LinkType -eq 'SymbolicLink' -and $existing.Target -eq $target) { return }
        if (Test-Path -LiteralPath $target) { throw "Move the existing DICOM viewer state from '$link' into '$target' before using HLS_DATA_DIR." }
        New-Item -ItemType Directory -Path (Split-Path -Parent $target) -Force | Out-Null
        Move-Item -LiteralPath $link -Destination $target
    } else {
        New-Item -ItemType Directory -Path $target -Force | Out-Null
    }
    New-Item -ItemType SymbolicLink -Path $link -Target $target | Out-Null
}

function Ensure-DicomToolkitRepo {
    param([Parameter(Mandatory)][string]$Path)

    if (Test-Path (Join-Path $Path "Deploy-DataAgent.ps1")) {
        Initialize-ToolkitStateDirectory -Path $Path
        return @{ Success = $true; Cloned = $false; Message = "DICOM Toolkit found at $Path" }
    }

    $git = Get-Command git -ErrorAction SilentlyContinue
    if (-not $git) {
        return @{ Success = $false; Cloned = $false; Message = "DICOM Toolkit missing at '$Path' and Git is not installed." }
    }

    $parent = Split-Path -Parent $Path
    if (-not (Test-Path $parent)) { New-Item -ItemType Directory -Path $parent -Force | Out-Null }

    if (Test-Path $Path) {
        $hasContent = @(Get-ChildItem -LiteralPath $Path -Force -ErrorAction SilentlyContinue).Count -gt 0
        if ($hasContent) {
            return @{ Success = $false; Cloned = $false; Message = "DICOM Toolkit path '$Path' exists but does not contain Deploy-DataAgent.ps1. Set -DicomToolkitPath or move/remove the incomplete directory." }
        }
    }

    Write-Host "  → DICOM Toolkit missing; cloning $DicomToolkitRepoUrl to $Path" -ForegroundColor Yellow
    git clone $DicomToolkitRepoUrl $Path
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path (Join-Path $Path "Deploy-DataAgent.ps1"))) {
        return @{ Success = $false; Cloned = $false; Message = "Failed to clone DICOM Toolkit from $DicomToolkitRepoUrl to '$Path'." }
    }

    Initialize-ToolkitStateDirectory -Path $Path
    return @{ Success = $true; Cloned = $true; Message = "DICOM Toolkit cloned to $Path" }
}

$DicomToolkitPath = Resolve-DicomToolkitPath -RequestedPath $DicomToolkitPath
if ($DicomToolkitPath) {
    Write-Host "  [PATH] DICOM Toolkit path: $DicomToolkitPath" -ForegroundColor DarkGray
}

# ── Granular flag reconciliation ──────────────────────────────────────
if ($ScaffoldingOnly) {
    Write-Host "  [MODE] Scaffolding-only: deploy resources and definitions without generating or ingesting data." -ForegroundColor Cyan
    $ReusePatients = $false
    $ReseedData = $false
    $UseCachedSynthea = $false
    $SkipSynthea = $true
    $SkipDeviceAssoc = $true
    $SkipDicom = $true
    $SkipFhirExport = $true
    $SkipRtiPhase2 = $true
    $SkipHdsSource = $false
    $SkipHdsPipelines = $true
    $SkipDataAgents = $true
    $SkipImaging = $true
    $SkipOntology = $true
    $SkipActivator = $true
    $SkipQualityMeasures = $true
    $SkipPayerActivator = $true
}
# Fine-grained skip flags from the Orchestrator UI are translated into
# the coarser switches consumed by the existing step logic.
# SkipSynthea implies the FHIR loader has nothing new to load; however
# the FHIR *service* infra still deploys so HDS / $export keep working.
if ($SkipFhir -and -not $SkipDicom) {
    Write-Host "  [VALIDATION] -SkipFhir implies -SkipDicom because the DICOM loader requires a FHIR Service endpoint." -ForegroundColor Yellow
    $SkipDicom = $true
}
if ($SkipSynthea -and -not $ScaffoldingOnly) { $ReusePatients = $true }
if ($ReseedData) {
    Write-Host "  [MODE] Data reseed: regenerate patients, replace FHIR resources, recreate device associations, and refresh export." -ForegroundColor Cyan
    $ReusePatients = $false
    $SkipFhir = $false
    $SkipSynthea = $false
    $SkipDeviceAssoc = $false
    $SkipFhirExport = $false
    $SkipHdsPipelines = $false
}
if ($Phase4 -or $Phase5) { $SkipPhase7 = $true }
if ($SkipFabric) {
    $SkipRtiPhase2 = $true
    $SkipActivator = $true
    $SkipPhase7 = $true
    $SkipPayerRti = $true
    $SkipPayerActivator = $true
    $SkipOpsAgent = $true
    $SkipGraphAgent = $true
}
if ($SkipPhase7) {
    $SkipPayerRti = $true
    $SkipPayerActivator = $true
    $SkipOpsAgent = $true
    $SkipGraphAgent = $true
}
if ([string]::IsNullOrWhiteSpace($PayerOpsEmail) -and -not [string]::IsNullOrWhiteSpace($AlertEmail)) { $PayerOpsEmail = $AlertEmail }
if ([string]::IsNullOrWhiteSpace($PayerOpsEmail)) { $SkipPayerActivator = $true }
# Additional granular skips are checked inline at each step entry point.
# The skip variables are available as $SkipRtiPhase2, $SkipHdsPipelines,
# $SkipDataAgents, $SkipImaging, $SkipOntology, $SkipActivator,
# $SkipDeviceAssoc.

# ============================================================================
# PREFLIGHT PREREQUISITE CHECKS
# ============================================================================

function Test-Prerequisites {
    <#
    .SYNOPSIS
        Validates all deployment prerequisites before starting.
        Exits with actionable error messages if any check fails.
    #>
    Write-Host ""
    Write-Host "+============================================================+" -ForegroundColor Cyan
    Write-Host "|              PREFLIGHT PREREQUISITE CHECKS                 |" -ForegroundColor Cyan
    Write-Host "+============================================================+" -ForegroundColor Cyan
    Write-Host ""

    $failures = @()
    $warnings = @()

    # 1. PowerShell version (7+)
    if ($PSVersionTable.PSVersion.Major -ge 7) {
        Write-Host "  ✓ PowerShell $($PSVersionTable.PSVersion)" -ForegroundColor Green
    } else {
        $failures += "PowerShell 7+ required (current: $($PSVersionTable.PSVersion)). Install from https://aka.ms/powershell"
        Write-Host "  ✗ PowerShell $($PSVersionTable.PSVersion) — version 7+ required" -ForegroundColor Red
    }

    # 2. Az PowerShell module
    $azModule = Get-Module -ListAvailable -Name Az.Accounts | Select-Object -First 1
    if ($azModule) {
        Write-Host "  ✓ Az module $($azModule.Version)" -ForegroundColor Green
    } else {
        $failures += "Az PowerShell module not found. Run: Install-Module Az -Scope CurrentUser"
        Write-Host "  ✗ Az module not installed" -ForegroundColor Red
    }

    # 3. Azure CLI
    try {
        $azVer = az version --output json 2>$null | ConvertFrom-Json
        $cliVer = $azVer.'azure-cli'
        if ($cliVer -match '(\d+)\.(\d+)\.(\d+)') {
            $major = [int]$Matches[1]
            $minor = [int]$Matches[2]
            if ($major -lt 2 -or ($major -eq 2 -and $minor -lt 50)) {
                $failures += "Azure CLI version $cliVer is too old. Version 2.50.0 or higher is required."
                Write-Host "  ✗ Azure CLI $cliVer — version 2.50.0+ required" -ForegroundColor Red
            } else {
                Write-Host "  ✓ Azure CLI $cliVer" -ForegroundColor Green
            }
        } else {
            $warnings += "Azure CLI version check inconclusive ($cliVer)."
            Write-Host "  ⚠ Azure CLI version unrecognized" -ForegroundColor Yellow
        }
    } catch {
        $failures += "Azure CLI not found. Install from https://aka.ms/installazurecli"
        Write-Host "  ✗ Azure CLI not installed" -ForegroundColor Red
    }

    # 4. Bicep
    try {
        $bicepOutput = (az bicep version 2>$null) -join ' '
        if ($bicepOutput -match '(\d+)\.(\d+)\.(\d+)') {
            $bMajor = [int]$Matches[1]
            $bMinor = [int]$Matches[2]
            if ($bMajor -eq 0 -and $bMinor -lt 20) {
                $failures += "Bicep CLI version $($Matches[1]).$($Matches[2]).$($Matches[3]) is too old. Version 0.20.0 or higher is required."
                Write-Host "  ✗ Bicep $($Matches[1]).$($Matches[2]).$($Matches[3]) — version 0.20.0+ required" -ForegroundColor Red
            } else {
                Write-Host "  ✓ Bicep $($Matches[1]).$($Matches[2]).$($Matches[3])" -ForegroundColor Green
            }
        } else {
            $warnings += "Bicep version check inconclusive. Run: az bicep install"
            Write-Host "  ⚠ Bicep version unknown" -ForegroundColor Yellow
        }
    } catch {
        $failures += "Bicep not installed. Run: az bicep install"
        Write-Host "  ✗ Bicep not installed" -ForegroundColor Red
    }

    # 5. Azure login
    try {
        $account = az account show --output json 2>$null | ConvertFrom-Json
        if ($account.id) {
            Write-Host "  ✓ Azure login: $($account.name) ($($account.id.Substring(0,8))...)" -ForegroundColor Green
        } else {
            $failures += "Not logged in to Azure. Run: az login"
            Write-Host "  ✗ Not logged in to Azure" -ForegroundColor Red
        }
    } catch {
        $failures += "Not logged in to Azure. Run: az login"
        Write-Host "  ✗ Not logged in to Azure" -ForegroundColor Red
    }

    # 6. Use the setup-managed interpreter, never an unrelated PATH default.
    $windowsHost = $env:OS -eq "Windows_NT" -or $PSVersionTable.OS -match "Windows"
    $venvPython = Join-Path $ScriptDir $(if ($windowsHost) { "orchestrator/.venv/Scripts/python.exe" } else { "orchestrator/.venv/bin/python" })
    if (Test-Path $venvPython) {
        $runtime = Get-PythonRuntimeInfo -File $venvPython
        if (Test-SupportedPythonRuntime -Runtime $runtime -Windows $windowsHost) {
            $script:deploymentPython = $runtime.executable
            Write-Host "  ✓ Python $($runtime.version -join '.') ($($runtime.platform)) from orchestrator/.venv" -ForegroundColor Green
        } else {
            $support = if ($windowsHost) { "Python 3.13 x64 (AMD64)" } else { "Python 3.13-3.14" }
            $failures += "orchestrator/.venv requires $support. Run .\setup-prereqs.ps1 to recreate it."
            Write-Host "  ✗ Backend Python venv is incompatible or unreadable" -ForegroundColor Red
        }
    } else {
        $warnings += "orchestrator/.venv is missing (needed for Python diagnostics, evaluation, and HDS source deployment). Run .\setup-prereqs.ps1."
        Write-Host "  ⚠ Setup-managed Python venv not found" -ForegroundColor Yellow
    }

    # 7. Git (needed for Phase 3 — DICOM toolkit)
    try {
        $gitVer = git --version 2>$null
        if ($gitVer -match "(\d+\.\d+\.\d+)") {
            Write-Host "  ✓ Git $($Matches[1])" -ForegroundColor Green
        }
    } catch {
        $warnings += "Git not found (only needed for Phase 3 DICOM toolkit)"
        Write-Host "  ⚠ Git not found (optional)" -ForegroundColor Yellow
    }

    # 8. Admin Security Group exists in Entra ID
    if ($AdminSecurityGroup -and -not $Phase2 -and -not $Phase3 -and -not $Phase4 -and -not $Phase5 -and -not $Phase7) {
        try {
            $grp = az ad group show --group $AdminSecurityGroup --query "id" -o tsv 2>$null
            if ($grp) {
                Write-Host "  ✓ Admin group '$AdminSecurityGroup' found" -ForegroundColor Green
            } else {
                $failures += "Security group '$AdminSecurityGroup' not found in Entra ID"
                Write-Host "  ✗ Security group '$AdminSecurityGroup' not found" -ForegroundColor Red
            }
        } catch {
            $failures += "Security group '$AdminSecurityGroup' not found in Entra ID"
            Write-Host "  ✗ Security group '$AdminSecurityGroup' not found" -ForegroundColor Red
        }
    }

    # 9. Fabric API reachable (tests token acquisition)
    try {
        $fabToken = Get-CachedAccessToken "https://api.fabric.microsoft.com"
        if ($fabToken -is [System.Security.SecureString]) {
            $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($fabToken)
            try { $fabToken = [System.Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
            finally { [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
        }
        $fabHeaders = @{ "Authorization" = "Bearer $fabToken" }
        $caps = Invoke-RestMethod -Uri "https://api.fabric.microsoft.com/v1/capacities" -Headers $fabHeaders

        if (-not [string]::IsNullOrWhiteSpace($CapacityName)) {
            try {
                $cap = Resolve-SelectedFabricCapacity -Capacities $caps -Name $CapacityName
                $scope = if ($CapacitySubscriptionId -or $CapacityResourceGroup) { " [$CapacitySubscriptionId/$CapacityResourceGroup]" } else { "" }
                Write-Host "  ✓ Selected Fabric capacity: $($cap.displayName) (SKU: $($cap.sku), State: $($cap.state))$scope" -ForegroundColor Green
            } catch {
                $failures += $_.Exception.Message
                Write-Host "  ✗ Selected Fabric capacity '$CapacityName' is not usable: $($_.Exception.Message)" -ForegroundColor Red
            }
        } else {
            $allPaidCaps = $caps.value | Where-Object { Test-FabricPaidFsku -Sku $_.sku }

            if ($allPaidCaps.Count -gt 0) {
                $activePaidCaps = $allPaidCaps | Where-Object { $_.state -eq "Active" }
                if ($activePaidCaps.Count -gt 0) {
                    $cap = $activePaidCaps | Select-Object -First 1
                    Write-Host "  ✓ Fabric capacity: $($cap.displayName) (SKU: $($cap.sku))" -ForegroundColor Green
                } else {
                    $cap = $allPaidCaps | Select-Object -First 1
                    $failures += "Fabric capacity '$($cap.displayName)' ($($cap.sku)) is currently paused ($($cap.state)). Please resume it before deploying."
                    Write-Host "  ✗ Fabric capacity: $($cap.displayName) (SKU: $($cap.sku)) — currently paused ($($cap.state))" -ForegroundColor Red
                }
            } else {
                $activeTrialCaps = $caps.value | Where-Object { $_.sku -like "FT*" -and $_.state -eq "Active" }
                if ($activeTrialCaps.Count -gt 0) {
                    $cap = $activeTrialCaps | Select-Object -First 1
                    $failures += "Trial capacity ($($cap.sku)) cannot deploy Healthcare Data Solutions. A paid F-SKU (F2+) is required."
                    Write-Host "  ✗ Fabric capacity: $($cap.displayName) (SKU: $($cap.sku)) — trial not supported" -ForegroundColor Red
                } else {
                    $failures += "No active paid Fabric capacity found. Please create or resume a paid F-SKU (F2+) at https://app.fabric.microsoft.com"
                    Write-Host "  ✗ No active paid Fabric capacity found" -ForegroundColor Red
                }
            }
        }
    } catch {
        $fabricCheckError = $_
        $fabricCheckBody = ""
        try { $fabricCheckBody = $fabricCheckError.ErrorDetails.Message } catch {}

        $workspaceCapacityId = $null
        try {
            $wsResp = Invoke-RestMethod -Uri "https://api.fabric.microsoft.com/v1/workspaces" -Headers $fabHeaders
            $existingWs = $wsResp.value | Where-Object { $_.displayName -eq $FabricWorkspaceName } | Select-Object -First 1
            if ($existingWs) {
                $wsDetail = Invoke-RestMethod -Uri "https://api.fabric.microsoft.com/v1/workspaces/$($existingWs.id)" -Headers $fabHeaders
                $workspaceCapacityId = $wsDetail.capacityId
            }
        } catch {}

        if ($workspaceCapacityId) {
            Write-Host "  ✓ Fabric workspace '$FabricWorkspaceName' already has capacity assigned ($workspaceCapacityId)" -ForegroundColor Green
            if ($fabricCheckBody -match "RequestDeniedByInboundPolicy") {
                Write-Host "    Note: /capacities is blocked by Fabric inbound policy; using workspace capacity state instead." -ForegroundColor DarkGray
            }
        } else {
            if ($fabricCheckBody -match "RequestDeniedByInboundPolicy") {
                $failures += "Fabric API capacities endpoint is blocked by inbound communication policy and workspace '$FabricWorkspaceName' has no visible capacity assignment. Connect from an allowed network/VPN or relax the Fabric policy."
            } else {
                $failures += "Cannot access Fabric API. Ensure Az module login has Fabric permissions."
            }
            Write-Host "  ✗ Fabric API unreachable: $($fabricCheckError.Exception.Message)" -ForegroundColor Red
        }
    }

    # 10. DicomToolkitPath (Phase 3 / imaging toolkit)
    $requiresDicomToolkit = -not $SkipImaging -and ($Phase2 -or $Phase3 -or (-not $Phase4 -and -not $Phase5 -and -not $Phase7))
    if ($requiresDicomToolkit) {
        $toolkit = Ensure-DicomToolkitRepo -Path $DicomToolkitPath
        if ($toolkit.Success) {
            Write-Host "  ✓ $($toolkit.Message)" -ForegroundColor Green
        } else {
            $failures += $toolkit.Message
            Write-Host "  ✗ $($toolkit.Message)" -ForegroundColor Red
        }
    }

    # 11. Azure Health Data Services region availability
    if (-not $SkipFhir) {
        try {
            $ahdsLocations = az provider show --namespace Microsoft.HealthcareApis `
                --query "resourceTypes[?resourceType=='workspaces'].locations[]" -o json 2>$null | ConvertFrom-Json

            if ($ahdsLocations -and $ahdsLocations.Count -gt 0) {
                # ARM returns display names ("East US"); normalise for comparison
                $normalised = $ahdsLocations | ForEach-Object { ($_ -replace '\s','').ToLower() }
                $locationKey = ($Location -replace '\s','').ToLower()

                if ($locationKey -in $normalised) {
                    Write-Host "  ✓ AHDS available in '$Location'" -ForegroundColor Green
                } else {
                    $supported = ($ahdsLocations | Sort-Object) -join ", "
                    $failures += "Azure Health Data Services is NOT available in '$Location'. Supported regions: $supported"
                    Write-Host "  ✗ AHDS not available in '$Location'" -ForegroundColor Red
                    Write-Host "    Supported regions:" -ForegroundColor Yellow
                    $ahdsLocations | Sort-Object | ForEach-Object { Write-Host "      • $_" -ForegroundColor White }
                }
            } else {
                $warnings += "Could not query AHDS region availability from ARM"
                Write-Host "  ⚠ Could not verify AHDS region availability" -ForegroundColor Yellow
            }
        } catch {
            $warnings += "Could not query AHDS region availability: $($_.Exception.Message)"
            Write-Host "  ⚠ Could not verify AHDS region availability" -ForegroundColor Yellow
        }
    }
    # 12. Workspace Private Link (WSPL) prerequisites
    if ($EnableWspl) {
        foreach ($wsplRp in @("Microsoft.Fabric", "Microsoft.Network", "Microsoft.App")) {
            $rpState = az provider show -n $wsplRp --subscription $ExpectedSubscriptionId --query registrationState -o tsv 2>$null
            if ($rpState -eq "Registered") {
                Write-Host "  ✓ WSPL provider registered: $wsplRp" -ForegroundColor Green
            } else {
                $warnings += "Resource provider '$wsplRp' is '$rpState' (auto-registering for WSPL)."
                Write-Host "  ⚠ WSPL provider '$wsplRp' is '$rpState'" -ForegroundColor Yellow
            }
        }
        if ($WsplVnetId) {
            $vnetShow = az network vnet show --ids $WsplVnetId -o json 2>$null
            if ($LASTEXITCODE -ne 0 -or -not $vnetShow) {
                $failures += "WSPL existing VNet '$WsplVnetId' was not found or is not accessible."
                Write-Host "  ✗ WSPL VNet not found: $WsplVnetId" -ForegroundColor Red
            } else {
                Write-Host "  ✓ WSPL existing VNet verified: $WsplVnetId" -ForegroundColor Green
            }
        }
        if ($WsplPeSubnetId) {
            $snetShow = az network vnet subnet show --ids $WsplPeSubnetId -o json 2>$null
            if ($LASTEXITCODE -ne 0 -or -not $snetShow) {
                $failures += "WSPL existing PE subnet '$WsplPeSubnetId' was not found."
                Write-Host "  ✗ WSPL PE subnet not found: $WsplPeSubnetId" -ForegroundColor Red
            } else {
                $snetObj = $snetShow | ConvertFrom-Json
                if ($snetObj.privateEndpointNetworkPolicies -and $snetObj.privateEndpointNetworkPolicies -ne "Disabled") {
                    $warnings += "WSPL PE subnet '$WsplPeSubnetId' has privateEndpointNetworkPolicies='$($snetObj.privateEndpointNetworkPolicies)' (should be 'Disabled')."
                }
                Write-Host "  ✓ WSPL existing PE subnet verified: $WsplPeSubnetId" -ForegroundColor Green
            }
        }
        if ($WsplPrivateDnsZoneId) {
            $dnsShow = az resource show --ids $WsplPrivateDnsZoneId -o json 2>$null
            if ($LASTEXITCODE -ne 0 -or -not $dnsShow) {
                $failures += "WSPL existing Private DNS Zone '$WsplPrivateDnsZoneId' was not found."
                Write-Host "  ✗ WSPL Private DNS Zone not found: $WsplPrivateDnsZoneId" -ForegroundColor Red
            } else {
                Write-Host "  ✓ WSPL existing Private DNS Zone verified: $WsplPrivateDnsZoneId" -ForegroundColor Green
            }
        }
        if ($ApplyWsplDenyImmediately -and $WsplInboundPolicy -eq "Deny") {
            $warnings += "ApplyWsplDenyImmediately is set with WsplInboundPolicy='Deny': this runner must have private VNet + Private DNS connectivity to privatelink.fabric.microsoft.com or Phases 2-7 will fail with HTTP 403 RequestDeniedByInboundPolicy."
        }
    }


    Write-Host ""

    # Report warnings
    if ($warnings.Count -gt 0) {
        Write-Host "  Warnings ($($warnings.Count)):" -ForegroundColor Yellow
        foreach ($w in $warnings) {
            Write-Host "    ⚠ $w" -ForegroundColor Yellow
        }
        Write-Host ""
    }

    # Fail on errors
    if ($failures.Count -gt 0) {
        Write-Host "  PREFLIGHT FAILED — $($failures.Count) issue(s) must be resolved:" -ForegroundColor Red
        Write-Host ""
        foreach ($f in $failures) {
            Write-Host "    ✗ $f" -ForegroundColor Red
        }
        Write-Host ""
        Write-Host "  Fix the above issues and re-run the deployment." -ForegroundColor Red
        Write-Host ""
        Pop-Location
        exit 1
    }

    Write-Host "  All preflight checks passed ✓" -ForegroundColor Green
    Write-Host ""
}

if (-not $Teardown) {
    az account set --subscription $ExpectedSubscriptionId --only-show-errors
    if ($LASTEXITCODE -ne 0) { throw "Azure CLI could not select expected subscription $ExpectedSubscriptionId before preflight." }
    $selectedAccount = az account show --output json | ConvertFrom-Json
    if ($LASTEXITCODE -ne 0 -or $selectedAccount.tenantId -ne $ExpectedTenantId -or $selectedAccount.id -ne $ExpectedSubscriptionId) {
        throw "Azure CLI context does not match the explicitly requested tenant and subscription."
    }
    try {
        $selectedContext = Set-AzContext -TenantId $ExpectedTenantId -SubscriptionId $ExpectedSubscriptionId -ErrorAction SilentlyContinue
        if ($selectedContext -and $selectedContext.Tenant.Id -and $selectedContext.Tenant.Id -ne $ExpectedTenantId) {
            throw "Az PowerShell selected an unexpected tenant."
        }
    } catch { }
    $tandemProviders = @(
        "Microsoft.Resources",
        "Microsoft.KeyVault",
        "Microsoft.ContainerRegistry",
        "Microsoft.EventHub",
        "Microsoft.ContainerInstance",
        "Microsoft.Storage",
        "Microsoft.HealthcareApis",
        "Microsoft.ManagedIdentity",
        "Microsoft.EventGrid"
    )
    if ($SnapshotFhirExportForDatabricks) {
        $tandemProviders += "Microsoft.Databricks"
    }
    if ($EnableWspl) {
        $tandemProviders += @("Microsoft.Fabric", "Microsoft.Network", "Microsoft.App")
    }
    foreach ($rp in $tandemProviders) {
        $rpState = az provider show -n $rp --subscription $ExpectedSubscriptionId --query registrationState -o tsv 2>$null
        if ($rpState -ne "Registered") {
            Write-Host "  ⚠ Resource provider '$rp' is $rpState — starting auto-registration in tandem with deployment..." -ForegroundColor Yellow
            az provider register --namespace $rp --subscription $ExpectedSubscriptionId --only-show-errors | Out-Null
        }
    }
}

# Run preflight checks (skip for teardown)
if (-not $Teardown) {
    Test-Prerequisites

    if (-not $SkipHdsPipelines -and -not $SkipHdsSource) {
        Write-Host "  Validating vendored Microsoft HDS v1.4.0 payload..." -ForegroundColor Cyan
        & "$ScriptDir/hds-source/Deploy-HdsSource.ps1" -FabricWorkspaceName $FabricWorkspaceName -ValidateOnly
        if ($LASTEXITCODE -ne 0) { throw "HDS source payload validation failed with exit code $LASTEXITCODE" }
    }
}

# ============================================================================
# DEPLOYMENT STATE FILE — shared context across phases
# Stored in state-tracking/ subfolder (fallback for standalone runs;
# the orchestrator persists resources to SQLite as primary store).
# ============================================================================

$stateDir = if ($env:HLS_STATE_DIR) { $env:HLS_STATE_DIR } elseif ($env:HLS_DATA_DIR) { Join-Path $env:HLS_DATA_DIR "state-tracking" } else { Join-Path $ScriptDir "state-tracking" }
if (-not (Test-Path $stateDir)) { New-Item -ItemType Directory -Path $stateDir -Force | Out-Null }
$stateFile = Join-Path $stateDir ".deployment-state-$FabricWorkspaceName.json"

function Read-DeploymentState {
    if (Test-Path $stateFile) {
        return Get-Content $stateFile -Raw | ConvertFrom-Json
    }
    return @{ phases = @() }
}

function Write-DeploymentState {
    param([object]$State)
    $State | ConvertTo-Json -Depth 10 | Set-Content $stateFile -Encoding UTF8
}

function Save-PhaseResult {
    param(
        [string]$PhaseName,
        [hashtable]$Resources = @{},
        [array]$Steps = @()
    )
    $state = Read-DeploymentState
    # Convert to hashtable if it's a PSCustomObject (from JSON)
    if ($state -is [PSCustomObject]) {
        $phases = @($state.phases)
    } else {
        $phases = @($state.phases)
    }
    $phaseEntry = @{
        phase     = $PhaseName
        timestamp = (Get-Date -Format "yyyy-MM-ddTHH:mm:ssZ")
        resources = $Resources
        steps     = $Steps
    }
    $phases += $phaseEntry
    Write-DeploymentState @{ phases = $phases }

    # Emit resource markers for orchestrator SQLite capture
    foreach ($k in $Resources.Keys) {
        Write-Host "##ORCH_RESOURCE:$k=$($Resources[$k])"
    }
}

function Get-PhaseResources {
    param([string]$PhaseName)
    $state = Read-DeploymentState
    $phase = $state.phases | Where-Object { $_.phase -eq $PhaseName } | Select-Object -Last 1
    if ($phase) { return $phase.resources }
    return @{}
}

$script:wsplStateFile = Join-Path $stateDir "wspl-state-$FabricWorkspaceName.json"
$script:wsplAcaSubnetId = $WsplAcaSubnetId
if ([string]::IsNullOrWhiteSpace($script:wsplAcaSubnetId)) {
    if (Test-Path $script:wsplStateFile) {
        try {
            $existingWsplState = Get-Content $script:wsplStateFile -Raw | ConvertFrom-Json
            if ($existingWsplState.acaSubnetId) { $script:wsplAcaSubnetId = [string]$existingWsplState.acaSubnetId }
            if ($existingWsplState.workspaceId -and -not $script:fabricWorkspaceId) { $script:fabricWorkspaceId = [string]$existingWsplState.workspaceId }
        } catch {}
    }
    if ([string]::IsNullOrWhiteSpace($script:wsplAcaSubnetId)) {
        try {
            $p1WsplRes = Get-PhaseResources -PhaseName "Phase1_WSPL"
            if ($p1WsplRes -and $p1WsplRes.acaSubnetId) { $script:wsplAcaSubnetId = [string]$p1WsplRes.acaSubnetId }
            if ($p1WsplRes -and $p1WsplRes.workspaceId -and -not $script:fabricWorkspaceId) { $script:fabricWorkspaceId = [string]$p1WsplRes.workspaceId }
        } catch {}
    }
}

function Set-WorkspaceCommunicationPolicy {
    param(
        [Parameter(Mandatory)][string]$WorkspaceId,
        [ValidateSet("Allow", "Deny")][string]$InboundAction = "Deny",
        [int]$MaxRetries = 8
    )
    $policyUri = "https://api.fabric.microsoft.com/v1/workspaces/$WorkspaceId/networking/communicationPolicy"
    $policyBody = @{
        inbound  = @{ publicAccessRules = @{ defaultAction = $InboundAction } }
        outbound = @{ publicAccessRules = @{ defaultAction = "Allow" } }
    } | ConvertTo-Json -Depth 6

    for ($attempt = 1; $attempt -le $MaxRetries; $attempt++) {
        try {
            $tok = Get-CachedAccessToken "https://api.fabric.microsoft.com"
            $hdrs = @{
                "Authorization"     = "Bearer $tok"
                "Content-Type"      = "application/json"
                "x-ms-fabric-skill" = "onelake-catalog-govern-cli"
            }
            Invoke-RestMethod -Method PUT -Uri $policyUri -Headers $hdrs -Body $policyBody -ErrorAction Stop | Out-Null
            Write-Host "  ✓ Workspace communicationPolicy updated: inbound.publicAccessRules.defaultAction = $InboundAction (Outbound = Allow)" -ForegroundColor Green
            Write-Host "    Note: Fabric WSPL communication policy changes can take up to 30 minutes to propagate across all regional gateways." -ForegroundColor DarkGray
            return
        } catch {
            $statusCode = $null
            try { $statusCode = [int]$_.Exception.Response.StatusCode } catch {}
            $errBody = if ($_.ErrorDetails -and $_.ErrorDetails.Message) { $_.ErrorDetails.Message } else { $_.Exception.Message }
            if (($statusCode -eq 403 -and $errBody -match 'RequestDeniedByInboundPolicy|Forbidden') -or $statusCode -in @(429, 500, 502, 503, 504)) {
                if ($attempt -lt $MaxRetries) {
                    $delay = [Math]::Min(120, 10 * [Math]::Pow(2, $attempt - 1))
                    Write-Host "  ⚠ communicationPolicy PUT transient HTTP ${statusCode}; retrying in ${delay}s ($attempt/$MaxRetries)..." -ForegroundColor Yellow
                    Start-Sleep -Seconds $delay
                    continue
                }
            }
            throw "Failed to set workspace communicationPolicy (inbound=$InboundAction) on workspace ${WorkspaceId}: $errBody"
        }
    }
}

function Invoke-WsplDeployment {
    param([Parameter(Mandatory)][string]$WorkspaceId)
    $wsplTemplate = Join-Path $ScriptDir "bicep/wspl.bicep"
    if (-not (Test-Path $wsplTemplate)) {
        throw "WSPL Bicep template not found at $wsplTemplate"
    }
    $wsIdClean = ($WorkspaceId -replace '[^a-zA-Z0-9]', '').ToLowerInvariant()
    $wsShort = if ($wsIdClean.Length -ge 4) { $wsIdClean.Substring(0, 4) } else { "wspl" }
    $wsplPrefixRaw = ($FabricWorkspaceName -replace '[^a-zA-Z0-9-]', '').ToLowerInvariant().Trim('-')
    if ([string]::IsNullOrWhiteSpace($wsplPrefixRaw)) { $wsplPrefixRaw = "hlswspl" }
    if ($wsplPrefixRaw.Length -gt 15) { $wsplPrefixRaw = $wsplPrefixRaw.Substring(0, 15).Trim('-') }
    $wsplPrefixRaw = "$wsplPrefixRaw-$wsShort"
    $effectiveCardioCidr = $WsplCardioAcaSubnetCidr
    if ([string]::IsNullOrWhiteSpace($effectiveCardioCidr)) {
        $effectiveCardioCidr = "10.240.4.0/23"
        if ($WsplVnetAddressPrefix -match '^(\d+\.\d+)\.\d+\.\d+/\d+$') {
            $firstTwo = $Matches[1]
            $candidate1 = "$firstTwo.4.0/23"
            $candidate2 = "$firstTwo.6.0/23"
            $effectiveCardioCidr = if ($WsplAcaSubnetCidr -ne $candidate1 -and $WsplPeSubnetCidr -notlike "$firstTwo.4.*" -and $WsplPeSubnetCidr -notlike "$firstTwo.5.*") { $candidate1 } else { $candidate2 }
        }
    }
    az group create --name $ResourceGroupName --location $Location --subscription $ExpectedSubscriptionId -o none 2>$null
    $wsplParamsFile = New-TemporaryFile
    try {
        @{
            '$schema'      = "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#"
            contentVersion = "1.0.0.0"
            parameters     = @{
                location                 = @{ value = $Location }
                tenantId                 = @{ value = $ExpectedTenantId }
                workspaceId              = @{ value = $WorkspaceId }
                prefix                   = @{ value = $wsplPrefixRaw }
                existingVnetId           = @{ value = $WsplVnetId }
                existingPeSubnetId       = @{ value = $WsplPeSubnetId }
                existingAcaSubnetId      = @{ value = $WsplAcaSubnetId }
                existingPrivateDnsZoneId = @{ value = $WsplPrivateDnsZoneId }
                vnetAddressPrefix        = @{ value = $WsplVnetAddressPrefix }
                peSubnetCidr             = @{ value = $WsplPeSubnetCidr }
                acaSubnetCidr            = @{ value = $WsplAcaSubnetCidr }
                cardioAcaSubnetCidr      = @{ value = $effectiveCardioCidr }
                tags                     = @{ value = $Tags }
            }
        } | ConvertTo-Json -Depth 10 | Set-Content -Path $wsplParamsFile -Encoding UTF8

        Write-Host "  Deploying WSPL Bicep template (bicep/wspl.bicep) to '$ResourceGroupName'..." -ForegroundColor White
        $wsplOutRaw = az deployment group create `
            --resource-group $ResourceGroupName `
            --subscription $ExpectedSubscriptionId `
            --name "wspl-$wsplPrefixRaw" `
            --template-file $wsplTemplate `
            --parameters "@$wsplParamsFile" `
            --query "properties.outputs" `
            -o json
        Assert-LastExternalCommandSucceeded "WSPL Bicep deployment (bicep/wspl.bicep)"
        $wsplOut = $wsplOutRaw | ConvertFrom-Json
    } finally {
        Remove-Item $wsplParamsFile -ErrorAction SilentlyContinue
    }

    $peId = [string]$wsplOut.fabricPrivateEndpointId.value
    $plsId = [string]$wsplOut.fabricPrivateLinkServiceId.value
    $peName = [string]$wsplOut.fabricPrivateEndpointName.value
    $vnetIdOut = [string]$wsplOut.vnetId.value
    $peSubnetIdOut = [string]$wsplOut.peSubnetId.value
    $acaSubnetIdOut = [string]$wsplOut.acaSubnetId.value
    $cardioAcaSubnetIdOut = [string]$wsplOut.cardioAcaSubnetId.value
    $dnsZoneIdOut = [string]$wsplOut.fabricPrivateDnsZoneId.value
    $wsApiFqdn = [string]$wsplOut.workspaceApiFqdn.value
    $wsDfsFqdn = [string]$wsplOut.workspaceDfsFqdn.value

    # Verify PE connection state == Approved and NIC private IPs
    $peShow = az network private-endpoint show --ids $peId -o json | ConvertFrom-Json
    Assert-LastExternalCommandSucceeded "Verify WSPL Private Endpoint"
    $connStates = @($peShow.privateLinkServiceConnections | ForEach-Object { $_.privateLinkServiceConnectionState.status })
    if ($connStates -notcontains "Approved") {
        throw "WSPL Private Endpoint '$peName' connection state is '$($connStates -join ',')' (expected 'Approved')."
    }
    $allocatedIps = @()
    foreach ($nicRef in @($peShow.networkInterfaces)) {
        if ($nicRef.id) {
            $nicObj = az network nic show --ids $nicRef.id -o json 2>$null | ConvertFrom-Json
            if ($nicObj -and $nicObj.ipConfigurations) {
                $allocatedIps += @($nicObj.ipConfigurations | ForEach-Object { $_.privateIPAddress } | Where-Object { $_ })
            }
        }
    }
    Write-Host "  ✓ WSPL Private Endpoint '$peName' Approved ($($allocatedIps.Count) private IPs: $($allocatedIps -join ', '))" -ForegroundColor Green
    Write-Host "  ✓ Workspace Private API FQDN : $wsApiFqdn" -ForegroundColor Green
    Write-Host "  ✓ Workspace Private DFS FQDN : $wsDfsFqdn" -ForegroundColor Green
    if ($acaSubnetIdOut) {
        $script:wsplAcaSubnetId = $acaSubnetIdOut
        Write-Host "  ✓ WSPL ACA Subnet (DICOM)    : $acaSubnetIdOut" -ForegroundColor Green
    }
    if ($cardioAcaSubnetIdOut) {
        Write-Host "  ✓ WSPL ACA Subnet (Cardio)   : $cardioAcaSubnetIdOut" -ForegroundColor Green
    }

    $wsplResources = @{
        workspaceId                = $WorkspaceId
        workspaceName              = $FabricWorkspaceName
        resourceGroupName          = $ResourceGroupName
        fabricPrivateLinkServiceId = $plsId
        fabricPrivateEndpointId    = $peId
        fabricPrivateEndpointName  = $peName
        vnetId                     = $vnetIdOut
        peSubnetId                 = $peSubnetIdOut
        acaSubnetId                = $acaSubnetIdOut
        cardioAcaSubnetId          = $cardioAcaSubnetIdOut
        fabricPrivateDnsZoneId     = $dnsZoneIdOut
        workspaceApiFqdn           = $wsApiFqdn
        workspaceDfsFqdn           = $wsDfsFqdn
        wsplInboundPolicy          = $WsplInboundPolicy
    }
    $wsplResources | ConvertTo-Json -Depth 6 | Set-Content -Path $script:wsplStateFile -Encoding UTF8
    Save-PhaseResult -PhaseName "Phase1_WSPL" -Resources $wsplResources

    if ($ApplyWsplDenyImmediately) {
        Set-WorkspaceCommunicationPolicy -WorkspaceId $WorkspaceId -InboundAction $WsplInboundPolicy
    }
}
# ============================================================================
# HELPERS
# ============================================================================

$stepNumber = 0
$stepResults = @()
$overallTimer = [System.Diagnostics.Stopwatch]::StartNew()
$hdsSourceJob = $null
$hdsSourceTimer = $null
$payerScaffoldJob = $null
$payerScaffoldTimer = $null

function Write-Banner {
    param([string]$Text, [ConsoleColor]$Color = 'Cyan')
    $width = 60
    $border = '=' * $width
    $pad = $width - $Text.Length
    $padLeft = [math]::Floor($pad / 2)
    $padRight = $pad - $padLeft
    $line = ' ' * $padLeft + $Text + ' ' * $padRight
    Write-Host ""
    Write-Host "+$border+" -ForegroundColor $Color
    Write-Host "|$line|" -ForegroundColor $Color
    Write-Host "+$border+" -ForegroundColor $Color
}

function Emit-PhaseTransition {
    param(
        [Parameter(Mandatory)][int]$Phase,
        [Parameter(Mandatory)][string]$Label,
        [int]$StepCount = 0
    )
    # Structured line for the Python orchestrator to parse.
    # Format: @@PHASE|<number>|<label>|<stepCount>@@
    Write-Host "@@PHASE|$Phase|$Label|$StepCount@@"
}

function Write-StepHeader {
    param([string]$Title, [string]$Description = "")
    $script:stepNumber++
    Write-Banner -Text "STEP $($script:stepNumber): $($Title.ToUpper())" -Color Cyan
    if ($Description) {
        Write-Host "  $Description" -ForegroundColor DarkGray
    }
    Write-Host ""
}

function Write-StepResult {
    param([string]$StepName, [bool]$Success, [string]$Duration, [string]$Detail = "")
    $icon = if ($Success) { "✓" } else { "✗" }
    $color = if ($Success) { "Green" } else { "Red" }
    $script:stepResults += @{
        Name     = $StepName
        Success  = $Success
        Duration = $Duration
        Detail   = $Detail
    }
    Write-Host ""
    Write-Host "  $icon  $StepName — $Duration" -ForegroundColor $color
    if ($Detail) { Write-Host "     $Detail" -ForegroundColor DarkGray }
    Write-Host ""
}

function Invoke-Step {
    param(
        [string]$StepName,
        [string]$Description,
        [scriptblock]$Action
    )
    Write-StepHeader -Title $StepName -Description $Description
    $timer = [System.Diagnostics.Stopwatch]::StartNew()

    try {
        & $Action
        $timer.Stop()
        Write-StepResult -StepName $StepName -Success $true `
            -Duration "$([math]::Round($timer.Elapsed.TotalMinutes, 1)) min"
    }
    catch {
        $timer.Stop()
        Write-StepResult -StepName $StepName -Success $false `
            -Duration "$([math]::Round($timer.Elapsed.TotalMinutes, 1)) min" `
            -Detail $_.Exception.Message
        Write-Host "ERROR: Step failed. Stopping pipeline." -ForegroundColor Red
        Write-Summary -PhaseName "Failed"
        Pop-Location
        exit 1
    }
}

function Invoke-DemoEnrichmentStep {
    if ($ScaffoldingOnly) { return }
    Invoke-Step -StepName "Synthetic FHIR Demo Enrichment" `
        -Description "Upsert payer coverage, appointments, conditions, and medications before export" -Action {
        if (-not $script:deploymentPython) { throw "Demo enrichment requires orchestrator/.venv. Run setup-prereqs.ps1." }
        & $script:deploymentPython (Join-Path $ScriptDir "synthea/apply_demo_enrichment.py") fhir `
            --subscription $ExpectedSubscriptionId --resource-group $ResourceGroupName
        Assert-LastExternalCommandSucceeded "Synthetic FHIR demo enrichment"
    }
}

function Start-HdsSourceDeployment {
    param(
        [Parameter(Mandatory)][string]$WorkspaceName,
        [Parameter(Mandatory)][string]$WorkspaceId
    )
    if ($script:hdsSourceJob) {
        throw "HDS source deployment is already running."
    }

    $deployScript = Join-Path $ScriptDir "hds-source/Deploy-HdsSource.ps1"
    $script:hdsSourceTimer = [System.Diagnostics.Stopwatch]::StartNew()
    $script:hdsSourceJob = Start-ThreadJob -ArgumentList $deployScript, $WorkspaceName, $WorkspaceId -ScriptBlock {
        param($HdsDeployScript, $HdsWorkspaceName, $HdsWorkspaceId)
        $ErrorActionPreference = "Stop"
        $global:LASTEXITCODE = 0
        & $HdsDeployScript -FabricWorkspaceName $HdsWorkspaceName -WorkspaceId $HdsWorkspaceId
        if ($LASTEXITCODE -ne 0) {
            throw "Deploy-HdsSource.ps1 failed with exit code $LASTEXITCODE"
        }
    }
    Write-Host "@@HDS_SOURCE|parallel|running|Started immediately after Fabric workspace; overlapping Azure, FHIR, DICOM, and RTI provisioning@@"
}

function Wait-HdsSourceDeployment {
    if (-not $script:hdsSourceJob) {
        throw "HDS source deployment was not started."
    }

    Write-Host "  HDS source deployment has been running in parallel; streaming progress until completion..." -ForegroundColor Cyan
    $job = $script:hdsSourceJob
    $receiveErrors = @()
    while ($job.State -in @("NotStarted", "Running")) {
        Receive-Job -Job $job -ErrorAction SilentlyContinue -ErrorVariable +receiveErrors |
            ForEach-Object { Write-Host ([string]$_) }
        if ($job.State -in @("NotStarted", "Running")) {
            Wait-Job -Job $job -Timeout 5 | Out-Null
        }
    }
    Receive-Job -Job $job -ErrorAction SilentlyContinue -ErrorVariable +receiveErrors |
        ForEach-Object { Write-Host ([string]$_) }
    $jobState = $job.State
    $jobReason = $job.ChildJobs[0].JobStateInfo.Reason
    Remove-Job -Job $job -Force
    $script:hdsSourceJob = $null
    $script:hdsSourceTimer.Stop()
    $duration = "$([math]::Round($script:hdsSourceTimer.Elapsed.TotalMinutes, 1)) min (parallel)"

    if ($jobState -ne "Completed") {
        $detail = if ($jobReason) { $jobReason.Message } elseif ($receiveErrors.Count -gt 0) { $receiveErrors[-1].Exception.Message } else { "HDS source deployment job ended in state $jobState" }
        throw $detail
    }
    return $duration
}

function Start-PayerScaffoldDeployment {
    param([Parameter(Mandatory)][hashtable]$Arguments)
    if ($script:payerScaffoldJob) {
        throw "Scaffolding payer deployment is already running."
    }

    $deployScript = Join-Path $ScriptDir "phase-7/deploy-payer-rti.ps1"
    $script:payerScaffoldTimer = [System.Diagnostics.Stopwatch]::StartNew()
    $script:payerScaffoldJob = Start-ThreadJob -ArgumentList $deployScript, $Arguments -ScriptBlock {
        param($PayerDeployScript, $PayerArguments)
        $ErrorActionPreference = "Stop"
        $global:LASTEXITCODE = 0
        & $PayerDeployScript @PayerArguments
        if ($LASTEXITCODE -ne 0) {
            throw "deploy-payer-rti.ps1 failed with exit code $LASTEXITCODE"
        }
    }
    Write-Host "@@PAYER_SCAFFOLD|parallel|running|Started after RTI core readiness@@"
}

function Wait-PayerScaffoldDeployment {
    if (-not $script:payerScaffoldJob) {
        throw "Scaffolding payer deployment was not started."
    }

    Write-Host "  Scaffolding payer definitions have been running in parallel; streaming progress until completion..." -ForegroundColor Cyan
    $job = $script:payerScaffoldJob
    $receiveErrors = @()
    while ($job.State -in @("NotStarted", "Running")) {
        Receive-Job -Job $job -ErrorAction SilentlyContinue -ErrorVariable +receiveErrors |
            ForEach-Object { Write-Host ([string]$_) }
        if ($job.State -in @("NotStarted", "Running")) {
            Wait-Job -Job $job -Timeout 5 | Out-Null
        }
    }
    Receive-Job -Job $job -ErrorAction SilentlyContinue -ErrorVariable +receiveErrors |
        ForEach-Object { Write-Host ([string]$_) }
    $jobState = $job.State
    $jobReason = $job.ChildJobs[0].JobStateInfo.Reason
    Remove-Job -Job $job -Force
    $script:payerScaffoldJob = $null
    $script:payerScaffoldTimer.Stop()
    $duration = "$([math]::Round($script:payerScaffoldTimer.Elapsed.TotalMinutes, 1)) min (parallel)"

    if ($jobState -ne "Completed") {
        $detail = if ($jobReason) { $jobReason.Message } elseif ($receiveErrors.Count -gt 0) { $receiveErrors[-1].Exception.Message } else { "Scaffolding payer deployment job ended in state $jobState" }
        throw $detail
    }
    return $duration
}

function Assert-LastExternalCommandSucceeded {
    param(
        [Parameter(Mandatory)][string]$CommandName
    )
    $exitCode = $global:LASTEXITCODE
    if ($null -ne $exitCode -and $exitCode -ne 0) {
        throw "$CommandName failed with exit code $exitCode"
    }
}

function Invoke-PostHdsRtiRefresh {
    param(
        [Parameter(Mandatory)][string]$WorkspaceName,
        [Parameter(Mandatory)][string]$ResourceGroup,
        [Parameter(Mandatory)][string]$DeploymentLocation,
        [hashtable]$ResourceTags = @{}
    )
    Write-Host "  Refreshing RTI device/patient/location dimensions after HDS pipelines..." -ForegroundColor Cyan
    $refreshArgs = @{
        Phase2 = $true
        FabricWorkspaceName = $WorkspaceName
        ResourceGroupName = $ResourceGroup
        Location = $DeploymentLocation
    }
    if ($ResourceTags.Count -gt 0) { $refreshArgs['Tags'] = $ResourceTags }
    $global:LASTEXITCODE = 0
    & "$ScriptDir/deploy-fabric-rti.ps1" @refreshArgs
    Assert-LastExternalCommandSucceeded "post-HDS deploy-fabric-rti.ps1 -Phase2"
}


function Write-Summary {
    param(
        [string]$Title = "DEPLOYMENT SUMMARY",
        [string]$PhaseName = "",
        [hashtable]$PhaseResources = @{}
    )
    $overallTimer.Stop()
    $totalMin = [math]::Round($overallTimer.Elapsed.TotalMinutes, 1)

    # Save phase results to state file
    if ($PhaseName) {
        $stepData = $script:stepResults | ForEach-Object {
            @{ name = $_.Name; success = $_.Success; duration = $_.Duration; detail = $_.Detail }
        }
        Save-PhaseResult -PhaseName $PhaseName -Resources $PhaseResources -Steps $stepData
    }

    Write-Banner -Text $Title -Color Magenta
    Write-Host ""

    foreach ($r in $script:stepResults) {
        $icon = if ($r.Success) { "✓" } else { "✗" }
        $color = if ($r.Success) { "Green" } else { "Red" }
        Write-Host "  $icon  $($r.Name.PadRight(40)) $($r.Duration)" -ForegroundColor $color
        if ($r.Detail) { Write-Host "       $($r.Detail)" -ForegroundColor DarkGray }
    }

    Write-Host ""
    $allPassed = ($script:stepResults | Where-Object { -not $_.Success }).Count -eq 0
    if ($allPassed) {
        Write-Host "  All steps completed successfully." -ForegroundColor Green
    } else {
        Write-Host "  Some steps failed. See above for details." -ForegroundColor Red
    }
    Write-Host "  Total time: $totalMin min" -ForegroundColor Cyan
    Write-Host ""

    # Keep prior attempts visibly separate from the result of this invocation.
    $state = Read-DeploymentState
    $phaseHistory = @($state.phases)
    if ($phaseHistory.Count -gt 1) {
        $priorAttempts = @($phaseHistory | Select-Object -First ($phaseHistory.Count - 1))
        if ($priorAttempts.Count -gt 0) {
            Write-Host "  PRIOR DEPLOYMENT ATTEMPTS (historical; not current status)" -ForegroundColor DarkGray
            foreach ($p in $priorAttempts) {
                $pSteps = @($p.steps)
                $pPassed = ($pSteps | Where-Object { $_.success }).Count
                $pTotal = $pSteps.Count
                $priorLabel = if ($pPassed -eq $pTotal) { "prior complete" } else { "prior incomplete" }
                Write-Host "    $priorLabel — $pPassed/$pTotal steps — $($p.timestamp)" -ForegroundColor DarkGray
            }
            Write-Host ""
        }
    }

    # Show key resources from state
    if ($state.phases) {
        $allResources = @{}
        foreach ($p in $state.phases) {
            if ($p.resources) {
                $p.resources.PSObject.Properties | ForEach-Object { $allResources[$_.Name] = $_.Value }
            }
        }
        if ($allResources.Count -gt 0) {
            Write-Host "  Resources (from state-tracking/.deployment-state-$FabricWorkspaceName.json):" -ForegroundColor DarkGray
            foreach ($k in $allResources.Keys | Sort-Object) {
                Write-Host "    $($k): $($allResources[$k])" -ForegroundColor DarkGray
            }
            Write-Host ""
        }
    }
}

function Resolve-StorageAccountName {
    param([string]$Name, [string]$Context = "Storage account")
    # Sanitize: lowercase, alphanumeric only, 3-24 chars
    $sanitized = ($Name.ToLower() -replace '[^a-z0-9]', '')
    if ($sanitized.Length -gt 24) { $sanitized = $sanitized.Substring(0, 24) }
    if ($sanitized.Length -lt 3)  { throw "$Context name '$Name' is too short after sanitization (got '$sanitized')." }
    if ($sanitized -ne $Name) {
        Write-Host "  ⚠ $Context name sanitized: '$Name' → '$sanitized'" -ForegroundColor Yellow
    }
    return $sanitized
}

function Move-FabricItemsToFolder {
    param(
        [Parameter(Mandatory)][string]$FabricWorkspaceName,
        [string]$WorkspaceId,
        [Parameter(Mandatory)][string]$FolderName,
        [Parameter(Mandatory)][array]$ItemTypes,
        [array]$ExcludedItemNames = @(),
        [string]$FabricApiBase = "https://api.fabric.microsoft.com/v1"
    )

    try {
        Write-Host "  Organizing items of type ($($ItemTypes -join ', ')) into folder '$FolderName'..." -ForegroundColor White
        $token = Get-CachedAccessToken "https://api.fabric.microsoft.com"
        $headers = @{ Authorization = "Bearer $token"; "Content-Type" = "application/json" }

        if (-not $WorkspaceId) {
            $ws = (Invoke-RestMethod -Uri "$FabricApiBase/workspaces" -Headers $headers -Method Get).value |
                Where-Object { $_.displayName -eq $FabricWorkspaceName } |
                Select-Object -First 1
            if (-not $ws) { throw "Workspace '$FabricWorkspaceName' not found" }
            $WorkspaceId = $ws.id
        }

        $items = @()
        foreach ($type in $ItemTypes) {
            try {
                $typeItems = (Invoke-RestMethod -Uri "$FabricApiBase/workspaces/$WorkspaceId/items?type=$type" -Headers $headers -Method Get).value
                if ($typeItems) { $items += $typeItems }
            } catch {
                Write-Host "    ⚠ Could not retrieve items of type '$type': $($_.Exception.Message)" -ForegroundColor Yellow
            }
        }

        if ($ExcludedItemNames.Count -gt 0) {
            $items = @($items | Where-Object { $_.displayName -notin $ExcludedItemNames })
        }

        if ($items.Count -eq 0) {
            Write-Host "  No items found to organize for types: $($ItemTypes -join ', ')." -ForegroundColor DarkGray
            return
        }

        # Find or create folder ONLY if there are items to move
        $folders = (Invoke-RestMethod -Uri "$FabricApiBase/workspaces/$WorkspaceId/folders" -Headers $headers -Method Get).value
        $folder = $folders | Where-Object { $_.displayName -eq $FolderName } | Select-Object -First 1
        if (-not $folder) {
            $folderBody = @{ displayName = $FolderName } | ConvertTo-Json -Depth 3
            $folder = Invoke-RestMethod -Uri "$FabricApiBase/workspaces/$WorkspaceId/folders" -Headers $headers -Method Post -Body $folderBody
            Write-Host "  ✓ Created folder '$FolderName'" -ForegroundColor Green
        }

        $moved = 0
        foreach ($item in $items) {
            if ($item.folderId -eq $folder.id) { continue }
            $moveBody = @{ targetFolderId = $folder.id } | ConvertTo-Json -Depth 3
            for ($attempt = 1; $attempt -le 4; $attempt++) {
                try {
                    Invoke-RestMethod -Uri "$FabricApiBase/workspaces/$WorkspaceId/items/$($item.id)/move" -Headers $headers -Method Post -Body $moveBody | Out-Null
                    $moved++
                    break
                } catch {
                    $errCode = $null
                    try { $errCode = [int]$_.Exception.Response.StatusCode } catch {}
                    if ($errCode -eq 429 -and $attempt -lt 4) {
                        $sleepSec = 10 * $attempt
                        Write-Host "    Throttled moving '$($item.displayName)' — retrying in ${sleepSec}s..." -ForegroundColor DarkYellow
                        Start-Sleep -Seconds $sleepSec
                    } else {
                        Write-Host "    ⚠ Could not move '$($item.displayName)': $($_.Exception.Message)" -ForegroundColor Yellow
                        break
                    }
                }
            }
        }
        Write-Host "  ✓ Folder '$FolderName' ready ($moved moved, $($items.Count) total)" -ForegroundColor Green
    } catch {
        Write-Host "  ⚠ Could not organize items into folder '$FolderName': $($_.Exception.Message)" -ForegroundColor Yellow
    }
}

function Move-FabricNotebooksToFolder {
    param(
        [Parameter(Mandatory)][string]$FabricWorkspaceName,
        [string]$WorkspaceId,
        [string]$FolderName = "Notebooks",
        [string]$FabricApiBase = "https://api.fabric.microsoft.com/v1"
    )
    $bootstrapNotebooks = @(
        'common_deployment_config', 'environment_deployer', 'health_data_manager_migration',
        'lakehouses_and_tables_deployer', 'master_deployer', 'notebook_deployer',
        'pipeline_deployer', 'powerbi_deployer', 'update_admin_config',
        'build_artifacts_validator', 'copy_sampledata', 'deployment_validator'
    )
    Move-FabricItemsToFolder -FabricWorkspaceName $FabricWorkspaceName -WorkspaceId $WorkspaceId -FolderName $FolderName -ItemTypes @("Notebook") -ExcludedItemNames $bootstrapNotebooks -FabricApiBase $FabricApiBase
}

function Remove-EmptyFabricFolders {
    param(
        [Parameter(Mandatory)][string]$FabricWorkspaceName,
        [string]$WorkspaceId,
        [Parameter(Mandatory)][array]$FolderNames,
        [string]$FabricApiBase = "https://api.fabric.microsoft.com/v1"
    )

    try {
        $token = Get-CachedAccessToken "https://api.fabric.microsoft.com"
        $headers = @{ Authorization = "Bearer $token"; "Content-Type" = "application/json" }

        if (-not $WorkspaceId) {
            $ws = (Invoke-RestMethod -Uri "$FabricApiBase/workspaces" -Headers $headers -Method Get).value |
                Where-Object { $_.displayName -eq $FabricWorkspaceName } |
                Select-Object -First 1
            if (-not $ws) { throw "Workspace '$FabricWorkspaceName' not found" }
            $WorkspaceId = $ws.id
        }

        $folders = (Invoke-RestMethod -Uri "$FabricApiBase/workspaces/$WorkspaceId/folders" -Headers $headers -Method Get).value
        $allItems = (Invoke-RestMethod -Uri "$FabricApiBase/workspaces/$WorkspaceId/items" -Headers $headers -Method Get).value
        foreach ($folder in @($folders | Where-Object { $_.displayName -in $FolderNames })) {
            $residual = @($allItems | Where-Object { $_.folderId -eq $folder.id })
            if ($residual.Count -gt 0) {
                Write-Host "  Skipping folder '$($folder.displayName)' — still holds $($residual.Count) item(s)" -ForegroundColor DarkGray
                continue
            }
            try {
                Invoke-RestMethod -Uri "$FabricApiBase/workspaces/$WorkspaceId/folders/$($folder.id)" -Headers $headers -Method Delete | Out-Null
                Write-Host "  ✓ Removed empty folder '$($folder.displayName)'" -ForegroundColor Green
            } catch {
                Write-Host "    ⚠ Could not delete folder '$($folder.displayName)': $($_.Exception.Message)" -ForegroundColor Yellow
            }
        }
    } catch {
        Write-Host "  ⚠ Could not remove empty folders: $($_.Exception.Message)" -ForegroundColor Yellow
    }
}

# ============================================================================
# PHASE 3 DIAGNOSTICS — Query lakehouse tables for row counts at checkpoints
# ============================================================================

function Sync-FabricSqlEndpointMetadata {
    # Ask a Lakehouse SQL analytics endpoint to pick up the latest Delta tables and versions; it
    # otherwise lags freshly materialized tables by many minutes. Best effort: callers still verify.
    param(
        [string]$WorkspaceId,
        [string]$EndpointId,
        [hashtable]$Headers,
        [string]$FabricApiBase = "https://api.fabric.microsoft.com/v1"
    )
    if (-not $EndpointId) { return }
    try {
        $response = Invoke-WebRequest -Method Post -Uri "$FabricApiBase/workspaces/$WorkspaceId/sqlEndpoints/$EndpointId/refreshMetadata" `
            -Headers $Headers -Body '{}' -ErrorAction Stop
        $location = [string]($response.Headers['Location'] | Select-Object -First 1)
        for ($poll = 0; $response.StatusCode -eq 202 -and $location -and $poll -lt 24; $poll++) {
            Start-Sleep -Seconds 5
            $status = [string](Invoke-RestMethod -Uri $location -Headers $Headers -ErrorAction Stop).status
            if ($status -in @('Succeeded', 'Failed', 'Cancelled')) { break }
        }
    } catch {
        Write-Host "  │    SQL endpoint metadata sync did not complete: $($_.Exception.Message)" -ForegroundColor DarkGray
    }
}

function Add-OntologyDatasourceToAgents {
    # Attach an ontology datasource to existing Data Agents and republish them. Phase 4 binds
    # ClinicalDeviceOntology; Phase 6 binds DevicePayerOntology once its Gold tables exist.
    param(
        [Parameter(Mandatory)][string]$WorkspaceId,
        [Parameter(Mandatory)][string]$OntologyName,
        [Parameter(Mandatory)][string[]]$AgentNames,
        [Parameter(Mandatory)][string]$UserDescription,
        [Parameter(Mandatory)][string]$DataSourceInstructions,
        [string[]]$RemoveOntologyNames = @(),
        [Parameter(Mandatory)][string[]]$EntityTypes,
        [switch]$OptionalAgents,
        [string]$FabricApiBase = "https://api.fabric.microsoft.com/v1"
    )

    $headers = @{ Authorization = "Bearer $(Get-CachedAccessToken 'https://api.fabric.microsoft.com')"; "Content-Type" = "application/json" }
    function Invoke-FabricGetWithRetry {
        param([Parameter(Mandatory)][string]$Uri, [int]$MaxRetries = 8)
        for ($attempt = 1; $attempt -le $MaxRetries; $attempt++) {
            try {
                return Invoke-RestMethod -Uri $Uri -Headers $headers -ErrorAction Stop
            } catch {
                $statusCode = $null
                try { $statusCode = [int]$_.Exception.Response.StatusCode } catch {}
                $errBody = if ($_.ErrorDetails -and $_.ErrorDetails.Message) { $_.ErrorDetails.Message } else { $_.Exception.Message }
                if (($statusCode -eq 403 -and $errBody -match 'RequestDeniedByInboundPolicy|Forbidden') -or $statusCode -in @(429, 500, 502, 503, 504)) {
                    if ($attempt -lt $MaxRetries) {
                        $delay = [Math]::Min(120, 10 * [Math]::Pow(2, $attempt - 1))
                        Write-Host "  Fabric API transient HTTP ${statusCode}; retrying in ${delay}s... ($attempt/$MaxRetries)" -ForegroundColor Yellow
                        Start-Sleep -Seconds $delay
                        continue
                    }
                }
                throw $_
            }
        }
    }

    $ontologies = (Invoke-FabricGetWithRetry -Uri "$FabricApiBase/workspaces/$WorkspaceId/ontologies").value
    $ontology = $ontologies | Where-Object { $_.displayName -eq $OntologyName } | Select-Object -First 1
    if (-not $ontology) { throw "Ontology '$OntologyName' not found — agent binding skipped" }

    $ontologyId = $ontology.id
    Write-Host "  ✓ Ontology found: $OntologyName ($ontologyId)" -ForegroundColor Green

    $agents = (Invoke-FabricGetWithRetry -Uri "$FabricApiBase/workspaces/$WorkspaceId/items?type=DataAgent").value
    $bindingFailures = @()
    foreach ($agentName in $AgentNames) {
        $agent = $agents | Where-Object { $_.displayName -eq $agentName } | Select-Object -First 1
        if (-not $agent) {
            $msg = "Agent '$agentName' not found"
            if ($OptionalAgents) { Write-Host "  ⚠ $msg; skipping optional ontology binding" -ForegroundColor Yellow; continue }
            $bindingFailures += $msg
            continue
        }

        Write-Host "  Binding $OntologyName to '$agentName'..." -ForegroundColor White
        $bound = $false
        for ($bindAttempt = 1; $bindAttempt -le 6 -and -not $bound; $bindAttempt++) {
            try {
                $headers = @{ Authorization = "Bearer $(Get-CachedAccessToken 'https://api.fabric.microsoft.com')"; "Content-Type" = "application/json" }
                $defResp = Invoke-WebRequest -Method POST `
                    -Uri "$FabricApiBase/workspaces/$WorkspaceId/dataAgents/$($agent.id)/getDefinition" `
                    -Headers $headers -UseBasicParsing -ErrorAction Stop
                if ($defResp.StatusCode -eq 200) {
                    $defResult = $defResp.Content | ConvertFrom-Json -Depth 50
                } elseif ($defResp.StatusCode -eq 202) {
                    $defLocation = [string]($defResp.Headers["Location"] | Select-Object -First 1)
                    $defOpId = [string]($defResp.Headers["x-ms-operation-id"] | Select-Object -First 1)
                    if ([string]::IsNullOrWhiteSpace($defLocation) -and -not [string]::IsNullOrWhiteSpace($defOpId)) {
                        $defLocation = "$FabricApiBase/operations/$defOpId"
                    }
                    if ([string]::IsNullOrWhiteSpace($defLocation)) { throw "Data Agent getDefinition returned 202 without a Location or x-ms-operation-id header for '$agentName'" }
                    $defResult = $null
                    for ($pollAttempt = 1; $pollAttempt -le 24; $pollAttempt++) {
                        Start-Sleep 5
                        $headers = @{ Authorization = "Bearer $(Get-CachedAccessToken 'https://api.fabric.microsoft.com')"; "Content-Type" = "application/json" }
                        $defOperation = Invoke-RestMethod -Uri $defLocation -Headers $headers -ErrorAction Stop
                        if ($defOperation.status -eq "Succeeded") {
                            $defResult = Invoke-RestMethod -Uri "$($defLocation.TrimEnd('/'))/result" -Headers $headers -ErrorAction Stop
                            break
                        }
                        if ($defOperation.status -eq "Failed") { throw "Data Agent getDefinition failed for '$agentName': $($defOperation.error.message)" }
                    }
                    if (-not $defResult) { throw "Data Agent getDefinition timed out for '$agentName'" }
                } else {
                    throw "Data Agent getDefinition returned HTTP $($defResp.StatusCode) for '$agentName'"
                }
                $existingParts = @($defResult.definition.parts)

                $ontologyNamesToRemove = @($RemoveOntologyNames + $OntologyName) | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Select-Object -Unique
                foreach ($removeName in $ontologyNamesToRemove) {
                    $safeRemoveName = [regex]::Escape("ontology-$removeName")
                    $safeLegacyPath = [regex]::Escape("ontologies/$removeName")
                    $existingParts = @($existingParts | Where-Object { $_.path -notmatch $safeRemoveName -and $_.path -notmatch $safeLegacyPath })
                }

                # An ontology datasource with an empty element list contributes nothing to the
                # agent: every entity type must be present and selected.
                $ontElements = @($EntityTypes | ForEach-Object {
                    [ordered]@{
                        id           = $_
                        is_selected  = $true
                        display_name = $_
                        type         = "ontology.entity"
                        description  = $null
                        children     = @()
                    }
                })

                $ontDatasourceJson = @{
                    '$schema'              = "https://developer.microsoft.com/json-schemas/fabric/item/dataAgent/definition/dataSource/1.0.0/schema.json"
                    artifactId             = $ontologyId
                    workspaceId            = $WorkspaceId
                    displayName            = $OntologyName
                    type                   = "ontology"
                    userDescription        = $UserDescription
                    dataSourceInstructions = $DataSourceInstructions
                    elements               = $ontElements
                } | ConvertTo-Json -Depth 10

                $ontFewShotsJson = (@{ '$schema' = "https://developer.microsoft.com/json-schemas/fabric/item/dataAgent/definition/fewShots/1.0.0/schema.json"; fewShots = @() } | ConvertTo-Json -Depth 5)
                $ontFolderName = "ontology-$OntologyName"
                $ontDsPart = @{
                    path        = "Files/Config/draft/$ontFolderName/datasource.json"
                    payload     = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($ontDatasourceJson))
                    payloadType = "InlineBase64"
                }
                $ontFsPart = @{
                    path        = "Files/Config/draft/$ontFolderName/fewshots.json"
                    payload     = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($ontFewShotsJson))
                    payloadType = "InlineBase64"
                }

                $updatedParts = @($existingParts) + @($ontDsPart, $ontFsPart)
                $updateBody = @{ definition = @{ parts = $updatedParts } }
                $updateResp = Invoke-WebRequest -Method POST `
                    -Uri "$FabricApiBase/workspaces/$WorkspaceId/dataAgents/$($agent.id)/updateDefinition" `
                    -Headers $headers `
                    -Body ($updateBody | ConvertTo-Json -Depth 20) `
                    -UseBasicParsing -ErrorAction Stop

                if ($updateResp.StatusCode -notin @(200, 202)) {
                    throw "Ontology datasource update returned HTTP $($updateResp.StatusCode) for '$agentName'"
                }
                if ($updateResp.StatusCode -eq 202) {
                    $upLocation = [string]($updateResp.Headers["Location"] | Select-Object -First 1)
                    $upOpId = [string]($updateResp.Headers["x-ms-operation-id"] | Select-Object -First 1)
                    if ([string]::IsNullOrWhiteSpace($upLocation) -and -not [string]::IsNullOrWhiteSpace($upOpId)) {
                        $upLocation = "$FabricApiBase/operations/$upOpId"
                    }
                    if ([string]::IsNullOrWhiteSpace($upLocation)) { throw "Ontology datasource update returned 202 without a Location or x-ms-operation-id header for '$agentName'" }
                    $updateComplete = $false
                    for ($pollAttempt = 1; $pollAttempt -le 24; $pollAttempt++) {
                        Start-Sleep 5
                        $headers = @{ Authorization = "Bearer $(Get-CachedAccessToken 'https://api.fabric.microsoft.com')"; "Content-Type" = "application/json" }
                        $upOp = Invoke-RestMethod -Uri $upLocation -Headers $headers -ErrorAction Stop
                        if ($upOp.status -eq "Succeeded") { $updateComplete = $true; break }
                        if ($upOp.status -eq "Failed") { throw "Ontology datasource update failed for '$agentName': $($upOp.error.message)" }
                    }
                    if (-not $updateComplete) { throw "Ontology datasource update timed out for '$agentName'" }
                }

                $publishBody = @{
                    publishedDescription = "$agentName with $OntologyName"
                } | ConvertTo-Json
                $publishResp = Invoke-WebRequest -Method POST `
                    -Uri "$FabricApiBase/workspaces/$WorkspaceId/dataAgents/$($agent.id)/staging/publish" `
                    -Headers $headers `
                    -Body $publishBody `
                    -UseBasicParsing -ErrorAction Stop
                if ($publishResp.StatusCode -eq 202) {
                    $pubLocation = [string]($publishResp.Headers["Location"] | Select-Object -First 1)
                    $pubOpId = [string]($publishResp.Headers["x-ms-operation-id"] | Select-Object -First 1)
                    if ([string]::IsNullOrWhiteSpace($pubLocation) -and -not [string]::IsNullOrWhiteSpace($pubOpId)) {
                        $pubLocation = "$FabricApiBase/operations/$pubOpId"
                    }
                    if ([string]::IsNullOrWhiteSpace($pubLocation)) { throw "Data Agent publish returned 202 without a Location or x-ms-operation-id header for '$agentName'" }
                    $pubComplete = $false
                    for ($pollAttempt = 1; $pollAttempt -le 24; $pollAttempt++) {
                        Start-Sleep 5
                        $headers = @{ Authorization = "Bearer $(Get-CachedAccessToken 'https://api.fabric.microsoft.com')"; "Content-Type" = "application/json" }
                        $pubOp = Invoke-RestMethod -Uri $pubLocation -Headers $headers -ErrorAction Stop
                        if ($pubOp.status -eq "Succeeded") { $pubComplete = $true; break }
                        if ($pubOp.status -eq "Failed") { throw "Data Agent publish failed for '$agentName': $($pubOp.error.message)" }
                    }
                    if (-not $pubComplete) { throw "Data Agent publish timed out for '$agentName'" }
                } elseif ($publishResp.StatusCode -ne 200) {
                    throw "Data Agent publish returned HTTP $($publishResp.StatusCode) for '$agentName'"
                }
                Write-Host "  ✓ $OntologyName datasource applied and '$agentName' published" -ForegroundColor Green
                $bound = $true
            } catch {
                $bindStatusCode = $null
                try { $bindStatusCode = [int]$_.Exception.Response.StatusCode } catch {}
                $bindBody = $_.ErrorDetails.Message
                if (($bindStatusCode -in @(429, 500, 502, 503, 504) -or $bindStatusCode -eq 403) -and $bindAttempt -lt 6) {
                    $delay = [Math]::Min(20 * $bindAttempt, 120)
                    Write-Host "    Agent binding transient HTTP $bindStatusCode for '$agentName' — retrying in ${delay}s... ($bindAttempt/6)" -ForegroundColor Yellow
                    if ($bindBody) { Write-Host $bindBody -ForegroundColor DarkGray }
                    Start-Sleep $delay
                    continue
                }
                $bindingFailures += "Could not bind $OntologyName to '$agentName': $($_.Exception.Message)"
            }
        }
    }

    if ($bindingFailures.Count -gt 0) {
        throw "Ontology agent binding failed: $($bindingFailures -join '; ')"
    }
}

function Write-Phase3Diagnostics {
    param(
        [string]$Checkpoint,             # e.g. "PRE-VIEWER", "POST-NOTEBOOK"
        [string]$WorkspaceId,
        [string]$FabricApiBase = "https://api.fabric.microsoft.com/v1",
        [switch]$RequireReportingTables
    )

    $diagTimestamp = Get-Date -Format "HH:mm:ss"
    Write-Host ""
    Write-Host "  ┌── DIAGNOSTICS [$Checkpoint] $diagTimestamp ──" -ForegroundColor DarkYellow
    Write-Host "  │" -ForegroundColor DarkYellow

    try {
        # Get cached tokens for API calls.
        $fabToken = Get-CachedAccessToken "https://api.fabric.microsoft.com"

        # Get a token for SQL access — try multiple resource URL formats
        $sqlToken = $null
        foreach ($sqlResource in @("https://database.windows.net/", "https://database.windows.net/.default", "https://database.windows.net")) {
            try {
                $sqlToken = Get-CachedAccessToken $sqlResource
                break
            } catch { continue }
        }
        if (-not $sqlToken) {
            Write-Host "  │  ⚠ Could not acquire SQL token — skipping SQL diagnostics" -ForegroundColor Yellow
        }

        # Discover lakehouses via Fabric API
        $fabH = @{ Authorization = "Bearer $fabToken"; "Content-Type" = "application/json" }
        $lakehouses = (Invoke-RestMethod -Uri "$FabricApiBase/workspaces/$WorkspaceId/lakehouses" -Headers $fabH).value

        # Helper: run a diagnostic query via python using the PS-acquired token
        function Invoke-DiagQuery {
            param([string]$Server, [string]$Database, [string]$Token, [string]$Query)
            if (-not $script:deploymentPython) { throw "Python diagnostics require orchestrator/.venv. Run .\setup-prereqs.ps1." }
            # Pass the token and query via env vars so Python doesn't need to re-authenticate
            # and we avoid any string escaping issues between PS and Python
            $env:_DIAG_SQL_TOKEN = $Token
            $env:_DIAG_SQL_QUERY = $Query
            $pyScript = @"
import pyodbc, struct, os
token = os.environ['_DIAG_SQL_TOKEN']
query = os.environ['_DIAG_SQL_QUERY']
tb = token.encode('UTF-16-LE')
ts = struct.pack(f'<I{len(tb)}s', len(tb), tb)
conn = pyodbc.connect(
    'DRIVER={ODBC Driver 18 for SQL Server};SERVER=$Server;DATABASE=$Database;Encrypt=Yes;',
    attrs_before={1256: ts})
cur = conn.cursor()
cur.execute(query)
for row in cur.fetchall():
    cols = '|'.join(str(c) if c is not None else '' for c in row)
    print(cols)
conn.close()
"@
            $result = $pyScript | & $script:deploymentPython - 2>&1
            Remove-Item Env:\_DIAG_SQL_TOKEN -ErrorAction SilentlyContinue
            Remove-Item Env:\_DIAG_SQL_QUERY -ErrorAction SilentlyContinue
            return $result
        }

        # --- Silver Lakehouse ---
        $silverLh = $lakehouses | Where-Object { $_.displayName -match '[Ss]ilver' } | Select-Object -First 1
        if ($silverLh) {
            $silverDetail = Invoke-RestMethod -Uri "$FabricApiBase/workspaces/$WorkspaceId/lakehouses/$($silverLh.id)" -Headers $fabH
            $silverServer = $silverDetail.properties.sqlEndpointProperties.connectionString
            $silverDb = $silverLh.displayName
            Write-Host "  │  Silver Lakehouse ($silverDb):" -ForegroundColor DarkYellow

            if ($silverServer -and $sqlToken) {
                $diagQuery = @"
SELECT 'ImagingMetastore' AS tbl, COUNT(*) AS cnt, COUNT(filePath) AS fp FROM dbo.ImagingMetastore
UNION ALL SELECT 'ImagingStudy', COUNT(*), 0 FROM dbo.ImagingStudy
UNION ALL SELECT 'Patient', COUNT(*), 0 FROM dbo.Patient
UNION ALL SELECT 'Condition', COUNT(*), 0 FROM dbo.Condition
"@
                $rows = Invoke-DiagQuery -Server $silverServer -Database $silverDb -Token $sqlToken -Query $diagQuery
                foreach ($line in $rows) {
                    if ($line -match '^(.+?)\|(\d+)\|(\d+)$') {
                        $tbl = $Matches[1].Trim()
                        $cnt = [int]$Matches[2]
                        $fp = [int]$Matches[3]
                        $icon = if ($cnt -gt 0) { "✓" } else { "○" }
                        $extra = if ($tbl -eq 'ImagingMetastore') { " (filePath: $fp)" } else { "" }
                        Write-Host "  │    $icon $($tbl.PadRight(25)) $($cnt.ToString().PadLeft(8)) rows$extra" -ForegroundColor $(if ($cnt -gt 0) { 'Green' } else { 'DarkGray' })
                    } elseif ($line -and $line -notmatch '^\s*$') {
                        Write-Host "  │    ! $line" -ForegroundColor DarkGray
                    }
                }
            } elseif (-not $silverServer) {
                Write-Host "  │    ⚠ SQL endpoint not available yet" -ForegroundColor Yellow
            } else {
                Write-Host "  │    ⚠ No SQL token — skipping row counts" -ForegroundColor Yellow
            }
        } else {
            Write-Host "  │  ⚠ Silver Lakehouse not found" -ForegroundColor Yellow
        }

        # --- Reporting Gold Lakehouse ---
        $reportingLh = $lakehouses | Where-Object { $_.displayName -eq 'healthcare1_reporting_gold' } | Select-Object -First 1
        if ($reportingLh) {
            $rptDetail = Invoke-RestMethod -Uri "$FabricApiBase/workspaces/$WorkspaceId/lakehouses/$($reportingLh.id)" -Headers $fabH
            $rptServer = $rptDetail.properties.sqlEndpointProperties.connectionString
            $rptDb = $reportingLh.displayName
            Write-Host "  │  Reporting Lakehouse ($rptDb):" -ForegroundColor DarkYellow

            if ($rptServer -and $sqlToken) {
                $rptQuery = @"
SELECT 'DicomFileReporting' AS tbl, COUNT(*) AS cnt FROM dbo.DicomFileReporting
UNION ALL SELECT 'ImagingStudyReporting', COUNT(*) FROM dbo.ImagingStudyReporting
UNION ALL SELECT 'PatientReporting', COUNT(*) FROM dbo.PatientReporting
"@
                # Fabric SQL analytics endpoints can lag several minutes exposing freshly
                # materialized tables (metadata sync), so allow ~5 min before failing the gate.
                $maxAttempts = if ($RequireReportingTables) { 20 } else { 1 }
                $reportingReady = $false
                for ($attempt = 1; $attempt -le $maxAttempts; $attempt++) {
                    $rptRows = Invoke-DiagQuery -Server $rptServer -Database $rptDb -Token $sqlToken -Query $rptQuery
                    $parsedRows = @($rptRows | Where-Object { $_ -match '^(.+?)\|(\d+)$' })
                    if ($parsedRows.Count -eq 3) {
                        foreach ($line in $parsedRows) {
                            $null = $line -match '^(.+?)\|(\d+)$'
                            $tbl = $Matches[1].Trim()
                            $cnt = [int]$Matches[2]
                            $icon = if ($cnt -gt 0) { "✓" } else { "○" }
                            Write-Host "  │    $icon $($tbl.PadRight(25)) $($cnt.ToString().PadLeft(8)) rows" -ForegroundColor $(if ($cnt -gt 0) { 'Green' } else { 'DarkGray' })
                        }
                        $reportingReady = $true
                        break
                    }
                    $detail = @($rptRows | Where-Object { $_ -and $_ -notmatch '^\s*$' }) -join ' '
                    Write-Host "  │    Reporting SQL metadata not ready (attempt $attempt/$maxAttempts): $detail" -ForegroundColor DarkGray
                    Sync-FabricSqlEndpointMetadata -WorkspaceId $WorkspaceId -EndpointId ([string]$rptDetail.properties.sqlEndpointProperties.id) `
                        -Headers $fabH -FabricApiBase $FabricApiBase
                    if ($attempt -lt $maxAttempts) { Start-Sleep -Seconds 15 }
                }
                if ($RequireReportingTables -and -not $reportingReady) {
                    throw "Reporting tables were materialized but did not become queryable through the SQL endpoint after $maxAttempts attempts."
                }
            } elseif (-not $rptServer) {
                if ($RequireReportingTables) { throw "Reporting Lakehouse SQL endpoint is not ready." }
                Write-Host "  │    SQL endpoint not ready" -ForegroundColor DarkGray
            } else {
                if ($RequireReportingTables) { throw "SQL token unavailable for required reporting table validation." }
                Write-Host "  │    ⚠ No SQL token — skipping row counts" -ForegroundColor Yellow
            }
        } else {
            if ($RequireReportingTables) { throw "Reporting Lakehouse was not created." }
            Write-Host "  │  Reporting Lakehouse not yet created" -ForegroundColor DarkGray
        }

    } catch {
        Write-Host "  │  ⚠ Diagnostics query failed: $($_.Exception.Message)" -ForegroundColor Yellow
        if ($RequireReportingTables) { throw }
    }

    Write-Host "  │" -ForegroundColor DarkYellow
    Write-Host "  └── END DIAGNOSTICS ──" -ForegroundColor DarkYellow
    Write-Host ""
}

# ============================================================================
# BANNER
# ============================================================================

Write-Banner -Text "MASIMO CLINICAL ALERT SYSTEM - FULL DEPLOYMENT" -Color Yellow
Write-Host ""
Write-Host "  Resource Group      : $ResourceGroupName" -ForegroundColor White
Write-Host "  Location            : $Location" -ForegroundColor White
Write-Host "  Patient Count       : $PatientCount" -ForegroundColor White
if ($ReseedData) { Write-Host "  Data Reseed         : Enabled (authoritative replacement)" -ForegroundColor Cyan }
Write-Host "  Fabric Workspace    : $FabricWorkspaceName" -ForegroundColor White
Write-Host "  Admin Group         : $AdminSecurityGroup" -ForegroundColor White
Write-Host ""

if ($Teardown) {
    Write-Host "  MODE: TEARDOWN (destroying all resources)" -ForegroundColor Red
} elseif ($Phase2) {
    Write-Host "  MODE: Phase 2 (RTI Phase 2 + HDS Pipelines + Data Agents)" -ForegroundColor Yellow
} elseif ($Phase3) {
    Write-Host "  MODE: Phase 3 only (Cohorting Agent + DICOM Viewer + Imaging Report)" -ForegroundColor Magenta
} elseif ($Phase4) {
    Write-Host "  MODE: Phase 4 only (Ontology + Agent binding + Data Activator)" -ForegroundColor Blue
} elseif ($Phase5) {
    Write-Host "  MODE: Phase 5 only (CMS Quality & Claims)" -ForegroundColor DarkYellow
} elseif ($Phase7) {
    Write-Host "  MODE: Phase 7 only (Payer RTI & Ops)" -ForegroundColor Cyan
} else {
    $skips = @()
    if ($SkipBaseInfra) { $skips += "Base Infra" }
    if ($SkipFhir) { $skips += "FHIR/Synthea" }
    if ($SkipDicom) { $skips += "DICOM" }
    if ($SkipFabric) { $skips += "Fabric" }
    if ($ReuseFabricRti) { $skips += "Fabric RTI deploy (reusing live resources)" }
    if ($SkipPhase7) { $skips += "Payer RTI & Ops" }
    if ($skips.Count -gt 0) {
        Write-Host "  SKIPPING: $($skips -join ', ')" -ForegroundColor Yellow
    } else {
        Write-Host "  MODE: Full deployment" -ForegroundColor Green
    }
    if ($RebuildContainers) {
        Write-Host "  REBUILD: Container images will be force-rebuilt" -ForegroundColor Yellow
    }
}
Write-Host ""

# ============================================================================
# TEARDOWN MODE
# ============================================================================

if ($Teardown) {
    Invoke-Step -StepName "Full Deployment Teardown" -Description "Removing $FabricWorkspaceName, $ResourceGroupName and owned front ends" -Action {
        if ([string]::IsNullOrWhiteSpace($ExpectedSubscriptionId)) {
            throw "Teardown requires -ExpectedSubscriptionId; the current Az/CLI context subscription is never used for deletion"
        }
        & (Join-Path $ScriptDir "Teardown-All.ps1") `
            -FabricWorkspaceName $FabricWorkspaceName -ResourceGroupName $ResourceGroupName `
            -SubscriptionId $ExpectedSubscriptionId -ExpectedTenantId $ExpectedTenantId -Force
        if ($LASTEXITCODE -ne 0) { throw "Teardown-All.ps1 failed with exit code $LASTEXITCODE" }
    }

    Write-Summary -PhaseName "Teardown"
    Pop-Location
    exit 0
}

# Phase-only continuations already have patients; -SkipFhir means reuse, not absence.
if (($Phase2 -or $Phase3 -or $Phase4 -or $Phase5) -and -not $SkipFhirExport -and -not $SkipHdsPipelines) {
    Invoke-DemoEnrichmentStep
}

# ============================================================================
# PHASE 2 ONLY MODE
# ============================================================================

if ($Phase2) {
    Emit-PhaseTransition -Phase 2 -Label "Active Patient Telemetry" -StepCount 1

    if (-not $SkipRtiPhase2) {
        Invoke-Step -StepName "Phase 2: Fabric RTI Enrichment" `
            -Description "Bronze shortcut, clinical pipeline, KQL shortcuts, enriched alerts" -Action {
            $phase2Args = @{
                Phase2              = $true
                FabricWorkspaceName = $FabricWorkspaceName
                ResourceGroupName   = $ResourceGroupName
                Location            = $Location
            }
            if ($SilverLakehouseId) { $phase2Args['SilverLakehouseId'] = $SilverLakehouseId }
            if ($SilverLakehouseName) { $phase2Args['SilverLakehouseName'] = $SilverLakehouseName }
            if ($Tags.Count -gt 0) { $phase2Args['Tags'] = $Tags }

            & "$ScriptDir/deploy-fabric-rti.ps1" @phase2Args
            if ($LASTEXITCODE -ne 0) { throw "deploy-fabric-rti.ps1 -Phase2 failed with exit code $LASTEXITCODE" }
        }
    } # end if (-not $SkipRtiPhase2)

    # DICOM shortcut + HDS pipelines (clinical, imaging, OMOP, optional CMA).
    # Do not gate this on -SkipDicom: resumed runs skip the DICOM loader after it succeeds,
    # but still need to create shortcuts and trigger HDS pipelines if that phase failed.
    if (-not $SkipHdsPipelines) {
        Emit-PhaseTransition -Phase 3 -Label "HDS Bridge + Row Gates" -StepCount 1
        Invoke-Step -StepName "Phase 3: DICOM Shortcut + HDS Pipelines" `
            -Description "Shortcut for DICOM data, then run clinical, imaging, OMOP, and optional CMA pipelines" -Action {
            $hdsPipelineArgs = @{
                FabricWorkspaceName = $FabricWorkspaceName
                ResourceGroupName   = $ResourceGroupName
                ExpectedSubscriptionId = $ExpectedSubscriptionId
                DeploymentPython = $script:deploymentPython
            }
            if ($RequireBronzeClinicalFhir) { $hdsPipelineArgs['RequireClinicalFhirData'] = $true }
            if ($RequireBronzeImagingDicom) { $hdsPipelineArgs['RequireImagingDicomData'] = $true }
            if ($SkipImaging) { $hdsPipelineArgs['SkipImagingPipeline'] = $true }
            $global:LASTEXITCODE = 0
            & "$ScriptDir/phase-2/storage-access-trusted-workspace.ps1" @hdsPipelineArgs
            Assert-LastExternalCommandSucceeded "storage-access-trusted-workspace.ps1"
            Invoke-PostHdsRtiRefresh -WorkspaceName $FabricWorkspaceName -ResourceGroup $ResourceGroupName -DeploymentLocation $Location -ResourceTags $Tags
        }
    }

    # Data Agents depend on ClinicalDeviceOntology. Do not deploy unbound agents in Phase 2-only mode.
    if (-not $SkipDataAgents) {
        if (-not $SkipOntology) {
            Write-Host "  ⚠ Skipping Data Agents in -Phase2 mode because ClinicalDeviceOntology is not deployed until Phase 4." -ForegroundColor Yellow
            Write-Host "    Run -Phase4 next, or use a full deployment, to deploy ontology-aware agents." -ForegroundColor DarkGray
        } else {
            Invoke-Step -StepName "Phase 2: Data Agents" `
                -Description "Deploy Patient 360 + Clinical Triage agents (ontology explicitly skipped)" -Action {
                Write-Host "  ⚠ Deploying Data Agents without ontology because -SkipOntology is set" -ForegroundColor Yellow
                Write-Host "  This step will:" -ForegroundColor White
                Write-Host "    [1/2] Create/update Patient 360 Data Agent" -ForegroundColor DarkGray
                Write-Host "    [2/2] Create/update Clinical Triage Data Agent" -ForegroundColor DarkGray
                Write-Host "  Architecture: KQL (TelemetryRaw + AlertHistory) + Lakehouse (Silver tables)" -ForegroundColor DarkGray
                Write-Host ""

                $global:LASTEXITCODE = 0
                & "$ScriptDir\phase-2\deploy-data-agents.ps1" `
                    -FabricWorkspaceName $FabricWorkspaceName `
                    -IncludeDicomImaging:((-not $SkipImaging) -and (-not $SkipDicom))
                Assert-LastExternalCommandSucceeded "deploy-data-agents.ps1"
            }
        }
    } # end if (-not $SkipDataAgents)

    if ($EnableWspl -and -not $Teardown -and -not $ApplyWsplDenyImmediately -and -not $DeferWsplCommunicationPolicy) {
        Invoke-Step -StepName "WSPL: Workspace Communication Policy ($WsplInboundPolicy)" `
            -Description "Apply workspace inbound publicAccessRules.defaultAction = $WsplInboundPolicy" -Action {
            $targetWsId = $script:fabricWorkspaceId
            if (-not $targetWsId) {
                $tok = Get-CachedAccessToken "https://api.fabric.microsoft.com"
                $hdrs = @{ Authorization = "Bearer $tok"; "Content-Type" = "application/json" }
                $wsObj = (Invoke-RestMethod -Uri "https://api.fabric.microsoft.com/v1/workspaces" -Headers $hdrs).value |
                    Where-Object { $_.displayName -eq $FabricWorkspaceName } | Select-Object -First 1
                if ($wsObj) { $targetWsId = $wsObj.id }
            }
            if (-not $targetWsId) { throw "Could not resolve workspace ID for '$FabricWorkspaceName' to apply WSPL communicationPolicy." }
            Set-WorkspaceCommunicationPolicy -WorkspaceId $targetWsId -InboundAction $WsplInboundPolicy
        }
    }
    Write-Summary -Title "PHASE 2 DEPLOYMENT SUMMARY" -PhaseName "Phase2" -PhaseResources @{
        FabricWorkspaceName = $FabricWorkspaceName
        ResourceGroupName   = $ResourceGroupName
    }
    Pop-Location
    exit 0
}

# ============================================================================
# PHASE 3 STANDALONE — Skip steps 1-6, run only imaging toolkit
# ============================================================================

if ($Phase3 -and -not $Phase2) {
    Write-Host "  >>  Skipping Phase 1 (infrastructure + ingestion)  (-Phase3)" -ForegroundColor DarkGray
    Write-Host "  >>  Skipping Phase 2 (RTI Phase 2 + Data Agents)  (-Phase3)" -ForegroundColor DarkGray
}

# ============================================================================
# PHASE 4 STANDALONE — Skip steps 1-7, run only ontology + activator
# ============================================================================

if ($Phase4 -and -not $Phase2 -and -not $Phase3) {
    Write-Host "  >>  Skipping Phase 1 (infrastructure + ingestion)  (-Phase4)" -ForegroundColor DarkGray
    Write-Host "  >>  Skipping Phase 2 (RTI Phase 2 + Data Agents)  (-Phase4)" -ForegroundColor DarkGray
    Write-Host "  >>  Skipping Phase 3 (imaging toolkit)             (-Phase4)" -ForegroundColor DarkGray
}

if ($Phase5 -and -not $Phase2 -and -not $Phase3 -and -not $Phase4) {
    Write-Host "  >>  Skipping Phase 1-5 (-Phase5); running CMS Quality & Claims only" -ForegroundColor DarkGray
}

if ($Phase7 -and -not $Phase2 -and -not $Phase3 -and -not $Phase4 -and -not $Phase5) {
    Write-Host "  >>  Skipping Phase 1-6 (-Phase7)" -ForegroundColor DarkGray
}

# ============================================================================
# STEP 1 — FABRIC WORKSPACE + IDENTITY (created first so HDS can be deployed during Azure steps)
# ============================================================================

if (-not $Phase5 -and -not $Phase7) { Emit-PhaseTransition -Phase 1 -Label "Data Fabric Foundation" -StepCount 4 }

if (-not $Phase3 -and -not $Phase4 -and -not $Phase5 -and -not $Phase7) {
    Invoke-Step -StepName "Phase 1: Fabric Workspace" `
        -Description "Create workspace '$FabricWorkspaceName' + assign capacity + provision identity" -Action {

        function Get-FabricToken {
            $t = Get-CachedAccessToken "https://api.fabric.microsoft.com"
            if ($t -is [System.Security.SecureString]) {
                $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($t)
                try { return [System.Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
                finally { [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
            }
            return $t
        }

        $fabToken = Get-FabricToken
        $fabHeaders = @{ "Authorization" = "Bearer $fabToken"; "Content-Type" = "application/json" }
        $fabBase = "https://api.fabric.microsoft.com/v1"

        # Check if workspace exists
        $wsResp = Invoke-RestMethod -Uri "$fabBase/workspaces" -Headers $fabHeaders
        $existingWs = $wsResp.value | Where-Object { $_.displayName -eq $FabricWorkspaceName }

        if ($existingWs) {
            $script:fabricWorkspaceId = $existingWs.id
            Write-Host "  ✓ Workspace already exists: $FabricWorkspaceName ($($script:fabricWorkspaceId))" -ForegroundColor Green
        } else {
            Write-Host "  Creating workspace '$FabricWorkspaceName'..." -ForegroundColor White
            $newWs = Invoke-RestMethod -Uri "$fabBase/workspaces" -Headers $fabHeaders -Method POST `
                -Body (@{
                    displayName = $FabricWorkspaceName
                    description = "Healthcare intelligence workspace for connected clinical devices, FHIR/HDS clinical foundations, DICOM imaging cohorts, Fabric IQ ontologies, CMS quality, claims analytics, payer operations, and real-time telemetry."
                } | ConvertTo-Json)
            $script:fabricWorkspaceId = $newWs.id
            Write-Host "  ✓ Workspace created: $FabricWorkspaceName ($($script:fabricWorkspaceId))" -ForegroundColor Green
        }

        # Ensure the workspace is assigned to the selected paid Fabric capacity.
        $selectedCapacitySpecified = -not [string]::IsNullOrWhiteSpace($CapacityName)
        $wsDetail = Invoke-RestMethod -Uri "$fabBase/workspaces/$($script:fabricWorkspaceId)" -Headers $fabHeaders
        $targetCap = $null

        if ($selectedCapacitySpecified -or -not $wsDetail.capacityId) {
            if ($selectedCapacitySpecified) {
                Write-Host "  Resolving selected Fabric capacity '$CapacityName'..." -ForegroundColor White
            } else {
                Write-Host "  Searching for an active paid Fabric capacity..." -ForegroundColor Yellow
            }

            $caps = Invoke-RestMethod -Uri "$fabBase/capacities" -Headers $fabHeaders
            $activePaidCaps = $caps.value | Where-Object {
                $_.state -eq "Active" -and $_.sku -like "F*" -and $_.sku -notlike "FT*" -and $_.sku -ne "PP3"
            }

            if ($selectedCapacitySpecified) {
                $targetCap = $activePaidCaps | Where-Object {
                    $_.displayName -eq $CapacityName -or $_.name -eq $CapacityName
                } | Select-Object -First 1
                if (-not $targetCap) {
                    $selectedCapacityRef = $CapacityName
                    if (-not [string]::IsNullOrWhiteSpace($CapacityResourceGroup)) { $selectedCapacityRef = "$CapacityResourceGroup/$selectedCapacityRef" }
                    if (-not [string]::IsNullOrWhiteSpace($CapacitySubscriptionId)) { $selectedCapacityRef = "$CapacitySubscriptionId/$selectedCapacityRef" }
                    throw "Selected Fabric capacity '$selectedCapacityRef' was not found as an active paid F-SKU capacity. Select a running paid F-SKU capacity; trial FT capacities are not supported."
                }
            } else {
                $targetCap = $activePaidCaps | Select-Object -First 1
                if (-not $targetCap) {
                    throw "No active paid Fabric F-SKU capacity found. Provision or resume a paid F-SKU (F2+) at https://portal.azure.com; trial FT capacities are not supported."
                }
            }
        }

        if ($selectedCapacitySpecified) {
            if ($wsDetail.capacityId -ne $targetCap.id) {
                $capacityVerb = if ($wsDetail.capacityId) { "Reassigning" } else { "Assigning" }
                Write-Host "  $capacityVerb workspace to selected capacity: $($targetCap.displayName) (SKU: $($targetCap.sku))..." -ForegroundColor White
                Invoke-RestMethod -Uri "$fabBase/workspaces/$($script:fabricWorkspaceId)/assignToCapacity" `
                    -Headers $fabHeaders -Method POST `
                    -Body (@{ capacityId = $targetCap.id } | ConvertTo-Json) | Out-Null
                Start-Sleep -Seconds 5
                Write-Host "  ✓ Selected capacity assigned" -ForegroundColor Green
            } else {
                Write-Host "  ✓ Workspace already assigned to selected capacity: $CapacityName" -ForegroundColor Green
            }
        } elseif (-not $wsDetail.capacityId) {
            Write-Host "  Assigning capacity: $($targetCap.displayName) (SKU: $($targetCap.sku))..." -ForegroundColor White
            Invoke-RestMethod -Uri "$fabBase/workspaces/$($script:fabricWorkspaceId)/assignToCapacity" `
                -Headers $fabHeaders -Method POST `
                -Body (@{ capacityId = $targetCap.id } | ConvertTo-Json) | Out-Null
            Start-Sleep -Seconds 5
            Write-Host "  ✓ Capacity assigned" -ForegroundColor Green
        } else {
            Write-Host "  ✓ Capacity already assigned" -ForegroundColor Green
        }

        # Provision workspace managed identity
        Write-Host "  Provisioning workspace managed identity..." -ForegroundColor White
        try {
            Invoke-RestMethod -Uri "$fabBase/workspaces/$($script:fabricWorkspaceId)/provisionIdentity" `
                -Headers $fabHeaders -Method POST | Out-Null
            Write-Host "  ✓ Workspace identity provisioned" -ForegroundColor Green
        } catch {
            $provisionError = $_.Exception.Message
            $identitySpId = az ad sp list --display-name $FabricWorkspaceName --query "[0].id" -o tsv 2>$null
            if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace($identitySpId)) {
                Write-Host "  ✓ Workspace identity already exists ($identitySpId)" -ForegroundColor Green
            } else {
                throw "Workspace identity provisioning failed and no existing identity could be verified: $provisionError"
            }
        }

        Write-Host ""
        Write-Host "  Workspace is ready. HDS source deployment will start immediately" -ForegroundColor DarkGray
        Write-Host "  and overlap the remaining Azure, FHIR, DICOM, and RTI steps." -ForegroundColor DarkGray
    }
}

if (-not $Phase3 -and -not $Phase4 -and -not $Phase5 -and -not $Phase7 -and -not $SkipHdsSource) {
    Start-HdsSourceDeployment -WorkspaceName $FabricWorkspaceName -WorkspaceId $script:fabricWorkspaceId
}

# ============================================================================
# STEP 1b — BASE AZURE INFRASTRUCTURE
# ============================================================================

if (-not $Phase3 -and -not $Phase4 -and -not $Phase5 -and -not $Phase7 -and -not $SkipBaseInfra) {
    $deployArgs = @{
        ResourceGroupName   = $ResourceGroupName
        Location            = $Location
        AdminSecurityGroup  = $AdminSecurityGroup
        Tags                = $Tags
        SpnClientId         = $SpnClientId
        SpnClientSecret     = $SpnClientSecret
        SpnTenantId         = $SpnTenantId
        FabricWorkspaceName = $FabricWorkspaceName
    }
    if ($SkipFabric) { $deployArgs['SkipTelemetry'] = $true }
    if ($ScaffoldingOnly) { $deployArgs['SkipEmulator'] = $true }
    if ($ScaffoldingOnly) {
        foreach ($producerName in @("masimo-emulator-grp", "synthea-generator-job", "fhir-loader-job", "dicom-loader-job", "claim-emulator-grp")) {
            $producerState = az container show --resource-group $ResourceGroupName --name $producerName --query "instanceView.state" -o tsv 2>$null
            if ($producerState -in @("Running", "Pending", "Waiting")) {
                Write-Host "  Stopping active data producer '$producerName' for scaffolding-only mode..." -ForegroundColor Yellow
                az container stop --resource-group $ResourceGroupName --name $producerName --only-show-errors | Out-Null
                if ($LASTEXITCODE -ne 0) { throw "Could not stop active data producer '$producerName'" }
            }
        }
    }

    Write-Host "  Checking for existing base infrastructure..." -ForegroundColor DarkGray
    $baseInfraExists = $false
    $baseDeployment = az deployment group show `
        --resource-group $ResourceGroupName `
        --name infra `
        --query properties.outputs 2>$null

    if ($LASTEXITCODE -eq 0 -and $baseDeployment) {
        Write-Host "  Found deployment record, verifying resources..." -ForegroundColor DarkGray
        $baseJson = $baseDeployment | ConvertFrom-Json
        $existingAcr = $baseJson.acrName.value
        $existingEhNs = $baseJson.eventHubNamespace.value

        if ($existingAcr -and $existingEhNs) {
            Write-Host "  Verifying ACR '$existingAcr' is healthy..." -ForegroundColor DarkGray
            $acrCheck = az acr show --name $existingAcr --query "provisioningState" -o tsv 2>$null
            if ($acrCheck -eq "Succeeded") {
                $baseInfraExists = $true
            }
        }
    } else {
        Write-Host "  No existing deployment found in '$ResourceGroupName'" -ForegroundColor DarkGray
    }

    if ($baseInfraExists) {
        $script:stepNumber++
        Write-Host ""
        Write-Host "  Base Azure infrastructure already exists -- skipping deployment" -ForegroundColor Green
        Write-Host "    ACR             : $existingAcr" -ForegroundColor DarkGray
        Write-Host "    Event Hub NS    : $existingEhNs" -ForegroundColor DarkGray

        if ($ScaffoldingOnly) {
            Write-Host "    Emulator ACI    : not deployed (scaffolding-only)" -ForegroundColor DarkGray
        } else {
            # Verify emulator ACI exists and is running
            Write-Host "  Verifying emulator container..." -ForegroundColor DarkGray
            $emulatorContainers = az container list -g $ResourceGroupName `
                --query "[?contains(name,'emulator')].{name:name, state:provisioningState, principalId:identity.principalId}" `
                -o json 2>$null | ConvertFrom-Json
            if ($emulatorContainers -and $emulatorContainers.Count -gt 0) {
                $emulatorAci = $emulatorContainers[0]
                Write-Host "    Emulator ACI    : $($emulatorAci.name) ($($emulatorAci.state))" -ForegroundColor DarkGray

                # Verify RBAC: emulator MI must have Event Hubs Data Sender
                if ($emulatorAci.principalId) {
                    $ehNsId = az eventhubs namespace show -g $ResourceGroupName -n $existingEhNs --query id -o tsv 2>$null
                    $senderRole = az role assignment list --assignee $emulatorAci.principalId `
                        --scope $ehNsId --role "Azure Event Hubs Data Sender" `
                        --query "[0].id" -o tsv 2>$null
                    if (-not $senderRole) {
                        Write-Host "    ⚠ Emulator MI missing 'Event Hubs Data Sender' RBAC — assigning..." -ForegroundColor Yellow
                        az role assignment create --assignee-object-id $emulatorAci.principalId `
                            --assignee-principal-type ServicePrincipal `
                            --role "Azure Event Hubs Data Sender" `
                            --scope $ehNsId -o none 2>$null
                        Write-Host "    ✓ RBAC assigned. Restarting emulator..." -ForegroundColor Green
                        Start-Sleep -Seconds 30
                        az container restart -g $ResourceGroupName -n $emulatorAci.name 2>$null
                        Write-Host "    ✓ Emulator restarted" -ForegroundColor Green
                    } else {
                        Write-Host "    ✓ Emulator RBAC verified (Event Hubs Data Sender)" -ForegroundColor DarkGray
                    }
                }
            } else {
                Write-Host "    ⚠ Emulator ACI not found — running deploy.ps1 to create it..." -ForegroundColor Yellow
                $global:LASTEXITCODE = 0
                & "$ScriptDir\phase-1\deploy.ps1" @deployArgs
                Assert-LastExternalCommandSucceeded "phase-1 deploy.ps1"
            }
        }

        Write-Host ""
        $script:stepResults += @{
            Name     = "Phase 1: Base Azure Infrastructure"
            Success  = $true
            Duration = "skipped"
            Detail   = "Already deployed (ACR: $existingAcr)"
        }
    } else {
        $stepDesc = if ($SkipFabric) { "ACR, Key Vault (deploy.ps1)" } elseif ($ScaffoldingOnly) { "Event Hub, ACR, and Key Vault without emulator" } else { "Event Hub, ACR, emulator container (deploy.ps1)" }
        Invoke-Step -StepName "Phase 1: Base Azure Infrastructure" `
            -Description $stepDesc -Action {
            if ($SkipFabric) {
                Write-Host "  [1/2] Creating resource group '$ResourceGroupName'..." -ForegroundColor White
                Write-Host "  [2/2] Deploying ACR, Key Vault (bicep/infra.bicep)..." -ForegroundColor White
            } elseif ($ScaffoldingOnly) {
                Write-Host "  [1/2] Creating resource group '$ResourceGroupName'..." -ForegroundColor White
                Write-Host "  [2/2] Deploying Event Hub, ACR, and Key Vault; emulator intentionally omitted..." -ForegroundColor White
            } else {
                Write-Host "  [1/4] Creating resource group '$ResourceGroupName'..." -ForegroundColor White
                Write-Host "  [2/4] Deploying Event Hub, ACR, Key Vault (bicep/infra.bicep)..." -ForegroundColor White
                Write-Host "  [3/4] Building emulator container image in ACR..." -ForegroundColor White
                Write-Host "  [4/4] Deploying emulator ACI container (bicep/emulator.bicep)..." -ForegroundColor White
            }
            Write-Host ""
            $global:LASTEXITCODE = 0
            & "$ScriptDir\phase-1\deploy.ps1" @deployArgs
            Assert-LastExternalCommandSucceeded "phase-1 deploy.ps1"
        }
    }
} else {
    Write-Host "  >>  Skipping base infrastructure (--SkipBaseInfra)" -ForegroundColor DarkGray
}
# ============================================================================
# STEP 1c — WORKSPACE PRIVATE LINK (WSPL) INFRASTRUCTURE
# ============================================================================
if ($EnableWspl -and -not $Phase3 -and -not $Phase4 -and -not $Phase5 -and -not $Phase7) {
    Invoke-Step -StepName "Phase 1: Workspace Private Link (WSPL)" `
        -Description "Deploy VNet/Subnets, Private DNS (privatelink.fabric.microsoft.com), Fabric PLS, and Workspace Private Endpoint" -Action {
        if (-not $script:fabricWorkspaceId) {
            $fabToken = Get-CachedAccessToken "https://api.fabric.microsoft.com"
            $fabHeaders = @{ "Authorization" = "Bearer $fabToken"; "Content-Type" = "application/json" }
            $wsResp = Invoke-RestMethod -Uri "https://api.fabric.microsoft.com/v1/workspaces" -Headers $fabHeaders
            $existingWs = $wsResp.value | Where-Object { $_.displayName -eq $FabricWorkspaceName } | Select-Object -First 1
            if (-not $existingWs) { throw "Cannot deploy WSPL: Fabric workspace '$FabricWorkspaceName' not found." }
            $script:fabricWorkspaceId = $existingWs.id
        }
        Invoke-WsplDeployment -WorkspaceId $script:fabricWorkspaceId
    }
}


# ============================================================================
# STEP 2 — FHIR SERVICE + SYNTHEA + LOADER (MODULAR)
# ============================================================================

if (-not $Phase3 -and -not $Phase4 -and -not $Phase5 -and -not $Phase7 -and (-not $SkipFhir -or -not $SkipDicom)) {
    if (-not $ScaffoldingOnly -and $ReusePatients -and -not $SourceResourceGroup -and -not $SkipFhir) {
        Write-Host "  >>  Reusing existing patients — skipping Synthea + FHIR Loader" -ForegroundColor Yellow
        Write-Host "      Existing patient/device data in FHIR will be preserved." -ForegroundColor DarkGray
    } else {
        $stepName = if ($ScaffoldingOnly) { "Phase 1: FHIR Infrastructure Scaffold" } elseif ($SkipFhir) { "Phase 1: Shared HDS Infrastructure" } else { "Phase 1: FHIR Service + Synthea + Loader" }
        $stepDesc = if ($ScaffoldingOnly) { "Deploy FHIR service and storage without synthetic data" } elseif ($SkipFhir) { "Deploy shared HDS workspace and storage" } else { "$PatientCount patients -> FHIR (deploy-fhir.ps1)" }

        Invoke-Step -StepName $stepName `
            -Description $stepDesc -Action {
            Write-Host "  This step will:" -ForegroundColor White
            if ($ScaffoldingOnly) {
                Write-Host "    [1/2] Deploy FHIR infrastructure (HDS workspace, FHIR R4, storage, UAMI)" -ForegroundColor DarkGray
                Write-Host "    [2/2] Skip Synthea, FHIR Loader, device associations, and DICOM Loader" -ForegroundColor DarkGray
            } elseif ($SkipFhir) {
                Write-Host "    [1/2] Deploy shared HDS workspace and ADLS storage account (FHIR Service bypassed)" -ForegroundColor DarkGray
                Write-Host "    [2/2] Skip Synthea & FHIR Loader (FHIR is unselected)" -ForegroundColor DarkGray
            } else {
                Write-Host "    [1/5] Deploy FHIR infrastructure (HDS workspace, FHIR R4, storage, UAMI)" -ForegroundColor DarkGray
                Write-Host "    [2/5] Build Synthea + Loader container images in ACR" -ForegroundColor DarkGray
                Write-Host "    [3/5] Run Synthea to generate $PatientCount synthetic patients" -ForegroundColor DarkGray
                Write-Host "    [4/5] Upload FHIR bundles, providers, and devices" -ForegroundColor DarkGray
                Write-Host "    [5/5] Create device associations for qualifying patients" -ForegroundColor DarkGray
            }
            if ($RebuildContainers) {
                Write-Host "    (Container images will be force-rebuilt)" -ForegroundColor Yellow
            }
            Write-Host ""

            $fhirArgs = @{
                ResourceGroupName  = $ResourceGroupName
                Location           = $Location
                AdminSecurityGroup = $AdminSecurityGroup
                ExpectedSubscriptionId = $ExpectedSubscriptionId
                DeploymentPython   = $script:deploymentPython
                PatientCount       = $PatientCount
                SkipDicom          = $true
            }
            if ($ScaffoldingOnly) { $fhirArgs['InfraOnly'] = $true }
            if ($ScaffoldingOnly -or $SkipFhirExport) { $fhirArgs['SkipFhirExport'] = $true }
            if ($SkipFhir) { $fhirArgs['SkipFhir'] = $true }
            if ($RebuildContainers) { $fhirArgs['RebuildContainers'] = $true }
            if ($UseCachedSynthea) { $fhirArgs['UseCachedSynthea'] = $true }
            if ($Tags.Count -gt 0) { $fhirArgs['Tags'] = $Tags }
            if ($SourceResourceGroup) { $fhirArgs['SourceResourceGroup'] = $SourceResourceGroup }
            if ($ReusePatients) { $fhirArgs['ReusePatients'] = $true }
            if ($ReseedData) { $fhirArgs['ReseedData'] = $true }

            & "$ScriptDir\phase-1\deploy-fhir.ps1" @fhirArgs
            if ($LASTEXITCODE -ne 0) { throw "deploy-fhir.ps1 failed with exit code $LASTEXITCODE" }
        }
    }
} else {
    Write-Host "  >>  Skipping FHIR / Synthea (--SkipFhir and DICOM also skipped)" -ForegroundColor DarkGray
}

# Fresh loads were enriched inside deploy-fhir before its first export. This also
# covers reuse/-SkipFhir continuations before DICOM, catch-up, or Fabric RTI export.
if (-not $Phase3 -and -not $Phase4 -and -not $Phase5 -and -not $Phase7 -and -not $SkipFhirExport -and -not $SkipHdsPipelines) {
    Invoke-DemoEnrichmentStep
}

# ============================================================================
# STEP 2b — DICOM LOADER
# ============================================================================

if (-not $Phase3 -and -not $Phase4 -and -not $Phase5 -and -not $Phase7 -and -not $SkipDicom) {
    Invoke-Step -StepName "Phase 1: DICOM Loader" `
        -Description "TCIA download, re-tag, ADLS upload, FHIR ImagingStudy creation (deploy-fhir.ps1 -RunDicom)" -Action {
        Write-Host "  This step will:" -ForegroundColor White
        Write-Host "    [1/2] Build DICOM Loader container image in ACR" -ForegroundColor DarkGray
        Write-Host "    [2/2] Run DICOM Loader (TCIA download, re-tag, ADLS upload, FHIR ImagingStudy)" -ForegroundColor DarkGray

        Write-Host ""

        $dicomArgs = @{
            ResourceGroupName  = $ResourceGroupName
            Location           = $Location
            AdminSecurityGroup = $AdminSecurityGroup
            ExpectedSubscriptionId = $ExpectedSubscriptionId
            DeploymentPython   = $script:deploymentPython
            RunDicom           = $true
        }
        if ($SkipFhirExport) { $dicomArgs['SkipFhirExport'] = $true }
        if ($SkipFhir) { $dicomArgs['SkipFhir'] = $true }
        if ($RebuildContainers) { $dicomArgs['RebuildContainers'] = $true }
        if ($Tags.Count -gt 0) { $dicomArgs['Tags'] = $Tags }
        if ($ReusePatients) { $dicomArgs['ReusePatients'] = $true }
        if ($SourceResourceGroup) { $dicomArgs['SourceResourceGroup'] = $SourceResourceGroup }

        & "$ScriptDir\phase-1\deploy-fhir.ps1" @dicomArgs
        if ($LASTEXITCODE -ne 0) { throw "deploy-fhir.ps1 -RunDicom failed with exit code $LASTEXITCODE" }
    }
} else {
    Write-Host "  >>  Skipping DICOM (--SkipDicom)" -ForegroundColor DarkGray
}

# ============================================================================
# STEP 2c — FHIR $EXPORT (ensure data exists for HDS pipelines)
# ============================================================================

if (-not $Phase3 -and -not $Phase4 -and -not $Phase5 -and -not $Phase7 -and -not $SkipFhirExport -and ($ReusePatients -or $SkipFhir)) {
    Invoke-Step -StepName "Phase 1: FHIR `$export (catch-up)" `
        -Description "Export enriched existing FHIR data to ADLS Gen2 for HDS pipelines" -Action {
        $fhirServices = az resource list -g $ResourceGroupName --subscription $ExpectedSubscriptionId `
            --resource-type "Microsoft.HealthcareApis/workspaces/fhirservices" -o json | ConvertFrom-Json
        Assert-LastExternalCommandSucceeded "Discover FHIR service for catch-up export"
        if (-not $fhirServices) {
            Write-Host "  Skipping catch-up export: no FHIR service exists." -ForegroundColor DarkGray
            return
        }
        $exportArgs = @{
            ResourceGroupName  = $ResourceGroupName
            Location           = $Location
            AdminSecurityGroup = $AdminSecurityGroup
            ExpectedSubscriptionId = $ExpectedSubscriptionId
            DeploymentPython   = $script:deploymentPython
            InfraOnly          = $true
        }
        if ($Tags.Count -gt 0) { $exportArgs['Tags'] = $Tags }
        # InfraOnly has its own catch-up export; do not maintain a second exporter here.
        & "$ScriptDir/phase-1/deploy-fhir.ps1" @exportArgs
        Assert-LastExternalCommandSucceeded "deploy-fhir.ps1 catch-up export"
    }
}

# ============================================================================
# STEP 3 — FABRIC RTI PHASE 1
# ============================================================================

if (-not $Phase3 -and -not $Phase4 -and -not $Phase5 -and -not $Phase7 -and -not $SkipFabric -and -not $ReuseFabricRti) {
    Emit-PhaseTransition -Phase 2 -Label "Active Patient Telemetry" -StepCount 2
}

if (-not $Phase3 -and -not $Phase4 -and -not $Phase5 -and -not $Phase7 -and -not $SkipFabric -and -not $ReuseFabricRti) {
    Invoke-Step -StepName "Phase 2: Fabric RTI" `
        -Description "Eventhouse, KQL DB, Eventstream, FHIR export, and core telemetry dashboard" -Action {
        Write-Host "  This step will:" -ForegroundColor White
        Write-Host "    [1/6] Create Fabric workspace '$FabricWorkspaceName'" -ForegroundColor DarkGray
        Write-Host "    [2/6] Create Eventhouse + KQL Database" -ForegroundColor DarkGray
        Write-Host "    [3/6] Deploy KQL tables and functions" -ForegroundColor DarkGray
        Write-Host "    [4/6] Create Event Hub cloud connection" -ForegroundColor DarkGray
        Write-Host "    [5/6] Create Eventstream (telemetry ingest)" -ForegroundColor DarkGray
        if (-not $SkipFhirExport) {
            Write-Host "    [6/6] Run FHIR `$export to ADLS Gen2" -ForegroundColor DarkGray
        } else {
            Write-Host "    [6/6] FHIR `$export (skipped)" -ForegroundColor Yellow
        }
        Write-Host ""

        $fabricArgs = @{
            FabricWorkspaceName = $FabricWorkspaceName
            ResourceGroupName   = $ResourceGroupName
            Location            = $Location
        }
        if ($SkipFhirExport) { $fabricArgs['SkipFhirExport'] = $true }
        if ($Tags.Count -gt 0) { $fabricArgs['Tags'] = $Tags }

        & "$ScriptDir/deploy-fabric-rti.ps1" @fabricArgs
        if ($LASTEXITCODE -ne 0) { throw "deploy-fabric-rti.ps1 failed with exit code $LASTEXITCODE" }
    }
} else {
    $skipReason = if ($ReuseFabricRti) { "-ReuseFabricRti; live RTI resources retained" } else { "-SkipFabric" }
    Write-Host "  >>  Skipping Fabric RTI deployment ($skipReason)" -ForegroundColor DarkGray
}

# HDS source provisioning above is parallel but does not run ingestion. RTI
# enrichment creates shortcuts; storage-access-trusted-workspace.ps1 below starts
# the first clinical pipeline. Gate both after the final Phase 2 export.
if ($SnapshotFhirExportForDatabricks -and -not $Phase3 -and -not $Phase4 -and -not $Phase5 -and -not $Phase7) {
    Invoke-Step -StepName "Databricks: Preserve FHIR export" `
        -Description "Server-side snapshot of FHIR export before HDS ingestion" -Action {
        & "$ScriptDir/utilities/snapshot-fhir-export.ps1" -ResourceGroupName $ResourceGroupName `
            -SubscriptionId $ExpectedSubscriptionId -ReuseSnapshot:$SkipFhirExport
        Assert-LastExternalCommandSucceeded "Databricks FHIR export snapshot"
    }
}

if ($ScaffoldingOnly -and -not $SkipPhase7 -and -not $Teardown -and -not $Phase7 -and (-not $SkipFabric -or $ReuseFabricRti)) {
    $payerScaffoldArgs = @{
        FabricWorkspaceName        = $FabricWorkspaceName
        ResourceGroupName          = $ResourceGroupName
        Location                   = $Location
        PayerOpsEmail              = $PayerOpsEmail
        ClaimEventRatePerMinute    = $ClaimEventRatePerMinute
        Tags                       = $Tags
        ExpectedTenantId           = $ExpectedTenantId
        ExpectedSubscriptionId     = $ExpectedSubscriptionId
        SkipPayerRti               = [bool]$SkipPayerRti
        SkipPayerActivator         = [bool]$SkipPayerActivator
        SkipOpsAgent               = [bool]$SkipOpsAgent
        SkipGraphAgent             = [bool]$SkipGraphAgent
        SkipClaimEmulator          = $true
        SkipSnapshotMaterialization = $true
    }
    Start-PayerScaffoldDeployment -Arguments $payerScaffoldArgs
}

# ============================================================================
# STEP 4 — HDS SOURCE DEPLOYMENT (Microsoft v1.4.0)
# ============================================================================

if (-not $Phase3 -and -not $Phase4 -and -not $Phase5 -and -not $Phase7) {
    if ($SkipHdsSource) {
        Write-Host "  >>  Skipping Microsoft HDS source deployment (verified successful in continuation source)" -ForegroundColor DarkGray
    } else {
        Emit-PhaseTransition -Phase 3 -Label "HDS Source Deployment" -StepCount 2
        Write-StepHeader -Title "Phase 3: HDS Source Deployment" `
            -Description "Await parallel Microsoft HDS/DTT v1.4.0 source deployment"
        try {
            $hdsDuration = Wait-HdsSourceDeployment
            Write-StepResult -StepName "Phase 3: HDS Source Deployment" -Success $true -Duration $hdsDuration
        } catch {
            $hdsDuration = "$([math]::Round($script:hdsSourceTimer.Elapsed.TotalMinutes, 1)) min (parallel)"
            Write-StepResult -StepName "Phase 3: HDS Source Deployment" -Success $false `
                -Duration $hdsDuration -Detail $_.Exception.Message
            Write-Host "ERROR: Parallel HDS deployment failed. Stopping pipeline." -ForegroundColor Red
            Write-Summary -PhaseName "Failed"
            Pop-Location
            exit 1
        }

        Move-FabricNotebooksToFolder -FabricWorkspaceName $FabricWorkspaceName
    }

    if (-not $SkipHdsPipelines) {
        $Phase2 = $true
        Emit-PhaseTransition -Phase 2 -Label "Active Patient Telemetry" -StepCount 1
        if (-not $SkipRtiPhase2) {
            Invoke-Step -StepName "Phase 2: Fabric RTI Enrichment (auto)" `
                -Description "Bronze shortcut, clinical pipeline, KQL shortcuts, enriched alerts" -Action {
                $phase2Args = @{
                    Phase2              = $true
                    FabricWorkspaceName = $FabricWorkspaceName
                    ResourceGroupName   = $ResourceGroupName
                    Location            = $Location
                }
                if ($Tags.Count -gt 0) { $phase2Args['Tags'] = $Tags }
                & "$ScriptDir/deploy-fabric-rti.ps1" @phase2Args
                if ($LASTEXITCODE -ne 0) { throw "deploy-fabric-rti.ps1 -Phase2 failed with exit code $LASTEXITCODE" }
            }
        }

        Emit-PhaseTransition -Phase 3 -Label "HDS Bridge + Row Gates" -StepCount 1
        Invoke-Step -StepName "Phase 3: DICOM Shortcut + HDS Pipelines (auto)" `
            -Description "Shortcut for DICOM data, then run clinical, imaging, OMOP, and optional CMA pipelines" -Action {
            $hdsPipelineArgs = @{
                FabricWorkspaceName = $FabricWorkspaceName
                ResourceGroupName   = $ResourceGroupName
                ExpectedSubscriptionId = $ExpectedSubscriptionId
                DeploymentPython = $script:deploymentPython
            }
            if ($RequireBronzeClinicalFhir) { $hdsPipelineArgs['RequireClinicalFhirData'] = $true }
            if ($RequireBronzeImagingDicom) { $hdsPipelineArgs['RequireImagingDicomData'] = $true }
            if ($SkipImaging) { $hdsPipelineArgs['SkipImagingPipeline'] = $true }
            $global:LASTEXITCODE = 0
            & "$ScriptDir/phase-2/storage-access-trusted-workspace.ps1" @hdsPipelineArgs
            Assert-LastExternalCommandSucceeded "storage-access-trusted-workspace.ps1"
            Invoke-PostHdsRtiRefresh -WorkspaceName $FabricWorkspaceName -ResourceGroup $ResourceGroupName -DeploymentLocation $Location -ResourceTags $Tags
            Move-FabricNotebooksToFolder -FabricWorkspaceName $FabricWorkspaceName

            $omopReportDir = Join-Path $ScriptDir "phase-2\omop-research-report"
            if (Test-Path $omopReportDir) {
                Write-Host ""
                Write-Host "  --- OMOP Academic Research Dashboard ---" -ForegroundColor Cyan
                Write-Host "  ✓ OMOP Academic Research Dashboard artifacts staged for deployment" -ForegroundColor Green
                Write-Host "    (4 pages: Cohort Feasibility & Attrition, Clinical Journeys & Pathways," -ForegroundColor DarkGray
                Write-Host "     Comorbidity & Baseline Characteristics, Measurement Density & Outliers)" -ForegroundColor DarkGray
            }
        }
    } else {
        Write-Host "  >>  HDS source artifacts deployed; pipeline execution and row gates skipped." -ForegroundColor DarkGray
    }
}

# Continuation runs can skip the already-completed HDS pipeline step. They still
# need RTI Phase 2 enrichment: otherwise a resume with -SkipHdsPipelines refreshes
# only core Eventhouse/Eventstream assets and then downstream phases run against
# stale/missing Silver shortcuts and enriched alert functions.
if (-not $Phase3 -and -not $Phase4 -and -not $Phase5 -and -not $Phase7 -and $SkipHdsPipelines) {
    if (-not $SkipFabric -and -not $SkipRtiPhase2) {
        Emit-PhaseTransition -Phase 2 -Label "Active Patient Telemetry" -StepCount 1
        Invoke-Step -StepName "Phase 2: Fabric RTI Enrichment (resume)" `
            -Description "KQL shortcuts and enriched alerts; HDS pipelines already completed" -Action {
            $phase2Args = @{
                Phase2              = $true
                FabricWorkspaceName = $FabricWorkspaceName
                ResourceGroupName   = $ResourceGroupName
                Location            = $Location
            }
            if ($SilverLakehouseId) { $phase2Args['SilverLakehouseId'] = $SilverLakehouseId }
            if ($SilverLakehouseName) { $phase2Args['SilverLakehouseName'] = $SilverLakehouseName }
            if ($Tags.Count -gt 0) { $phase2Args['Tags'] = $Tags }

            & "$ScriptDir/deploy-fabric-rti.ps1" @phase2Args
            if ($LASTEXITCODE -ne 0) { throw "deploy-fabric-rti.ps1 -Phase2 failed with exit code $LASTEXITCODE" }
        }
    }
    $Phase2 = $true
}

# ============================================================================
# STEP 6 — DATA AGENTS (after Phase 2 + OMOP)
# ============================================================================

# Deploy Data Agents only after ontology exists. If ontology is enabled, Phase 4 deploys
# ClinicalDeviceOntology first and then creates/updates ontology-aware agents.
if ($Phase2 -and -not $SkipDataAgents) {
    if (-not $SkipOntology) {
        Write-Host "  >>  Deferring Data Agents until Phase 4 ontology is deployed" -ForegroundColor DarkGray
    } else {
        Invoke-Step -StepName "Phase 2: Data Agents" `
            -Description "Deploy Patient 360 + Clinical Triage agents (ontology explicitly skipped)" -Action {
            Write-Host "  ⚠ Deploying Data Agents without ontology because -SkipOntology is set" -ForegroundColor Yellow
            Write-Host "  This step will:" -ForegroundColor White
            Write-Host "    [1/2] Create/update Patient 360 Data Agent" -ForegroundColor DarkGray
            Write-Host "    [2/2] Create/update Clinical Triage Data Agent" -ForegroundColor DarkGray
            Write-Host "  Architecture: KQL (TelemetryRaw + AlertHistory) + Lakehouse (Silver tables)" -ForegroundColor DarkGray
            Write-Host ""

            $global:LASTEXITCODE = 0
            & "$ScriptDir\phase-2\deploy-data-agents.ps1" `
                -FabricWorkspaceName $FabricWorkspaceName `
                -IncludeDicomImaging:((-not $SkipImaging) -and (-not $SkipDicom))
            Assert-LastExternalCommandSucceeded "deploy-data-agents.ps1"
        }
    }
}

# ============================================================================
# STEP 7 — PHASE 3: COHORTING AGENT + DICOM VIEWER (FabricDicomCohortingToolkit)
# Requires: Gold OMOP pipeline completed, Silver + Gold lakehouses populated
# ============================================================================

if (-not $Phase5 -and -not $Phase7) { Emit-PhaseTransition -Phase 3 -Label "Multimodal Cohorting & Imaging" -StepCount 1 }

if (($Phase2 -or $Phase3) -and -not $SkipImaging) {
    # Phase 3 preflight: verify Gold OMOP lakehouse has data
    $runPhase3 = $true

    if ($Phase3 -or $Phase2) {
        Invoke-Step -StepName "Phase 3: Imaging & Reporting" `
            -Description "Cohorting Agent + DICOM Viewer (FabricDicomCohortingToolkit)" -Action {

            # Validate or bootstrap toolkit path
            $toolkit = Ensure-DicomToolkitRepo -Path $DicomToolkitPath
            if (-not $toolkit.Success) {
                throw $toolkit.Message
            }

            Write-Host "  ┌──────────────────────────────────────────────────────────────┐" -ForegroundColor Magenta
            Write-Host "  │  PHASE 3: FabricDicomCohortingToolkit Deployment            │" -ForegroundColor Magenta
            Write-Host "  └──────────────────────────────────────────────────────────────┘" -ForegroundColor Magenta
            Write-Host ""

            # Preflight: Check Gold OMOP lakehouse has data
            Write-Host "  --- PREFLIGHT: Gold OMOP Lakehouse Check ---" -ForegroundColor Cyan
            try {
                function Get-FabricTokenLocal {
                    $t = Get-CachedAccessToken "https://api.fabric.microsoft.com"
                    if ($t -is [System.Security.SecureString]) {
                        $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($t)
                        try { return [System.Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
                        finally { [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
                    }
                    return $t
                }
                $p3Token = Get-FabricTokenLocal
                $p3Headers = @{ Authorization = "Bearer $p3Token"; "Content-Type" = "application/json" }
                $p3Base = "https://api.fabric.microsoft.com/v1"

                function Invoke-P3FabricRest {
                    param(
                        [Parameter(Mandatory)][string]$Uri,
                        [string]$Method = 'GET',
                        [object]$Body = $null,
                        [string]$Label = 'Fabric request'
                    )
                    for ($attempt = 1; $attempt -le 8; $attempt++) {
                        try {
                            $p3Token = Get-FabricTokenLocal
                            $headers = @{ Authorization = "Bearer $p3Token"; "Content-Type" = "application/json" }
                            if ($Body -ne $null) {
                                return Invoke-RestMethod -Uri $Uri -Headers $headers -Method $Method -Body $Body -ErrorAction Stop
                            }
                            return Invoke-RestMethod -Uri $Uri -Headers $headers -Method $Method -ErrorAction Stop
                        } catch {
                            $statusCode = $null
                            try { $statusCode = [int]$_.Exception.Response.StatusCode } catch {}
                            $errBody = $_.ErrorDetails.Message
                            $isTransient = $statusCode -in @(403, 429, 500, 502, 503, 504) -and ($errBody -match 'RequestDeniedByInboundPolicy|Forbidden|Too Many Requests|Internal|Unavailable|Gateway' -or $statusCode -ne 403)
                            if ($isTransient -and $attempt -lt 8) {
                                $delay = [Math]::Min(15 * $attempt, 90)
                                Write-Host "  $Label transient HTTP ${statusCode}; retrying in ${delay}s... ($attempt/8)" -ForegroundColor Yellow
                                if ($errBody) { Write-Host "    $errBody" -ForegroundColor DarkGray }
                                Start-Sleep -Seconds $delay
                                continue
                            }
                            throw
                        }
                    }
                }

                $p3Ws = (Invoke-P3FabricRest -Uri "$p3Base/workspaces" -Label 'List workspaces').value |
                    Where-Object { $_.displayName -eq $FabricWorkspaceName }
                $p3WsId = $p3Ws.id

                $p3Items = (Invoke-P3FabricRest -Uri "$p3Base/workspaces/$p3WsId/items?type=Lakehouse" -Label 'List Phase 3 lakehouses').value
                $goldLh = $p3Items | Where-Object { $_.displayName -match 'gold_omop' } | Select-Object -First 1

                if (-not $goldLh) {
                    throw "Gold OMOP Lakehouse not found. Ensure the OMOP pipeline has completed before running Phase 3."
                }
                Write-Host "  ✓ Gold OMOP Lakehouse: $($goldLh.displayName) ($($goldLh.id))" -ForegroundColor Green
            } catch {
                Write-Host "  ✗ Gold OMOP preflight failed: $($_.Exception.Message)" -ForegroundColor Red
                throw "Phase 3 requires the Gold OMOP pipeline to have completed. Run the OMOP pipeline first."
            }

            # The imaging agent selects agent_imaging_summary and the agent_Imaging* functions in
            # the Eventhouse. Phase 7 creates the other grounding assets; on a fresh workspace this
            # step runs first, so create the imaging ones here (idempotent).
            $p3Kql = (Invoke-P3FabricRest -Uri "$p3Base/workspaces/$p3WsId/kqlDatabases" `
                -Label 'Find KQL database for imaging grounding').value | Select-Object -First 1
            if (-not $p3Kql) { throw "No KQL database in '$FabricWorkspaceName'; Phase 2 RTI must run before Phase 3." }
            $p3KustoUri = [string]$p3Kql.properties.queryServiceUri
            $p3KustoHeaders = @{ Authorization = "Bearer $(Get-CachedAccessToken $p3KustoUri)"; 'Content-Type' = 'application/json' }
            . (Join-Path $ScriptDir "phase-7/agent-grounding-backfills.ps1")
            Invoke-ImagingAgentGrounding -KustoUri $p3KustoUri -DatabaseName $p3Kql.displayName -KustoHeaders $p3KustoHeaders

            # Step 3a: Deploy Cohorting Data Agent
            Write-Host ""
            Write-Host "  --- Step 7a: Cohorting Data Agent ---" -ForegroundColor Cyan
            Write-Host "  Deploying HDS Multi-Layer Imaging Cohort Agent..." -ForegroundColor White
            Write-Host "    Source: $DicomToolkitPath/Deploy-DataAgent.ps1" -ForegroundColor DarkGray
            Write-Host ""

            $global:LASTEXITCODE = 0
            & "$DicomToolkitPath/Deploy-DataAgent.ps1" `
                -FabricWorkspaceName $FabricWorkspaceName `
                -WorkspaceId $p3WsId
            Assert-LastExternalCommandSucceeded "Phase 3 Deploy-DataAgent.ps1"
            $cohortAgents = (Invoke-P3FabricRest `
                -Uri "$p3Base/workspaces/$p3WsId/items?type=DataAgent" `
                -Label 'Find imaging cohort Data Agent').value
            $cohortAgent = $cohortAgents | Where-Object {
                $_.displayName -eq "HDS Multi-Layer Imaging Cohort Agent"
            } | Select-Object -First 1
            if (-not $cohortAgent) { throw "Imaging cohort Data Agent was not created" }
            $cohortPublishBody = @{
                publishedDescription = "Published imaging cohort configuration for $FabricWorkspaceName"
            } | ConvertTo-Json
            Invoke-P3FabricRest `
                -Uri "$p3Base/workspaces/$p3WsId/dataAgents/$($cohortAgent.id)/staging/publish" `
                -Method Post `
                -Body $cohortPublishBody `
                -Label 'Publish imaging cohort Data Agent' | Out-Null
            Write-Host "  ✓ Imaging cohort Data Agent published" -ForegroundColor Green

            Write-Host ""

            # ── DIAGNOSTIC CHECKPOINT: Before DICOM Viewer ──
            Write-Phase3Diagnostics -Checkpoint "PRE-VIEWER (7b)" -WorkspaceId $p3WsId

            # Step 3b: Deploy DICOM Viewer (Azure infra + OHIF)
            # Step 3b: Deploy DICOM Viewer FIRST (viewer URL needed by notebook)
            # Use the main Azure RG so all resources stay together
            $viewerRg = if ($DicomViewerResourceGroup -eq "rg-hds-dicom-viewer") { $ResourceGroupName } else { $DicomViewerResourceGroup }
            Write-Host "  --- Step 7b: DICOM Viewer ---" -ForegroundColor Cyan
            Write-Host "  Deploying OHIF Viewer + DICOMweb Proxy to Azure..." -ForegroundColor White
            Write-Host "    Resource Group: $viewerRg (shared with Phase 1)" -ForegroundColor DarkGray
            Write-Host ""

            $global:LASTEXITCODE = 0
            $dicomViewerArgs = @{
                ResourceGroup       = $viewerRg
                FabricWorkspaceName = $FabricWorkspaceName
                Location            = $Location
            }
            if (-not [string]::IsNullOrWhiteSpace($script:wsplAcaSubnetId)) {
                $dicomViewerArgs['InfrastructureSubnetId'] = $script:wsplAcaSubnetId
            }
            & "$DicomToolkitPath/dicom-viewer/Deploy-DicomViewer.ps1" @dicomViewerArgs
            Assert-LastExternalCommandSucceeded "Deploy-DicomViewer.ps1"

            Write-Host ""

            # Use the exact viewer host that passed deployment health. This may be
            # the SWA or the proxy-hosted fallback when azurestaticapps.net is unreachable.
            $ohifViewerBaseUrl = ""
            $viewerStateFile = Join-Path $DicomToolkitPath "dicom-viewer/state-tracking/.deployment-state.json"
            if (-not (Test-Path $viewerStateFile)) { throw "DICOM viewer deployment state is missing: $viewerStateFile" }
            try {
                $viewerState = Get-Content $viewerStateFile -Raw | ConvertFrom-Json
                $viewerHost = if ($viewerState.viewerUrl) { [string]$viewerState.viewerUrl } elseif ($viewerState.swaHostname) { "https://$($viewerState.swaHostname)" } else { "" }
                if ([string]::IsNullOrWhiteSpace($viewerHost)) { throw "Viewer state contains no healthy viewer URL." }
                $ohifViewerBaseUrl = "$($viewerHost.TrimEnd('/'))/viewer?StudyInstanceUIDs="
                Write-Host "  ✓ Verified OHIF Viewer URL: $ohifViewerBaseUrl ($($viewerState.viewerMode))" -ForegroundColor Green
            } catch {
                throw "Could not resolve the verified OHIF viewer URL from deployment state: $($_.Exception.Message)"
            }

            # Step 3c: Create Reporting Lakehouse + Materialize Notebook
            Write-Host "  --- Step 7c: Reporting Tables ---" -ForegroundColor Cyan
            Write-Host "  Creating reporting lakehouse and running materialization notebook..." -ForegroundColor White

            # Create reporting lakehouse if it doesn't exist
            $existingLh = (Invoke-P3FabricRest -Uri "$p3Base/workspaces/$p3WsId/lakehouses" -Label 'List reporting lakehouses').value |
                Where-Object { $_.displayName -eq "healthcare1_reporting_gold" }
            if (-not $existingLh) {
                Write-Host "  Creating healthcare1_reporting_gold lakehouse..." -ForegroundColor White
                $lhBody = '{"displayName":"healthcare1_reporting_gold","type":"Lakehouse"}'
                Invoke-P3FabricRest -Uri "$p3Base/workspaces/$p3WsId/items" -Method Post -Body $lhBody -Label 'Create reporting lakehouse' | Out-Null
                Write-Host "  ✓ Reporting lakehouse created" -ForegroundColor Green
            } else {
                Write-Host "  ✓ Reporting lakehouse already exists" -ForegroundColor Green
            }

            # Deploy + run notebook (pass explicit OHIF URL when available)
            $nbArgs = @{
                FabricWorkspaceName      = $FabricWorkspaceName
                WorkspaceId               = $p3WsId
                DicomViewerResourceGroup = $viewerRg
            }
            if ($ohifViewerBaseUrl) { $nbArgs['OhifViewerBaseUrl'] = $ohifViewerBaseUrl }
            $global:LASTEXITCODE = 0
            & "$DicomToolkitPath/deploy-notebook.ps1" @nbArgs
            Assert-LastExternalCommandSucceeded "deploy-notebook.ps1"
            Move-FabricNotebooksToFolder -FabricWorkspaceName $FabricWorkspaceName -WorkspaceId $p3WsId
            Write-Host ""

            # ── DIAGNOSTIC CHECKPOINT: After notebook materialization ──
            Write-Phase3Diagnostics -Checkpoint "POST-NOTEBOOK (7c)" -WorkspaceId $p3WsId -RequireReportingTables

            # Step 3d: Deploy Power BI Direct Lake Report
            Write-Host "  --- Step 7d: Power BI Imaging Report (Direct Lake) ---" -ForegroundColor Cyan
            $reportArgs = @{ FabricWorkspaceName = $FabricWorkspaceName }
            if ($ohifViewerBaseUrl) { $reportArgs['OhifViewerBaseUrl'] = $ohifViewerBaseUrl }
            $global:LASTEXITCODE = 0
            & "$DicomToolkitPath\Deploy-ImagingReport.ps1" @reportArgs
            Assert-LastExternalCommandSucceeded "Deploy-ImagingReport.ps1"
            Write-Host ""

            # ── DIAGNOSTIC CHECKPOINT: After PBI report, before final checks ──
            Write-Phase3Diagnostics -Checkpoint "POST-REPORT (7d)" -WorkspaceId $p3WsId

            # Step 3e: Add proxy MI to Fabric workspace + verify DICOM index
            Write-Host "  --- Step 7e: DICOM Viewer Permissions + Index ---" -ForegroundColor Cyan
            try {
                # Get proxy MI principal ID
                $proxyPrincipalId = az containerapp show -g $viewerRg -n "hds-dicom-proxy" `
                    --query "identity.principalId" -o tsv 2>$null
                if ($proxyPrincipalId) {
                    Write-Host "  Proxy MI: $proxyPrincipalId" -ForegroundColor DarkGray

                    # Add proxy MI as Contributor on Fabric workspace (for OneLake DFS reads)
                    # Check if already assigned
                    $existingRoles = (Invoke-P3FabricRest -Uri "$p3Base/workspaces/$p3WsId/roleAssignments" -Label 'List workspace role assignments').value
                    $alreadyAssigned = $existingRoles | Where-Object { $_.principal.id -eq $proxyPrincipalId }

                    if ($alreadyAssigned) {
                        Write-Host "  ✓ Proxy MI already has workspace access ($($alreadyAssigned.role))" -ForegroundColor Green
                    } else {
                        $roleBody = @{
                            principal = @{ id = $proxyPrincipalId; type = "ServicePrincipal" }
                            role = "Contributor"
                        } | ConvertTo-Json -Depth 3

                        Invoke-P3FabricRest -Uri "$p3Base/workspaces/$p3WsId/roleAssignments" `
                            -Method POST -Body $roleBody -Label 'Assign proxy workspace role' | Out-Null
                        Write-Host "  ✓ Added proxy MI as Contributor on workspace (required for OneLake DFS reads)" -ForegroundColor Green
                    }
                } else {
                    Write-Host "  ⚠ Could not find proxy MI — viewer may not have OneLake access" -ForegroundColor Yellow
                }

                # Check if DICOM index has studies
                $proxyFqdn = az containerapp show -g $viewerRg -n "hds-dicom-proxy" `
                    --query "properties.configuration.ingress.fqdn" -o tsv 2>$null
                if (-not $proxyFqdn) {
                    $viewerStateFile = Join-Path $DicomToolkitPath "dicom-viewer/state-tracking/.deployment-state.json"
                    if (Test-Path $viewerStateFile) {
                        try {
                            $viewerState = Get-Content $viewerStateFile -Raw | ConvertFrom-Json
                            if ($viewerState.proxyUrl) {
                                $proxyFqdn = ([uri]$viewerState.proxyUrl).Host
                                Write-Host "  Proxy FQDN recovered from deployment state: $proxyFqdn" -ForegroundColor DarkGray
                            }
                        } catch { }
                    }
                }
                if ($proxyFqdn) {
                    try {
                        # The DICOM proxy is an Azure Container App that scales to zero, so a
                        # cold start can exceed a single 10s probe. Warm it up with bounded
                        # retries before treating unreachability as a failure.
                        $healthResp = $null
                        $healthErr = $null
                        for ($healthAttempt = 1; $healthAttempt -le 6; $healthAttempt++) {
                            try {
                                $healthResp = Invoke-RestMethod -Uri "https://$proxyFqdn/health" -TimeoutSec 30
                                break
                            } catch {
                                $healthErr = $_
                                if ($healthAttempt -lt 6) {
                                    $healthDelay = [Math]::Min(30, 5 * $healthAttempt)
                                    Write-Host "  DICOM proxy warming up (cold start); retrying in ${healthDelay}s... ($healthAttempt/6)" -ForegroundColor Yellow
                                    Start-Sleep -Seconds $healthDelay
                                }
                            }
                        }
                        if ($null -eq $healthResp) { throw $healthErr }
                        $studyCount = $healthResp.studies
                        Write-Host "  DICOM index: $studyCount studies" -ForegroundColor $(if ($studyCount -gt 0) { 'Green' } else { 'Yellow' })

                        if ($studyCount -eq 0) {
                            # Auto-rebuild: the index was built in 3b before data was fully available
                            Write-Host "  ⚠ DICOM index is empty — auto-rebuilding from current Silver data..." -ForegroundColor Yellow

                            try {
                                $global:LASTEXITCODE = 0
                                $dicomRebuildArgs = @{
                                    ResourceGroup       = $viewerRg
                                    FabricWorkspaceName = $FabricWorkspaceName
                                    Location            = $Location
                                    SkipOhifBuild       = $true
                                    Force               = $true
                                }
                                if (-not [string]::IsNullOrWhiteSpace($script:wsplAcaSubnetId)) {
                                    $dicomRebuildArgs['InfrastructureSubnetId'] = $script:wsplAcaSubnetId
                                }
                                & "$DicomToolkitPath\dicom-viewer\Deploy-DicomViewer.ps1" @dicomRebuildArgs
                                Assert-LastExternalCommandSucceeded "Deploy-DicomViewer.ps1 -SkipOhifBuild -Force"

                                # Re-check after rebuild
                                Start-Sleep -Seconds 5
                                $healthResp2 = Invoke-RestMethod -Uri "https://$proxyFqdn/health" -TimeoutSec 30
                                $studyCount2 = $healthResp2.studies
                                if ($studyCount2 -gt 0) {
                                    Write-Host "  ✓ DICOM index rebuilt: $studyCount2 studies" -ForegroundColor Green
                                } else {
                                    Write-Host "  ⚠ Index still empty after rebuild. Manual rebuild:" -ForegroundColor Yellow
                                    Write-Host "    & `"$DicomToolkitPath\dicom-viewer\Deploy-DicomViewer.ps1`" ``" -ForegroundColor Cyan
                                    Write-Host "        -ResourceGroup `"$viewerRg`" ``" -ForegroundColor Cyan
                                    Write-Host "        -FabricWorkspaceName `"$FabricWorkspaceName`" ``" -ForegroundColor Cyan
                                    Write-Host "        -Location `"$Location`" -SkipOhifBuild -Force" -ForegroundColor Cyan
                                    throw "DICOM index is still empty after rebuild"
                                }
                            } catch {
                                Write-Host "  ⚠ Auto-rebuild failed: $($_.Exception.Message)" -ForegroundColor Yellow
                                Write-Host "    Manual rebuild:" -ForegroundColor Yellow
                                Write-Host "    & `"$DicomToolkitPath\dicom-viewer\Deploy-DicomViewer.ps1`" ``" -ForegroundColor Cyan
                                Write-Host "        -ResourceGroup `"$viewerRg`" ``" -ForegroundColor Cyan
                                Write-Host "        -FabricWorkspaceName `"$FabricWorkspaceName`" ``" -ForegroundColor Cyan
                                Write-Host "        -Location `"$Location`" -SkipOhifBuild -Force" -ForegroundColor Cyan
                                throw "DICOM index auto-rebuild failed: $($_.Exception.Message)"
                            }
                        }
                    } catch {
                        Write-Host "  ⚠ Could not reach proxy health endpoint" -ForegroundColor Yellow
                        throw "DICOM proxy health endpoint is not reachable: $($_.Exception.Message)"
                    }
                }
                else {
                    throw "DICOM proxy FQDN not found for hds-dicom-proxy"
                }
            } catch {
                Write-Host "  ⚠ Post-deploy check failed: $($_.Exception.Message)" -ForegroundColor Yellow
                throw
            }

            # ── DIAGNOSTIC CHECKPOINT: Final state after all Phase 3 steps ──
            Write-Phase3Diagnostics -Checkpoint "FINAL (Phase 3 complete)" -WorkspaceId $p3WsId
            Write-Host ""
        }
    }
}

# ============================================================================
# STEPS 8-9 — PHASE 4: ONTOLOGY + AGENT BINDING
# Requires: Silver Lakehouse populated, clinical pipeline completed,
#           Eventhouse with TelemetryRaw + AlertHistory tables
# ============================================================================

if (-not $Phase3 -and -not $Phase5 -and -not $Phase7) { Emit-PhaseTransition -Phase 4 -Label "Connected Semantic Intelligence" -StepCount 1 }

if (($Phase4 -or ($Phase2 -and -not $Phase3)) -and -not $SkipOntology) {
    Invoke-Step -StepName "Phase 4: Ontology" `
        -Description "Clinical pipeline check, ontology deployment, agent binding" -Action {

        function Get-FabricTokenLocal {
            $t = Get-CachedAccessToken "https://api.fabric.microsoft.com"
            if ($t -is [System.Security.SecureString]) {
                $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($t)
                try { return [System.Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
                finally { [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
            }
            return $t
        }

        function Invoke-P4Rest {
            param([Parameter(Mandatory)][string]$Uri, [string]$Method = 'GET', [object]$Body = $null)
            for ($attempt = 1; $attempt -le 6; $attempt++) {
                try {
                    $p4Token = Get-FabricTokenLocal
                    $headers = @{ Authorization = "Bearer $p4Token"; "Content-Type" = "application/json" }
                    if ($null -ne $Body) { return Invoke-RestMethod -Uri $Uri -Headers $headers -Method $Method -Body $Body -TimeoutSec 60 -ErrorAction Stop }
                    return Invoke-RestMethod -Uri $Uri -Headers $headers -Method $Method -TimeoutSec 60 -ErrorAction Stop
                } catch {
                    $sc = $null; try { $sc = [int]$_.Exception.Response.StatusCode } catch {}
                    $msg = if ($_.ErrorDetails.Message) { $_.ErrorDetails.Message } else { $_.Exception.Message }
                    $isTimeout = $msg -match 'HttpClient\.Timeout|TimeoutException|OperationCanceledException|timed out'
                    if (($isTimeout -or $sc -in @(429, 500, 502, 503, 504) -or ($sc -eq 403 -and $msg -match 'RequestDeniedByInboundPolicy|Forbidden')) -and $attempt -lt 6) {
                        $delay = [Math]::Min(15 * $attempt, 60)
                        Write-Host "    Fabric REST transient error ($($sc ?? 'timeout')) — retrying in ${delay}s ($attempt/6)..." -ForegroundColor Yellow
                        Start-Sleep -Seconds $delay
                        continue
                    }
                    throw
                }
            }
        }

        $p4Token = Get-FabricTokenLocal
        $p4Headers = @{ Authorization = "Bearer $p4Token"; "Content-Type" = "application/json" }
        $p4Base = "https://api.fabric.microsoft.com/v1"

        # Resolve workspace
        $p4Ws = (Invoke-P4Rest -Uri "$p4Base/workspaces").value |
            Where-Object { $_.displayName -eq $FabricWorkspaceName }
        if (-not $p4Ws) { throw "Workspace '$FabricWorkspaceName' not found" }
        $p4WsId = $p4Ws.id
        Write-Host "  ✓ Workspace: $FabricWorkspaceName ($p4WsId)" -ForegroundColor Green

        $existingP4Ontologies = @()
        try { $existingP4Ontologies = @((Invoke-P4Rest -Uri "$p4Base/workspaces/$p4WsId/ontologies").value) } catch {}
        $existingClinOnt = $existingP4Ontologies | Where-Object { $_.displayName -eq 'ClinicalDeviceOntology' } | Select-Object -First 1
        if ($existingClinOnt -and $SkipDataAgents -and -not $ReplaceOntology -and -not $Phase4) {
            Write-Host "  ✓ ClinicalDeviceOntology ($($existingClinOnt.id)) and clinical Data Agents already deployed; skipping Phase 4 on continuation." -ForegroundColor Green
            return
        }

        # ── Step 8a: Verify clinical pipeline has completed ──
        Write-Host ""
        Write-Host "  --- Step 8a: Clinical Pipeline Verification ---" -ForegroundColor Cyan

        $clinPipelineName = "healthcare1_msft_clinical_data_foundation_ingestion"
        $pipelines = (Invoke-P4Rest -Uri "$p4Base/workspaces/$p4WsId/items?type=DataPipeline").value
        $clinPipeline = $pipelines | Where-Object { $_.displayName -eq $clinPipelineName } | Select-Object -First 1

        $clinVerified = $false
        if ($clinPipeline) {
            $clinRuns = (Invoke-P4Rest -Uri "$p4Base/workspaces/$p4WsId/items/$($clinPipeline.id)/jobs/instances?limit=1").value
            if ($clinRuns -and $clinRuns[0].status -eq 'Completed') {
                Write-Host "  ✓ Clinical pipeline last run: Completed ($($clinRuns[0].endTimeUtc))" -ForegroundColor Green
                $clinVerified = $true
            } elseif ($clinRuns -and $clinRuns[0].status -eq 'InProgress') {
                Write-Host "  Clinical pipeline is still running — waiting..." -ForegroundColor Yellow
                $clinStart = Get-Date
                while ((New-TimeSpan -Start $clinStart).TotalMinutes -lt 30) {
                    Start-Sleep 30
                    $p4Token = Get-FabricTokenLocal
                    $p4Headers = @{ Authorization = "Bearer $p4Token"; "Content-Type" = "application/json" }
                    $clinRuns = (Invoke-RestMethod -Uri "$p4Base/workspaces/$p4WsId/items/$($clinPipeline.id)/jobs/instances?limit=1" -Headers $p4Headers).value
                    $clinElapsed = [math]::Round((New-TimeSpan -Start $clinStart).TotalMinutes, 1)
                    Write-Host "    [$clinElapsed min] Status: $($clinRuns[0].status)" -ForegroundColor DarkGray
                    if ($clinRuns[0].status -eq 'Completed') { $clinVerified = $true; break }
                    if ($clinRuns[0].status -in @('Failed', 'Cancelled')) { break }
                }
                if ($clinVerified) {
                    Write-Host "  ✓ Clinical pipeline completed" -ForegroundColor Green
                } else {
                    Write-Host "  ⚠ Clinical pipeline did not complete — ontology deployment will fail" -ForegroundColor Yellow
                }
            } elseif (-not $clinRuns) {
                Write-Host "  ⚠ Clinical pipeline has never been run — invoking now..." -ForegroundColor Yellow
                try {
                    Invoke-WebRequest -Method POST `
                        -Uri "$p4Base/workspaces/$p4WsId/items/$($clinPipeline.id)/jobs/Pipeline/instances" `
                        -Headers $p4Headers -UseBasicParsing | Out-Null
                    Write-Host "  Clinical pipeline invoked — waiting for completion..." -ForegroundColor White
                    $clinStart = Get-Date
                    while ((New-TimeSpan -Start $clinStart).TotalMinutes -lt 30) {
                        Start-Sleep 30
                        $p4Token = Get-FabricTokenLocal
                        $p4Headers = @{ Authorization = "Bearer $p4Token"; "Content-Type" = "application/json" }
                        $clinRuns = (Invoke-RestMethod -Uri "$p4Base/workspaces/$p4WsId/items/$($clinPipeline.id)/jobs/instances?limit=1" -Headers $p4Headers).value
                        $clinElapsed = [math]::Round((New-TimeSpan -Start $clinStart).TotalMinutes, 1)
                        Write-Host "    [$clinElapsed min] Status: $($clinRuns[0].status)" -ForegroundColor DarkGray
                        if ($clinRuns[0].status -eq 'Completed') { $clinVerified = $true; break }
                        if ($clinRuns[0].status -in @('Failed', 'Cancelled')) { break }
                    }
                    if ($clinVerified) {
                        Write-Host "  ✓ Clinical pipeline completed" -ForegroundColor Green
                    } else {
                        Write-Host "  ⚠ Clinical pipeline did not complete in time" -ForegroundColor Yellow
                    }
                } catch {
                    Write-Host "  ⚠ Could not invoke clinical pipeline: $($_.Exception.Message)" -ForegroundColor Yellow
                }
            } else {
                Write-Host "  ⚠ Clinical pipeline last status: $($clinRuns[0].status)" -ForegroundColor Yellow
            }
        } else {
            Write-Host "  ⚠ Clinical pipeline not found in workspace" -ForegroundColor Yellow
        }
        if (-not $clinVerified) {
            throw "Clinical pipeline was not verified as Completed; ontology deployment requires completed Silver clinical data"
        }


        # ── Step 8b: Materialize DeviceAssociation table ──
        Write-Host ""
        Write-Host "  --- Step 8b: DeviceAssociation Table ---" -ForegroundColor Cyan

        $deviceAssociationMaterialized = $false
        if ($SkipFabric) {
            Write-Host "  Bypassing DeviceAssociation table materialization (--SkipFabric active)" -ForegroundColor Yellow
        } else {
            Write-Host "  Materializing DeviceAssociation from Basic table (Silver Lakehouse)..." -ForegroundColor White

            # Find Silver Lakehouse
            $p4Token = Get-FabricTokenLocal
            $p4Headers = @{ Authorization = "Bearer $p4Token"; "Content-Type" = "application/json" }
            try {
                $p4Lakehouses = (Invoke-RestMethod -Uri "$p4Base/workspaces/$p4WsId/lakehouses" -Headers $p4Headers -ErrorAction Stop).value
            } catch {
                $p4StatusCode = $null
                try { $p4StatusCode = [int]$_.Exception.Response.StatusCode } catch {}
                if ($p4StatusCode -eq 404) {
                    $p4Lakehouses = (Invoke-RestMethod -Uri "$p4Base/workspaces/$p4WsId/items" -Headers $p4Headers -ErrorAction Stop).value | Where-Object { $_.type -eq 'Lakehouse' }
                } else {
                    throw $_
                }
            }
            $p4SilverLh = $p4Lakehouses | Where-Object { $_.displayName -match '[Ss]ilver' } | Select-Object -First 1

            if ($p4SilverLh) {
            $p4SilverLhId = $p4SilverLh.id
            Write-Host "  ✓ Silver Lakehouse: $($p4SilverLh.displayName) ($p4SilverLhId)" -ForegroundColor Green

            # Gold reporting lakehouse: DevicePayerOntology binds every entity and contextualization
            # here, so the projection notebook mirrors the Silver projections into it.
            $p4GoldLh = $p4Lakehouses | Where-Object { $_.displayName -match 'reporting_gold' } | Select-Object -First 1
            if (-not $p4GoldLh) { $p4GoldLh = $p4Lakehouses | Where-Object { $_.displayName -match '[Gg]old' } | Select-Object -First 1 }
            $p4GoldLhId = if ($p4GoldLh) { $p4GoldLh.id } else { "" }
            if ($p4GoldLhId) {
                Write-Host "  ✓ Gold Lakehouse: $($p4GoldLh.displayName) ($p4GoldLhId)" -ForegroundColor Green
            } else {
                Write-Host "  ! Gold Lakehouse not found — payer ontology projections will not be mirrored" -ForegroundColor Yellow
            }

            # Read the notebook content
            $daNotebookPath = Join-Path $ScriptDir "fabric-rti\sql\create-device-association-table.ipynb"
            if (Test-Path $daNotebookPath) {
                # Load the projection notebook from the repository so the deployed notebook and the
                # checked-in notebook can never drift. The notebook ships with empty placeholders.
                $daIpynbJson = Get-Content -Path $daNotebookPath -Raw
                # Placeholders live inside JSON string literals, so their quotes are backslash-escaped.
                $daIpynbJson = $daIpynbJson.Replace('WORKSPACE_ID = \"\"', "WORKSPACE_ID = \`"$p4WsId\`"")
                # Replace the longer mirror token first; it contains LAKEHOUSE_ID.
                $daIpynbJson = $daIpynbJson.Replace('MIRROR_LAKEHOUSE_ID = \"\"', "MIRROR_LAKEHOUSE_ID = \`"$p4GoldLhId\`"")
                $daIpynbJson = $daIpynbJson.Replace('LAKEHOUSE_ID = \"\"', "LAKEHOUSE_ID = \`"$p4SilverLhId\`"")

                # The graph-model loader reads zero rows from the change-data-feed enabled HDS Silver
                # Patient/Device tables and cannot resolve an edge whose source node table lives in a
                # different lakehouse from the edge table, so these projections are load-bearing.
                if ($daIpynbJson -notmatch 'PatientOntology') {
                    throw "Projection notebook is missing the PatientOntology projection required by the ontology graph bindings"
                }
                $daIpynbBase64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($daIpynbJson))

                # Check for existing notebook and delete
                $p4Items = $null
                for ($listAttempt = 1; $listAttempt -le 8; $listAttempt++) {
                    try {
                        $p4Token = Get-FabricTokenLocal
                        $p4Headers = @{ Authorization = "Bearer $p4Token"; "Content-Type" = "application/json" }
                        $p4Items = (Invoke-RestMethod -Uri "$p4Base/workspaces/$p4WsId/items" -Headers $p4Headers -ErrorAction Stop).value
                        break
                    } catch {
                        $listStatusCode = $null
                        try { $listStatusCode = [int]$_.Exception.Response.StatusCode } catch {}
                        $listBody = $_.ErrorDetails.Message
                        if (($listStatusCode -in @(429, 500, 502, 503, 504) -or $listStatusCode -eq 403) -and $listAttempt -lt 8) {
                            $delay = [Math]::Min(15 * $listAttempt, 90)
                            Write-Host "    Fabric item list transient HTTP $listStatusCode — retrying in ${delay}s... ($listAttempt/8)" -ForegroundColor Yellow
                            if ($listBody) { Write-Host $listBody -ForegroundColor DarkGray }
                            Start-Sleep $delay
                            continue
                        }
                        throw $_
                    }
                }
                $existingDaNb = $p4Items | Where-Object { $_.displayName -match '^create_device_association_table(_\d+)?$' -and $_.type -eq "Notebook" }
                if ($existingDaNb) {
                    if ($existingDaNb -is [array]) { $existingDaNb = $existingDaNb[0] }
                    Write-Host "  Deleting existing notebook..." -ForegroundColor DarkGray
                    try {
                        Invoke-RestMethod -Uri "$p4Base/workspaces/$p4WsId/items/$($existingDaNb.id)" -Headers $p4Headers -Method Delete
                    } catch {
                        Write-Host "  ⚠ Could not delete notebook: $($_.Exception.Message)" -ForegroundColor Yellow
                    }
                    Start-Sleep 5
                }

                $daNotebookDisplayName = "create_device_association_table"

                # Create notebook
                $daNbBody = @{
                    displayName = $daNotebookDisplayName
                    type = "Notebook"
                    definition = @{
                        format = "ipynb"
                        parts = @(
                            @{
                                path = "artifact.content.ipynb"
                                payload = $daIpynbBase64
                                payloadType = "InlineBase64"
                            }
                        )
                    }
                } | ConvertTo-Json -Depth 5

                $daNbCreated = $false
                for ($attempt = 1; $attempt -le 8; $attempt++) {
                    try {
                        $p4Token = Get-FabricTokenLocal
                        $p4Headers = @{ Authorization = "Bearer $p4Token"; "Content-Type" = "application/json" }
                        $daNbResp = Invoke-WebRequest -Uri "$p4Base/workspaces/$p4WsId/items" `
                            -Headers $p4Headers -Method Post -Body $daNbBody -UseBasicParsing -ErrorAction Stop
                        if ($daNbResp.StatusCode -eq 202) {
                            $daNbLocation = [string]($daNbResp.Headers["Location"] | Select-Object -First 1)
                            $daNbOpId = [string]($daNbResp.Headers["x-ms-operation-id"] | Select-Object -First 1)
                            if ([string]::IsNullOrWhiteSpace($daNbLocation) -and -not [string]::IsNullOrWhiteSpace($daNbOpId)) {
                                $daNbLocation = "$p4Base/operations/$daNbOpId"
                            }
                            if ($daNbLocation) {
                                for ($poll = 0; $poll -lt 30; $poll++) {
                                    Start-Sleep 5
                                    $p4Token = Get-FabricTokenLocal
                                    $p4Headers = @{ Authorization = "Bearer $p4Token"; "Content-Type" = "application/json" }
                                    $daOp = Invoke-RestMethod -Uri $daNbLocation -Headers $p4Headers -ErrorAction Stop
                                    if ($daOp.status -eq "Succeeded") { break }
                                    if ($daOp.status -in @("Failed", "Cancelled")) { throw "DeviceAssociation notebook create LRO $($daOp.status): $($daOp | ConvertTo-Json -Compress)" }
                                }
                            } else {
                                Start-Sleep 10
                            }
                        }
                        $daNbCreated = $true
                        break
                    } catch {
                        $errCode = $null
                        try { $errCode = [int]$_.Exception.Response.StatusCode } catch {}
                        $errBody = $_.ErrorDetails.Message
                        if ($errCode -eq 409) {
                            if ($attempt -lt 3) {
                                Write-Host "    409 Conflict (Name Reservation Lock) — retrying in 10s ($attempt/3)" -ForegroundColor Yellow
                                Start-Sleep 10
                            } else {
                                $timestamp = Get-Date -Format "yyyyMMddHHmmss"
                                $daNotebookDisplayName = "create_device_association_table_$timestamp"
                                Write-Host "    409 Conflict persisted. Bypassing lock by suffixing notebook to: $daNotebookDisplayName" -ForegroundColor Cyan
                                $daNbBodyObj = $daNbBody | ConvertFrom-Json
                                $daNbBodyObj.displayName = $daNotebookDisplayName
                                $daNbBody = $daNbBodyObj | ConvertTo-Json -Depth 5
                            }
                        } elseif (($errCode -in @(429, 500, 502, 503, 504) -or $errCode -eq 403) -and $attempt -lt 8) {
                            $delay = [Math]::Min(15 * $attempt, 90)
                            Write-Host "    Notebook create transient HTTP $errCode — retrying in ${delay}s... ($attempt/8)" -ForegroundColor Yellow
                            if ($errBody) { Write-Host $errBody -ForegroundColor DarkGray }
                            Start-Sleep $delay
                        } else { throw }
                    }
                }

                if ($daNbCreated) {
                    # Find the notebook and run it
                    $p4Token = Get-FabricTokenLocal
                    $p4Headers = @{ Authorization = "Bearer $p4Token"; "Content-Type" = "application/json" }
                    $daNb = (Invoke-RestMethod -Uri "$p4Base/workspaces/$p4WsId/items" -Headers $p4Headers).value |
                        Where-Object { $_.type -eq "Notebook" -and $_.displayName -eq $daNotebookDisplayName }
                    Move-FabricNotebooksToFolder -FabricWorkspaceName $FabricWorkspaceName -WorkspaceId $p4WsId
                    if ($daNb) {
                        Write-Host "  Running notebook (attached to Silver Lakehouse)..." -ForegroundColor White
                        try {
                            $runBody = @{
                                executionData = @{
                                    defaultLakehouse = @{
                                        id = $p4SilverLhId
                                        workspaceId = $p4WsId
                                    }
                                }
                            } | ConvertTo-Json -Depth 5
                            Invoke-WebRequest -Method POST `
                                -Uri "$p4Base/workspaces/$p4WsId/items/$($daNb.id)/jobs/instances?jobType=RunNotebook" `
                                -Headers $p4Headers -Body $runBody -UseBasicParsing | Out-Null
                            Write-Host "  ✓ DeviceAssociation notebook invoked" -ForegroundColor Green

                            # Wait for notebook to complete (~1-2 min)
                            $daStart = Get-Date
                            while ((New-TimeSpan -Start $daStart).TotalMinutes -lt 10) {
                                Start-Sleep 15
                                $p4Token = Get-FabricTokenLocal
                                $p4Headers = @{ Authorization = "Bearer $p4Token"; "Content-Type" = "application/json" }
                                try {
                                    $remainingPollSeconds = [Math]::Max(1, [Math]::Ceiling(600 - (New-TimeSpan -Start $daStart).TotalSeconds))
                                    $daJobs = (Invoke-RestMethod -Uri "$p4Base/workspaces/$p4WsId/items/$($daNb.id)/jobs/instances?limit=1" -Headers $p4Headers -TimeoutSec ([Math]::Min(30, $remainingPollSeconds)) -ErrorAction Stop).value
                                } catch {
                                    $jobStatusCode = $null
                                    try { $jobStatusCode = [int]$_.Exception.Response.StatusCode } catch {}
                                    $jobBody = $_.ErrorDetails.Message
                                    if ($jobStatusCode -in @(429, 500, 502, 503, 504) -or ($jobStatusCode -eq 403 -and $jobBody -match "RequestDeniedByInboundPolicy")) {
                                        Write-Host "    DeviceAssociation job status transient HTTP $jobStatusCode — retrying..." -ForegroundColor Yellow
                                        continue
                                    }
                                    $networkException = $_.Exception
                                    $recoverableTransport = $false
                                    $tlsFailure = $false
                                    while ($networkException) {
                                        if ($networkException -is [System.Security.Authentication.AuthenticationException]) { $tlsFailure = $true }
                                        if ($networkException -is [System.IO.IOException] -or $networkException -is [System.Net.Sockets.SocketException] -or $networkException -is [System.TimeoutException] -or $networkException -is [System.OperationCanceledException]) { $recoverableTransport = $true }
                                        $networkException = $networkException.InnerException
                                    }
                                    if (-not $jobStatusCode -and $recoverableTransport -and -not $tlsFailure) {
                                        Write-Host "    DeviceAssociation job status transient transport error — retrying within deadline..." -ForegroundColor Yellow
                                        continue
                                    }
                                    throw $_
                                }
                                if ($daJobs -and $daJobs[0].status -eq 'Completed') {
                                    Write-Host "  ✓ DeviceAssociation table materialized" -ForegroundColor Green
                                    $deviceAssociationMaterialized = $true
                                    break
                                } elseif ($daJobs -and $daJobs[0].status -in @('Failed', 'Cancelled')) {
                                    throw "DeviceAssociation notebook $($daJobs[0].status)"
                                }
                                $daElapsed = [math]::Round((New-TimeSpan -Start $daStart).TotalMinutes, 1)
                                Write-Host "    [$daElapsed min] Notebook: $($daJobs[0].status)" -ForegroundColor DarkGray
                            }
                            if (-not $deviceAssociationMaterialized) {
                                throw "DeviceAssociation notebook did not complete within 10 minutes"
                            }
                        } catch {
                            throw "Could not run DeviceAssociation notebook: $($_.Exception.Message)"
                        }
                    }
                    else {
                        throw "DeviceAssociation notebook was created but not found for execution"
                    }
                }
                else {
                    throw "DeviceAssociation notebook item was not created"
                }
            } else {
                throw "Notebook source not found at: $daNotebookPath"
            }
        } else {
            throw "Silver Lakehouse not found — cannot materialize DeviceAssociation"
        }
    }

        if (-not $SkipFabric -and -not $deviceAssociationMaterialized) {
            throw "DeviceAssociation table was not materialized"
        }

        # ── Step 8c: Deploy Ontology ──
        Write-Host ""
        Write-Host "  --- Step 8c: Ontology Deployment ---" -ForegroundColor Cyan
        Write-Host "  Deploying ClinicalDeviceOntology (DevicePayerOntology follows the Phase 6 Gold materialization)..." -ForegroundColor White

        Invoke-Step -StepName "Phase 4: Ontology Deployment" -Description "Deploying the clinical ontology" -Action {
            Write-Host "  Deploying ClinicalDeviceOntology (clinical device graph only)..." -ForegroundColor White

            # FHIR and DICOM families are always projected and bound. -SkipFhir/-SkipDicom only skip
            # loading (a continuation passes them after an earlier run loaded the data), and HDS
            # creates every Silver table, so a family that was never loaded yields empty entities.
            $clinicalOntologyArgs = @{
                FabricWorkspaceName = $FabricWorkspaceName
                OntologyName        = "ClinicalDeviceOntology"
                IncludeFhir         = $true
                IncludeDicom        = $true
                IncludeTelemetry    = [bool](-not $SkipFabric)
                IncludeGold         = $false
                ReplaceExisting     = [bool]$ReplaceOntology
            }
            $global:LASTEXITCODE = 0
            & "$ScriptDir\phase-4\deploy-ontology.ps1" @clinicalOntologyArgs
            Assert-LastExternalCommandSucceeded "deploy-ontology.ps1 ClinicalDeviceOntology"
            Write-Host ""
        }

        # ── Step 8d: Deploy ontology-aware clinical Data Agents ──
        if (-not $SkipDataAgents) {
            Write-Host "  --- Step 8d: Ontology-Aware Clinical Data Agents ---" -ForegroundColor Cyan
            Invoke-Step -StepName "Phase 4: Ontology-Aware Data Agents" `
                -Description "Deploy Patient 360 + Clinical Triage after ClinicalDeviceOntology exists" -Action {
                Write-Host "  This step will:" -ForegroundColor White
                Write-Host "    [1/2] Create/update Patient 360 Data Agent with ClinicalDeviceOntology" -ForegroundColor DarkGray
                Write-Host "    [2/2] Create/update Clinical Triage Data Agent with ClinicalDeviceOntology" -ForegroundColor DarkGray
                Write-Host "  Architecture: KQL + Silver Lakehouse + ClinicalDeviceOntology" -ForegroundColor DarkGray
                Write-Host ""

                $global:LASTEXITCODE = 0
                & "$ScriptDir\phase-2\deploy-data-agents.ps1" `
                    -FabricWorkspaceName $FabricWorkspaceName `
                    -IncludeDicomImaging:((-not $SkipImaging) -and (-not $SkipDicom))
                Assert-LastExternalCommandSucceeded "deploy-data-agents.ps1"
            }
            Write-Host ""
        }

        # ── Step 8d: Bind ontologies to the right Data Agents ──
        Write-Host "  --- Step 8d: Agent Ontology Binding ---" -ForegroundColor Cyan

        $clinicalAgentNames = @("Patient 360", "Clinical Triage")
        if (-not $SkipImaging) { $clinicalAgentNames += "HDS Multi-Layer Imaging Cohort Agent" }

        Add-OntologyDatasourceToAgents -WorkspaceId $p4WsId `
            -OntologyName "ClinicalDeviceOntology" `
            -AgentNames $clinicalAgentNames `
            -UserDescription "Clinical device semantic layer for Patient, Device, Encounter, Condition, MedicationRequest, Observation, ImagingStudy, DeviceAssociation, and real-time DeviceTelemetry." `
            -DataSourceInstructions "Use this ontology for clinical device vocabulary and relationship grounding only. It maps Patient↔Device, Patient→Encounter, Patient→Condition, Patient→Observation, Patient→MedicationRequest, Patient→ImagingStudy, and Device→DeviceTelemetry across Lakehouse and Eventhouse sources. Clinical alerts remain available through the KQL/Data Activator path (fn_ClinicalAlerts / ClinicalAlertActivator) rather than this ontology until Fabric exposes actionable AlertHistory ontology import diagnostics. The actual patient-device assignment rows and patient home/location demographics must still be queried from the Lakehouse dbo.Basic and dbo.Patient tables. Do not use it for payer/claims reasoning." `
            -RemoveOntologyNames @("DevicePayerOntology") `
            -EntityTypes @("Patient", "Encounter", "Condition", "MedRequest", "Observation", "ImagingStudy", "Device", "DeviceAssoc", "DeviceTelemetry")

        Write-Host ""
    }
}

    # ============================================================================
    # PHASE 5 — Bedside Alerting & Action
    # ============================================================================

    Emit-PhaseTransition -Phase 5 -Label "Bedside Alerting & Action" -StepCount 1

    # ── Step 9: Data Activator ──
    Invoke-Step -StepName "Phase 5: Data Activator" `
        -Description "Reflex item with KQL source and email alerting rule" -Action {

        if ($SkipActivator) {
            Write-Host "  ⚠ Skipping Activator deployment (-SkipActivator is set)" -ForegroundColor Yellow
            return
        }

        function Get-FabricTokenLocal {
            $t = Get-CachedAccessToken "https://api.fabric.microsoft.com"
            if ($t -is [System.Security.SecureString]) {
                $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($t)
                try { return [System.Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
                finally { [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
            }
            return $t
        }

        if (-not $AlertEmail) {
            Write-Host "  ⚠ No -AlertEmail specified — skipping Activator deployment" -ForegroundColor Yellow
            Write-Host "    Re-run with -AlertEmail 'nurse@hospital.com' to enable email alerts" -ForegroundColor DarkGray
        } else {
            Write-Host "  Alert email:     $AlertEmail" -ForegroundColor White
            Write-Host "  Tier threshold:  $AlertTierThreshold" -ForegroundColor White
            Write-Host "  Cooldown:        $AlertCooldownMinutes min" -ForegroundColor White

            $p4Token = Get-FabricTokenLocal
            $p4Headers = @{ Authorization = "Bearer $p4Token"; "Content-Type" = "application/json" }
            $p4Base = "https://api.fabric.microsoft.com/v1"

            function Test-FabricTransientError {
                param([object]$StatusCode, [string]$ErrorText = "")
                $status = $null
                try { if ($null -ne $StatusCode) { $status = [int]$StatusCode } } catch { return $false }
                if ($status -in @(429, 500, 502, 503, 504)) { return $true }
                return ($status -eq 403 -and $ErrorText -match 'RequestDeniedByInboundPolicy|inbound communication policy|Forbidden')
            }

            function Invoke-P4ActivatorRest {
                param(
                    [Parameter(Mandatory)][string]$Uri,
                    [string]$Method = 'GET',
                    [object]$Body = $null,
                    [string]$Label = 'Fabric request'
                )
                for ($attempt = 1; $attempt -le 8; $attempt++) {
                    try {
                        $token = Get-FabricTokenLocal
                        $headers = @{ Authorization = "Bearer $token"; "Content-Type" = "application/json" }
                        if ($Body -ne $null) { return Invoke-RestMethod -Uri $Uri -Headers $headers -Method $Method -Body $Body -ErrorAction Stop }
                        return Invoke-RestMethod -Uri $Uri -Headers $headers -Method $Method -ErrorAction Stop
                    } catch {
                        $statusCode = $null
                        try { $statusCode = [int]$_.Exception.Response.StatusCode } catch {}
                        $errBody = if ($_.ErrorDetails -and $_.ErrorDetails.Message) { $_.ErrorDetails.Message } else { $_.Exception.Message }
                        if ((Test-FabricTransientError -StatusCode $statusCode -ErrorText $errBody) -and $attempt -lt 8) {
                            $delay = [Math]::Min(15 * $attempt, 90)
                            Write-Host "  $Label transient HTTP ${statusCode}; retrying in ${delay}s... ($attempt/8)" -ForegroundColor Yellow
                            if ($errBody) { Write-Host "    $errBody" -ForegroundColor DarkGray }
                            Start-Sleep -Seconds $delay
                            continue
                        }
                        throw
                    }
                }
            }

            function Invoke-P4ActivatorWeb {
                param(
                    [Parameter(Mandatory)][string]$Uri,
                    [string]$Method = 'GET',
                    [object]$Body = $null,
                    [string]$Label = 'Fabric request'
                )
                for ($attempt = 1; $attempt -le 8; $attempt++) {
                    try {
                        $token = Get-FabricTokenLocal
                        $headers = @{ Authorization = "Bearer $token"; "Content-Type" = "application/json" }
                        if ($Body -ne $null) { return Invoke-WebRequest -Uri $Uri -Headers $headers -Method $Method -Body $Body -UseBasicParsing -ErrorAction Stop }
                        return Invoke-WebRequest -Uri $Uri -Headers $headers -Method $Method -UseBasicParsing -ErrorAction Stop
                    } catch {
                        $statusCode = $null
                        try { $statusCode = [int]$_.Exception.Response.StatusCode } catch {}
                        $errBody = if ($_.ErrorDetails -and $_.ErrorDetails.Message) { $_.ErrorDetails.Message } else { $_.Exception.Message }
                        if ((Test-FabricTransientError -StatusCode $statusCode -ErrorText $errBody) -and $attempt -lt 8) {
                            $delay = [Math]::Min(15 * $attempt, 90)
                            Write-Host "  $Label transient HTTP ${statusCode}; retrying in ${delay}s... ($attempt/8)" -ForegroundColor Yellow
                            if ($errBody) { Write-Host "    $errBody" -ForegroundColor DarkGray }
                            Start-Sleep -Seconds $delay
                            continue
                        }
                        throw
                    }
                }
            }

            # Resolve workspace ID
            $p4Workspaces = (Invoke-P4ActivatorRest -Uri "$p4Base/workspaces" -Label 'List workspaces').value
            $p4Ws = $p4Workspaces | Where-Object { $_.displayName -eq $FabricWorkspaceName } | Select-Object -First 1
            if (-not $p4Ws) {
                throw "Workspace '$FabricWorkspaceName' not found — cannot deploy Activator"
            }
            $p4WsId = $p4Ws.id

            $reflexName = "ClinicalAlertActivator"

            # Check for existing Reflex
            $p4Items = (Invoke-P4ActivatorRest -Uri "$p4Base/workspaces/$p4WsId/items" -Label 'List workspace items').value
            $existingReflex = $p4Items | Where-Object { $_.displayName -eq $reflexName -and $_.type -eq 'Reflex' }

            $reflexId = $null
            if ($existingReflex) {
                if ($existingReflex -is [array]) { $existingReflex = $existingReflex[0] }
                $reflexId = $existingReflex.id
                Write-Host "  ✓ Reflex '$reflexName' already exists ($reflexId) — skipping re-deploy." -ForegroundColor Green
                return
            }

            # Discover KQL Database for KQL source (itemId must be KQL DB, not Eventhouse)
            $p4KqlDbs = (Invoke-P4ActivatorRest -Uri "$p4Base/workspaces/$p4WsId/kqlDatabases" -Label 'List KQL databases').value
            $p4KqlDb = $p4KqlDbs | Where-Object { $_.displayName -match 'Masimo' } | Select-Object -First 1
            if (-not $p4KqlDb) { $p4KqlDb = $p4KqlDbs | Select-Object -First 1 }
            if ($p4KqlDb -is [array]) { $p4KqlDb = $p4KqlDb[0] }

            if (-not $p4KqlDb) {
                throw "No KQL Database found — cannot configure ClinicalAlertActivator data source"
            } else {
                Write-Host "  ✓ KQL Database: $($p4KqlDb.displayName) ($($p4KqlDb.id))" -ForegroundColor Green

                # Generate GUIDs for entities
                $containerId   = [guid]::NewGuid().ToString()
                $kqlSourceId   = [guid]::NewGuid().ToString()
                $eventViewId   = [guid]::NewGuid().ToString()
                $objectViewId  = [guid]::NewGuid().ToString()
                $attrDeviceId  = [guid]::NewGuid().ToString()
                $attrAlertTier = [guid]::NewGuid().ToString()
                $attrSpo2Id    = [guid]::NewGuid().ToString()
                $attrPrId      = [guid]::NewGuid().ToString()
                $attrPatientId = [guid]::NewGuid().ToString()
                $attrMessageId = [guid]::NewGuid().ToString()

                $ruleApplied = $false
                $kqlQuery = "fn_ClinicalAlerts($AlertCooldownMinutes) | where alert_tier in ('CRITICAL', 'URGENT') | project device_id, alert_tier, spo2, pr, patient_name, message, alert_time"

                # Build instance strings as raw JSON (PowerShell ConvertTo-Json corrupts nested instance strings)
                $srcEvtInst = '{"templateId":"SourceEvent","templateVersion":"1.1","steps":[{"name":"SourceEventStep","id":"' + [guid]::NewGuid().ToString() + '","rows":[{"name":"SourceSelector","kind":"SourceReference","arguments":[{"name":"entityId","type":"string","value":"' + $kqlSourceId + '"}]}]}]}'
                $idPartInst = '{"templateId":"IdentityPartAttribute","templateVersion":"1.1","steps":[{"name":"IdPartStep","id":"' + [guid]::NewGuid().ToString() + '","rows":[{"name":"TypeAssertion","kind":"TypeAssertion","arguments":[{"name":"op","type":"string","value":"Text"},{"name":"format","type":"string","value":""}]}]}]}'

                function New-BasicAttrInstance([string]$evId, [string]$fieldName, [string]$dataType) {
                    '{"templateId":"BasicEventAttribute","templateVersion":"1.1","steps":[{"name":"EventSelectStep","id":"' + [guid]::NewGuid().ToString() + '","rows":[{"name":"EventSelector","kind":"Event","arguments":[{"kind":"EventReference","type":"complex","arguments":[{"name":"entityId","type":"string","value":"' + $evId + '"}],"name":"event"}]},{"name":"EventFieldSelector","kind":"EventField","arguments":[{"name":"fieldName","type":"string","value":"' + $fieldName + '"}]}]},{"name":"EventComputeStep","id":"' + [guid]::NewGuid().ToString() + '","rows":[{"name":"TypeAssertion","kind":"TypeAssertion","arguments":[{"name":"op","type":"string","value":"' + $dataType + '"},{"name":"format","type":"string","value":""}]}]}]}'
                }

                # Build entities array (KQL source uses itemId+workspaceId, NOT targetUniqueIdentifier)
                $entities = @(
                    @{uniqueIdentifier=$containerId; payload=@{name="Clinical Alerts";type="kqlQueries"}; type="container-v1"},
                    @{uniqueIdentifier=$kqlSourceId; payload=@{name="fn_ClinicalAlerts"; runSettings=@{executionIntervalInSeconds=($AlertCooldownMinutes*60)}; query=@{queryString=$kqlQuery}; eventhouseItem=@{itemId=$p4KqlDb.id; workspaceId=$p4WsId; itemType="KustoDatabase"}; parentContainer=@{targetUniqueIdentifier=$containerId}}; type="kqlSource-v1"},
                    @{uniqueIdentifier=$eventViewId; payload=@{name="Clinical alert events"; parentContainer=@{targetUniqueIdentifier=$containerId}; definition=@{type="Event"; instance=$srcEvtInst}}; type="timeSeriesView-v1"},
                    @{uniqueIdentifier=$objectViewId; payload=@{name="Device"; parentContainer=@{targetUniqueIdentifier=$containerId}; definition=@{type="Object"}}; type="timeSeriesView-v1"},
                    @{uniqueIdentifier=$attrDeviceId; payload=@{name="device_id"; parentObject=@{targetUniqueIdentifier=$objectViewId}; parentContainer=@{targetUniqueIdentifier=$containerId}; definition=@{type="Attribute"; instance=$idPartInst}}; type="timeSeriesView-v1"},
                    @{uniqueIdentifier=$attrAlertTier; payload=@{name="alert_tier"; parentObject=@{targetUniqueIdentifier=$objectViewId}; parentContainer=@{targetUniqueIdentifier=$containerId}; definition=@{type="Attribute"; instance=(New-BasicAttrInstance $eventViewId "alert_tier" "Text")}}; type="timeSeriesView-v1"},
                    @{uniqueIdentifier=$attrSpo2Id; payload=@{name="spo2"; parentObject=@{targetUniqueIdentifier=$objectViewId}; parentContainer=@{targetUniqueIdentifier=$containerId}; definition=@{type="Attribute"; instance=(New-BasicAttrInstance $eventViewId "spo2" "Number")}}; type="timeSeriesView-v1"},
                    @{uniqueIdentifier=$attrPrId; payload=@{name="pr"; parentObject=@{targetUniqueIdentifier=$objectViewId}; parentContainer=@{targetUniqueIdentifier=$containerId}; definition=@{type="Attribute"; instance=(New-BasicAttrInstance $eventViewId "pr" "Number")}}; type="timeSeriesView-v1"},
                    @{uniqueIdentifier=$attrPatientId; payload=@{name="patient_name"; parentObject=@{targetUniqueIdentifier=$objectViewId}; parentContainer=@{targetUniqueIdentifier=$containerId}; definition=@{type="Attribute"; instance=(New-BasicAttrInstance $eventViewId "patient_name" "Text")}}; type="timeSeriesView-v1"},
                    @{uniqueIdentifier=$attrMessageId; payload=@{name="message"; parentObject=@{targetUniqueIdentifier=$objectViewId}; parentContainer=@{targetUniqueIdentifier=$containerId}; definition=@{type="Attribute"; instance=(New-BasicAttrInstance $eventViewId "message" "Text")}}; type="timeSeriesView-v1"}
                )

                $entitiesJson = ConvertTo-Json -InputObject $entities -Depth 30 -Compress

                # Build rule entity as raw JSON using EventTrigger v1.2.4 (reverse-engineered from portal-created rule)
                # Key differences from docs: EventTrigger not AttributeTrigger, OnEveryValue not EachTime,
                # no parentObject, email fields use EventFieldReference arrays, context uses NameReferencePair
                function FR([string]$f) { '{"arguments":[{"name":"fieldName","type":"string","value":"'+$f+'"}],"kind":"EventFieldReference","type":"complex"}' }
                function NR([string]$f) { '{"arguments":[{"name":"name","type":"string","value":"'+$f+'"},{"arguments":[{"name":"fieldName","type":"string","value":"'+$f+'"}],"kind":"EventFieldReference","name":"reference","type":"complexReference"}],"kind":"NameReferencePair","type":"complex"}' }

                $ruleInst = '{"templateId":"EventTrigger","templateVersion":"1.2.4","steps":[' +
                    '{"id":"' + [guid]::NewGuid().ToString() + '","name":"FieldsDefaultsStep","rows":[{"arguments":[{"arguments":[{"name":"entityId","type":"string","value":"' + $eventViewId + '"}],"kind":"EventReference","name":"event","type":"complex"}],"kind":"Event","name":"EventSelector"}]},' +
                    '{"id":"' + [guid]::NewGuid().ToString() + '","name":"EventDetectStep","rows":[{"arguments":[],"kind":"OnEveryValue","name":"OnEveryValue"}]},' +
                    '{"id":"' + [guid]::NewGuid().ToString() + '","name":"ActStep","rows":[{"arguments":[' +
                        '{"name":"messageLocale","type":"string","value":"en-us"},' +
                        '{"name":"sentTo","type":"array","values":[{"type":"string","value":"' + $AlertEmail + '"}]},' +
                        '{"name":"copyTo","type":"array","values":[]},' +
                        '{"name":"bCCTo","type":"array","values":[]},' +
                        '{"name":"subject","type":"array","values":[{"name":"string","type":"string","value":"CLINICAL ALERT - SpO2 low on "},' + (FR 'device_id') + ']},' +
                        '{"name":"headline","type":"array","values":[' + (FR 'alert_tier') + ',{"name":"string","type":"string","value":" ALERT: "},' + (FR 'patient_name') + ',{"name":"string","type":"string","value":" - SpO2 "},' + (FR 'spo2') + ']},' +
                        '{"name":"optionalMessage","type":"array","values":[{"name":"string","type":"string","value":"SpO2: "},' + (FR 'spo2') + ',{"name":"string","type":"string","value":"% | PR: "},' + (FR 'pr') + ',{"name":"string","type":"string","value":" bpm | "},' + (FR 'message') + ']},' +
                        '{"name":"additionalInformation","type":"array","values":[' + (NR 'device_id') + ',' + (NR 'alert_tier') + ',' + (NR 'spo2') + ',' + (NR 'pr') + ',' + (NR 'patient_name') + ',' + (NR 'message') + ']}' +
                    '],"kind":"EmailMessage","name":"EmailBinding"}]}' +
                ']}'

                $ruleEntityJson = '{"uniqueIdentifier":"' + [guid]::NewGuid().ToString() + '","payload":{"name":"Clinical alert events alert","parentContainer":{"targetUniqueIdentifier":"' + $containerId + '"},"definition":{"type":"Rule","instance":"' + ($ruleInst -replace '"', '\"') + '","settings":{"shouldRun":true,"shouldApplyRuleOnUpdate":true}}},"type":"timeSeriesView-v1"}'

                # Append rule entity to the serialized array
                $fullEntitiesJson = $entitiesJson.TrimEnd(']') + ',' + $ruleEntityJson + ']'

                # Serialize data pipeline entities without rule (Create Item rejects EventTrigger rules)
                $entitiesNoRuleB64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($entitiesJson))

                if (-not $reflexId) {
                    # Step 1: Create Reflex with data pipeline only
                    $createBody = @{
                        displayName = $reflexName
                        description = "Clinical alert activator: emails $AlertEmail on $AlertTierThreshold+ alerts from fn_ClinicalAlerts($AlertCooldownMinutes)."
                        type = "Reflex"
                        definition = @{ parts = @(@{path="ReflexEntities.json"; payload=$entitiesNoRuleB64; payloadType="InlineBase64"}) }
                    } | ConvertTo-Json -Depth 10

                    try {
                        $rResp = Invoke-P4ActivatorWeb -Uri "$p4Base/workspaces/$p4WsId/items" `
                            -Method POST -Body $createBody -Label 'Create ClinicalAlertActivator'
                        if ($rResp.StatusCode -eq 201) {
                            $reflexId = ($rResp.Content | ConvertFrom-Json).id
                            Write-Host "  ✓ Reflex created with KQL pipeline: $reflexName ($reflexId)" -ForegroundColor Green
                        } elseif ($rResp.StatusCode -eq 202) {
                            $rOpId = $rResp.Headers["x-ms-operation-id"]
                            if ($rOpId -is [array]) { $rOpId = $rOpId[0] }
                            Write-Host "  Provisioning..." -ForegroundColor DarkGray
                            for ($poll = 0; $poll -lt 30; $poll++) {
                                Start-Sleep 5
                                $p4Token = Get-FabricTokenLocal
                                $p4Headers = @{ Authorization = "Bearer $p4Token"; "Content-Type" = "application/json" }
                                $op = Invoke-P4ActivatorRest -Uri "$p4Base/operations/$rOpId" -Label 'Poll Reflex create operation'
                                if ($op.status -ne 'Running') { break }
                            }
                            Start-Sleep 3
                            $p4Items2 = (Invoke-P4ActivatorRest -Uri "$p4Base/workspaces/$p4WsId/items" -Label 'Refresh workspace items').value
                            $reflex = $p4Items2 | Where-Object { $_.displayName -eq $reflexName -and $_.type -eq 'Reflex' }
                            if ($reflex -is [array]) { $reflex = $reflex[0] }
                            if ($reflex) {
                                $reflexId = $reflex.id
                                Write-Host "  ✓ Reflex created with KQL pipeline: $reflexName ($reflexId)" -ForegroundColor Green
                            } else {
                                throw "Reflex create operation completed but '$reflexName' was not found"
                            }
                        }
                    } catch {
                        $errMsg = $_.Exception.Message
                        try { $errMsg = ($_.ErrorDetails.Message | ConvertFrom-Json).message } catch {}
                        throw "Could not create Reflex: $errMsg"
                    }
                }
                if (-not $reflexId) { throw "Reflex '$reflexName' was not created" }

                # Step 2: Add email rule via updateDefinition (Create Item rejects EventTrigger with KQL source)
                if ($reflexId) {
                    Write-Host "  Adding email rule (EventTrigger v1.2.4 → $AlertEmail)..." -ForegroundColor White
                    Start-Sleep 5
                    try {
                        $p4Token = Get-FabricTokenLocal
                        $p4Headers = @{ Authorization = "Bearer $p4Token"; "Content-Type" = "application/json" }
                        $fullB64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($fullEntitiesJson))
                        $updateBody = @{ definition = @{ parts = @(@{path="ReflexEntities.json"; payload=$fullB64; payloadType="InlineBase64"}) } } | ConvertTo-Json -Depth 10
                        $ruleResp = Invoke-P4ActivatorWeb -Method POST `
                            -Uri "$p4Base/workspaces/$p4WsId/items/$reflexId/updateDefinition" `
                            -Body $updateBody -Label 'Update ClinicalAlertActivator definition'
                        if ($ruleResp.StatusCode -notin @(200, 202)) { throw "Rule update returned HTTP $($ruleResp.StatusCode)" }
                        $ruleApplied = $true
                        Write-Host "  ✓ Email rule added (shouldRun=true)" -ForegroundColor Green
                    } catch {
                        $ruleErr = $_.Exception.Message
                        try { $ruleErr = ($_.ErrorDetails.Message | ConvertFrom-Json).message } catch {}
                        throw "Could not push rule: $ruleErr"
                    }
                }
            }

            if ($reflexId -and $ruleApplied) {
                Write-Host ""
                Write-Host "  ╔═══════════════════════════════════════════════════════╗" -ForegroundColor Green
                Write-Host "  ║  ✓ Data Activator deployed!                          ║" -ForegroundColor Green
                Write-Host "  ╚═══════════════════════════════════════════════════════╝" -ForegroundColor Green
                Write-Host ""
                Write-Host "  Reflex:     $reflexName ($reflexId)" -ForegroundColor White
                Write-Host "  KQL source: fn_ClinicalAlerts($AlertCooldownMinutes) every ${AlertCooldownMinutes}min" -ForegroundColor White
                Write-Host "  Object:     Device (keyed by device_id)" -ForegroundColor White
                Write-Host "  Attributes: alert_tier, spo2, pr, patient_name, message" -ForegroundColor White
                Write-Host "  Rule:       Email $AlertEmail on every alert event" -ForegroundColor White
            }
            else {
                throw "ClinicalAlertActivator was not fully deployed"
            }
        }

        Write-Host ""
    }

# ============================================================================
# PHASE 6 — Population Health & Quality
# Materializes Gold star schema tables, computes CMS quality measures,
# Star Ratings, HCC risk adjustment, readmission risk ML model,
# cost & utilization analytics, and deploys the Population Health &
# Quality Dashboard Power BI report (10 pages).
# Requires: Silver Lakehouse populated with FHIR data (including
#           ExplanationOfBenefit, Coverage, Condition, Observation,
#           MedicationRequest, Immunization tables)
# ============================================================================

if (-not $Phase3 -and -not $Phase4 -and -not $Phase7) {
Emit-PhaseTransition -Phase 6 -Label "CMS Quality & Performance" -StepCount 1

    Invoke-Step -StepName "Phase 6: CMS Quality Measures" `
        -Description "Claims materialization, quality measures, payer ontology, Power BI report" -Action {

        if ($SkipQualityMeasures) {
            Write-Host "  ⚠ Skipping CMS Quality Measures (-SkipQualityMeasures is set)" -ForegroundColor Yellow
            return
        }

        function Get-FabricTokenLocal {
            $t = Get-CachedAccessToken "https://api.fabric.microsoft.com"
            if ($t -is [System.Security.SecureString]) {
                $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($t)
                try { return [System.Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
                finally { [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
            }
            return $t
        }

        function Get-P5FabricHttpError {
            param([Parameter(Mandatory)]$ErrorRecord)

            $statusCode = $null
            try {
                if ($null -ne $ErrorRecord.Exception.Response.StatusCode) {
                    $statusCode = [int]$ErrorRecord.Exception.Response.StatusCode
                }
            } catch {}
            if ($null -eq $statusCode) {
                try {
                    if ($null -ne $ErrorRecord.Exception.Response.StatusCode.value__) {
                        $statusCode = [int]$ErrorRecord.Exception.Response.StatusCode.value__
                    }
                } catch {}
            }

            $textParts = @()
            try { if ($ErrorRecord.ErrorDetails.Message) { $textParts += [string]$ErrorRecord.ErrorDetails.Message } } catch {}
            try { if ($ErrorRecord.Exception.Message) { $textParts += [string]$ErrorRecord.Exception.Message } } catch {}
            try {
                $responseContent = $ErrorRecord.Exception.Response.Content
                if ($responseContent) {
                    $responseText = $responseContent.ReadAsStringAsync().GetAwaiter().GetResult()
                    if ($responseText) { $textParts += [string]$responseText }
                }
            } catch {}
            try {
                $responseStream = $ErrorRecord.Exception.Response.GetResponseStream()
                if ($responseStream) {
                    $reader = [System.IO.StreamReader]::new($responseStream)
                    try {
                        $responseText = $reader.ReadToEnd()
                        if ($responseText) { $textParts += [string]$responseText }
                    } finally {
                        $reader.Dispose()
                    }
                }
            } catch {}

            $errText = ($textParts |
                Where-Object { -not [string]::IsNullOrWhiteSpace($_) } |
                Select-Object -Unique) -join "`n"

            if ($null -eq $statusCode -and $errText -match '(?i)\b(403|429|500|502|503|504)\b') {
                $statusCode = [int]$Matches[1]
            }

            [pscustomobject]@{
                StatusCode = $statusCode
                Text = $errText
            }
        }

        function Test-P5FabricTransientError {
            param(
                [AllowNull()][object]$StatusCode,
                [AllowNull()][string]$ErrorText
            )

            $status = $null
            try {
                if ($null -ne $StatusCode) { $status = [int]$StatusCode }
            } catch {
                return $false
            }

            if ($status -in @(429, 500, 502, 503, 504)) { return $true }
            if ($null -eq $status -and $ErrorText -match '(?i)HttpClient\.Timeout|TimeoutException|OperationCanceledException|The request was canceled due to the configured HttpClient\.Timeout') { return $true }
            if ($status -ne 403) { return $false }

            return ($ErrorText -match '(?i)RequestDeniedByInboundPolicy|inbound communication policy|Response status code does not indicate success:\s*403\s*\(Forbidden\)|HTTP\s*403\s*\(Forbidden\)|\b403\s+Forbidden\b')
        }

        function Invoke-P5FabricRest {
            param(
                [Parameter(Mandatory)][string]$Uri,
                [string]$Method = 'GET',
                [object]$Body = $null,
                [string]$Label = 'Fabric request'
            )
            for ($attempt = 1; $attempt -le 8; $attempt++) {
                try {
                    $token = Get-FabricTokenLocal
                    $headers = @{ Authorization = "Bearer $token"; "Content-Type" = "application/json" }
                    if ($Body -ne $null) {
                        return Invoke-RestMethod -Uri $Uri -Headers $headers -Method $Method -Body $Body -ErrorAction Stop
                    }
                    return Invoke-RestMethod -Uri $Uri -Headers $headers -Method $Method -ErrorAction Stop
                } catch {
                    $fabricError = Get-P5FabricHttpError -ErrorRecord $_
                    $isTransient = Test-P5FabricTransientError -StatusCode $fabricError.StatusCode -ErrorText $fabricError.Text
                    if ($isTransient -and $attempt -lt 8) {
                        $delay = [Math]::Min(15 * $attempt, 90)
                        $statusLabel = if ($null -ne $fabricError.StatusCode) { $fabricError.StatusCode } else { 'unknown' }
                        Write-Host "  $Label transient HTTP ${statusLabel}; retrying in ${delay}s... ($attempt/8)" -ForegroundColor Yellow
                        if ($fabricError.Text.Trim()) { Write-Host "    $($fabricError.Text.Trim())" -ForegroundColor DarkGray }
                        Start-Sleep -Seconds $delay
                        continue
                    }
                    if ($fabricError.Text.Trim()) { throw "$Label failed (HTTP $($fabricError.StatusCode)): $($fabricError.Text.Trim())" }
                    throw
                }
            }
        }

        function Invoke-P5FabricWeb {
            param(
                [Parameter(Mandatory)][string]$Uri,
                [string]$Method = 'GET',
                [object]$Body = $null,
                [string]$Label = 'Fabric request'
            )
            for ($attempt = 1; $attempt -le 8; $attempt++) {
                try {
                    $token = Get-FabricTokenLocal
                    $headers = @{ Authorization = "Bearer $token"; "Content-Type" = "application/json" }
                    if ($Body -ne $null) {
                        return Invoke-WebRequest -Uri $Uri -Headers $headers -Method $Method -Body $Body -UseBasicParsing -ErrorAction Stop
                    }
                    return Invoke-WebRequest -Uri $Uri -Headers $headers -Method $Method -UseBasicParsing -ErrorAction Stop
                } catch {
                    $fabricError = Get-P5FabricHttpError -ErrorRecord $_
                    $isTransient = Test-P5FabricTransientError -StatusCode $fabricError.StatusCode -ErrorText $fabricError.Text
                    if ($isTransient -and $attempt -lt 8) {
                        $delay = [Math]::Min(15 * $attempt, 90)
                        $statusLabel = if ($null -ne $fabricError.StatusCode) { $fabricError.StatusCode } else { 'unknown' }
                        Write-Host "  $Label transient HTTP ${statusLabel}; retrying in ${delay}s... ($attempt/8)" -ForegroundColor Yellow
                        if ($fabricError.Text.Trim()) { Write-Host "    $($fabricError.Text.Trim())" -ForegroundColor DarkGray }
                        Start-Sleep -Seconds $delay
                        continue
                    }
                    if ($fabricError.Text.Trim()) { throw "$Label failed (HTTP $($fabricError.StatusCode)): $($fabricError.Text.Trim())" }
                    throw
                }
            }
        }

        function New-P5ItemDefinitionFromDirectory {
            param(
                [Parameter(Mandatory)][string]$ItemDirectory,
                [Parameter(Mandatory)][string]$Format,
                [hashtable]$Replacements = @{}
            )
            if (-not (Test-Path $ItemDirectory)) { throw "Fabric artifact directory not found: $ItemDirectory" }
            $root = (Resolve-Path $ItemDirectory).Path
            $parts = @()
            foreach ($file in Get-ChildItem -Path $root -Recurse -File | Sort-Object FullName) {
                $relativePath = $file.FullName.Substring($root.Length).TrimStart([IO.Path]::DirectorySeparatorChar, [IO.Path]::AltDirectorySeparatorChar) -replace '\\', '/'
                $content = [IO.File]::ReadAllText($file.FullName)
                foreach ($key in $Replacements.Keys) { $content = $content.Replace([string]$key, [string]$Replacements[$key]) }
                $parts += @{ path = $relativePath; payload = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($content)); payloadType = 'InlineBase64' }
            }
            if ($parts.Count -eq 0) { throw "Fabric artifact directory is empty: $ItemDirectory" }
            return @{ format = $Format; parts = $parts }
        }

        function Wait-P5ItemByName {
            param([string]$Type, [string]$DisplayName)
            for ($attempt = 1; $attempt -le 24; $attempt++) {
                $item = (Invoke-P5FabricRest -Uri "$p5Base/workspaces/$p5WsId/items?type=$Type" -Label "Resolve $DisplayName").value |
                    Where-Object { $_.displayName -eq $DisplayName } | Select-Object -First 1
                if ($item -and $item.id) { return $item }
                Start-Sleep -Seconds 5
            }
            throw "Fabric $Type '$DisplayName' did not become visible."
        }

        function Wait-P5FabricOperation {
            param(
                [Parameter(Mandatory)][object]$Response,
                [Parameter(Mandatory)][string]$Label
            )
            if ([int]$Response.StatusCode -ne 202) { return }
            $location = [string]($Response.Headers['Location'] | Select-Object -First 1)
            if ([string]::IsNullOrWhiteSpace($location)) {
                $opId = [string]($Response.Headers['x-ms-operation-id'] | Select-Object -First 1)
                if (-not [string]::IsNullOrWhiteSpace($opId)) { $location = "$p5Base/operations/$opId" }
            }
            if ([string]::IsNullOrWhiteSpace($location)) { throw "$Label returned HTTP 202 without a Location or x-ms-operation-id header." }
            for ($attempt = 1; $attempt -le 60; $attempt++) {
                Start-Sleep -Seconds 5
                $operation = Invoke-P5FabricRest -Uri $location -Label "$Label operation"
                $status = [string]$operation.status
                if ($status -eq 'Succeeded') { return }
                if ($status -in @('Failed', 'Cancelled')) {
                    $detail = $operation | ConvertTo-Json -Depth 30 -Compress
                    throw "$Label operation $status`: $detail"
                }
            }
            throw "$Label operation did not complete within 5 minutes."
        }

        function Invoke-P5PowerBiRest {
            param(
                [Parameter(Mandatory)][string]$Uri,
                [string]$Method = 'GET',
                [object]$Body = $null,
                [string]$Label = 'Power BI request'
            )
            for ($attempt = 1; $attempt -le 5; $attempt++) {
                try {
                    $token = Get-CachedAccessToken "https://analysis.windows.net/powerbi/api"
                    $headers = @{ Authorization = "Bearer $token"; "Content-Type" = "application/json" }
                    if ($Body -ne $null) { return Invoke-RestMethod -Uri $Uri -Headers $headers -Method $Method -Body $Body -ErrorAction Stop }
                    return Invoke-RestMethod -Uri $Uri -Headers $headers -Method $Method -ErrorAction Stop
                } catch {
                    $errorInfo = Get-P5FabricHttpError -ErrorRecord $_
                    $isTransient = Test-P5FabricTransientError -StatusCode $errorInfo.StatusCode -ErrorText $errorInfo.Text
                    if ($isTransient -and $attempt -lt 5) {
                        $delay = [Math]::Min(15 * $attempt, 60)
                        Write-Host "  $Label transient failure; retrying in ${delay}s... ($attempt/5)" -ForegroundColor Yellow
                        Start-Sleep -Seconds $delay
                        continue
                    }
                    throw
                }
            }
        }

        function Invoke-P5PowerBiWeb {
            param(
                [Parameter(Mandatory)][string]$Uri,
                [string]$Method = 'GET',
                [object]$Body = $null,
                [string]$Label = 'Power BI request'
            )
            for ($attempt = 1; $attempt -le 5; $attempt++) {
                try {
                    $token = Get-CachedAccessToken "https://analysis.windows.net/powerbi/api"
                    $headers = @{ Authorization = "Bearer $token"; "Content-Type" = "application/json" }
                    if ($Body -ne $null) { return Invoke-WebRequest -Uri $Uri -Headers $headers -Method $Method -Body $Body -UseBasicParsing -ErrorAction Stop }
                    return Invoke-WebRequest -Uri $Uri -Headers $headers -Method $Method -UseBasicParsing -ErrorAction Stop
                } catch {
                    $errorInfo = Get-P5FabricHttpError -ErrorRecord $_
                    $isTransient = Test-P5FabricTransientError -StatusCode $errorInfo.StatusCode -ErrorText $errorInfo.Text
                    if ($isTransient -and $attempt -lt 5) {
                        $delay = [Math]::Min(15 * $attempt, 60)
                        Write-Host "  $Label transient failure; retrying in ${delay}s... ($attempt/5)" -ForegroundColor Yellow
                        Start-Sleep -Seconds $delay
                        continue
                    }
                    throw
                }
            }
        }

        $p5Token = Get-FabricTokenLocal
        $p5Headers = @{ Authorization = "Bearer $p5Token"; "Content-Type" = "application/json" }
        $p5Base = "https://api.fabric.microsoft.com/v1"

        # Resolve workspace
        $p5Ws = (Invoke-P5FabricRest -Uri "$p5Base/workspaces" -Label 'List workspaces').value |
            Where-Object { $_.displayName -eq $FabricWorkspaceName }
        if (-not $p5Ws) { throw "Workspace '$FabricWorkspaceName' not found" }
        $p5WsId = $p5Ws.id
        Write-Host "  Workspace: $FabricWorkspaceName ($p5WsId)" -ForegroundColor Green

        # ── Step 10a: Upload and run materialization notebook ──
        Write-Host ""
        Write-Host "  --- Step 10a: Claims & Quality Materialization ---" -ForegroundColor Cyan

        $qualityNotebookPath = Join-Path $ScriptDir "phase-5\materialize_claims_quality.py"
        $qualityNotebookCompleted = $false
        if (Test-Path $qualityNotebookPath) {
            $pyContent = Get-Content $qualityNotebookPath -Raw

            # Build a minimal ipynb from the Python source
            $cellSource = ($pyContent -split "`n") | ForEach-Object { "$_`n" }
            $ipynbJson = @{
                nbformat = 4; nbformat_minor = 5
                metadata = @{
                    language_info = @{ name = "python" }
                    kernel_info = @{ name = "synapse_pyspark" }
                    "microsoft.fabric" = @{
                        lakehouse = @{ known_lakehouses = @() }
                    }
                }
                cells = @(
                    @{
                        cell_type = "code"; source = $cellSource
                        metadata = @{}; outputs = @(); execution_count = $null
                    }
                )
            } | ConvertTo-Json -Depth 10

            $ipynbB64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($ipynbJson))

            # Create or update the notebook in Fabric
            $nbName = "NB_Materialize_Claims_Quality"
            $p5Token = Get-FabricTokenLocal
            $p5Headers = @{ Authorization = "Bearer $p5Token"; "Content-Type" = "application/json" }
            $existingNbs = (Invoke-P5FabricRest -Uri "$p5Base/workspaces/$p5WsId/items?type=Notebook" -Label 'List materialization notebooks').value
            $existingNb = $existingNbs | Where-Object { $_.displayName -eq $nbName } | Select-Object -First 1

            $createBodyObj = @{
                displayName = $nbName
                type = "Notebook"
                definition = @{
                    format = "ipynb"
                    parts = @(@{ path = "artifact.content.ipynb"; payload = $ipynbB64; payloadType = "InlineBase64" })
                }
            }

            if ($existingNb -and $existingNb.id) {
                Write-Host "  Notebook '$nbName' exists — updating definition..." -ForegroundColor White
                $updateBody = @{
                    definition = @{
                        format = "ipynb"
                        parts = @(@{ path = "artifact.content.ipynb"; payload = $ipynbB64; payloadType = "InlineBase64" })
                    }
                } | ConvertTo-Json -Depth 10
                try {
                    $nbUpdateResp = Invoke-P5FabricWeb -Method POST -Uri "$p5Base/workspaces/$p5WsId/items/$($existingNb.id)/updateDefinition" `
                        -Body $updateBody -Label 'Update materialization notebook'
                    Wait-P5FabricOperation -Response $nbUpdateResp -Label 'Update materialization notebook'
                    $nbId = $existingNb.id
                } catch {
                    $updateStatus = (Get-P5FabricHttpError -ErrorRecord $_).StatusCode
                    if ($updateStatus -eq 404) {
                        Write-Host "  Existing notebook id was not runnable/updatable — creating a fresh materialization notebook." -ForegroundColor Yellow
                        $existingNb = $null
                    } else {
                        throw
                    }
                }
            } elseif ($existingNb) {
                Write-Host "  Existing notebook listing had no item id — creating a fresh materialization notebook." -ForegroundColor Yellow
                $existingNb = $null
            }

            if (-not $nbId) {
                Write-Host "  Creating notebook '$nbName'..." -ForegroundColor White
                $createBody = $createBodyObj | ConvertTo-Json -Depth 10
                try {
                    $createResp = Invoke-P5FabricWeb -Method POST -Uri "$p5Base/workspaces/$p5WsId/items" `
                        -Body $createBody -Label 'Create materialization notebook'
                    Wait-P5FabricOperation -Response $createResp -Label 'Create materialization notebook'
                } catch {
                    $createStatus = (Get-P5FabricHttpError -ErrorRecord $_).StatusCode
                    if ($createStatus -eq 409) {
                        $nbName = "NB_Materialize_Claims_Quality_$(Get-Date -Format 'yyyyMMddHHmmss')"
                        Write-Host "  Name reservation lock hit — creating '$nbName' instead." -ForegroundColor Yellow
                        $createBodyObj.displayName = $nbName
                        $createBody = $createBodyObj | ConvertTo-Json -Depth 10
                        $createResp = Invoke-P5FabricWeb -Method POST -Uri "$p5Base/workspaces/$p5WsId/items" `
                            -Body $createBody -Label 'Create renamed materialization notebook'
                        Wait-P5FabricOperation -Response $createResp -Label 'Create renamed materialization notebook'
                    } else {
                        throw
                    }
                }
                $nbId = $null
                try { if ($createResp.Content) { $nbId = ($createResp.Content | ConvertFrom-Json).id } } catch {}
                if (-not $nbId) {
                    Write-Host "  Notebook create returned no item id — waiting for Fabric item propagation..." -ForegroundColor Yellow
                    for ($nbLookupAttempt = 1; $nbLookupAttempt -le 12; $nbLookupAttempt++) {
                        Start-Sleep -Seconds 5
                        $p5Token = Get-FabricTokenLocal
                        $p5Headers = @{ Authorization = "Bearer $p5Token"; "Content-Type" = "application/json" }
                        $nbAfterCreate = (Invoke-P5FabricRest -Uri "$p5Base/workspaces/$p5WsId/items?type=Notebook" -Label 'Find created materialization notebook').value |
                            Where-Object { $_.displayName -eq $nbName } |
                            Select-Object -First 1
                        if ($nbAfterCreate -and $nbAfterCreate.id) {
                            $nbId = $nbAfterCreate.id
                            break
                        }
                    }
                }
            }
            if (-not $nbId) { throw "Notebook '$nbName' was created/updated but no Fabric item id could be resolved." }
            Write-Host "  ✓ Notebook: $nbName ($nbId)" -ForegroundColor Green
            Move-FabricNotebooksToFolder -FabricWorkspaceName $FabricWorkspaceName -WorkspaceId $p5WsId

            # Run the notebook (or reuse if its latest job already Completed)
            $priorQualityJobs = $null
            try { $priorQualityJobs = (Invoke-P5FabricRest -Uri "$p5Base/workspaces/$p5WsId/items/$nbId/jobs/instances?limit=1" -Label 'Check prior materialization notebook run').value } catch {}
            if ($priorQualityJobs -and $priorQualityJobs[0].status -eq 'Completed') {
                Write-Host "  ✓ Materialization notebook '$nbName' latest run already Completed — reusing." -ForegroundColor Green
                $qualityNotebookCompleted = $true
            } else {
            Write-Host "  Running materialization notebook..." -ForegroundColor White
            try {
                $p5Token = Get-FabricTokenLocal
                $p5Headers = @{ Authorization = "Bearer $p5Token"; "Content-Type" = "application/json" }
                Invoke-P5FabricWeb -Method POST `
                    -Uri "$p5Base/workspaces/$p5WsId/items/$nbId/jobs/instances?jobType=RunNotebook" `
                    -Body '{}' -Label 'Run materialization notebook' | Out-Null
                Write-Host "  ✓ Notebook invoked — waiting for completion..." -ForegroundColor Green

                $nbStart = Get-Date
                while ((New-TimeSpan -Start $nbStart).TotalMinutes -lt 20) {
                    Start-Sleep 20
                    $p5Token = Get-FabricTokenLocal
                    $p5Headers = @{ Authorization = "Bearer $p5Token"; "Content-Type" = "application/json" }
                    try {
                        $nbJobs = (Invoke-P5FabricRest -Uri "$p5Base/workspaces/$p5WsId/items/$nbId/jobs/instances?limit=1" -Label 'Poll materialization notebook').value
                    } catch {
                        $pollError = Get-P5FabricHttpError -ErrorRecord $_
                        if (Test-P5FabricTransientError -StatusCode $pollError.StatusCode -ErrorText $pollError.Text) {
                            $nbElapsed = [math]::Round((New-TimeSpan -Start $nbStart).TotalMinutes, 1)
                            $statusLabel = if ($null -ne $pollError.StatusCode) { $pollError.StatusCode } else { 'unknown' }
                            Write-Host "    [$nbElapsed min] Notebook status poll transient HTTP ${statusLabel}; retrying..." -ForegroundColor Yellow
                            if ($pollError.Text.Trim()) { Write-Host "      $($pollError.Text.Trim())" -ForegroundColor DarkGray }
                            continue
                        }
                        throw
                    }
                    $nbElapsed = [math]::Round((New-TimeSpan -Start $nbStart).TotalMinutes, 1)
                    if ($nbJobs -and $nbJobs[0].status -eq 'Completed') {
                        Write-Host "  ✓ Materialization complete ($nbElapsed min)" -ForegroundColor Green
                        $qualityNotebookCompleted = $true
                        break
                    } elseif ($nbJobs -and $nbJobs[0].status -in @('Failed', 'Cancelled')) {
                        Write-Host "  ⚠ Notebook $($nbJobs[0].status) after $nbElapsed min" -ForegroundColor Yellow
                        throw "CMS Quality materialization notebook $($nbJobs[0].status)"
                    }
                    Write-Host "    [$nbElapsed min] Status: $($nbJobs[0].status)" -ForegroundColor DarkGray
                }
                if (-not $qualityNotebookCompleted) {
                    throw "CMS Quality materialization notebook did not complete within 20 min"
                }
            } catch {
                Write-Host "  ⚠ Could not run notebook: $($_.Exception.Message)" -ForegroundColor Yellow
                throw
            }
            }
        } else {
            Write-Host "  ⚠ Notebook source not found at: $qualityNotebookPath" -ForegroundColor Yellow
            throw "Notebook source not found at: $qualityNotebookPath"
        }

        # ── Step 10a2: DevicePayerOntology ──
        # The payer ontology binds Gold tables (fact_claim, care_gaps, agg_risk_scores,
        # FactDiagnosisOntology, ...) that only the materialization above writes, so it is deployed
        # here: in Phase 4 a fresh workspace has none of them yet.
        if (-not $SkipOntology) {
            Write-Host "  --- Step 10a2: DevicePayerOntology ---" -ForegroundColor Cyan
            $payerOntologyArgs = @{
                FabricWorkspaceName = $FabricWorkspaceName
                OntologyName        = "DevicePayerOntology"
                IncludeFhir         = $true
                IncludeDicom        = $true
                IncludeTelemetry    = [bool](-not $SkipFabric)
                IncludeGold         = $true
                ReplaceExisting     = [bool]$ReplaceOntology
            }
            $global:LASTEXITCODE = 0
            & "$ScriptDir\phase-4\deploy-ontology.ps1" @payerOntologyArgs
            Assert-LastExternalCommandSucceeded "deploy-ontology.ps1 DevicePayerOntology"
            Add-OntologyDatasourceToAgents -WorkspaceId $p5WsId `
                -OntologyName "DevicePayerOntology" `
                -AgentNames @("Payer Ops Triage", "Healthcare Graph Agent", "HealthcareOpsAgent") `
                -UserDescription "Payer-oriented device ontology linking Patient, Device, Diagnosis, Claim, Payer, CareGap, PatientRisk, HighCostClaimant, clinical alerts, and telemetry." `
                -DataSourceInstructions "Use this ontology for claims, payer operations, care gaps, high-cost claimant, RAF/risk, payer-category, and device-to-payer questions. It keeps payer semantics out of the clinical-device ontology while preserving patient/device/diagnosis/claim relationships." `
                -RemoveOntologyNames @("ClinicalDeviceOntology") `
                -EntityTypes @("Patient", "Encounter", "Condition", "MedRequest", "Observation", "ImagingStudy", "Device", "DeviceAssoc", "DeviceTelemetry", "Claim", "Payer", "Diagnosis", "PatientDiagnosis", "MedAdherence", "CareGap", "PatientRisk", "HighCostClaimant") `
                -OptionalAgents
            Write-Host ""
        }

        # ── Step 10b: Deploy Population Health & Quality Dashboard report ──
        Write-Host ""
        Write-Host "  --- Step 10b: Population Health & Quality Dashboard ---" -ForegroundColor Cyan

        $reportDir = Join-Path $ScriptDir "phase-5\cms-quality-report"
        if (Test-Path $reportDir) {
            $qualityModelName = 'Population Health & Quality Semantic Model'
            $qualityReportName = 'Population Health & Quality Dashboard'
            $qualityModelDir = Join-Path $reportDir 'Population Health & Quality Dashboard.SemanticModel'
            $qualityReportDir = Join-Path $reportDir 'Population Health & Quality Dashboard.Report'

            $goldItems = (Invoke-P5FabricRest -Uri "$p5Base/workspaces/$p5WsId/items?type=Lakehouse" -Label 'List reporting lakehouses').value
            $reportingGold = $goldItems | Where-Object { $_.displayName -eq 'healthcare1_reporting_gold' } | Select-Object -First 1
            if (-not $reportingGold) { throw "Reporting Gold lakehouse 'healthcare1_reporting_gold' not found." }
            $goldDetail = Invoke-P5FabricRest -Uri "$p5Base/workspaces/$p5WsId/lakehouses/$($reportingGold.id)" -Label 'Get reporting Gold SQL endpoint'
            $goldSqlEndpoint = [string]$goldDetail.properties.sqlEndpointProperties.connectionString
            if ([string]::IsNullOrWhiteSpace($goldSqlEndpoint)) { throw 'Reporting Gold SQL endpoint is unavailable.' }

            $qualityModelDefinition = New-P5ItemDefinitionFromDirectory -ItemDirectory $qualityModelDir -Format 'TMDL' -Replacements @{
                '__SQL_ENDPOINT__' = $goldSqlEndpoint
                '__DATABASE_NAME__' = 'healthcare1_reporting_gold'
            }
            $qualityModels = (Invoke-P5FabricRest -Uri "$p5Base/workspaces/$p5WsId/items?type=SemanticModel" -Label 'List quality semantic models').value
            $qualityModel = $qualityModels | Where-Object { $_.displayName -eq $qualityModelName } | Select-Object -First 1
            if ($qualityModel) {
                $modelBody = @{ definition = $qualityModelDefinition } | ConvertTo-Json -Depth 100 -Compress
                $modelResponse = Invoke-P5FabricWeb -Method POST -Uri "$p5Base/workspaces/$p5WsId/items/$($qualityModel.id)/updateDefinition" -Body $modelBody -Label 'Update quality semantic model'
                Wait-P5FabricOperation -Response $modelResponse -Label 'Update quality semantic model'
            } else {
                $modelBody = @{ displayName = $qualityModelName; type = 'SemanticModel'; definition = $qualityModelDefinition } | ConvertTo-Json -Depth 100 -Compress
                $modelResponse = Invoke-P5FabricWeb -Method POST -Uri "$p5Base/workspaces/$p5WsId/items" -Body $modelBody -Label 'Create quality semantic model'
                Wait-P5FabricOperation -Response $modelResponse -Label 'Create quality semantic model'
                $qualityModel = Wait-P5ItemByName -Type 'SemanticModel' -DisplayName $qualityModelName
            }
            if (-not $qualityModel -or -not $qualityModel.id) { $qualityModel = Wait-P5ItemByName -Type 'SemanticModel' -DisplayName $qualityModelName }
            $qualityDatasetId = [string]$qualityModel.id

            $modelConnection = "Data Source=powerbi://api.powerbi.com/v1.0/myorg/$FabricWorkspaceName;initial catalog=$qualityModelName;integrated security=ClaimsToken;semanticmodelid=$qualityDatasetId"
            $qualityReportDefinition = New-P5ItemDefinitionFromDirectory -ItemDirectory $qualityReportDir -Format 'PBIR' -Replacements @{ '__SEMANTIC_MODEL_CONNECTION__' = $modelConnection }
            $qualityReports = (Invoke-P5FabricRest -Uri "$p5Base/workspaces/$p5WsId/items?type=Report" -Label 'List quality reports').value
            $qualityReport = $qualityReports | Where-Object { $_.displayName -eq $qualityReportName } | Select-Object -First 1
            if ($qualityReport) {
                $reportBody = @{ definition = $qualityReportDefinition } | ConvertTo-Json -Depth 100 -Compress
                $reportResponse = Invoke-P5FabricWeb -Method POST -Uri "$p5Base/workspaces/$p5WsId/items/$($qualityReport.id)/updateDefinition" -Body $reportBody -Label 'Update quality report'
                Wait-P5FabricOperation -Response $reportResponse -Label 'Update quality report'
            } else {
                $reportBody = @{ displayName = $qualityReportName; type = 'Report'; definition = $qualityReportDefinition } | ConvertTo-Json -Depth 100 -Compress
                $reportResponse = Invoke-P5FabricWeb -Method POST -Uri "$p5Base/workspaces/$p5WsId/items" -Body $reportBody -Label 'Create quality report'
                Wait-P5FabricOperation -Response $reportResponse -Label 'Create quality report'
                $qualityReport = Wait-P5ItemByName -Type 'Report' -DisplayName $qualityReportName
            }
            Write-Host "  ✓ Quality semantic model/report: $qualityModelName ($qualityDatasetId) / $qualityReportName" -ForegroundColor Green
            Write-Host "    Five integrated pages with KPI, chart, table, and slicer visuals deployed from the canonical PBIR artifact" -ForegroundColor DarkGray
            # --- Programmatic SPN Credential Patching ---
            $spnSuccess = $false
            $kvName = (az keyvault list --resource-group $ResourceGroupName --query "[0].name" -o tsv 2>$null)
            if ($kvName) {
                Write-Host "  [Key Vault] Checking securely for stored SPN credentials in '$kvName'..." -ForegroundColor White
                $spnId = (az keyvault secret show --vault-name $kvName --name "SpnClientId" --query value -o tsv 2>$null)
                $spnKey = (az keyvault secret show --vault-name $kvName --name "SpnClientSecret" --query value -o tsv 2>$null)
                $spnTenant = (az keyvault secret show --vault-name $kvName --name "SpnTenantId" --query value -o tsv 2>$null)
                
                if ($spnId -and $spnKey) {
                    Write-Host "  Retrieved SPN credentials from Key Vault securely." -ForegroundColor White
                    Write-Host "  Attempting to patch Direct Lake semantic model credentials via Power BI API..." -ForegroundColor White
                    try {
                        # Find Gateway and Datasource IDs from the live semantic model.
                        $dsUrl = "https://api.powerbi.com/v1.0/myorg/groups/$p5WsId/datasets/$qualityDatasetId/datasources"
                        $dsResp = Invoke-P5PowerBiRest -Uri $dsUrl -Label 'List quality report datasources'
                        $dsList = $dsResp.value
                        
                        if ($dsList -and $dsList.Count -gt 0) {
                            $gatewayId = $dsList[0].gatewayId
                            $datasourceId = $dsList[0].datasourceId
                            
                            # Patch Credentials
                            $patchUrl = "https://api.powerbi.com/v1.0/myorg/gateways/$gatewayId/datasources/$datasourceId"
                            $credentialData = @(
                                @{ name = "appId"; value = $spnId }
                                @{ name = "appKey"; value = $spnKey }
                                @{ name = "tenantId"; value = $spnTenant }
                            )
                            $credentialsStr = @{ credentialData = $credentialData } | ConvertTo-Json -Compress
                            
                            $patchBody = @{
                                credentialDetails = @{
                                    credentialType = "ServicePrincipal"
                                    credentials = $credentialsStr
                                    encryptedConnection = "Encrypted"
                                    encryptionAlgorithm = "None"
                                    privacyLevel = "Organizational"
                                }
                            } | ConvertTo-Json -Depth 10
                            
                            # Use the web wrapper for PATCH because REST PATCH behavior varies across PowerShell hosts.
                            $patchResp = Invoke-P5PowerBiWeb -Method PATCH -Uri $patchUrl -Body $patchBody -Label 'Patch quality report datasource credentials'
                            if ($patchResp.StatusCode -eq 200) {
                                Write-Host "  ✓ Service Principal credentials programmatically bound — no manual sign-in required!" -ForegroundColor Green
                                $spnSuccess = $true
                            }
                        }
                    } catch {
                        Write-Host "  ⚠ Automated credential binding failed: $_" -ForegroundColor Yellow
                    }
                }
            }
            
            if (-not $spnSuccess) {
                # A just-written Direct Lake model answers 400 for its first minutes; the same query
                # passes later with no credential change. Retry before asking for manual authorization.
                $queryBody = @{ queries = @(@{ query = 'EVALUATE ROW("Rows", COUNTROWS(''agg_quality_measures''))' }); serializerSettings = @{ includeNulls = $true } } | ConvertTo-Json -Depth 8
                $queryUrl = "https://api.powerbi.com/v1.0/myorg/groups/$p5WsId/datasets/$qualityDatasetId/executeQueries"
                $validationDeadline = (Get-Date).AddMinutes(5)
                $validationError = ''
                while ($true) {
                    try {
                        $queryResult = Invoke-P5PowerBiRest -Method POST -Uri $queryUrl -Body $queryBody -Label 'Validate quality semantic model DAX'
                        if (@($queryResult.results[0].tables[0].rows).Count -gt 0) {
                            Write-Host "  ✓ Quality semantic model executes DAX successfully; no manual credential action is required." -ForegroundColor Green
                            $spnSuccess = $true
                            break
                        }
                        $validationError = 'query returned no rows'
                    } catch {
                        $validationError = $_.Exception.Message
                    }
                    if ((Get-Date) -ge $validationDeadline) { break }
                    Start-Sleep -Seconds 20
                }
                if (-not $spnSuccess) {
                    Write-Host "  Quality semantic model query validation did not pass within 5 minutes: $validationError" -ForegroundColor Yellow
                }
            }

            # Print highly visible prompt to authorize Direct Lake credentials if SPN was not configured/failed
            if (-not $spnSuccess) {
                Write-Host ""
                Write-Host "  ╔═══════════════════════════════════════════════════════╗" -ForegroundColor Yellow
                Write-Host "  ║  ⚠️  ACTION REQUIRED: AUTHORIZE DATA CONNECTION         ║" -ForegroundColor Yellow
                Write-Host "  ╚═══════════════════════════════════════════════════════╝" -ForegroundColor Yellow
                Write-Host "  To view the Population Health & Quality Dashboard, you" -ForegroundColor Yellow
                Write-Host "  MUST authorize the semantic model connection in the portal." -ForegroundColor Yellow
                Write-Host "  Click 'Edit credentials' -> OAuth2 to bind your token." -ForegroundColor Yellow
                Write-Host ""
                Write-Host "  Settings: https://app.fabric.microsoft.com/groups/$p5WsId/settings/datasets/$qualityDatasetId" -ForegroundColor Cyan
                Write-Host ""
            }
        } else {
            Write-Host "  ⚠ Report directory not found at: $reportDir" -ForegroundColor Yellow
            throw "Report directory not found at: $reportDir"
        }

        # ── Step 10c: Readmission Risk Data Activator Alert ──
        Write-Host ""
        Write-Host "  --- Step 10c: Readmission Risk Alert (Data Activator) ---" -ForegroundColor Cyan

        if (-not $ScaffoldingOnly -and $AlertEmail) {
            # Activator's supported programmable source is KQL. Expose the
            # reporting-lakehouse Delta table through a KQL DB OneLake shortcut,
            # then bind a real ReflexEntities definition to that external table.
            $p5KqlDbs = (Invoke-P5FabricRest -Uri "$p5Base/workspaces/$p5WsId/kqlDatabases" -Label 'List KQL databases for readmission alerts').value
            $p5KqlDb = $p5KqlDbs | Where-Object { $_.displayName -match 'Masimo' } | Select-Object -First 1
            if (-not $p5KqlDb) { $p5KqlDb = $p5KqlDbs | Select-Object -First 1 }
            if (-not $p5KqlDb) { throw 'No KQL Database found for ReadmissionRiskAlert.' }

            $riskShortcutName = 'QualityReadmissionRiskScores'
            $shortcutBody = @{
                name = $riskShortcutName
                path = '/Tables'
                target = @{ oneLake = @{
                    workspaceId = $p5WsId
                    itemId = $reportingGold.id
                    path = 'Tables/readmission_risk_scores'
                } }
            } | ConvertTo-Json -Depth 10
            Invoke-P5FabricRest -Method POST `
                -Uri "$p5Base/workspaces/$p5WsId/items/$($p5KqlDb.id)/shortcuts?shortcutConflictPolicy=CreateOrOverwrite" `
                -Body $shortcutBody -Label 'Create readmission-risk OneLake shortcut' | Out-Null

            $p5KqlDetail = Invoke-P5FabricRest -Uri "$p5Base/workspaces/$p5WsId/kqlDatabases/$($p5KqlDb.id)" -Label 'Get KQL endpoint for readmission alerts'
            $p5KustoUri = [string]$p5KqlDetail.properties.queryServiceUri
            if ([string]::IsNullOrWhiteSpace($p5KustoUri)) { throw 'KQL query endpoint is unavailable for ReadmissionRiskAlert.' }
            $p5KustoToken = Get-CachedAccessToken $p5KustoUri
            $p5KustoHeaders = @{ Authorization = "Bearer $p5KustoToken"; 'Content-Type' = 'application/json' }
            $riskExternalUrl = "https://onelake.dfs.fabric.microsoft.com/$p5WsId/$($p5KqlDb.id)/Tables/$riskShortcutName;impersonate"
            $riskExternalCommand = ".create-or-alter external table $riskShortcutName kind=delta (h@'$riskExternalUrl')"
            for ($kAttempt = 1; $kAttempt -le 5; $kAttempt++) {
                try {
                    Invoke-RestMethod -Method POST -Uri "$p5KustoUri/v1/rest/mgmt" -Headers $p5KustoHeaders `
                        -Body (@{ db = $p5KqlDb.displayName; csl = $riskExternalCommand } | ConvertTo-Json) -ErrorAction Stop | Out-Null
                    Invoke-RestMethod -Method POST -Uri "$p5KustoUri/v1/rest/query" -Headers $p5KustoHeaders `
                        -Body (@{ db = $p5KqlDb.displayName; csl = "external_table('$riskShortcutName') | take 1 | count" } | ConvertTo-Json) -ErrorAction Stop | Out-Null
                    break
                } catch {
                    if ($kAttempt -lt 5) {
                        $delay = 5 * $kAttempt
                        Write-Host "  ⚠ QualityReadmissionRiskScores external table not yet ready (shortcut propagating); retrying in ${delay}s ($kAttempt/5)..." -ForegroundColor Yellow
                        Start-Sleep -Seconds $delay
                    } else {
                        throw
                    }
                }
            }

            $riskContainerId = [guid]::NewGuid().ToString()
            $riskSourceId = [guid]::NewGuid().ToString()
            $riskEventId = [guid]::NewGuid().ToString()
            $riskObjectId = [guid]::NewGuid().ToString()
            $riskPatientId = [guid]::NewGuid().ToString()

            function New-P5BasicAttrInstance([string]$eventId, [string]$fieldName, [string]$dataType) {
                '{"templateId":"BasicEventAttribute","templateVersion":"1.1","steps":[{"name":"EventSelectStep","id":"' + [guid]::NewGuid().ToString() + '","rows":[{"name":"EventSelector","kind":"Event","arguments":[{"kind":"EventReference","type":"complex","arguments":[{"name":"entityId","type":"string","value":"' + $eventId + '"}],"name":"event"}]},{"name":"EventFieldSelector","kind":"EventField","arguments":[{"name":"fieldName","type":"string","value":"' + $fieldName + '"}]}]},{"name":"EventComputeStep","id":"' + [guid]::NewGuid().ToString() + '","rows":[{"name":"TypeAssertion","kind":"TypeAssertion","arguments":[{"name":"op","type":"string","value":"' + $dataType + '"},{"name":"format","type":"string","value":""}]}]}]}'
            }
            function P5FR([string]$field) { '{"arguments":[{"name":"fieldName","type":"string","value":"' + $field + '"}],"kind":"EventFieldReference","type":"complex"}' }
            function P5NR([string]$field) { '{"arguments":[{"name":"name","type":"string","value":"' + $field + '"},{"arguments":[{"name":"fieldName","type":"string","value":"' + $field + '"}],"kind":"EventFieldReference","name":"reference","type":"complexReference"}],"kind":"NameReferencePair","type":"complex"}' }

            $riskSourceEvent = '{"templateId":"SourceEvent","templateVersion":"1.1","steps":[{"name":"SourceEventStep","id":"' + [guid]::NewGuid().ToString() + '","rows":[{"name":"SourceSelector","kind":"SourceReference","arguments":[{"name":"entityId","type":"string","value":"' + $riskSourceId + '"}]}]}]}'
            $riskIdentity = '{"templateId":"IdentityPartAttribute","templateVersion":"1.1","steps":[{"name":"IdPartStep","id":"' + [guid]::NewGuid().ToString() + '","rows":[{"name":"TypeAssertion","kind":"TypeAssertion","arguments":[{"name":"op","type":"string","value":"Text"},{"name":"format","type":"string","value":""}]}]}]}'
            $riskQuery = "external_table('$riskShortcutName') | where risk_tier == 'High' | project patient_id, risk_tier, risk_probability, los_days, admit_date=tostring(admit_date), message=strcat('30-day readmission risk ', round(100.0*risk_probability,1), '%')"
            $riskEntities = @(
                @{ uniqueIdentifier=$riskContainerId; payload=@{name='Readmission Risk Alerts';type='kqlQueries'}; type='container-v1' },
                @{ uniqueIdentifier=$riskSourceId; payload=@{name='ReadmissionRiskScores';runSettings=@{executionIntervalInSeconds=86400};query=@{queryString=$riskQuery};eventhouseItem=@{itemId=$p5KqlDb.id;workspaceId=$p5WsId;itemType='KustoDatabase'};parentContainer=@{targetUniqueIdentifier=$riskContainerId}};type='kqlSource-v1' },
                @{ uniqueIdentifier=$riskEventId; payload=@{name='Readmission risk events';parentContainer=@{targetUniqueIdentifier=$riskContainerId};definition=@{type='Event';instance=$riskSourceEvent}};type='timeSeriesView-v1' },
                @{ uniqueIdentifier=$riskObjectId; payload=@{name='Patient';parentContainer=@{targetUniqueIdentifier=$riskContainerId};definition=@{type='Object'}};type='timeSeriesView-v1' },
                @{ uniqueIdentifier=$riskPatientId; payload=@{name='patient_id';parentObject=@{targetUniqueIdentifier=$riskObjectId};parentContainer=@{targetUniqueIdentifier=$riskContainerId};definition=@{type='Attribute';instance=$riskIdentity}};type='timeSeriesView-v1' }
            )
            foreach ($field in @(@('risk_tier','Text'),@('risk_probability','Number'),@('los_days','Number'),@('admit_date','Text'),@('message','Text'))) {
                $riskEntities += @{ uniqueIdentifier=[guid]::NewGuid().ToString();payload=@{name=$field[0];parentObject=@{targetUniqueIdentifier=$riskObjectId};parentContainer=@{targetUniqueIdentifier=$riskContainerId};definition=@{type='Attribute';instance=(New-P5BasicAttrInstance $riskEventId $field[0] $field[1])}};type='timeSeriesView-v1' }
            }
            $riskEntitiesJson = ConvertTo-Json -InputObject $riskEntities -Depth 30 -Compress
            $riskRuleInstance = '{"templateId":"EventTrigger","templateVersion":"1.2.4","steps":[' +
                '{"id":"' + [guid]::NewGuid().ToString() + '","name":"FieldsDefaultsStep","rows":[{"arguments":[{"arguments":[{"name":"entityId","type":"string","value":"' + $riskEventId + '"}],"kind":"EventReference","name":"event","type":"complex"}],"kind":"Event","name":"EventSelector"}]},' +
                '{"id":"' + [guid]::NewGuid().ToString() + '","name":"EventDetectStep","rows":[{"arguments":[],"kind":"OnEveryValue","name":"OnEveryValue"}]},' +
                '{"id":"' + [guid]::NewGuid().ToString() + '","name":"ActStep","rows":[{"arguments":[' +
                    '{"name":"messageLocale","type":"string","value":"en-us"},' +
                    '{"name":"sentTo","type":"array","values":[{"type":"string","value":"' + $AlertEmail + '"}]},' +
                    '{"name":"copyTo","type":"array","values":[]},{"name":"bCCTo","type":"array","values":[]},' +
                    '{"name":"subject","type":"array","values":[{"name":"string","type":"string","value":"HIGH READMISSION RISK - "},' + (P5FR 'patient_id') + ']},' +
                    '{"name":"headline","type":"array","values":[' + (P5FR 'risk_tier') + ',{"name":"string","type":"string","value":" risk: "},' + (P5FR 'patient_id') + ']},' +
                    '{"name":"optionalMessage","type":"array","values":[' + (P5FR 'message') + ']},' +
                    '{"name":"additionalInformation","type":"array","values":[' + (P5NR 'patient_id') + ',' + (P5NR 'risk_tier') + ',' + (P5NR 'risk_probability') + ',' + (P5NR 'los_days') + ',' + (P5NR 'admit_date') + ',' + (P5NR 'message') + ']}' +
                '],"kind":"EmailMessage","name":"EmailBinding"}]}' +
            ']}'
            $riskRuleJson = '{"uniqueIdentifier":"' + [guid]::NewGuid().ToString() + '","payload":{"name":"High readmission risk alert","parentContainer":{"targetUniqueIdentifier":"' + $riskContainerId + '"},"definition":{"type":"Rule","instance":"' + ($riskRuleInstance -replace '"','\"') + '","settings":{"shouldRun":true,"shouldApplyRuleOnUpdate":true}}},"type":"timeSeriesView-v1"}'
            $riskFullJson = $riskEntitiesJson.TrimEnd(']') + ',' + $riskRuleJson + ']'
            $riskEntitiesB64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($riskEntitiesJson))
            $riskFullB64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($riskFullJson))

            $existingRiskReflex = (Invoke-P5FabricRest -Uri "$p5Base/workspaces/$p5WsId/items?type=Reflex" -Label 'List readmission risk alerts').value |
                Where-Object { $_.displayName -eq 'ReadmissionRiskAlert' } | Select-Object -First 1
            if ($existingRiskReflex) {
                $riskReflexId = $existingRiskReflex.id
            } else {
                $createPayload = @{displayName='ReadmissionRiskAlert';description='Daily high readmission-risk alerts from healthcare1_reporting_gold.';type='Reflex';definition=@{parts=@(@{path='ReflexEntities.json';payload=$riskEntitiesB64;payloadType='InlineBase64'})}} | ConvertTo-Json -Depth 15
                $riskCreate = Invoke-P5FabricWeb -Method POST -Uri "$p5Base/workspaces/$p5WsId/items" -Body $createPayload -Label 'Create ReadmissionRiskAlert'
                if ($riskCreate.StatusCode -notin @(200,201,202)) { throw "ReadmissionRiskAlert create returned HTTP $($riskCreate.StatusCode)" }
                Wait-P5FabricOperation -Response $riskCreate -Label 'Create ReadmissionRiskAlert'
                $riskReflexId = $null
                try { if ($riskCreate.Content) { $riskReflexId = ($riskCreate.Content | ConvertFrom-Json).id } } catch {}
                for ($attempt = 1; -not $riskReflexId -and $attempt -le 24; $attempt++) {
                    Start-Sleep 5
                    $created = (Invoke-P5FabricRest -Uri "$p5Base/workspaces/$p5WsId/items?type=Reflex" -Label 'Find ReadmissionRiskAlert').value | Where-Object { $_.displayName -eq 'ReadmissionRiskAlert' } | Select-Object -First 1
                    if ($created) { $riskReflexId = $created.id }
                }
            }
            if (-not $riskReflexId) { throw 'ReadmissionRiskAlert was not created or discovered.' }
            $riskUpdateBody = @{definition=@{parts=@(@{path='ReflexEntities.json';payload=$riskFullB64;payloadType='InlineBase64'})}} | ConvertTo-Json -Depth 15
            $riskUpdate = Invoke-P5FabricWeb -Method POST -Uri "$p5Base/workspaces/$p5WsId/items/$riskReflexId/updateDefinition" -Body $riskUpdateBody -Label 'Update ReadmissionRiskAlert'
            if ($riskUpdate.StatusCode -notin @(200,202)) { throw "ReadmissionRiskAlert update returned HTTP $($riskUpdate.StatusCode)" }
            Wait-P5FabricOperation -Response $riskUpdate -Label 'Update ReadmissionRiskAlert'
            Write-Host "  ✓ Readmission Risk alert configured for: $AlertEmail (daily; Reflex $riskReflexId)" -ForegroundColor Green
        } else {
            Write-Host "  ⚠ Readmission Risk alert skipped (no AlertEmail or Activator disabled)" -ForegroundColor Yellow
        }

        Write-Host ""
    }
}

if ((-not $SkipPhase7 -and -not $Teardown) -or $Phase7) {
    Emit-PhaseTransition -Phase 7 -Label "Payer RTI & Ops" -StepCount 4

    if ($script:payerScaffoldJob) {
        Write-StepHeader -Title "Phase 7: Payer RTI & Ops" `
            -Description "Await payer RTI definitions started after RTI core readiness"
        try {
            $payerDuration = Wait-PayerScaffoldDeployment
            Write-StepResult -StepName "Phase 7: Payer RTI & Ops" -Success $true -Duration $payerDuration
        } catch {
            $payerDuration = "$([math]::Round($script:payerScaffoldTimer.Elapsed.TotalMinutes, 1)) min (parallel)"
            Write-StepResult -StepName "Phase 7: Payer RTI & Ops" -Success $false `
                -Duration $payerDuration -Detail $_.Exception.Message
            Write-Host "ERROR: Parallel scaffolding payer deployment failed. Stopping pipeline." -ForegroundColor Red
            Write-Summary -PhaseName "Failed"
            Pop-Location
            exit 1
        }
    } else {
        Invoke-Step -StepName "Phase 7: Payer RTI & Ops" `
            -Description "Claim-stream ingestion, payer KQL scoring, operations agents, graph attach instructions" -Action {

            $global:LASTEXITCODE = 0
            & "$ScriptDir/phase-7/deploy-payer-rti.ps1" `
                -FabricWorkspaceName $FabricWorkspaceName `
                -ResourceGroupName $ResourceGroupName `
                -Location $Location `
                -PayerOpsEmail $PayerOpsEmail `
                -ClaimEventRatePerMinute $ClaimEventRatePerMinute `
                -Tags $Tags `
                -ExpectedTenantId $ExpectedTenantId `
                -ExpectedSubscriptionId $ExpectedSubscriptionId `
                -SkipPayerRti:$SkipPayerRti `
                -SkipPayerActivator:$SkipPayerActivator `
                -SkipOpsAgent:$SkipOpsAgent `
                -SkipGraphAgent:$SkipGraphAgent `
                -SkipClaimEmulator:$ScaffoldingOnly `
                -SkipSnapshotMaterialization:$ScaffoldingOnly
            Assert-LastExternalCommandSucceeded "deploy-payer-rti.ps1"
        }
    }
}

if (-not $Teardown) {
    Write-Host ""
    Write-Host "=============================================================" -ForegroundColor Cyan
    Write-Host "  ORGANIZING FABRIC WORKSPACE RESOURCES INTO FOLDERS          " -ForegroundColor Cyan
    Write-Host "=============================================================" -ForegroundColor Cyan
    Write-Host ""
    
    try {
        $pSweepToken = Get-CachedAccessToken "https://api.fabric.microsoft.com"
        $pSweepHeaders = @{ Authorization = "Bearer $pSweepToken"; "Content-Type" = "application/json" }
        $pSweepWs = (Invoke-RestMethod -Uri "https://api.fabric.microsoft.com/v1/workspaces" -Headers $pSweepHeaders).value |
            Where-Object { $_.displayName -eq $FabricWorkspaceName } |
            Select-Object -First 1
        if ($pSweepWs) {
            $pSweepWsId = $pSweepWs.id
            
            # 1. Move Notebooks
            Move-FabricItemsToFolder -FabricWorkspaceName $FabricWorkspaceName -WorkspaceId $pSweepWsId -FolderName "Notebooks" -ItemTypes @("Notebook")
            
            # 2. Move Pipelines
            Move-FabricItemsToFolder -FabricWorkspaceName $FabricWorkspaceName -WorkspaceId $pSweepWsId -FolderName "Pipelines" -ItemTypes @("DataPipeline")
            
            # 3. Move Reports & Semantic Models (Power BI)
            Move-FabricItemsToFolder -FabricWorkspaceName $FabricWorkspaceName -WorkspaceId $pSweepWsId -FolderName "Reports and Semantic Models" -ItemTypes @("Report", "SemanticModel")
            
            # 4. Move Real-Time (Dashboards, Eventstreams, Activators)
            Move-FabricItemsToFolder -FabricWorkspaceName $FabricWorkspaceName -WorkspaceId $pSweepWsId -FolderName "Real-Time" -ItemTypes @("KQLDashboard", "Eventstream", "Reflex")
            
            # 5. Move Data Agents
            Move-FabricItemsToFolder -FabricWorkspaceName $FabricWorkspaceName -WorkspaceId $pSweepWsId -FolderName "Agents" -ItemTypes @("DataAgent", "OperationsAgent")

            # 6. Remove now-empty HDS bootstrap folders. The notebook sweep above
            #    drains master_deployer/deployment_validator and peers into
            #    "Notebooks", leaving these staging folders present but empty.
            Remove-EmptyFabricFolders -FabricWorkspaceName $FabricWorkspaceName -WorkspaceId $pSweepWsId -FolderNames @("deployment_notebooks", "validation_notebooks")
        }
    } catch {
        Write-Host "  ⚠ Workspace sweep organization failed: $_" -ForegroundColor Yellow
    }
}

# ============================================================================
# POST-DEPLOY EVALUATION (opt-in via -RunEval)
# ============================================================================
# Validates that reports render (no blank visuals), Data Agents answer queries,
# and RTI dashboards return data. Non-fatal: reports results, never blocks deploy.
if ($RunEval -and -not $Teardown) {
    Write-Host ""
    Write-Host "=== Post-deploy evaluation (eval/deployment_eval_harness.py) ===" -ForegroundColor Cyan
    $evalScript = Join-Path $ScriptDir "eval/deployment_eval_harness.py"
    if (Test-Path $evalScript) {
        $evalJson = Join-Path $ScriptDir "eval/$FabricWorkspaceName-eval.json"
        if ($script:deploymentPython) {
            & $script:deploymentPython $evalScript --workspace $FabricWorkspaceName --json-out $evalJson
            if ($LASTEXITCODE -eq 0) {
                Write-Host "  ✓ Deployment evaluation passed" -ForegroundColor Green
            } else {
                Write-Host "  ⚠ Deployment evaluation reported issues (exit $LASTEXITCODE) — see $evalJson" -ForegroundColor Yellow
                Write-Host "    Note: Data Agents are published automatically; legacy Assistants API failures require MCP validation. Ontology graph refresh remains a manual preview step." -ForegroundColor DarkGray
            }
        } else {
            Write-Host "  ⚠ Compatible orchestrator/.venv not found; run .\setup-prereqs.ps1 before evaluation" -ForegroundColor Yellow
        }
    } else {
        Write-Host "  ⚠ eval harness not found at $evalScript" -ForegroundColor Yellow
    }
}
# ============================================================================
# FINAL WSPL COMMUNICATION POLICY LOCKDOWN
# ============================================================================
if ($EnableWspl -and -not $Teardown -and -not $ApplyWsplDenyImmediately -and -not $DeferWsplCommunicationPolicy) {
    Invoke-Step -StepName "WSPL: Workspace Communication Policy ($WsplInboundPolicy)" `
        -Description "Apply workspace inbound publicAccessRules.defaultAction = $WsplInboundPolicy" -Action {
        $targetWsId = $script:fabricWorkspaceId
        if (-not $targetWsId) {
            $tok = Get-CachedAccessToken "https://api.fabric.microsoft.com"
            $hdrs = @{ Authorization = "Bearer $tok"; "Content-Type" = "application/json" }
            $wsObj = (Invoke-RestMethod -Uri "https://api.fabric.microsoft.com/v1/workspaces" -Headers $hdrs).value |
                Where-Object { $_.displayName -eq $FabricWorkspaceName } | Select-Object -First 1
            if ($wsObj) { $targetWsId = $wsObj.id }
        }
        if (-not $targetWsId) { throw "Could not resolve workspace ID for '$FabricWorkspaceName' to apply WSPL communicationPolicy." }
        Set-WorkspaceCommunicationPolicy -WorkspaceId $targetWsId -InboundAction $WsplInboundPolicy
    }
}


# ============================================================================
# SUMMARY
# ============================================================================

$summaryTitle = $requestedSummaryTitle
$summaryPhase = $requestedSummaryPhase
Write-Summary -Title $summaryTitle -PhaseName $summaryPhase -PhaseResources @{
    FabricWorkspaceName = $FabricWorkspaceName
    ResourceGroupName   = $ResourceGroupName
    Location            = $Location
}
Pop-Location


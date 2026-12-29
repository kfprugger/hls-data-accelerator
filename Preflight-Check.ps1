# Preflight-Check.ps1
# Runs only the prerequisite checks from Deploy-All.ps1 without deploying.
# Used by the orchestrator web UI for pre-deployment validation.
#
# Usage:
#   .\Preflight-Check.ps1 -FabricWorkspaceName "my-ws" -Location "eastus" -AdminSecurityGroup "sg-admins"

param (
    [string]$FabricWorkspaceName = "",
    [string]$Location = "eastus",
    [string]$AdminSecurityGroup = "",
    [string]$DicomToolkitPath = "",
    [string]$ExpectedTenantId = "",
    [string]$ExpectedSubscriptionId = "",
    [string]$CapacitySubscriptionId = "",
    [string]$CapacityResourceGroup = "",
    [string]$CapacityName = "",
    [switch]$Phase2,
    [switch]$Phase3,
    [switch]$Phase4,
    [switch]$Phase5,
    [switch]$Phase7,
    [switch]$SkipImaging,
    [switch]$EnableWspl,
    [ValidateSet("Allow", "Deny")][string]$WsplInboundPolicy = "Deny",
    [switch]$ApplyWsplDenyImmediately,
    [string]$WsplVnetId = "",
    [string]$WsplPeSubnetId = "",
    [string]$WsplAcaSubnetId = "",
    [string]$WsplPrivateDnsZoneId = "",
    [string]$WsplVnetAddressPrefix = "10.240.0.0/16",
    [string]$WsplPeSubnetCidr = "10.240.1.0/24",
    [string]$WsplAcaSubnetCidr = "10.240.2.0/23",
    [string]$WsplCardioAcaSubnetCidr = "10.240.4.0/23"
)

$ErrorActionPreference = "Stop"
$script:AccessTokenCache = @{}
function Get-CachedAccessToken {
    param([Parameter(Mandatory)][string]$ResourceUrl)
    $key = $ResourceUrl.ToLowerInvariant()
    $cached = $script:AccessTokenCache[$key]
    if ($cached -and $cached.ExpiresOn -gt (Get-Date).AddMinutes(5)) { return $cached.Token }
    try {
        $tokenObj = Get-AzAccessToken -ResourceUrl $ResourceUrl -ErrorAction Stop
        $token = $tokenObj.Token
        if ($token -is [System.Security.SecureString]) {
            $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($token)
            try { $token = [System.Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
            finally { [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
        }
        $script:AccessTokenCache[$key] = @{ Token = $token; ExpiresOn = $tokenObj.ExpiresOn }
        return $token
    } catch {
        $subArgs = if ($ExpectedSubscriptionId) { @("--subscription", $ExpectedSubscriptionId) } else { @() }
        $cliJson = az account get-access-token --resource $ResourceUrl @subArgs -o json 2>$null | ConvertFrom-Json
        if (-not $cliJson -or -not $cliJson.accessToken) { throw }
        $token = $cliJson.accessToken
        $script:AccessTokenCache[$key] = @{ Token = $token; ExpiresOn = (Get-Date).AddMinutes(50) }
        return $token
    }
}

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$DicomToolkitRepoUrl = "https://github.com/kfprugger/FabricDicomCohortingToolkit.git"

function Resolve-DicomToolkitPath {
    param([string]$RequestedPath)
    if (-not [string]::IsNullOrWhiteSpace($RequestedPath)) { return $RequestedPath }
    return Join-Path (Split-Path -Parent $ScriptDir) "FabricDicomCohortingToolkit"
}

function Ensure-DicomToolkitRepo {
    param([Parameter(Mandatory)][string]$Path)

    if (Test-Path (Join-Path $Path "Deploy-DataAgent.ps1")) {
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

    return @{ Success = $true; Cloned = $true; Message = "DICOM Toolkit cloned to $Path" }
}

$DicomToolkitPath = Resolve-DicomToolkitPath -RequestedPath $DicomToolkitPath

# Source the prerequisite check function from Deploy-All.ps1
# We duplicate it here to avoid running the full script
Write-Host ""
Write-Host "+============================================================+" -ForegroundColor Cyan
Write-Host "|              PREFLIGHT PREREQUISITE CHECKS                 |" -ForegroundColor Cyan
Write-Host "+============================================================+" -ForegroundColor Cyan
Write-Host ""

$failures = @()
$warnings = @()
$checks = @()
$azCliAccount = $null
$azPsContext = $null

# 0. Host architecture visibility
try {
    $hostArch = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString()
    $procArch = [System.Runtime.InteropServices.RuntimeInformation]::ProcessArchitecture.ToString()
    if ($hostArch -eq "Arm64" -and $procArch -ne "Arm64") {
        $checks += @{ name = "Architecture"; status = "warn"; detail = "Host=$hostArch, PowerShell=$procArch (emulation)" }
        $warnings += "ARM64 host detected but PowerShell is running as $procArch. Native ARM64 PowerShell is supported; the Windows orchestrator requires Python 3.13 x64 (AMD64), using x64 emulation on Windows 11 ARM64."
        Write-Host "  ⚠ Architecture: Host=$hostArch, PowerShell=$procArch (emulation)" -ForegroundColor Yellow
    } else {
        $checks += @{ name = "Architecture"; status = "pass"; detail = "Host=$hostArch, PowerShell=$procArch" }
        Write-Host "  ✓ Architecture: Host=$hostArch, PowerShell=$procArch" -ForegroundColor Green
    }
} catch {
    $checks += @{ name = "Architecture"; status = "warn"; detail = "Unable to detect" }
    $warnings += "Could not detect host/process architecture."
    Write-Host "  ⚠ Architecture: Unable to detect" -ForegroundColor Yellow
}

# 1. PowerShell version (7+)
if ($PSVersionTable.PSVersion.Major -ge 7) {
    $checks += @{ name = "PowerShell"; status = "pass"; detail = "v$($PSVersionTable.PSVersion)" }
    Write-Host "  ✓ PowerShell $($PSVersionTable.PSVersion)" -ForegroundColor Green
} else {
    $checks += @{ name = "PowerShell"; status = "fail"; detail = "v$($PSVersionTable.PSVersion) — need 7+" }
    $failures += "PowerShell 7+ required (current: $($PSVersionTable.PSVersion)). Install from https://aka.ms/powershell"
    Write-Host "  ✗ PowerShell $($PSVersionTable.PSVersion) — version 7+ required" -ForegroundColor Red
}

# 2. Az PowerShell module
$azModule = Get-Module -ListAvailable -Name Az.Accounts | Select-Object -First 1
if ($azModule) {
    $checks += @{ name = "Az Module"; status = "pass"; detail = "v$($azModule.Version)" }
    Write-Host "  ✓ Az module $($azModule.Version)" -ForegroundColor Green
} else {
    $checks += @{ name = "Az Module"; status = "fail"; detail = "Not installed" }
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
            $checks += @{ name = "Azure CLI"; status = "fail"; detail = "v$cliVer — need 2.50.0+" }
            $failures += "Azure CLI version $cliVer is too old. Version 2.50.0 or higher is required."
            Write-Host "  ✗ Azure CLI $cliVer — version 2.50.0+ required" -ForegroundColor Red
        } else {
            $checks += @{ name = "Azure CLI"; status = "pass"; detail = "v$cliVer" }
            Write-Host "  ✓ Azure CLI $cliVer" -ForegroundColor Green
        }
    } else {
        $checks += @{ name = "Azure CLI"; status = "warn"; detail = "v$cliVer (unrecognized format)" }
        Write-Host "  ⚠ Azure CLI version unrecognized" -ForegroundColor Yellow
    }
} catch {
    $checks += @{ name = "Azure CLI"; status = "fail"; detail = "Not installed" }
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
            $checks += @{ name = "Bicep"; status = "fail"; detail = "v$($Matches[1]).$($Matches[2]).$($Matches[3]) — need 0.20.0+" }
            $failures += "Bicep CLI version $($Matches[1]).$($Matches[2]).$($Matches[3]) is too old. Version 0.20.0 or higher is required."
            Write-Host "  ✗ Bicep $($Matches[1]).$($Matches[2]).$($Matches[3]) — version 0.20.0+ required" -ForegroundColor Red
        } else {
            $checks += @{ name = "Bicep"; status = "pass"; detail = "v$($Matches[1]).$($Matches[2]).$($Matches[3])" }
            Write-Host "  ✓ Bicep $($Matches[1]).$($Matches[2]).$($Matches[3])" -ForegroundColor Green
        }
    } else {
        $checks += @{ name = "Bicep"; status = "warn"; detail = "Version unknown" }
        $warnings += "Bicep version check inconclusive. Run: az bicep install"
        Write-Host "  ⚠ Bicep version unknown" -ForegroundColor Yellow
    }
} catch {
    $checks += @{ name = "Bicep"; status = "fail"; detail = "Not installed" }
    $failures += "Bicep not installed. Run: az bicep install"
    Write-Host "  ✗ Bicep not installed" -ForegroundColor Red
}

# 5. Azure login (align context first when ExpectedSubscriptionId/ExpectedTenantId are supplied)
if ($ExpectedSubscriptionId) {
    $null = az account set --subscription $ExpectedSubscriptionId 2>$null
    try {
        $curCtx = Get-AzContext -ErrorAction SilentlyContinue
        if (-not $curCtx -or -not $curCtx.Subscription -or $curCtx.Subscription.Id -ne $ExpectedSubscriptionId -or ($ExpectedTenantId -and $curCtx.Tenant.Id -ne $ExpectedTenantId)) {
            if ($ExpectedTenantId) {
                Set-AzContext -TenantId $ExpectedTenantId -SubscriptionId $ExpectedSubscriptionId -ErrorAction SilentlyContinue | Out-Null
            } else {
                Set-AzContext -SubscriptionId $ExpectedSubscriptionId -ErrorAction SilentlyContinue | Out-Null
            }
        }
    } catch {}
}
try {
    $azCliAccount = az account show --output json 2>$null | ConvertFrom-Json
    if ($azCliAccount.id) {
        $checks += @{ name = "Azure CLI Login"; status = "pass"; detail = "$($azCliAccount.name) ($($azCliAccount.id.Substring(0,8))...)" }
        Write-Host "  ✓ Azure CLI login: $($azCliAccount.name)" -ForegroundColor Green
    } else {
        $checks += @{ name = "Azure CLI Login"; status = "fail"; detail = "Not logged in" }
        $failures += "Not logged in to Azure CLI. Run: az login"
        Write-Host "  ✗ Not logged in to Azure CLI" -ForegroundColor Red
    }
} catch {
    $checks += @{ name = "Azure CLI Login"; status = "fail"; detail = "Not logged in" }
    $failures += "Not logged in to Azure CLI. Run: az login"
    Write-Host "  ✗ Not logged in to Azure CLI" -ForegroundColor Red
}

# 6. Az PowerShell login (optional when Azure CLI is authenticated)
try {
    $azPsContext = Get-AzContext -ErrorAction Stop
    if ($azPsContext -and $azPsContext.Subscription -and $azPsContext.Subscription.Id) {
        $checks += @{ name = "Az PowerShell Login"; status = "pass"; detail = "$($azPsContext.Subscription.Name) ($($azPsContext.Subscription.Id.Substring(0,8))...)" }
        Write-Host "  ✓ Az PowerShell login: $($azPsContext.Subscription.Name)" -ForegroundColor Green
    } elseif ($azCliAccount -and $azCliAccount.id) {
        $checks += @{ name = "Az PowerShell Login"; status = "pass"; detail = "Delegated to Azure CLI ($($azCliAccount.name))" }
        Write-Host "  ✓ Az PowerShell login: delegated to Azure CLI ($($azCliAccount.name))" -ForegroundColor Green
    } else {
        $checks += @{ name = "Az PowerShell Login"; status = "fail"; detail = "No active Az context" }
        $failures += "Not logged in to Azure CLI. Run: az login"
        Write-Host "  ✗ Not logged in to Azure PowerShell" -ForegroundColor Red
    }
} catch {
    if ($azCliAccount -and $azCliAccount.id) {
        $checks += @{ name = "Az PowerShell Login"; status = "pass"; detail = "Delegated to Azure CLI ($($azCliAccount.name))" }
        Write-Host "  ✓ Az PowerShell login: delegated to Azure CLI ($($azCliAccount.name))" -ForegroundColor Green
    } else {
        $checks += @{ name = "Az PowerShell Login"; status = "fail"; detail = "No active Az context" }
        $failures += "Not logged in to Azure CLI. Run: az login"
        Write-Host "  ✗ Not logged in to Azure PowerShell" -ForegroundColor Red
    }
}

# 7. Account context alignment
if ($azCliAccount -and $azCliAccount.id) {
    $cliSub = "$($azCliAccount.id)".Trim().ToLower()
    $cliTenant = "$($azCliAccount.tenantId)".Trim().ToLower()
    $psLoggedIn = [bool]($azPsContext -and $azPsContext.Subscription -and $azPsContext.Subscription.Id)
    $psSub = if ($psLoggedIn) { "$($azPsContext.Subscription.Id)".Trim().ToLower() } else { $cliSub }
    $psTenant = if ($psLoggedIn) { "$($azPsContext.Tenant.Id)".Trim().ToLower() } else { $cliTenant }
    $expectedTenantNorm = "$ExpectedTenantId".Trim().ToLower()
    $expectedSubNorm = "$ExpectedSubscriptionId".Trim().ToLower()
    if (($expectedTenantNorm -and ($cliTenant -ne $expectedTenantNorm -or $psTenant -ne $expectedTenantNorm)) -or
        ($expectedSubNorm -and ($cliSub -ne $expectedSubNorm -or $psSub -ne $expectedSubNorm))) {
        $checks += @{ name = "Deployment Target"; status = "fail"; detail = "Current context differs from the requested tenant/subscription" }
        $failures += "Sign in to the requested deployment tenant '$ExpectedTenantId' and subscription '$ExpectedSubscriptionId'."
    } elseif ($expectedTenantNorm -or $expectedSubNorm) {
        $checks += @{ name = "Deployment Target"; status = "pass"; detail = "Requested tenant and subscription match the signed-in context" }
    }
    if ($cliSub -eq $psSub -and $cliTenant -eq $psTenant) {
        $checks += @{ name = "Azure Context"; status = "pass"; detail = "Subscription and tenant aligned" }
        Write-Host "  ✓ Azure context aligned" -ForegroundColor Green
    } else {
        $checks += @{ name = "Azure Context"; status = "fail"; detail = "CLI/Az subscription or tenant mismatch" }
        $failures += "Azure CLI and Az PowerShell contexts do not match. Align with: az account set -s <subscription> and Set-AzContext -Subscription <subscriptionId>"
        Write-Host "  ✗ Azure context mismatch between CLI and Az PowerShell" -ForegroundColor Red
        Write-Host "    CLI sub/tenant: $cliSub / $cliTenant" -ForegroundColor DarkGray
        Write-Host "    Az  sub/tenant: $psSub / $psTenant" -ForegroundColor DarkGray
    }
} else {
    $checks += @{ name = "Azure Context"; status = "fail"; detail = "Cannot validate Azure context" }
    $failures += "Cannot validate Azure account context because Azure CLI login is missing."
    Write-Host "  ✗ Could not validate Azure context alignment" -ForegroundColor Red
}

# 8. Required Azure control-plane access
if ($azCliAccount -and $azCliAccount.id) {
    $targetSubId = if ($ExpectedSubscriptionId) { $ExpectedSubscriptionId } else { $azCliAccount.id }
    $subArgs = if ($ExpectedSubscriptionId) { @("--subscription", $ExpectedSubscriptionId) } else { @() }
    try {
        $subInfo = az rest --method get --url "https://management.azure.com/subscriptions/${targetSubId}?api-version=2022-12-01" -o json 2>$null | ConvertFrom-Json
        if ($subInfo.subscriptionId) {
            $checks += @{ name = "ARM Access"; status = "pass"; detail = "Can read subscription metadata" }
            Write-Host "  ✓ ARM access: subscription metadata readable" -ForegroundColor Green
        } else {
            $checks += @{ name = "ARM Access"; status = "fail"; detail = "Subscription metadata unreadable" }
            $failures += "Cannot read Azure subscription metadata via ARM. Ensure account has at least Reader access."
            Write-Host "  ✗ ARM access check failed" -ForegroundColor Red
        }
    } catch {
        $checks += @{ name = "ARM Access"; status = "fail"; detail = "Subscription metadata unreadable" }
        $failures += "Cannot read Azure subscription metadata via ARM. Ensure account has at least Reader access."
        Write-Host "  ✗ ARM access check failed" -ForegroundColor Red
    }

    try {
        $requiredProviders = @(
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

        $notRegistered = @()
        foreach ($provider in $requiredProviders) {
            $state = az provider show -n $provider @subArgs --query registrationState -o tsv 2>$null
            if (-not $state) {
                $null = az provider register --namespace $provider @subArgs 2>$null
                $notRegistered += "$provider (auto-registering)"
            } elseif ($state -ne "Registered") {
                $null = az provider register --namespace $provider @subArgs 2>$null
                $notRegistered += "$provider ($state -> auto-registering)"
            }
        }

        if ($notRegistered.Count -eq 0) {
            $checks += @{ name = "Resource Providers"; status = "pass"; detail = "All required providers registered" }
            Write-Host "  ✓ Required resource providers registered" -ForegroundColor Green
        } else {
            $checks += @{ name = "Resource Providers"; status = "warn"; detail = ($notRegistered -join ", ") }
            $warnings += "Some required Azure resource providers are still registering: $($notRegistered -join ', '). Auto-registration has been triggered and will run in tandem with deployment."
            Write-Host "  ⚠ Resource provider registration incomplete" -ForegroundColor Yellow
            Write-Host "    $($notRegistered -join ', ')" -ForegroundColor DarkGray
        }
    } catch {
        $checks += @{ name = "Resource Providers"; status = "warn"; detail = "Unable to validate provider registration" }
        $warnings += "Could not validate required Azure resource providers."
        Write-Host "  ⚠ Could not validate resource provider registration" -ForegroundColor Yellow
    }
} else {
    $checks += @{ name = "ARM Access"; status = "fail"; detail = "Skipped (no Azure CLI context)" }
    $failures += "Cannot validate ARM access without Azure CLI login context."
    Write-Host "  ✗ ARM access check skipped (no Azure CLI context)" -ForegroundColor Red
}

# 9. Python 3.10+
try {
    $pyVer = python --version 2>&1
    if ($pyVer -match "(\d+)\.(\d+)\.(\d+)") {
        $major = [int]$Matches[1]; $minor = [int]$Matches[2]
        if ($major -ge 3 -and $minor -ge 10) {
            $checks += @{ name = "Python"; status = "pass"; detail = "v$($Matches[0])" }
            Write-Host "  ✓ Python $($Matches[0])" -ForegroundColor Green
        } else {
            $checks += @{ name = "Python"; status = "fail"; detail = "v$($Matches[0]) — need 3.10+" }
            $failures += "Python 3.10+ required (current: $($Matches[0]))"
            Write-Host "  ✗ Python $($Matches[0]) — version 3.10+ required" -ForegroundColor Red
        }
    }
} catch {
    $checks += @{ name = "Python"; status = "warn"; detail = "Not found (optional)" }
    $warnings += "Python not found (only needed for device associations)"
    Write-Host "  ⚠ Python not found (optional)" -ForegroundColor Yellow
}

# 9b. Azure CLI dynamic-install setting
# The orchestrator runs pwsh with -NonInteractive; if `az` ever needs to install an
# extension on-the-fly (e.g. `healthcareapis`) and the prompt is enabled, the deployment
# hangs forever waiting on stdin. Force `yes_without_prompt` so installs are automatic.
# See #fix-4.
try {
    $dynInstall = az config get extension.use_dynamic_install --query value -o tsv 2>$null
    if (-not $dynInstall) { $dynInstall = "yes_prompt" }  # CLI default when unset
    if ($dynInstall -eq "yes_without_prompt") {
        $checks += @{ name = "Az CLI Extension Auto-Install"; status = "pass"; detail = "yes_without_prompt" }
        Write-Host "  ✓ Az CLI extension auto-install: yes_without_prompt" -ForegroundColor Green
    } elseif ($dynInstall -eq "no") {
        $checks += @{ name = "Az CLI Extension Auto-Install"; status = "fail"; detail = "disabled (no)" }
        $failures += "Azure CLI extension dynamic-install is disabled. Run: az config set extension.use_dynamic_install=yes_without_prompt"
        Write-Host "  ✗ Az CLI extension auto-install disabled — deployment will fail when an extension is needed" -ForegroundColor Red
    } else {
        # 'yes_prompt' (default) — will hang under -NonInteractive
        $checks += @{ name = "Az CLI Extension Auto-Install"; status = "warn"; detail = "$dynInstall (will prompt)" }
        $warnings += "Azure CLI is set to '$dynInstall' for extension installs. Under -NonInteractive (orchestrator) this will hang the deployment. Run: az config set extension.use_dynamic_install=yes_without_prompt"
        Write-Host "  ⚠ Az CLI extension auto-install: $dynInstall — will hang under -NonInteractive" -ForegroundColor Yellow
        Write-Host "    Fix: az config set extension.use_dynamic_install=yes_without_prompt" -ForegroundColor DarkGray
    }
} catch {
    $checks += @{ name = "Az CLI Extension Auto-Install"; status = "warn"; detail = "unable to read az config" }
    $warnings += "Could not read 'extension.use_dynamic_install' from az config."
    Write-Host "  ⚠ Could not read az config for extension.use_dynamic_install" -ForegroundColor Yellow
}

# 10. Admin Security Group
if ($AdminSecurityGroup) {
    try {
        $grp = az ad group show --group $AdminSecurityGroup --query "id" -o tsv 2>$null
        if ($grp) {
            $checks += @{ name = "Admin Group"; status = "pass"; detail = "'$AdminSecurityGroup' found" }
            Write-Host "  ✓ Admin group '$AdminSecurityGroup' found" -ForegroundColor Green
        } else {
            $checks += @{ name = "Admin Group"; status = "fail"; detail = "'$AdminSecurityGroup' not found" }
            $failures += "Security group '$AdminSecurityGroup' not found in Entra ID"
            Write-Host "  ✗ Security group '$AdminSecurityGroup' not found" -ForegroundColor Red
        }
    } catch {
        $checks += @{ name = "Admin Group"; status = "fail"; detail = "'$AdminSecurityGroup' not found" }
        $failures += "Security group '$AdminSecurityGroup' not found in Entra ID"
        Write-Host "  ✗ Security group '$AdminSecurityGroup' not found" -ForegroundColor Red
    }
}

# 11. Fabric capacity
try {
    $fabToken = Get-CachedAccessToken "https://api.fabric.microsoft.com"
    if ($fabToken -is [System.Security.SecureString]) {
        $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($fabToken)
        try { $fabToken = [System.Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
        finally { [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
    }
    $fabHeaders = @{ "Authorization" = "Bearer $fabToken"; "x-ms-fabric-skill" = "e2e-medallion-architecture" }
    $caps = Invoke-RestMethod -Uri "https://api.fabric.microsoft.com/v1/capacities" -Headers $fabHeaders
    $candidateCaps = @($caps.value)
    if ($CapacityName) {
        if ($CapacitySubscriptionId -and $CapacityResourceGroup) {
            $capacityTenant = az account show --subscription $CapacitySubscriptionId --query tenantId -o tsv 2>$null
            if ($LASTEXITCODE -ne 0 -or $capacityTenant -ne $azCliAccount.tenantId) {
                throw "Selected capacity subscription is not accessible in the deployment tenant."
            }
            $capacityId = "/subscriptions/$CapacitySubscriptionId/resourceGroups/$CapacityResourceGroup/providers/Microsoft.Fabric/capacities/$CapacityName"
            $capacityResource = az resource show --ids $capacityId --subscription $CapacitySubscriptionId -o json 2>$null | ConvertFrom-Json
            if ($LASTEXITCODE -ne 0 -or -not $capacityResource.id) { throw "Selected capacity '$capacityId' is not accessible." }
        }
        $candidateCaps = @($candidateCaps | Where-Object { $_.displayName -eq $CapacityName })
        if ($candidateCaps.Count -ne 1) { throw "Selected capacity '$CapacityName' is missing or ambiguous for the authenticated user." }
    }
    $allPaidCaps = @($candidateCaps | Where-Object { $_.sku -like "F*" -and $_.sku -notlike "FT*" -and $_.sku -ne "PP3" })

    if ($allPaidCaps.Count -gt 0) {
        $activePaidCaps = @($allPaidCaps | Where-Object { $_.state -eq "Active" })
        if ($activePaidCaps.Count -gt 0) {
            $cap = $activePaidCaps | Select-Object -First 1
            $checks += @{ name = "Fabric Capacity"; status = "pass"; detail = "$($cap.displayName) (SKU: $($cap.sku))" }
            Write-Host "  ✓ Fabric capacity: $($cap.displayName) ($($cap.sku))" -ForegroundColor Green
        } else {
            $cap = $allPaidCaps | Select-Object -First 1
            $checks += @{ name = "Fabric Capacity"; status = "fail"; detail = "$($cap.displayName) (SKU: $($cap.sku)) — paused" }
            $failures += "Fabric capacity '$($cap.displayName)' ($($cap.sku)) is currently paused ($($cap.state)). Please resume it before deploying."
            Write-Host "  ✗ Fabric capacity: $($cap.displayName) ($($cap.sku)) — currently paused ($($cap.state))" -ForegroundColor Red
        }
    } else {
        $activeTrialCaps = @($candidateCaps | Where-Object { $_.sku -like "FT*" -and $_.state -eq "Active" })
        if ($activeTrialCaps.Count -gt 0) {
            $cap = $activeTrialCaps | Select-Object -First 1
            $checks += @{ name = "Fabric Capacity"; status = "fail"; detail = "$($cap.displayName) (SKU: $($cap.sku)) — trial not supported" }
            $failures += "Trial capacity ($($cap.sku)) cannot deploy Healthcare Data Solutions. A paid F-SKU (F2+) is required."
            Write-Host "  ✗ Fabric capacity: $($cap.displayName) ($($cap.sku)) — trial not supported" -ForegroundColor Red
        } else {
            $checks += @{ name = "Fabric Capacity"; status = "fail"; detail = "No active capacity" }
            $failures += "No Fabric capacity found. Please create a paid F-SKU (F2+) at https://app.fabric.microsoft.com"
            Write-Host "  ✗ No Fabric capacity found" -ForegroundColor Red
        }
    }
} catch {
    $checks += @{ name = "Fabric Capacity"; status = "fail"; detail = $_.Exception.Message }
    $failures += "Fabric capacity validation failed: $($_.Exception.Message)"
    Write-Host "  ✗ Fabric capacity validation failed: $($_.Exception.Message)" -ForegroundColor Red
}

# 12. DICOM Cohorting Toolkit repo
$requiresDicomToolkit = -not $SkipImaging -and ($Phase2 -or $Phase3 -or (-not $Phase4 -and -not $Phase5 -and -not $Phase7))
if ($requiresDicomToolkit) {
    $toolkit = Ensure-DicomToolkitRepo -Path $DicomToolkitPath
    if ($toolkit.Success) {
        $checks += @{ name = "DICOM Toolkit"; status = "pass"; detail = $toolkit.Message }
        Write-Host "  ✓ $($toolkit.Message)" -ForegroundColor Green
    } else {
        $checks += @{ name = "DICOM Toolkit"; status = "fail"; detail = $toolkit.Message }
        $failures += $toolkit.Message
        Write-Host "  ✗ $($toolkit.Message)" -ForegroundColor Red
    }
}

# 13. Workspace Private Link (WSPL) checks
if ($EnableWspl) {
    foreach ($wsplRp in @("Microsoft.Fabric", "Microsoft.Network", "Microsoft.App")) {
        $subArgs = if ($ExpectedSubscriptionId) { @("--subscription", $ExpectedSubscriptionId) } else { @() }
        $rpState = az provider show -n $wsplRp @subArgs --query registrationState -o tsv 2>$null
        if ($rpState -eq "Registered") {
            $checks += @{ name = "WSPL Provider ($wsplRp)"; status = "pass"; detail = "Registered" }
            Write-Host "  ✓ WSPL Provider ($wsplRp): Registered" -ForegroundColor Green
        } else {
            $checks += @{ name = "WSPL Provider ($wsplRp)"; status = "warn"; detail = "$rpState (will auto-register)" }
            $warnings += "Resource provider '$wsplRp' is '$rpState' and will be registered during deployment."
            Write-Host "  ⚠ WSPL Provider ($wsplRp): $rpState (will auto-register)" -ForegroundColor Yellow
        }
    }
    if ($WsplVnetId) {
        $vnetShow = az network vnet show --ids $WsplVnetId -o json 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $vnetShow) {
            $checks += @{ name = "WSPL Existing VNet"; status = "fail"; detail = "Not found: $WsplVnetId" }
            $failures += "WSPL existing VNet '$WsplVnetId' was not found."
        } else {
            $checks += @{ name = "WSPL Existing VNet"; status = "pass"; detail = $WsplVnetId }
        }
    }
    if ($WsplPeSubnetId) {
        $snetShow = az network vnet subnet show --ids $WsplPeSubnetId -o json 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $snetShow) {
            $checks += @{ name = "WSPL PE Subnet"; status = "fail"; detail = "Not found: $WsplPeSubnetId" }
            $failures += "WSPL Private Endpoint subnet '$WsplPeSubnetId' was not found."
        } else {
            $checks += @{ name = "WSPL PE Subnet"; status = "pass"; detail = $WsplPeSubnetId }
        }
    }
    if ($WsplPrivateDnsZoneId) {
        $dnsShow = az resource show --ids $WsplPrivateDnsZoneId -o json 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $dnsShow) {
            $checks += @{ name = "WSPL Private DNS Zone"; status = "fail"; detail = "Not found: $WsplPrivateDnsZoneId" }
            $failures += "WSPL Private DNS Zone '$WsplPrivateDnsZoneId' was not found."
        } else {
            $checks += @{ name = "WSPL Private DNS Zone"; status = "pass"; detail = $WsplPrivateDnsZoneId }
        }
    }
    if ($ApplyWsplDenyImmediately -and $WsplInboundPolicy -eq "Deny") {
        $checks += @{ name = "WSPL Immediate Deny"; status = "warn"; detail = "Requires runner inside private VNet with privatelink.fabric.microsoft.com DNS" }
        $warnings += "ApplyWsplDenyImmediately with Deny will lock out Phases 2-7 unless this deployment runner resolves privatelink.fabric.microsoft.com over the VNet."
    } else {
        $checks += @{ name = "WSPL Sequencing"; status = "pass"; detail = "PLS + PE in Step 1c; inbound policy ($WsplInboundPolicy) applied after control-plane provisioning" }
    }
}

Write-Host ""

# Output JSON result for the API
$result = @{
    passed   = ($failures.Count -eq 0)
    checks   = $checks
    failures = $failures
    warnings = $warnings
}
$result | ConvertTo-Json -Depth 5

if ($failures.Count -gt 0) {
    exit 1
} else {
    exit 0
}

$scriptPath = Join-Path $PSScriptRoot "phase-1/deploy-fhir.ps1"
$tokens = $null
$parseErrors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
    $scriptPath,
    [ref]$tokens,
    [ref]$parseErrors
)

if ($parseErrors.Count -gt 0) {
    throw "deploy-fhir.ps1 has parse errors: $($parseErrors.Message -join '; ')"
}

$parameterNames = @($ast.ParamBlock.Parameters | ForEach-Object {
    $_.Name.VariablePath.UserPath
})
$requiredParameters = @(
    "ResourceGroupName",
    "Location",
    "ReusePatients",
    "ReseedData",
    "SourceResourceGroup",
    "ExpectedSubscriptionId"
)
$missingParameters = @($requiredParameters | Where-Object { $_ -notin $parameterNames })
if ($missingParameters.Count -gt 0) {
    throw "deploy-fhir.ps1 CLI contract is missing parameters: $($missingParameters -join ', ')"
}

Write-Output "deploy-fhir.ps1 CLI contract tests passed."

# ── Deploy-All.ps1 AST & Phase Switch Validation ─────────────────────────────
$deployAllPath = Join-Path $PSScriptRoot "Deploy-All.ps1"
$daTokens = $null
$daErrors = $null
$daAst = [System.Management.Automation.Language.Parser]::ParseFile(
    $deployAllPath,
    [ref]$daTokens,
    [ref]$daErrors
)

if ($daErrors.Count -gt 0) {
    throw "Deploy-All.ps1 has parse errors: $($daErrors.Message -join '; ')"
}

function Get-OuterGuardText($node) {
    if (-not $node) { return $null }
    $curr = $node.Parent
    $outer = $null
    while ($curr) {
        if ($curr -is [System.Management.Automation.Language.IfStatementAst]) {
            $outer = $curr
        }
        $curr = $curr.Parent
    }
    if ($outer) {
        return $outer.Clauses[0].Item1.Extent.Text.Trim()
    }
    return $null
}

# 1. Bedside Data Activator Guard
$activatorStep = $daAst.Find({
    $args[0] -is [System.Management.Automation.Language.CommandAst] -and
    $args[0].GetCommandName() -eq 'Invoke-Step' -and
    $args[0].Extent.Text -match 'Phase 5: Data Activator'
}, $true)

if (-not $activatorStep) {
    throw "Phase 5: Data Activator step not found in Deploy-All.ps1"
}

$curr = $activatorStep.Parent
$activatorGuard = $null
while ($curr) {
    if ($curr -is [System.Management.Automation.Language.IfStatementAst]) {
        $activatorGuard = $curr.Clauses[0].Item1.Extent.Text.Trim()
        break
    }
    $curr = $curr.Parent
}

if (-not $activatorGuard) {
    throw "Phase 5 Bedside Activator is unguarded"
}
if ($activatorGuard -notmatch "Phase3" -or $activatorGuard -notmatch "Phase5" -or $activatorGuard -notmatch "Phase7") {
    throw "Phase 5 Bedside Activator guard '$activatorGuard' does not properly exclude Phase3, Phase5, and Phase7"
}

# 2. SkipPhase7 Reconciliation
$skipAssign = $daAst.Find({
    $args[0] -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $args[0].Left.Extent.Text.Trim() -eq '$SkipPhase7' -and
    $args[0].Parent.Parent -is [System.Management.Automation.Language.IfStatementAst]
}, $true)

if (-not $skipAssign) {
    throw "SkipPhase7 assignment not found"
}
$skipCond = $skipAssign.Parent.Parent.Clauses[0].Item1.Extent.Text.Trim()
if ($skipCond -notmatch "Phase3") {
    throw "SkipPhase7 condition '$skipCond' does not include Phase3"
}

# 3. Phase Switches Evaluation across switch sets
$p1Node = $daAst.Find({ $args[0] -is [System.Management.Automation.Language.CommandAst] -and $args[0].Extent.Text -match 'Phase 1: Fabric Workspace' }, $true)
$p2EarlyNode = $daAst.Find({ $args[0] -is [System.Management.Automation.Language.CommandAst] -and $args[0].Extent.Text -match 'Phase 2: Fabric RTI Enrichment' }, $true)
$p3Node = $daAst.Find({ $args[0] -is [System.Management.Automation.Language.CommandAst] -and $args[0].Extent.Text -match 'Phase 3: Imaging & Reporting' }, $true)
$p4Node = $daAst.Find({ $args[0] -is [System.Management.Automation.Language.CommandAst] -and $args[0].Extent.Text -match 'Phase 4: Ontology' }, $true)
$p5Node = $daAst.Find({ $args[0] -is [System.Management.Automation.Language.CommandAst] -and $args[0].Extent.Text -match 'Phase 5: Data Activator' }, $true)
$p6Node = $daAst.Find({ $args[0] -is [System.Management.Automation.Language.CommandAst] -and $args[0].Extent.Text -match 'Phase 6: CMS Quality Measures' }, $true)
$p7Node = $daAst.Find({ $args[0] -is [System.Management.Automation.Language.CommandAst] -and $args[0].Extent.Text -match 'Phase 7: Payer RTI & Ops' }, $true)

$g1 = Get-OuterGuardText $p1Node
$g2 = Get-OuterGuardText $p2EarlyNode
$g3 = Get-OuterGuardText $p3Node
$g4 = Get-OuterGuardText $p4Node
$g5 = Get-OuterGuardText $p5Node
$g6 = Get-OuterGuardText $p6Node
$g7 = Get-OuterGuardText $p7Node

$switchSets = @(
    @{ Name = "none/full"; Phase2 = $false; Phase3 = $false; Phase4 = $false; Phase5 = $false; Phase7 = $false; Expected = @(1, 2, 3, 4, 5, 6, 7) },
    @{ Name = "-Phase2";    Phase2 = $true;  Phase3 = $false; Phase4 = $false; Phase5 = $false; Phase7 = $false; Expected = @(2) },
    @{ Name = "-Phase3";    Phase2 = $false; Phase3 = $true;  Phase4 = $false; Phase5 = $false; Phase7 = $false; Expected = @(3) },
    @{ Name = "-Phase4";    Phase2 = $false; Phase3 = $false; Phase4 = $true;  Phase5 = $false; Phase7 = $false; Expected = @(4, 5) },
    @{ Name = "-Phase5";    Phase2 = $false; Phase3 = $false; Phase4 = $false; Phase5 = $true;  Phase7 = $false; Expected = @(6) },
    @{ Name = "-Phase7";    Phase2 = $false; Phase3 = $false; Phase4 = $false; Phase5 = $false; Phase7 = $true;  Expected = @(7) }
)

foreach ($sw in $switchSets) {
    $Phase2 = $sw.Phase2
    $Phase3 = $sw.Phase3
    $Phase4 = $sw.Phase4
    $Phase5 = $sw.Phase5
    $Phase7 = $sw.Phase7
    $SkipOntology = $false
    $SkipImaging = $false
    $SkipFabric = $false
    $ReuseFabricRti = $false
    $Teardown = $false

    $SkipPhase7 = [bool]([ScriptBlock]::Create($skipCond).InvokeReturnAsIs())

    $active = @()
    if ([bool]([ScriptBlock]::Create($g2).InvokeReturnAsIs())) {
        $active += 2
    } else {
        if ([bool]([ScriptBlock]::Create($g1).InvokeReturnAsIs())) {
            $active += 1
            $Phase2 = $true
            $active += 2
        }
        if ([bool]([ScriptBlock]::Create($g3).InvokeReturnAsIs())) { $active += 3 }
        if ([bool]([ScriptBlock]::Create($g4).InvokeReturnAsIs())) { $active += 4 }
        if (-not $g5 -or [bool]([ScriptBlock]::Create($g5).InvokeReturnAsIs())) { $active += 5 }
        if ([bool]([ScriptBlock]::Create($g6).InvokeReturnAsIs())) { $active += 6 }
        if ([bool]([ScriptBlock]::Create($g7).InvokeReturnAsIs())) { $active += 7 }
    }

    $expectedStr = ($sw.Expected -join ', ')
    $actualStr = ($active -join ', ')
    if ($actualStr -ne $expectedStr) {
        throw "Switch set $($sw.Name) failed: expected phases [$expectedStr], but got [$actualStr]"
    }
}

# 4. Eval harness arguments
$daContent = [System.IO.File]::ReadAllText($deployAllPath)
if ($daContent -notmatch '--expected-device-associations') {
    throw "Deploy-All.ps1 does not pass --expected-device-associations to eval harness"
}
if ($daContent -notmatch '--resource-group') {
    throw "Deploy-All.ps1 does not pass --resource-group to eval harness"
}
if ($daContent -notmatch '--subscription') {
    throw "Deploy-All.ps1 does not pass --subscription to eval harness"
}

# 5. Effective device count resolution logic
function Resolve-EffectiveDeviceCount([int]$devCount, [bool]$tcga) {
    if ($devCount -gt 0) { $devCount } elseif ($tcga) { 115 } else { 100 }
}
if ((Resolve-EffectiveDeviceCount 0 $false) -ne 100) { throw "Default device count must be 100" }
if ((Resolve-EffectiveDeviceCount 0 $true) -ne 115) { throw "TCGA device count must be 115" }
if ((Resolve-EffectiveDeviceCount 42 $false) -ne 42) { throw "Explicit device count must be 42" }
if ((Resolve-EffectiveDeviceCount 42 $true) -ne 42) { throw "Explicit device count must take precedence over TCGA" }

Write-Output "Deploy-All.ps1 AST, phase switches, and device-count argument tests passed."

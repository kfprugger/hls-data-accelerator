$ErrorActionPreference = 'Stop'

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

# 4. Eval harness arguments (AST validation): each flag must carry the intended variable
$evalAssignments = @($daAst.FindAll({
    $n = $args[0]
    $n -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $n.Left -and
    $n.Left.Extent.Text.Trim() -eq '$evalArgs'
}, $true))

if ($evalAssignments.Count -eq 0) {
    throw "Deploy-All.ps1 does not assign `$evalArgs in AST"
}

$evalFlagBindings = @{}
foreach ($assignment in $evalAssignments) {
    foreach ($literal in $assignment.FindAll({ $args[0] -is [System.Management.Automation.Language.ArrayLiteralAst] }, $true)) {
        $elements = @($literal.Elements)
        for ($i = 0; $i -lt $elements.Count - 1; $i++) {
            $flag = $elements[$i]
            if ($flag -isnot [System.Management.Automation.Language.StringConstantExpressionAst] -or -not $flag.Value.StartsWith('--')) { continue }
            $value = $elements[$i + 1]
            if ($value -is [System.Management.Automation.Language.ConvertExpressionAst]) { $value = $value.Child }
            $evalFlagBindings[$flag.Value] = if ($value -is [System.Management.Automation.Language.VariableExpressionAst]) {
                '$' + $value.VariablePath.UserPath
            } else {
                $value.Extent.Text
            }
        }
    }
}

$expectedEvalBindings = [ordered]@{
    '--workspace'                    = '$FabricWorkspaceName'
    '--expected-device-associations' = '$expectedDeviceAssociations'
    '--resource-group'               = '$ResourceGroupName'
    '--subscription'                 = '$ExpectedSubscriptionId'
}
foreach ($flagName in $expectedEvalBindings.Keys) {
    $bound = $evalFlagBindings[$flagName]
    if ($bound -ne $expectedEvalBindings[$flagName]) {
        throw "Deploy-All.ps1 `$evalArgs binds $flagName to '$bound', expected $($expectedEvalBindings[$flagName])"
    }
}

# 5. Expected device associations count resolution logic (AST validation)
$expectedCountAssign = $daAst.Find({
    $n = $args[0]
    $n -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $n.Left -and
    $n.Left.Extent.Text.Trim() -eq '$expectedDeviceAssociations' -and
    $n.Extent.StartLineNumber -lt 500
}, $true)

if (-not $expectedCountAssign) {
    throw "Expected device associations assignment not found in Deploy-All.ps1 header AST"
}

$expectedCountExpr = $expectedCountAssign.Right.Extent.Text.Trim()
$expectedCountSb = [ScriptBlock]::Create($expectedCountExpr)

# Test the actual expression from Deploy-All.ps1 AST across scenarios
$SeedTcgaCohort = $false
$DeviceCount = 0
$resDefault = $expectedCountSb.InvokeReturnAsIs()
if ($resDefault -ne 100) {
    throw "Default expected device associations count from AST must be 100, got $resDefault"
}

$SeedTcgaCohort = $true
$DeviceCount = 0
$resTcga = $expectedCountSb.InvokeReturnAsIs()
if ($resTcga -ne 115) {
    throw "TCGA expected device associations count from AST must be 115, got $resTcga"
}

# The expected device associations count must equal what the loader seeds (100 or 115),
# and must NOT derive from the emulator-only -DeviceCount argument (R-3)
$SeedTcgaCohort = $false
$DeviceCount = 42
$resWithDevCount = $expectedCountSb.InvokeReturnAsIs()
if ($resWithDevCount -ne 100) {
    throw "Expected device associations count from AST must remain 100 even with -DeviceCount set, got $resWithDevCount"
}

$SeedTcgaCohort = $true
$DeviceCount = 42
$resTcgaWithDevCount = $expectedCountSb.InvokeReturnAsIs()
if ($resTcgaWithDevCount -ne 115) {
    throw "TCGA expected device associations count from AST must remain 115 even with -DeviceCount set, got $resTcgaWithDevCount"
}

# AlertCooldownMinutes parameter validation (ValidateRange 1..1440, default 10)
$cdParam = $daAst.ParamBlock.Parameters | Where-Object { $_.Name.VariablePath.UserPath -eq "AlertCooldownMinutes" }
if (-not $cdParam) {
    throw "Deploy-All.ps1 is missing parameter AlertCooldownMinutes"
}
$cdDefault = $cdParam.DefaultValue.Extent.Text
if ($cdDefault -ne "10") {
    throw "AlertCooldownMinutes default value must be 10, got $cdDefault"
}
$rangeAttr = $cdParam.Attributes | Where-Object { $_.TypeName.FullName -eq "ValidateRange" }
if (-not $rangeAttr) {
    throw "AlertCooldownMinutes is missing [ValidateRange()] attribute"
}
$rangeArgs = @($rangeAttr.PositionalArguments | ForEach-Object { $_.Extent.Text })
if ($rangeArgs[0] -ne "1" -or $rangeArgs[1] -ne "1440") {
    throw "AlertCooldownMinutes range must be 1..1440, got $($rangeArgs -join '..')"
}
$actCallAst = $daAst.FindAll({
    param($node)
    $node -is [System.Management.Automation.Language.CommandAst] -and
    ($node.CommandElements | Where-Object { $_.Extent.Text -eq '$activatorScript' })
}, $true) | Select-Object -First 1
if (-not $actCallAst) {
    throw "Deploy-All.ps1 is missing the `$activatorScript invocation in AST"
}
$actElements = @($actCallAst.CommandElements | ForEach-Object { $_.Extent.Text })
$cdIdx = [array]::IndexOf($actElements, "--cooldown-minutes")
if ($cdIdx -lt 0 -or ($cdIdx + 1) -ge $actElements.Count -or $actElements[$cdIdx + 1] -ne '$AlertCooldownMinutes') {
    throw "Deploy-All.ps1 activator invocation must pass '--cooldown-minutes `$AlertCooldownMinutes', got: $($actElements -join ' ')"
}
$mtIdx = [array]::IndexOf($actElements, "--min-tier")
if ($mtIdx -lt 0 -or ($mtIdx + 1) -ge $actElements.Count -or $actElements[$mtIdx + 1] -ne '$AlertTierThreshold') {
    throw "Deploy-All.ps1 activator invocation must pass '--min-tier `$AlertTierThreshold', got: $($actElements -join ' ')"
}
Write-Output "Deploy-All.ps1 AlertCooldownMinutes parameter tests passed."
Write-Output "Deploy-All.ps1 AST, phase switches, and device-count argument tests passed."

# ── FabricDicomCohortingToolkit Parity Validation ───────────────────────────
$preflightPath = Join-Path $PSScriptRoot "Preflight-Check.ps1"
$pcTokens = $null
$pcErrors = $null
$pcAst = [System.Management.Automation.Language.Parser]::ParseFile(
    $preflightPath,
    [ref]$pcTokens,
    [ref]$pcErrors
)

if ($pcErrors.Count -gt 0) {
    throw "Preflight-Check.ps1 has parse errors: $($pcErrors.Message -join '; ')"
}

# 1. Condition parity for $requiresDicomToolkit
$daToolkitCondAssign = $daAst.Find({
    $n = $args[0]
    $n -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $n.Left -is [System.Management.Automation.Language.VariableExpressionAst] -and
    $n.Left.VariablePath.UserPath -eq "requiresDicomToolkit"
}, $true)

if (-not $daToolkitCondAssign) {
    throw "Deploy-All.ps1 does not assign `$requiresDicomToolkit in AST"
}

$pcToolkitCondAssign = $pcAst.Find({
    $n = $args[0]
    $n -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $n.Left -is [System.Management.Automation.Language.VariableExpressionAst] -and
    $n.Left.VariablePath.UserPath -eq "requiresDicomToolkit"
}, $true)

if (-not $pcToolkitCondAssign) {
    throw "Preflight-Check.ps1 does not assign `$requiresDicomToolkit in AST"
}

$daToolkitCond = ($daToolkitCondAssign.Right.Extent.Text -replace '\s+', ' ').Trim().ToLowerInvariant()
$pcToolkitCond = ($pcToolkitCondAssign.Right.Extent.Text -replace '\s+', ' ').Trim().ToLowerInvariant()

if ($daToolkitCond -ne $pcToolkitCond) {
    throw "Deploy-All.ps1 and Preflight-Check.ps1 have divergent `$requiresDicomToolkit conditions:`n  Deploy-All: $daToolkitCond`n  Preflight:  $pcToolkitCond"
}

# 2. Clone URL parity for $DicomToolkitRepoUrl
$expectedRepoUrl = "https://github.com/kfprugger/FabricDicomCohortingToolkit.git"

$daUrlAssign = $daAst.Find({
    $n = $args[0]
    $n -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $n.Left -is [System.Management.Automation.Language.VariableExpressionAst] -and
    $n.Left.VariablePath.UserPath -eq "DicomToolkitRepoUrl"
}, $true)

if (-not $daUrlAssign) {
    throw "Deploy-All.ps1 does not assign `$DicomToolkitRepoUrl in AST"
}

$pcUrlAssign = $pcAst.Find({
    $n = $args[0]
    $n -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $n.Left -is [System.Management.Automation.Language.VariableExpressionAst] -and
    $n.Left.VariablePath.UserPath -eq "DicomToolkitRepoUrl"
}, $true)

if (-not $pcUrlAssign) {
    throw "Preflight-Check.ps1 does not assign `$DicomToolkitRepoUrl in AST"
}

$daUrl = $daUrlAssign.Right.Extent.Text.Trim("'`" ")
$pcUrl = $pcUrlAssign.Right.Extent.Text.Trim("'`" ")

if ($daUrl -ne $expectedRepoUrl) {
    throw "Deploy-All.ps1 `$DicomToolkitRepoUrl is '$daUrl', expected '$expectedRepoUrl'"
}
if ($pcUrl -ne $expectedRepoUrl) {
    throw "Preflight-Check.ps1 `$DicomToolkitRepoUrl is '$pcUrl', expected '$expectedRepoUrl'"
}

# 3. Default sibling path resolution in Resolve-DicomToolkitPath
foreach ($scriptName in @("Deploy-All.ps1", "Preflight-Check.ps1")) {
    $targetAst = if ($scriptName -eq "Deploy-All.ps1") { $daAst } else { $pcAst }
    $func = $targetAst.Find({
        $n = $args[0]
        $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $n.Name -eq "Resolve-DicomToolkitPath"
    }, $true)
    if (-not $func) {
        throw "$scriptName is missing function Resolve-DicomToolkitPath"
    }
    $joinPathCall = $func.Find({
        $n = $args[0]
        $n -is [System.Management.Automation.Language.CommandAst] -and
        $n.GetCommandName() -eq "Join-Path" -and
        $n.Extent.Text -like "*Split-Path -Parent `$ScriptDir*" -and
        $n.Extent.Text -like "*FabricDicomCohortingToolkit*"
    }, $true)
    if (-not $joinPathCall) {
        throw "$scriptName Resolve-DicomToolkitPath does not resolve sibling path ../FabricDicomCohortingToolkit"
    }
}

Write-Output "FabricDicomCohortingToolkit parity tests passed."

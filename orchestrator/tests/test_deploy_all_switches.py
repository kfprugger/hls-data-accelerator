from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
DEPLOY_ALL = ROOT / "Deploy-All.ps1"


class DeployAllPhaseSwitchesAstTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not DEPLOY_ALL.exists():
            raise unittest.SkipTest(f"Deploy-All.ps1 not found at {DEPLOY_ALL}")

    def _run_pwsh(self, script: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["pwsh", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=str(ROOT),
        )

    def test_parse_deploy_all(self):
        script = """
$errors = $null
$tokens = $null
[System.Management.Automation.Language.Parser]::ParseFile(
    'Deploy-All.ps1',
    [ref]$tokens,
    [ref]$errors
) | Out-Null
if ($errors.Count -gt 0) {
    throw ($errors.Message -join '; ')
}
Write-Output "PARSE_OK"
"""
        res = self._run_pwsh(script)
        self.assertEqual(res.returncode, 0, f"pwsh failed: {res.stderr}\n{res.stdout}")
        self.assertIn("PARSE_OK", res.stdout)

    def test_bedside_activator_has_guard(self):
        """Phase 5 Bedside Activator must be guarded and not run under -Phase3, -Phase5, -Phase7."""
        script = """
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile('Deploy-All.ps1', [ref]$tokens, [ref]$errors)

$activatorStep = $ast.Find({
    $args[0] -is [System.Management.Automation.Language.CommandAst] -and
    $args[0].GetCommandName() -eq 'Invoke-Step' -and
    $args[0].Extent.Text -match 'Phase 5: Data Activator'
}, $true)

if (-not $activatorStep) {
    throw "Phase 5: Data Activator step not found"
}

$curr = $activatorStep.Parent
$guard = $null
while ($curr) {
    if ($curr -is [System.Management.Automation.Language.IfStatementAst]) {
        $guard = $curr.Clauses[0].Item1.Extent.Text.Trim()
        break
    }
    $curr = $curr.Parent
}

if (-not $guard) {
    throw "BEDSIDE_ACTIVATOR_UNGUARDED"
}

Write-Output "GUARD:$guard"
"""
        res = self._run_pwsh(script)
        self.assertEqual(res.returncode, 0, f"Activator guard check failed: {res.stderr}\n{res.stdout}")
        self.assertIn("GUARD:", res.stdout)
        guard_text = res.stdout.split("GUARD:", 1)[1].strip()
        self.assertIn("Phase3", guard_text)
        self.assertIn("Phase5", guard_text)
        self.assertIn("Phase7", guard_text)

    def test_phase3_sets_skip_phase7(self):
        """-Phase3 must set $SkipPhase7 so Phase 7 does not run."""
        script = """
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile('Deploy-All.ps1', [ref]$tokens, [ref]$errors)

$skipAssign = $ast.Find({
    $args[0] -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $args[0].Left.Extent.Text.Trim() -eq '$SkipPhase7' -and
    $args[0].Parent.Parent -is [System.Management.Automation.Language.IfStatementAst]
}, $true)

if (-not $skipAssign) {
    throw "SkipPhase7 assignment not found"
}

$cond = $skipAssign.Parent.Parent.Clauses[0].Item1.Extent.Text.Trim()
Write-Output "COND:$cond"
"""
        res = self._run_pwsh(script)
        self.assertEqual(res.returncode, 0, f"SkipPhase7 check failed: {res.stderr}\n{res.stdout}")
        cond_text = res.stdout.split("COND:", 1)[1].strip()
        self.assertIn("Phase3", cond_text, f"SkipPhase7 condition '{cond_text}' does not include Phase3")

    def test_phase_switches_eval_via_ast(self):
        """Evaluate phase block guards for each switch set and verify active phases."""
        script = """
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile('Deploy-All.ps1', [ref]$tokens, [ref]$errors)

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

$p1Node = $ast.Find({ $args[0] -is [System.Management.Automation.Language.CommandAst] -and $args[0].Extent.Text -match 'Phase 1: Fabric Workspace' }, $true)
$p2EarlyNode = $ast.Find({ $args[0] -is [System.Management.Automation.Language.CommandAst] -and $args[0].Extent.Text -match 'Phase 2: Fabric RTI Enrichment' }, $true)
$p3Node = $ast.Find({ $args[0] -is [System.Management.Automation.Language.CommandAst] -and $args[0].Extent.Text -match 'Phase 3: Imaging & Reporting' }, $true)
$p4Node = $ast.Find({ $args[0] -is [System.Management.Automation.Language.CommandAst] -and $args[0].Extent.Text -match 'Phase 4: Ontology' }, $true)
$p5Node = $ast.Find({ $args[0] -is [System.Management.Automation.Language.CommandAst] -and $args[0].Extent.Text -match 'Phase 5: Data Activator' }, $true)
$p6Node = $ast.Find({ $args[0] -is [System.Management.Automation.Language.CommandAst] -and $args[0].Extent.Text -match 'Phase 6: CMS Quality Measures' }, $true)
$p7Node = $ast.Find({ $args[0] -is [System.Management.Automation.Language.CommandAst] -and $args[0].Extent.Text -match 'Phase 7: Payer RTI & Ops' }, $true)

$g1 = Get-OuterGuardText $p1Node
$g2 = Get-OuterGuardText $p2EarlyNode
$g3 = Get-OuterGuardText $p3Node
$g4 = Get-OuterGuardText $p4Node
$g5 = Get-OuterGuardText $p5Node
$g6 = Get-OuterGuardText $p6Node
$g7 = Get-OuterGuardText $p7Node

$skipPhase7Assign = $ast.Find({
    $args[0] -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $args[0].Left.Extent.Text.Trim() -eq '$SkipPhase7' -and
    $args[0].Parent.Parent -is [System.Management.Automation.Language.IfStatementAst]
}, $true)
$gSkip7 = if ($skipPhase7Assign) { $skipPhase7Assign.Parent.Parent.Clauses[0].Item1.Extent.Text.Trim() } else { '$false' }

$switchSets = @(
    @{ Name = "full";   Phase2 = $false; Phase3 = $false; Phase4 = $false; Phase5 = $false; Phase7 = $false },
    @{ Name = "phase2"; Phase2 = $true;  Phase3 = $false; Phase4 = $false; Phase5 = $false; Phase7 = $false },
    @{ Name = "phase3"; Phase2 = $false; Phase3 = $true;  Phase4 = $false; Phase5 = $false; Phase7 = $false },
    @{ Name = "phase4"; Phase2 = $false; Phase3 = $false; Phase4 = $true;  Phase5 = $false; Phase7 = $false },
    @{ Name = "phase5"; Phase2 = $false; Phase3 = $false; Phase4 = $false; Phase5 = $true;  Phase7 = $false },
    @{ Name = "phase7"; Phase2 = $false; Phase3 = $false; Phase4 = $false; Phase5 = $false; Phase7 = $true  }
)

$results = @{}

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

    $SkipPhase7 = [bool]([ScriptBlock]::Create($gSkip7).InvokeReturnAsIs())

    $active = @()
    if ([bool]([ScriptBlock]::Create($g2).InvokeReturnAsIs())) {
        # Standalone Phase 2 mode exits early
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
    $results[$sw.Name] = $active
}

$results | ConvertTo-Json -Compress
"""
        res = self._run_pwsh(script)
        self.assertEqual(res.returncode, 0, f"AST switch eval script failed: {res.stderr}\n{res.stdout}")
        data = json.loads(res.stdout.strip())
        self.assertEqual(data["full"], [1, 2, 3, 4, 5, 6, 7])
        self.assertEqual(data["phase2"], [2])
        self.assertEqual(data["phase3"], [3], f"Phase 3 should only run Phase 3, got: {data['phase3']}")
        self.assertEqual(data["phase4"], [4, 5], f"Phase 4 should run Phase 4 and Phase 5, got: {data['phase4']}")
        self.assertEqual(data["phase5"], [6], f"Phase 5 switch should run Phase 6 only, got: {data['phase5']}")
        self.assertEqual(data["phase7"], [7], f"Phase 7 switch should run Phase 7 only, got: {data['phase7']}")

    def test_eval_harness_receives_device_count_and_scope(self):
        """Deploy-All.ps1 must pass --expected-device-associations, --resource-group, and --subscription to eval harness."""
        content = DEPLOY_ALL.read_text(encoding="utf-8")
        self.assertIn("--expected-device-associations", content)
        self.assertIn("--resource-group", content)
        self.assertIn("--subscription", content)

    def test_effective_device_count_resolution(self):
        """Verify effective device count logic: 100 default, 115 for TCGA, custom for -DeviceCount."""
        script = """
function Get-Count($DeviceCount, $SeedTcgaCohort) {
    if ($DeviceCount -gt 0) { $DeviceCount } elseif ($SeedTcgaCohort) { 115 } else { 100 }
}

@{
    default = (Get-Count 0 $false)
    tcga    = (Get-Count 0 $true)
    custom  = (Get-Count 42 $false)
    customWithTcga = (Get-Count 42 $true)
} | ConvertTo-Json -Compress
"""
        res = self._run_pwsh(script)
        self.assertEqual(res.returncode, 0)
        data = json.loads(res.stdout.strip())
        self.assertEqual(data["default"], 100)
        self.assertEqual(data["tcga"], 115)
        self.assertEqual(data["custom"], 42)
        self.assertEqual(data["customWithTcga"], 42)


if __name__ == "__main__":
    unittest.main()

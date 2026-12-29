from __future__ import annotations

import importlib
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any


class DeployCapacitySelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._repo_root = Path(__file__).resolve().parents[2]
        self._orchestrator_dir = str(Path(__file__).resolve().parents[1])
        if self._orchestrator_dir not in sys.path:
            sys.path.insert(0, self._orchestrator_dir)
        self.addCleanup(self._cleanup_imports)

        self.invoke_powershell = importlib.import_module("activities.invoke_powershell")

    def _cleanup_imports(self) -> None:
        sys.modules.pop("activities.invoke_powershell", None)
        sys.modules.pop("shared.policy_tags", None)
        if self._orchestrator_dir in sys.path:
            sys.path.remove(self._orchestrator_dir)

    def base_deploy_config(self, **overrides: Any) -> dict[str, Any]:
        config: dict[str, Any] = {
            "expected_tenant_id": "11111111-1111-1111-1111-111111111111",
            "expected_subscription_id": "22222222-2222-2222-2222-222222222222",
            "fabric_workspace_name": "clinical-fabric-ws",
            "resource_group_name": "rg-clinical-deploy",
            "location": "eastus",
            "patient_count": 25,
            "capacity_subscription_id": "sub-selected-001",
            "capacity_resource_group": "rg-paid-capacity",
            "capacity_name": "paid-f64-capacity",
        }
        config.update(overrides)
        return config

    def assert_argument_pair(self, args: list[str], name: str, value: str) -> None:
        self.assertIn(name, args)
        self.assertEqual(args[args.index(name) + 1], value)

    def test_deploy_arg_builder_passes_selected_capacity_in_file_mode_without_tags(self) -> None:
        args = self.invoke_powershell._build_deploy_args(self.base_deploy_config(tags={}))

        self.assertEqual(args[:4], ["pwsh", "-NoProfile", "-NonInteractive", "-File"])
        self.assert_argument_pair(args, "-CapacitySubscriptionId", "sub-selected-001")
        self.assert_argument_pair(args, "-CapacityResourceGroup", "rg-paid-capacity")
        self.assert_argument_pair(args, "-CapacityName", "paid-f64-capacity")

    def test_deploy_arg_builder_passes_selected_capacity_in_command_mode_with_tags(self) -> None:
        args = self.invoke_powershell._build_deploy_args(
            self.base_deploy_config(tags={"Owner": "Clinical Ops"})
        )

        self.assertEqual(args[:4], ["pwsh", "-NoProfile", "-NonInteractive", "-Command"])
        command = args[-1]
        self.assertIn("-CapacitySubscriptionId 'sub-selected-001'", command)
        self.assertIn("-CapacityResourceGroup 'rg-paid-capacity'", command)
        self.assertIn("-CapacityName 'paid-f64-capacity'", command)
        self.assertIn("-Tags ", command)
        self.assertNotIn(" -File ", command)

    @unittest.skipIf(shutil.which("pwsh") is None, "PowerShell is required to test Deploy-All.ps1")
    def test_deploy_all_script_accepts_and_assigns_the_selected_capacity_contract(self) -> None:
        script_path = self._repo_root / "Deploy-All.ps1"
        ast_probe = r'''
$ErrorActionPreference = 'Stop'
$Path = $env:DEPLOY_ALL_PS1
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Path, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw $errors[0].Message }

# Run only the capacity block, never the deployment entry point.
$start = $ast.Find({
    param($node)
    $node -is [System.Management.Automation.Language.AssignmentStatementAst] -and
        $node.Left.VariablePath.UserPath -eq 'selectedCapacitySpecified'
}, $true)
$statements = $start.Parent.Statements
$first = $statements.IndexOf($start)
$end = $statements.Where({
    $_ -is [System.Management.Automation.Language.AssignmentStatementAst] -and
        $_.Left.VariablePath.UserPath -eq 'existingIdentity'
}, 'First')[0]
$last = $statements.IndexOf($end) - 1
if ($first -lt 0 -or $last -le $first) { throw 'Cannot isolate workspace capacity selection' }
$assign = [scriptblock]::Create(($statements[$first..$last].Extent.Text -join "`n"))

$fabBase = 'https://fabric.invalid/v1'
$fabHeaders = @{}
$script:fabricWorkspaceId = 'workspace'
$FabricWorkspaceName = 'demo'
$CapacitySubscriptionId = 'sub'
$CapacityResourceGroup = 'rg'
$workspaceUri = "$fabBase/workspaces/$script:fabricWorkspaceId"

function Invoke-RestMethod($Uri, $Headers) {
    if ($Uri -eq "$fabBase/capacities") {
        return @{ value = @(
            @{ id = 'other'; displayName = 'first'; state = 'Active'; sku = 'F2' }
            @{ id = 'wanted'; displayName = 'selected'; state = 'Active'; sku = 'F64' }
        ) }
    }
    if ($Uri -ne $workspaceUri) { throw "Unexpected GET $Uri" }
    if (!$result.posted) { return @{ capacityId = $initial } }
    $result.reads++
    if ($scenario -eq 'failed') { return @{ capacityAssignmentProgress = 'Failed' } }
    if ($result.reads -eq 1) { return @{ capacityId = 'other'; capacityAssignmentProgress = 'Completed' } }
    $progress = if ($scenario -eq 'timeout' -or $result.reads -eq 2) { 'InProgress' } else { 'Completed' }
    return @{ capacityId = 'wanted'; capacityAssignmentProgress = $progress }
}
function Invoke-WebRequest($Uri, $Method, $Body, $Headers, $ContentType, [switch]$UseBasicParsing) {
    if ($Uri -ne "$workspaceUri/assignToCapacity" -or $Method -ne 'POST') { throw "Unexpected $Method $Uri" }
    $result.posted += ($Body | ConvertFrom-Json).capacityId
    return @{ StatusCode = 202; Headers = @{} }
}
function Start-Sleep($Seconds) { $result.waits++ }

function Test-Assignment($scenario, $CapacityName = 'selected', $initial = 'other') {
    $result = @{ posted = @(); reads = 0; waits = 0; error = $null }
    try { & $assign 6>$null }
    catch { $result.error = $_.Exception.Message }
    return $result
}
@{
    paramNames = @($ast.ParamBlock.Parameters | ForEach-Object { $_.Name.VariablePath.UserPath })
    selected = Test-Assignment 'selected'
    missing = Test-Assignment 'missing' 'unavailable'
    assigned = Test-Assignment 'assigned' 'selected' 'wanted'
    failed = Test-Assignment 'failed'
    timeout = Test-Assignment 'timeout'
} | ConvertTo-Json -Depth 5
'''

        proc = subprocess.run(
            [
                "pwsh",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                ast_probe,
            ],
            check=False,
            text=True,
            capture_output=True,
            env={**os.environ, "DEPLOY_ALL_PS1": str(script_path)},
            timeout=30,
        )

        self.assertEqual(proc.returncode, 0, proc.stderr)
        contract = json.loads(proc.stdout)
        for parameter_name in ("CapacitySubscriptionId", "CapacityResourceGroup", "CapacityName"):
            self.assertIn(parameter_name, contract["paramNames"])

        selected = contract["selected"]
        self.assertIsNone(selected["error"])
        self.assertEqual(selected["posted"], ["wanted"])
        self.assertEqual(selected["reads"], 3, "Require both the selected ID and Completed")
        self.assertIsNone(contract["assigned"]["error"])
        self.assertEqual(contract["assigned"]["posted"], [])
        self.assertEqual(contract["missing"]["posted"], [])
        self.assertIn("sub/rg/unavailable", contract["missing"]["error"])
        self.assertIn("failed to assign", contract["failed"]["error"])
        self.assertEqual(contract["failed"]["reads"], 1)
        self.assertIn("did not complete", contract["timeout"]["error"])
        self.assertGreater(contract["timeout"]["reads"], 1)
        self.assertGreater(contract["timeout"]["waits"], 0)


if __name__ == "__main__":
    unittest.main()

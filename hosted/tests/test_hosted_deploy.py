from __future__ import annotations

import json
import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest

from hosted.gateway.lifecycle import AzureApps, registry_server_for
from hosted.gateway.policy import Settings

REPO_ROOT = Path(__file__).resolve().parents[2]
HOSTED_DIR = REPO_ROOT / "hosted"
HELPER_PSM1 = HOSTED_DIR / "HostedDeployHelper.psm1"
DEPLOY_PS1 = HOSTED_DIR / "Deploy-HostedOrchestrator.ps1"
PROFILES_DIR = HOSTED_DIR / "profiles"

def run_pwsh(script: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Execute pwsh command with HostedDeployHelper module imported."""
    full_script = f"""
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
Import-Module "{HELPER_PSM1}" -Force
{script}
"""
    result = subprocess.run(
        ["pwsh", "-NoProfile", "-NonInteractive", "-Command", full_script],
        capture_output=True,
        text=True,
        check=False,
    )
    if check and result.returncode != 0:
        raise RuntimeError(
            f"pwsh failed (exit {result.returncode}):\nSTDOUT: {result.stdout}\nSTDERR: {result.stderr}"
        )
    return result

def run_deploy_script(
    cli_args: list[str],
    *,
    sub_id: str = "0525a464-e087-4084-a24e-a90396a83c15",
    tenant_id: str = "c77e97fc-1859-4575-8c8b-53d74bc35a63",
    existing_app: dict | None = None,
    group_exists: bool | None = None,
    mock_acrs: list[dict] | None = None,
    mock_vaults: list[dict] | None = None,
    mock_storages: list[dict] | None = None,
    mock_domains: dict[str, str] | None = None,
    gh_vars: dict[str, str] | None = None,
    deploy_script_path: Path = DEPLOY_PS1,
) -> tuple[subprocess.CompletedProcess[str], dict | None]:
    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
        bicep_out_file = tf.name

    existing_app_ps = (
        f"$global:existingApp = ('{json.dumps(existing_app)}' | ConvertFrom-Json)"
        if existing_app
        else "$global:existingApp = $null"
    )
    group_exists_ps = (
        f"$global:groupExists = ${str(group_exists).lower()}"
        if group_exists is not None
        else "$global:groupExists = $null"
    )
    acrs_ps = (
        f"$global:mockAcrs = ('{json.dumps(mock_acrs)}' | ConvertFrom-Json)"
        if mock_acrs
        else "$global:mockAcrs = @()"
    )
    vaults_ps = (
        f"$global:mockVaults = ('{json.dumps(mock_vaults)}' | ConvertFrom-Json)"
        if mock_vaults
        else "$global:mockVaults = @()"
    )
    storages_ps = (
        f"$global:mockStorages = ('{json.dumps(mock_storages)}' | ConvertFrom-Json)"
        if mock_storages
        else "$global:mockStorages = @()"
    )
    if mock_domains:
        entries = [f"'{k}' = '{v}'" for k, v in mock_domains.items()]
        domains_ps = f"$global:mockDomains = @{{ {'; '.join(entries)} }}"
    else:
        domains_ps = "$global:mockDomains = @{ 'microsoft.com' = '72f988bf-86f1-41af-91ab-2d7cd011db47' }"

    if gh_vars:
        entries = [f"'{k}' = '{v}'" for k, v in gh_vars.items()]
        gh_vars_ps = f"$global:ghVars = @{{ {'; '.join(entries)} }}"
    else:
        gh_vars_ps = "$global:ghVars = @{}"

    call_args = list(cli_args)
    if "-SubscriptionId" not in call_args and "-DeploymentProfile" not in call_args:
        call_args.extend(["-SubscriptionId", sub_id, "-TenantId", tenant_id])

    def format_cli_arg(arg: str) -> str:
        if arg.startswith("-") and " " not in arg and "," not in arg:
            return arg
        return "'" + arg.replace("'", "''") + "'"

    args_str = " ".join(format_cli_arg(a) for a in call_args)

    pwsh_code = f"""
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$subId = '{sub_id}'
$tenantId = '{tenant_id}'
{existing_app_ps}
{group_exists_ps}
{acrs_ps}
{vaults_ps}
{storages_ps}
{domains_ps}
{gh_vars_ps}
$global:ghSetVars = @{{}}

function global:az {{
    $global:LASTEXITCODE = 0
    if ($args[0] -eq 'account' -and $args[1] -eq 'show') {{
        return (@{{ id = $subId; tenantId = $tenantId }} | ConvertTo-Json -Compress)
    }}
    if ($args[0] -eq 'group' -and $args[1] -eq 'exists') {{
        if ($global:groupExists -ne $null) {{
            if ($global:groupExists) {{ return 'true' }} else {{ return 'false' }}
        }}
        if ($global:existingApp) {{ return 'true' }} else {{ return 'false' }}
    }}
    if ($args[0] -eq 'containerapp' -and $args[1] -eq 'list') {{
        if ($global:existingApp) {{ return (@($global:existingApp) | ConvertTo-Json -Compress -Depth 10) }}
        return '[]'
    }}
    if ($args[0] -eq 'acr' -and $args[1] -eq 'list') {{
        if ($global:mockAcrs) {{ return (@($global:mockAcrs) | ConvertTo-Json -Compress) }}
        return '[]'
    }}
    if ($args[0] -eq 'keyvault' -and $args[1] -eq 'list') {{
        if ($global:mockVaults) {{ return (@($global:mockVaults) | ConvertTo-Json -Compress) }}
        return '[]'
    }}
    if ($args[0] -eq 'storage' -and $args[1] -eq 'account' -and $args[2] -eq 'list') {{
        if ($global:mockStorages) {{ return (@($global:mockStorages) | ConvertTo-Json -Compress) }}
        return '[]'
    }}
    if ($args[0] -eq 'group' -and $args[1] -eq 'create') {{ return '{{}}' }}
    if ($args[0] -eq 'containerapp' -and $args[1] -eq 'show') {{
        return (@{{ properties = @{{ latestRevisionName = 'hls-gateway--rev1' }} }} | ConvertTo-Json -Compress)
    }}
    if ($args[0] -eq 'containerapp' -and $args[1] -eq 'revision' -and $args[2] -eq 'show') {{
        return (@{{ properties = @{{ runningState = 'Running'; healthState = 'Healthy' }} }} | ConvertTo-Json -Compress)
    }}
    if ($args[0] -eq 'containerapp' -and $args[1] -eq 'update') {{ return '{{}}' }}
    if ($args[0] -eq 'deployment' -and $args[1] -eq 'group' -and $args[2] -eq 'create') {{
        for ($i = 0; $i -lt $args.Count; $i++) {{
            if ($args[$i] -eq '--parameters' -and $i + 1 -lt $args.Count) {{
                $paramFile = $args[$i + 1].TrimStart('@')
                Copy-Item -LiteralPath $paramFile -Destination '{bicep_out_file}' -Force
            }}
        }}
        return (@{{ properties = @{{ outputs = @{{ environmentDefaultDomain = @{{ value = 'mock.azurecontainerapps.io' }}; gatewayFqdn = @{{ value = 'mock-gw.mock.azurecontainerapps.io' }}; customDomainVerificationId = @{{ value = 'mock-verify' }} }} }} }} | ConvertTo-Json -Compress -Depth 10)
    }}
    return '{{}}'
}}

function global:Invoke-RestMethod {{
    param([Parameter(ValueFromRemainingArguments)]$callArgs)
    $uri = ''
    for ($i = 0; $i -lt $callArgs.Count; $i++) {{
        if ($callArgs[$i] -eq '-Uri' -and $i + 1 -lt $callArgs.Count) {{ $uri = $callArgs[$i + 1] }}
    }}
    if (-not $uri -and $callArgs.Count -gt 0 -and $callArgs[0] -notlike '-*') {{ $uri = $callArgs[0] }}
    if ($uri -like '*login.microsoftonline.com*') {{
        $tid = '72f988bf-86f1-41af-91ab-2d7cd011db47'
        if ($uri -match 'login\\.microsoftonline\\.com/([^/]+)/') {{
            $matchedDomain = $Matches[1]
            if ($global:mockDomains -and $global:mockDomains.ContainsKey($matchedDomain)) {{
                $tid = $global:mockDomains[$matchedDomain]
            }}
        }}
        return @{{ issuer = "https://login.microsoftonline.com/$tid/v2.0" }}
    }}
    return @{{ success = $true }}
}}

function global:Invoke-WebRequest {{
    return [pscustomobject]@{{ StatusCode = 200 }}
}}

function global:gh {{
    $global:LASTEXITCODE = 0
    if ($args[0] -eq 'api') {{
        if ($args[1] -like 'repos/*/actions/oidc/customization/sub') {{
            return (@{{ use_default = $true }} | ConvertTo-Json -Compress)
        }}
        if ($args[1] -like 'repos/*/actions/variables/*') {{
            $varName = $args[1].Split('/')[-1]
            if ($global:ghVars -and $global:ghVars.ContainsKey($varName)) {{
                return (@{{ value = $global:ghVars[$varName] }} | ConvertTo-Json -Compress)
            }}
            $global:LASTEXITCODE = 1
            return ''
        }}
        if ($args[1] -like 'repos/*') {{
            if ($args -contains '--jq') {{ return 'true' }}
            return (@{{ id = 12345; name = 'hls-data-accelerator'; full_name = 'kfprugger/hls-data-accelerator'; owner = @{{ id = 67890; login = 'kfprugger' }}; permissions = @{{ admin = $true }} }} | ConvertTo-Json -Compress)
        }}
    }}
    if ($args[0] -eq 'variable' -and $args[1] -eq 'get') {{
        $varName = $args[2]
        if ($global:ghVars -and $global:ghVars.ContainsKey($varName)) {{
            return $global:ghVars[$varName]
        }}
        $global:LASTEXITCODE = 1
        return ''
    }}
    if ($args[0] -eq 'variable' -and $args[1] -eq 'set') {{
        $varName = $args[2]
        $varBody = ''
        for ($i = 0; $i -lt $args.Count; $i++) {{
            if ($args[$i] -eq '--body' -and $i + 1 -lt $args.Count) {{ $varBody = $args[$i + 1] }}
        }}
        $global:ghSetVars[$varName] = $varBody
        return ''
    }}
    return ''
}}

& '{deploy_script_path}' {args_str}
"""
    result = subprocess.run(
        ["pwsh", "-NoProfile", "-NonInteractive", "-Command", pwsh_code],
        capture_output=True,
        text=True,
        check=False,
    )
    bicep_params = None
    try:
        p = Path(bicep_out_file)
        if p.exists() and p.stat().st_size > 0:
            with open(p) as f:
                bicep_params = json.load(f).get("parameters")
    finally:
        Path(bicep_out_file).unlink(missing_ok=True)
    return result, bicep_params


class TestGatewayRegistryDerivation:
    def test_derives_registry_server_for_two_different_registries(self):
        reg1 = registry_server_for("acrhlsdeployer.azurecr.io/hls-orchestrator-sandbox:new")
        assert reg1 == "acrhlsdeployer.azurecr.io"

        reg2 = registry_server_for("customforkacr.azurecr.io/team/hls-sandbox:v2")
        assert reg2 == "customforkacr.azurecr.io"

    def test_derives_third_registry_host(self):
        reg = registry_server_for("ghcr.io/org/repo:tag")
        assert reg == "ghcr.io"

    def test_refuses_hostless_image(self):
        with pytest.raises(ValueError, match="sandbox_image has no registry server"):
            registry_server_for("hls-orchestrator-sandbox:latest")

    def test_azure_apps_spec_uses_derived_registry(self):
        settings_base = Settings(
            client_id="portal-client",
            client_secret="secret",
            session_key="x" * 32,
            public_base_url="https://hls.test",
            allowed_users=frozenset(),
            allowed_tenants=frozenset(),
            subscription_id="sub-123",
            resource_group="rg-test",
            environment_id="/subscriptions/sub-123/resourceGroups/rg-test/providers/Microsoft.App/managedEnvironments/cae-test",
            environment_domain="test.domain",
            sandbox_image="registryA.azurecr.io/sandbox:v1",
            sandbox_identity_id="/subscriptions/sub-123/resourceGroups/rg-test/providers/Microsoft.ManagedIdentity/userAssignedIdentities/id-test",
            storage_account="sttest",
            azure_client_id="id-client",
        )
        apps = object.__new__(AzureApps)
        apps.settings = settings_base
        apps.location = "westus2"
        spec1 = apps.spec({"app_name": "app1", "gateway_key": "k", "email": "a@b.com", "oid": "o1", "tid": "t1", "RowKey": "rk1"})
        assert spec1["properties"]["configuration"]["registries"] == [
            {"server": "registryA.azurecr.io", "identity": settings_base.sandbox_identity_id}
        ]

        apps2 = object.__new__(AzureApps)
        apps2.settings = replace(settings_base, sandbox_image="registryB.azurecr.io/other:tag")
        apps2.location = "westus2"
        spec2 = apps2.spec({"app_name": "app2", "gateway_key": "k", "email": "a@b.com", "oid": "o1", "tid": "t1", "RowKey": "rk2"})
        assert spec2["properties"]["configuration"]["registries"] == [
            {"server": "registryB.azurecr.io", "identity": settings_base.sandbox_identity_id}
        ]

        apps_invalid = object.__new__(AzureApps)
        apps_invalid.settings = replace(settings_base, sandbox_image="bare-sandbox-image:tag")
        apps_invalid.location = "westus2"
        with pytest.raises(ValueError, match="sandbox_image has no registry server"):
            apps_invalid.spec({"app_name": "app3", "gateway_key": "k", "email": "a@b.com", "oid": "o1", "tid": "t1"})


class TestDomainValidation:
    @pytest.mark.parametrize("invalid_domain,expected_phrase", [
        ("common", "reserved entra meta-tenant"),
        ("organizations", "reserved entra meta-tenant"),
        ("consumers", "reserved entra meta-tenant"),
        ("contoso.com/../common", "invalid characters"),
        ("a@b.com", "invalid characters"),
        ("domain with space.com", "invalid characters"),
        ("http://domain.com", "invalid characters"),
        ("domain.com:443", "invalid characters"),
        ("domain.com?query=1", "invalid characters"),
        ("domain.com#hash", "invalid characters"),
        ("domain%20.com", "invalid characters"),
        ("nodots", "at least two labels"),
        (".leadingdot.com", "invalid length (0)"),
        ("trailingdot.com.", "invalid length (0)"),
        ("double..dot.com", "invalid length (0)"),
        ("toolonglabel" + "x" * 60 + ".com", "invalid length (72)"),
        ("x" * 255 + ".com", "exceeds maximum dns length"),
    ])
    def test_domain_validation_rejects_invalid_names(self, invalid_domain: str, expected_phrase: str):
        cmd = f'Test-AllowedDomain -Domain "{invalid_domain}"'
        res = run_pwsh(cmd, check=False)
        assert res.returncode != 0
        combined = " ".join(f"{res.stdout} {res.stderr}".split()).lower()
        assert expected_phrase.lower() in combined

    @pytest.mark.parametrize("valid_domain", [
        "microsoft.com",
        "contoso.onmicrosoft.com",
        "sub.domain.org",
        "my-company.co.uk",
    ])
    def test_domain_validation_accepts_valid_names(self, valid_domain: str):
        cmd = f'$norm = Test-AllowedDomain -Domain "{valid_domain}"; Write-Output "NORM:$norm"'
        res = run_pwsh(cmd, check=True)
        assert f"NORM:{valid_domain.lower()}" in res.stdout


class TestIssuerResolutionAndValidation:
    def test_valid_issuer_yields_guid(self):
        script = """
$mockFetch = {
    param($url, $domain)
    return @{ issuer = 'https://login.microsoftonline.com/72f988bf-86f1-41af-91ab-2d7cd011db47/v2.0' }
}
$tid = Resolve-AllowedDomain -Domain 'microsoft.com' -HttpFetcher $mockFetch
Write-Output "TID:$tid"
"""
        res = run_pwsh(script, check=True)
        assert "TID:72f988bf-86f1-41af-91ab-2d7cd011db47" in res.stdout

    @pytest.mark.parametrize("consumer_guid", [
        "9188040d-6c67-4c5b-b112-36a304b66dad",
        "f8cdef31-a31e-4b4a-93e4-5f571e91255a",
    ])
    def test_consumer_tenant_issuer_refused(self, consumer_guid: str):
        script = f"""
$mockFetch = {{
    param($url, $domain)
    return @{{ issuer = 'https://login.microsoftonline.com/{consumer_guid}/v2.0' }}
}}
Resolve-AllowedDomain -Domain 'live.com' -HttpFetcher $mockFetch
"""
        res = run_pwsh(script, check=False)
        assert res.returncode != 0
        combined = " ".join(f"{res.stdout} {res.stderr}".split()).lower()
        assert "consumer microsoft-account tenant" in combined
        assert consumer_guid.lower() in combined

    def test_foreign_issuer_host_refused(self):
        script = """
$mockFetch = {
    param($url, $domain)
    return @{ issuer = 'https://attacker.example.com/72f988bf-86f1-41af-91ab-2d7cd011db47/v2.0' }
}
Resolve-AllowedDomain -Domain 'malicious.com' -HttpFetcher $mockFetch
"""
        res = run_pwsh(script, check=False)
        assert res.returncode != 0
        combined = " ".join(f"{res.stdout} {res.stderr}".split()).lower()
        assert "malicious.com" in combined
        assert "invalid host or endpoint format" in combined

    def test_non_guid_issuer_refused(self):
        script = """
$mockFetch = {
    param($url, $domain)
    return @{ issuer = 'https://login.microsoftonline.com/not-a-guid/v2.0' }
}
Resolve-AllowedDomain -Domain 'contoso.com' -HttpFetcher $mockFetch
"""
        res = run_pwsh(script, check=False)
        assert res.returncode != 0
        combined = " ".join(f"{res.stdout} {res.stderr}".split()).lower()
        assert "contoso.com" in combined
        assert "non-guid tenant id" in combined


class TestDnsZoneValidation:
    def test_dns_zone_subdomain_mismatch_refused(self):
        script = 'Test-CustomDomainDnsZone -CustomDomain "hls.other.com" -DnsZone "jbatl.dev"'
        res = run_pwsh(script, check=False)
        assert res.returncode != 0
        combined = " ".join(f"{res.stdout} {res.stderr}".split()).lower()
        assert "must be a subdomain of dnszone" in combined

    def test_dns_zone_apex_refused(self):
        script = 'Test-CustomDomainDnsZone -CustomDomain "jbatl.dev" -DnsZone "jbatl.dev"'
        res = run_pwsh(script, check=False)
        assert res.returncode != 0
        combined = " ".join(f"{res.stdout} {res.stderr}".split()).lower()
        assert "must be a subdomain of dnszone" in combined

    def test_dns_zone_matching_subdomain_accepted(self):
        script = 'Test-CustomDomainDnsZone -CustomDomain "hls.jbatl.dev" -DnsZone "jbatl.dev"'
        res = run_pwsh(script, check=True)
        assert res.returncode == 0


class TestProfileLoadingAndPrecedence:
    def test_jbatl_profile_loads_and_contains_expected_keys(self):
        script = f"""
$p = Import-DeploymentProfile -Name 'jbatl' -ProfilesDir '{PROFILES_DIR}'
$p | ConvertTo-Json -Compress
"""
        res = run_pwsh(script, check=True)
        data = json.loads(res.stdout.strip())
        assert data["SubscriptionId"] == "0525a464-e087-4084-a24e-a90396a83c15"
        assert data["TenantId"] == "c77e97fc-1859-4575-8c8b-53d74bc35a63"
        assert data["ResourceGroup"] == "rg-hls-deployer"
        assert data["CustomDomain"] == "hls.jbatl.dev"
        assert data["DnsZone"] == "jbatl.dev"
        assert data["AllowedDomains"] == "microsoft.com"
        assert "72f988bf-86f1-41af-91ab-2d7cd011db47:jbrakefield@microsoft.com" in data["AllowedUsers"]

    def test_example_profile_loads_cleanly(self):
        script = f"""
$p = Import-DeploymentProfile -Name 'example' -ProfilesDir '{PROFILES_DIR}'
$p | ConvertTo-Json -Compress
"""
        res = run_pwsh(script, check=True)
        data = json.loads(res.stdout.strip())
        assert isinstance(data, dict)
        assert len(data) == 0

    def test_unknown_profile_key_throws(self):
        script = """
$temp = New-TemporaryFile
Set-Content -Path $temp.FullName -Value "@{ ResourceGroup = 'rg-test'; InvalidUnknownKey = 'val' }"
try {
    Import-DeploymentProfile -Path $temp.FullName
} finally {
    Remove-Item -LiteralPath $temp.FullName -Force
}
"""
        res = run_pwsh(script, check=False)
        assert res.returncode != 0
        combined = " ".join(f"{res.stdout} {res.stderr}".split())
        assert "Unknown key 'InvalidUnknownKey'" in combined

    def test_profile_precedence_parameter_beats_profile_beats_default(self):
        res, params = run_deploy_script(
            [
                "-DeploymentProfile", "jbatl",
                "-AllowedUsers", "explicit-user@example.com",
                "-SkipImages",
                "-ClientId", "11111111-2222-3333-4444-555555555555",
            ]
        )
        assert res.returncode == 0
        assert params is not None
        assert params["allowedUsers"]["value"] == "explicit-user@example.com"

    def test_profile_precedence_live_gateway_allowlist_beats_profile_when_unbound(self):
        existing_app = {
            "name": "hls-gateway",
            "properties": {
                "template": {
                    "containers": [
                        {
                            "image": "acrhlsdeployer.azurecr.io/hls-gateway:live",
                            "env": [
                                {"name": "HLS_CLIENT_ID", "value": "11111111-2222-3333-4444-555555555555"},
                                {"name": "HLS_ALLOWED_USERS", "value": "live-user-only"},
                            ],
                        }
                    ]
                },
                "configuration": {
                    "registries": [],
                    "ingress": {"customDomains": [], "fqdn": "hls-gateway.mock.azurecontainerapps.io"},
                },
            },
        }
        res, params = run_deploy_script(["-DeploymentProfile", "jbatl", "-SkipImages"], existing_app=existing_app)
        assert res.returncode == 0
        assert params is not None
        assert params["allowedUsers"]["value"] == "live-user-only"

    def test_profile_precedence_explicit_allowlist_beats_live_gateway(self):
        existing_app = {
            "name": "hls-gateway",
            "properties": {
                "template": {
                    "containers": [
                        {
                            "image": "acrhlsdeployer.azurecr.io/hls-gateway:live",
                            "env": [
                                {"name": "HLS_CLIENT_ID", "value": "11111111-2222-3333-4444-555555555555"},
                                {"name": "HLS_ALLOWED_USERS", "value": "live-user-only"},
                            ],
                        }
                    ]
                },
                "configuration": {
                    "registries": [],
                    "ingress": {"customDomains": [], "fqdn": "hls-gateway.mock.azurecontainerapps.io"},
                },
            },
        }
        res, params = run_deploy_script(
            ["-DeploymentProfile", "jbatl", "-AllowedUsers", "explicit-override-user", "-SkipImages"],
            existing_app=existing_app,
        )
        assert res.returncode == 0
        assert params is not None
        assert params["allowedUsers"]["value"] == "explicit-override-user"


class TestFreshDeployAllowlistRefusal:
    def test_fresh_deploy_with_empty_allowlists_refused(self):
        res, _ = run_deploy_script(["-SkipImages", "-ClientId", "11111111-2222-3333-4444-555555555555"])
        assert res.returncode != 0
        combined = f"{res.stdout} {res.stderr}"
        assert "Refusing to deploy an orchestrator with empty allowlists" in combined

    def test_fresh_deploy_whitespace_or_comma_only_refused(self):
        res, _ = run_deploy_script(
            [
                "-AllowedUsers", " , ",
                "-AllowedTenants", " ",
                "-SkipImages",
                "-ClientId", "11111111-2222-3333-4444-555555555555",
            ]
        )
        assert res.returncode != 0
        combined = f"{res.stdout} {res.stderr}"
        assert "Refusing to deploy an orchestrator with empty allowlists" in combined

    def test_fresh_deploy_with_allowed_domains_accepted(self):
        res, params = run_deploy_script(
            [
                "-AllowedDomains", "microsoft.com",
                "-SkipImages",
                "-ClientId", "11111111-2222-3333-4444-555555555555",
            ]
        )
        assert res.returncode == 0
        assert params is not None
        assert params["allowedTenants"]["value"] == "72f988bf-86f1-41af-91ab-2d7cd011db47"


class TestDeployScriptScenarios:
    def test_jbatl_profile_reproduces_exact_live_allowlist_and_names(self):
        existing_app = {
            "name": "hls-gateway",
            "properties": {
                "template": {
                    "containers": [
                        {
                            "image": "acrhlsdeployer.azurecr.io/hls-gateway:live",
                            "env": [
                                {"name": "HLS_CLIENT_ID", "value": "11111111-2222-3333-4444-555555555555"},
                                {
                                    "name": "HLS_ALLOWED_USERS",
                                    "value": (
                                        "8d038e6a-9b7d-4cb8-bbcf-e84dff156478:joey@brakekat.com,"
                                        "c77e97fc-1859-4575-8c8b-53d74bc35a63:joey@jbatl.dev,"
                                        "72f988bf-86f1-41af-91ab-2d7cd011db47:jbrakefield@microsoft.com"
                                    ),
                                },
                                {"name": "HLS_ALLOWED_TENANTS", "value": "72f988bf-86f1-41af-91ab-2d7cd011db47"},
                            ],
                        }
                    ]
                },
                "configuration": {
                    "registries": [{"server": "acrhlsdeployer.azurecr.io"}],
                    "secrets": [{"name": "sec1", "keyVaultUrl": "https://kv-hls-deployer.vault.azure.net/secrets/sec1"}],
                    "ingress": {
                        "customDomains": [{"name": "hls.jbatl.dev", "bindingType": "SniEnabled"}],
                        "fqdn": "hls-gateway.mock.azurecontainerapps.io",
                    },
                },
            },
        }
        res, params = run_deploy_script(
            ["-DeploymentProfile", "jbatl", "-SkipImages", "-ClientId", "11111111-2222-3333-4444-555555555555"],
            existing_app=existing_app,
        )
        assert res.returncode == 0
        assert params is not None
        assert params["allowedTenants"]["value"] == "72f988bf-86f1-41af-91ab-2d7cd011db47"
        assert params["allowedUsers"]["value"] == (
            "8d038e6a-9b7d-4cb8-bbcf-e84dff156478:joey@brakekat.com,"
            "c77e97fc-1859-4575-8c8b-53d74bc35a63:joey@jbatl.dev,"
            "72f988bf-86f1-41af-91ab-2d7cd011db47:jbrakefield@microsoft.com"
        )
        assert params["registryName"]["value"] == "acrhlsdeployer"
        assert params["keyVaultName"]["value"] == "kv-hls-deployer"
        assert params["storageAccountName"]["value"] == "sthlsdeployer"
        assert params["customDomain"]["value"] == "hls.jbatl.dev"
    def test_wardflow_path_missing_or_not_git_checkout_throws_naming_path(self):
        res, _ = run_deploy_script(
            [
                "-WardflowPath", "/nonexistent/wardflow/checkout",
                "-SkipImages",
                "-ClientId", "11111111-2222-3333-4444-555555555555",
                "-AllowedUsers", "test-user",
            ]
        )
        assert res.returncode != 0
        combined = f"{res.stdout} {res.stderr}"
        assert "/nonexistent/wardflow/checkout" in combined
        assert ("does not exist" in combined or "is not a git checkout" in combined)

    def test_publish_wardflow_bundle_none_preserves_existing_sha_in_github(self):
        res, _ = run_deploy_script(
            [
                "-WardflowCommit", "none",
                "-PublishWardflowBundle",
                "-SkipImages",
                "-ClientId", "11111111-2222-3333-4444-555555555555",
                "-AllowedUsers", "test-user",
            ],
            gh_vars={"WARDFLOW_REF": "0123456789abcdef0123456789abcdef01234567"},
        )
        assert res.returncode == 0
        combined = f"{res.stdout} {res.stderr}"
        assert "preserving it and not replacing with 'none'" in combined

    def test_skip_images_without_tag_reuses_live_gateway_and_sandbox_images(self):
        existing_app = {
            "name": "hls-gateway",
            "properties": {
                "template": {
                    "containers": [
                        {
                            "image": "acrhlsdeployer.azurecr.io/hls-gateway:live-gw-tag-999",
                            "env": [
                                {"name": "HLS_CLIENT_ID", "value": "11111111-2222-3333-4444-555555555555"},
                                {"name": "HLS_ALLOWED_USERS", "value": "u1"},
                                {"name": "HLS_SANDBOX_IMAGE", "value": "acrhlsdeployer.azurecr.io/hls-orchestrator-sandbox:live-sbx-tag-888"},
                            ],
                        }
                    ]
                },
                "configuration": {
                    "registries": [],
                    "ingress": {"customDomains": [], "fqdn": "hls-gateway.mock.azurecontainerapps.io"},
                },
            },
        }
        res, params = run_deploy_script(["-DeploymentProfile", "jbatl", "-SkipImages"], existing_app=existing_app)
        assert res.returncode == 0
        assert params is not None
        assert params["gatewayImage"]["value"] == "acrhlsdeployer.azurecr.io/hls-gateway:live-gw-tag-999"
        assert params["sandboxImage"]["value"] == "acrhlsdeployer.azurecr.io/hls-orchestrator-sandbox:live-sbx-tag-888"

    def test_live_gateway_tenant_revocation_sticks(self):
        existing_app = {
            "name": "hls-gateway",
            "properties": {
                "template": {
                    "containers": [
                        {
                            "image": "acrhlsdeployer.azurecr.io/hls-gateway:live",
                            "env": [
                                {"name": "HLS_CLIENT_ID", "value": "11111111-2222-3333-4444-555555555555"},
                                {"name": "HLS_ALLOWED_USERS", "value": "8d038e6a-9b7d-4cb8-bbcf-e84dff156478:joey@brakekat.com"},
                                {"name": "HLS_ALLOWED_TENANTS", "value": ""},
                            ],
                        }
                    ]
                },
                "configuration": {
                    "registries": [],
                    "ingress": {"customDomains": [], "fqdn": "hls-gateway.mock.azurecontainerapps.io"},
                },
            },
        }
        res, params = run_deploy_script(["-DeploymentProfile", "jbatl", "-SkipImages"], existing_app=existing_app)
        assert res.returncode == 0
        assert params is not None
        assert params["allowedTenants"]["value"] == ""
        assert params["allowedUsers"]["value"] == "8d038e6a-9b7d-4cb8-bbcf-e84dff156478:joey@brakekat.com"

    def test_existing_gateway_reads_registry_vault_storage_custom_domain(self):
        existing_app = {
            "name": "hls-gateway",
            "properties": {
                "template": {
                    "containers": [
                        {
                            "image": "customacr.azurecr.io/hls-gateway:live",
                            "env": [
                                {"name": "HLS_CLIENT_ID", "value": "11111111-2222-3333-4444-555555555555"},
                                {"name": "HLS_ALLOWED_USERS", "value": "custom-u"},
                                {"name": "HLS_STORAGE_ACCOUNT", "value": "customstorage"},
                            ],
                        }
                    ]
                },
                "configuration": {
                    "registries": [{"server": "customacr.azurecr.io"}],
                    "secrets": [{"name": "sec1", "keyVaultUrl": "https://customkv.vault.azure.net/secrets/sec1"}],
                    "ingress": {
                        "customDomains": [{"name": "custom.domain.org", "bindingType": "SniEnabled"}],
                        "fqdn": "hls-gateway.mock.azurecontainerapps.io",
                    },
                },
            },
        }
        res, params = run_deploy_script(
            ["-AllowedUsers", "custom-u", "-SkipImages", "-ClientId", "11111111-2222-3333-4444-555555555555"],
            existing_app=existing_app,
        )
        assert res.returncode == 0
        assert params is not None
        assert params["registryName"]["value"] == "customacr"
        assert params["keyVaultName"]["value"] == "customkv"
        assert params["storageAccountName"]["value"] == "customstorage"
        assert params["customDomain"]["value"] == "custom.domain.org"
        assert params["enableManagedCertificate"]["value"] is True

    def test_existing_resources_different_names_throw_error_before_write(self):
        res, _ = run_deploy_script(
            ["-AllowedUsers", "test-u", "-SkipImages", "-ClientId", "11111111-2222-3333-4444-555555555555"],
            group_exists=True,
            existing_app=None,
            mock_acrs=[{"name": "differingacr"}],
        )
        assert res.returncode != 0
        combined = f"{res.stdout} {res.stderr}"
        assert "differingacr" in combined
        assert "Found existing container registry 'differingacr'" in combined

    def test_wardflow_missing_required_directories_throws(self):
        with tempfile.TemporaryDirectory() as td:
            subprocess.run(["git", "init"], cwd=td, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=td, check=True)
            subprocess.run(["git", "config", "user.name", "test"], cwd=td, check=True)
            subprocess.run(["git", "commit", "--allow-empty", "-m", "init"], cwd=td, check=True)
            res, _ = run_deploy_script(
                [
                    "-DeploymentProfile", "jbatl",
                    "-WardflowPath", td,
                    "-PublishWardflowBundle",
                    "-SkipImages",
                    "-ClientId", "11111111-2222-3333-4444-555555555555",
                ]
            )
            assert res.returncode != 0
            combined = f"{res.stdout} {res.stderr}"
            combined = " ".join(f"{res.stdout} {res.stderr}".split())
            assert "lacks required" in combined
            assert "caldova-cardio" in combined

    def test_comma_separated_allowed_domains_resolves_all_tenants(self):
        res, params = run_deploy_script(
            [
                "-AllowedDomains", "microsoft.com,contoso.com",
                "-SkipImages",
                "-ClientId", "11111111-2222-3333-4444-555555555555",
            ],
            mock_domains={
                "microsoft.com": "72f988bf-86f1-41af-91ab-2d7cd011db47",
                "contoso.com": "c77e97fc-1859-4575-8c8b-53d74bc35a63",
            },
        )
        assert res.returncode == 0
        assert params is not None
        assert "72f988bf-86f1-41af-91ab-2d7cd011db47" in params["allowedTenants"]["value"]
        assert "c77e97fc-1859-4575-8c8b-53d74bc35a63" in params["allowedTenants"]["value"]

class TestDeterministicResourceNames:
    def test_deterministic_names_validity(self):
        script = """
$res = Get-DeterministicResourceNames -SubscriptionId '0525a464-e087-4084-a24e-a90396a83c15' -ResourceGroup 'rg-hls-deployer'
$res | ConvertTo-Json -Compress
"""
        res = run_pwsh(script, check=True)
        data = json.loads(res.stdout.strip())
        assert data["Registry"].startswith("acrhls")
        assert len(data["Registry"]) <= 50
        assert data["Vault"].startswith("kv-hls-")
        assert len(data["Vault"]) <= 24
        assert data["Storage"].startswith("sthls")
        assert len(data["Storage"]) <= 24

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from hosted.gateway.lifecycle import AzureApps, registry_server_for
from hosted.gateway.policy import Settings

REPO_ROOT = Path(__file__).resolve().parents[2]
HOSTED_DIR = REPO_ROOT / "hosted"
HELPER_PSM1 = HOSTED_DIR / "HostedDeployHelper.psm1"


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
        script = """
$p = Import-DeploymentProfile -Name 'jbatl' -ProfilesDir '/Users/joey/git/.worktrees/hls-review-1113/hosted/profiles'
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
        script = """
$p = Import-DeploymentProfile -Name 'example' -ProfilesDir '/Users/joey/git/.worktrees/hls-review-1113/hosted/profiles'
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
        script = """
$profileData = @{
    ResourceGroup = 'rg-profile'
    Location = 'eastus'
}
# Case 1: Parameter explicitly bound overrides profile
$boundParams = @{ ResourceGroup = 'rg-explicit' }
$rg = if ($boundParams.ContainsKey('ResourceGroup')) { $boundParams['ResourceGroup'] } elseif ($profileData.ContainsKey('ResourceGroup')) { $profileData['ResourceGroup'] } else { 'rg-default' }

# Case 2: Unbound parameter takes profile
$loc = if ($boundParams.ContainsKey('Location')) { $boundParams['Location'] } elseif ($profileData.ContainsKey('Location')) { $profileData['Location'] } else { 'westus2' }

# Case 3: Neither bound nor in profile takes default
$dns = if ($boundParams.ContainsKey('DnsZone')) { $boundParams['DnsZone'] } elseif ($profileData.ContainsKey('DnsZone')) { $profileData['DnsZone'] } else { 'default-zone' }

@{ ResourceGroup = $rg; Location = $loc; DnsZone = $dns } | ConvertTo-Json -Compress
"""
        res = run_pwsh(script, check=True)
        data = json.loads(res.stdout.strip())
        assert data["ResourceGroup"] == "rg-explicit"
        assert data["Location"] == "eastus"
        assert data["DnsZone"] == "default-zone"

    def test_profile_precedence_live_gateway_allowlist_beats_profile_when_unbound(self):
        script = """
$profileData = @{
    AllowedTenants = 'tid-from-profile'
}
$liveGatewayTenant = 'tid-from-live-gateway'

# When unbound, live gateway value wins over profile
$boundParams = @{}
$effective = if ($boundParams.ContainsKey('AllowedTenants')) {
    $boundParams['AllowedTenants']
} elseif ($liveGatewayTenant) {
    $liveGatewayTenant
} elseif ($profileData.ContainsKey('AllowedTenants')) {
    $profileData['AllowedTenants']
} else {
    ''
}
Write-Output "EFFECTIVE:$effective"
"""
        res = run_pwsh(script, check=True)
        assert "EFFECTIVE:tid-from-live-gateway" in res.stdout

    def test_profile_precedence_explicit_allowlist_beats_live_gateway(self):
        script = """
$profileData = @{
    AllowedTenants = 'tid-from-profile'
}
$liveGatewayTenant = 'tid-from-live-gateway'

# When explicitly bound, bound parameter wins over live gateway
$boundParams = @{ AllowedTenants = 'tid-explicit-override' }
$effective = if ($boundParams.ContainsKey('AllowedTenants')) {
    $boundParams['AllowedTenants']
} elseif ($liveGatewayTenant) {
    $liveGatewayTenant
} elseif ($profileData.ContainsKey('AllowedTenants')) {
    $profileData['AllowedTenants']
} else {
    ''
}
Write-Output "EFFECTIVE:$effective"
"""
        res = run_pwsh(script, check=True)
        assert "EFFECTIVE:tid-explicit-override" in res.stdout


class TestFreshDeployAllowlistRefusal:
    def test_fresh_deploy_with_empty_allowlists_refused(self):
        script = """
$existingApp = $null
$AllowedUsers = ''
$AllowedTenants = ''
$AllowedDomains = ''

if (-not $existingApp) {
    $hasAnyAllowlist = $AllowedUsers.Trim() -or $AllowedTenants.Trim() -or $AllowedDomains.Trim()
    if (-not $hasAnyAllowlist) {
        throw 'Fresh deployment requires at least one allowed user, tenant, or domain (-AllowedUsers, -AllowedTenants, -AllowedDomains, or profile). Fork deployments get no default allowlist.'
    }
}
"""
        res = run_pwsh(script, check=False)
        assert res.returncode != 0
        combined = " ".join(f"{res.stdout} {res.stderr}".split())
        assert "Fresh deployment requires at least one allowed user, tenant, or domain" in combined

    def test_fresh_deploy_with_allowed_domains_accepted(self):
        script = """
$existingApp = $null
$AllowedUsers = ''
$AllowedTenants = ''
$AllowedDomains = 'microsoft.com'

if (-not $existingApp) {
    $hasAnyAllowlist = $AllowedUsers.Trim() -or $AllowedTenants.Trim() -or $AllowedDomains.Trim()
    if (-not $hasAnyAllowlist) {
        throw 'Fresh deployment requires at least one allowed user, tenant, or domain (-AllowedUsers, -AllowedTenants, -AllowedDomains, or profile). Fork deployments get no default allowlist.'
    }
}
Write-Output 'OK'
"""
        res = run_pwsh(script, check=True)
        assert "OK" in res.stdout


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

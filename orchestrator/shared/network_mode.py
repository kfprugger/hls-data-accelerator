"""Read Azure Policy before any provider registration or public deployment."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from ipaddress import IPv4Address, IPv4Network
import json
import re
import subprocess
import time
import uuid

import requests

from .full_teardown import ARM, AzureCliTokens, TeardownRefused
from .policy_tags import REQUIRED_POLICY_TAG_KEY, REQUIRED_POLICY_TAG_VALUE


# Include optional destinations: a later add-on must not bypass the base estate's policy.
_TYPES = {
    'microsoft.storage/storageaccounts', 'microsoft.keyvault/vaults',
    'microsoft.containerregistry/registries', 'microsoft.eventhub/namespaces',
    'microsoft.healthcareapis/workspaces', 'microsoft.healthcareapis/workspaces/fhirservices',
    'microsoft.healthcareapis/workspaces/dicomservices', 'microsoft.databricks/workspaces',
    'microsoft.app/managedenvironments', 'microsoft.cognitiveservices/accounts',
    'microsoft.app/containerapps',
    'microsoft.operationalinsights/workspaces', 'microsoft.containerinstance/containergroups',
    'microsoft.web/sites', 'microsoft.web/staticsites', 'microsoft.insights/components',
}
_PARAMETER = re.compile(r"\[parameters\(['\"]([^'\"]+)['\"]\)\]", re.I)
# Only model the resource tag on templates that guarantee it, never a group tag.
_TAGGED_TYPES = {'microsoft.storage/storageaccounts', 'microsoft.keyvault/vaults'}
_TAG_FIELDS = {f'tags[{REQUIRED_POLICY_TAG_KEY}]'.lower(), f"tags['{REQUIRED_POLICY_TAG_KEY}']".lower()}
_TAG_CONCAT = re.compile(
    r"\[concat\(\s*'tags\['\s*,\s*parameters\('([^']+)'\)\s*,\s*'\]'\s*\)\]", re.I | re.ASCII)


_PUBLIC_FIELDS = {
    'publicnetworkaccess': 'enabled',
    'networkacls.defaultaction': 'allow',
    'networkruleset.defaultaction': 'allow',
}


def cardiology_group(config):
    return f"rg-{config['fabric_workspace_name']}-cardio"


def deployment_groups(config):
    groups = [config.get('resource_group_name') or 'rg-medtech-rti-fhir']
    if config.get('deploy_cardiology'):
        groups.append(cardiology_group(config))
    return groups


def _value(value, params):
    match = _PARAMETER.fullmatch(value) if isinstance(value, str) else None
    return params.get(match[1].lower()) if match else value


def _parameters(definition, binding, parent):
    values = {k.lower(): v.get('defaultValue') for k, v in (definition.get('parameters') or {}).items()}
    for name, arg in (binding.get('parameters') or {}).items():
        values[name.lower()] = _value(arg['value'], parent)
    return values


def _matches(condition, resource_type, params):
    """Three-valued evaluation. Unknown location, tag or expression cannot prove safety."""
    if 'not' in condition:
        match = _matches(condition['not'], resource_type, params)
        return None if match is None else not match
    for key, decisive in (('allOf', False), ('anyOf', True)):
        if key in condition:
            parts = [_matches(child, resource_type, params) for child in condition[key]]
            if decisive in parts:
                return decisive
            return None if None in parts else not decisive
    field = str(_value(condition.get('field'), params)).lower()
    if tag := _TAG_CONCAT.fullmatch(field):
        key = params.get(tag[1])
        if not isinstance(key, str) or key.lower() != REQUIRED_POLICY_TAG_KEY.lower():
            return None
        field = f'tags[{key.lower()}]'
    if field == 'type':
        actual = resource_type
    elif resource_type in _TAGGED_TYPES and field in _TAG_FIELDS:
        actual = REQUIRED_POLICY_TAG_VALUE.lower()
    else:
        actual = _PUBLIC_FIELDS.get(field.rsplit('/', 1)[-1])
        if actual is None:
            return None
    for op in ('equals', 'notEquals', 'in', 'notIn'):
        if op in condition:
            expected = _value(condition[op], params)
            items = expected if isinstance(expected, list) else [expected]
            if any(not isinstance(x, str) or x.startswith('[') for x in items):
                return None
            found = any(actual == x.lower() for x in items)
            return not found if op in ('notEquals', 'notIn') else found
    return None


def _references_public_access(value, params):
    if isinstance(value, dict):
        return any(_references_public_access(v, params) for v in value.values())
    if isinstance(value, list):
        return any(_references_public_access(v, params) for v in value)
    text = str(_value(value, params)).lower()
    return any(alias in text for alias in _PUBLIC_FIELDS)


def _restricts_public(rule, params, effects):
    then = rule['then']
    effect = str(_value(then['effect'], params)).lower()
    effects = effects | {effect}
    if effects <= {'audit', 'auditifnotexists', 'deployifnotexists', 'disabled', 'manual', 'denyaction'}:
        return False
    condition = rule['if']
    denial = ('deny' in effects or effect == 'none' or effect.startswith('['))
    if not (denial and _references_public_access(condition, params)):
        details = then.get('details') or {}
        operations = details if isinstance(details, list) else details.get('operations', [])
        for op in operations:
            field = str(_value(op.get('field', ''), params)).lower().rsplit('/', 1)[-1]
            if field in _PUBLIC_FIELDS and str(_value(op.get('value'), params)).lower() != _PUBLIC_FIELDS[field]:
                break
        else:
            return False
    return any(_matches(condition, kind, params) is not False for kind in _TYPES)


def _definition_id(binding):
    path = binding['policyDefinitionId']
    if not re.fullmatch(r'/(?:[^?#]+/)?providers/Microsoft\.Authorization/policy(?:Set)?Definitions/[^/?#]+', path, re.I):
        raise ValueError('invalid definition ID')
    version = binding.get('effectiveDefinitionVersion') or binding.get('definitionVersion')
    if version:
        if not re.fullmatch(r'\d+\.\d+\.\d+(?:-preview)?', version):
            raise ValueError('unresolved policy version')
        path += '/versions/' + version
    return path


def _applies(assignment, target):
    if assignment.get('enforcementMode', 'Default').lower() == 'donotenforce':
        return False
    scope = assignment['scope'].lower().rstrip('/')
    # The unfiltered subscription list includes inherited policies and descendants.
    if scope.startswith('/subscriptions/') and not (
        (target + '/').startswith(scope + '/') or (scope + '/').startswith(target + '/')
    ):
        return False
    return not any((target + '/').startswith(s.lower().rstrip('/') + '/')
                   for s in (assignment.get('notScopes') or []))


def _restriction(subscription, groups, get):
    root = f'/subscriptions/{subscription}'
    targets = [f'{root}/resourcegroups/{group.lower()}' for group in groups]
    endpoint = f'{ARM}{root}/providers/Microsoft.Authorization/policyAssignments'
    api = '?api-version=2025-03-01'
    expand = '&$expand=EffectiveDefinitionVersion'
    url = endpoint + api + expand
    assignments = []
    seen = set()
    while url:
        if not url.lower().startswith(endpoint.lower() + '?') or url in seen or len(seen) >= 100:
            raise ValueError('invalid policy pagination')
        seen.add(url)
        page = get(url)
        if not isinstance(page['value'], list):
            raise ValueError('invalid policy inventory')
        for item in page['value']:
            assignment = item['properties']
            if any(_applies(assignment, target) for target in targets):
                assignments.append(assignment)
        url = page.get('nextLink')

    definitions = {}

    def fetch(path):
        # Initiative members can pin older versions than the latest policy.
        query = api + expand if '/policysetdefinitions/' in path.lower() else api
        return get(f'{ARM}{path}{query}')['properties']

    def load(bindings):
        paths = dict.fromkeys(_definition_id(b) for b in bindings)
        missing = [path for path in paths if path not in definitions]
        if len(definitions) + len(missing) > 4096:
            raise ValueError('policy inventory too large')
        with ThreadPoolExecutor(max_workers=6) as pool:
            definitions.update(zip(missing, pool.map(fetch, missing)))

    load(assignments)
    load(child for definition in list(definitions.values()) for child in definition.get('policyDefinitions', []))
    for assignment in assignments:
        definition = definitions[_definition_id(assignment)]
        params = _parameters(definition, assignment, {})
        # A scoped override may promote Audit to Deny. Never let one hide a restriction.
        effects = set()
        for override in assignment.get('overrides') or []:
            if override['kind'].lower() != 'policyeffect':
                raise ValueError('unsupported policy version override')
            effects.add(override['value'].lower())
        if 'policyDefinitions' in definition:
            for child in definition['policyDefinitions']:
                policy = definitions[_definition_id(child)]
                if _restricts_public(policy['policyRule'], _parameters(policy, child, params), effects):
                    return child['policyDefinitionId']
        elif _restricts_public(definition['policyRule'], params, effects):
            return assignment['policyDefinitionId']
    return None


def _inventory(subscription, tenant, groups):
    subscription = str(uuid.UUID(subscription))
    tokens = AzureCliTokens(subscription, runner=partial(subprocess.run, timeout=25))
    token = tokens.token(ARM)
    if not tokens.tenant_id or (tenant and tokens.tenant_id.lower() != tenant.lower()):
        raise ValueError('tenant mismatch')
    deadline = time.monotonic() + 90

    def get(url):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('policy inventory deadline')
        with requests.get(url, headers={'Authorization': f'Bearer {token}'},
                          allow_redirects=False, timeout=min(remaining, 15)) as response:
            if response.status_code != 200:
                raise ValueError(f'policy read failed: HTTP {response.status_code}')
            return response.json()

    return _restriction(subscription, groups, get)


def public_ipv4(value: str) -> str:
    error = 'Expected one public IPv4 address for jump host SSH.'
    try:
        address = IPv4Address(value)
    except ValueError as exc:
        raise ValueError(error) from exc
    if (str(address) != value or not address.is_global or address.is_multicast
            or value == '168.63.129.16'):  # Azure platform virtual IP
        raise ValueError(error)
    return value


def local_operator_ip() -> str:
    # Use the local machine's direct egress, not a configured HTTP proxy.
    try:
        with requests.Session() as session:
            session.trust_env = False
            response = session.get('https://api.ipify.org', timeout=5, allow_redirects=False)
            if response.status_code == 200:
                return public_ipv4(response.text.strip())
    except requests.RequestException as exc:
        raise ValueError('Cannot determine the local public IPv4 for SSH. Check access to api.ipify.org.') from exc
    raise ValueError('Public IPv4 lookup failed. Private deployment blocked.')


def validate_private_batch(config):
    """Validate before starting billable infrastructure and again inside the runner."""
    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
    from cryptography.hazmat.primitives.serialization import load_ssh_public_key

    if config.get('network_mode') != 'private':
        raise ValueError('Private deployment requires an explicit private selection.')
    if not all(config.get(k) for k in ('resource_group_name', 'fabric_workspace_name', 'capacity_name',
                                      'capacity_resource_group', 'capacity_subscription_id', 'admin_security_group')):
        raise ValueError('Private requires a new resource group, workspace, admin group and paid Fabric capacity.')
    if not re.fullmatch(r'[a-z][a-z0-9]{1,30}', config['location']) or not 1 <= config['patient_count'] <= 10000:
        raise ValueError('Invalid Azure region or patient count (1–10000).')
    if any(config.get(k) for k in (
        'deploy_databricks', 'deploy_cardiology', 'deploy_rayfin_apps', 'reuse_fabric_rti',
        'scaffolding_only', 'reuse_patients', 'reseed_data', 'source_resource_group', 'dicom_toolkit_path',
        'phase2_only', 'phase3_only', 'phase4_only', 'phase7_only', 'continue_from_instance_id',
        'skip_base_infra', 'skip_fhir', 'skip_synthea', 'skip_fhir_export', 'skip_hds_source',
        'skip_hds_pipelines', 'skip_dicom', 'skip_imaging', 'skip_quality_measures',
    )) or not all(config.get(k) is True for k in (
        'skip_fabric', 'skip_rti_phase2', 'skip_phase7', 'skip_activator',
        'skip_data_agents', 'skip_ontology', 'skip_device_assoc',
    )):
        raise ValueError('Private supports new clinical and imaging batch deployments only. '
                         'Disable streaming, agents, ontology, alerts and add-ons. Do not reuse an existing deployment.')
    try:
        vnet = IPv4Network(config['private_vnet_prefix'])
        ranges = (IPv4Network('10.0.0.0/8'), IPv4Network('172.16.0.0/12'), IPv4Network('192.168.0.0/16'))
        if (vnet.prefixlen != 16 or str(vnet) != config['private_vnet_prefix']
                or not any(vnet.subnet_of(block) for block in ranges)):
            raise ValueError
    except (KeyError, ValueError) as exc:
        raise ValueError('Use a dedicated RFC 1918 /16.') from exc
    key = config.get('private_ssh_public_key', '')
    try:
        if not re.fullmatch(r'ssh-(?:ed25519|rsa) [A-Za-z0-9+/]+=*(?: [^\r\n]+)?', key):
            raise ValueError
        parsed = load_ssh_public_key(key.encode())
        if not (isinstance(parsed, ed25519.Ed25519PublicKey)
                or isinstance(parsed, rsa.RSAPublicKey) and parsed.key_size >= 2048):
            raise ValueError
    except (ValueError, UnsupportedAlgorithm) as exc:
        raise ValueError('Enter one OpenSSH Ed25519 or RSA (2048 bits or larger) public key.') from exc


def resolve_network_mode(requested, subscription, tenant, groups):
    if requested not in ('auto', 'public', 'private'):
        raise ValueError('network_mode must be auto, public or private')
    if requested == 'private':
        reason = 'Private access requires the orchestrator’s dedicated batch runner.'
    else:
        try:
            if not isinstance(groups, list) or not groups or not all(groups):
                raise ValueError('missing target resource group')
            restriction = _inventory(subscription, tenant, groups)
        except (TeardownRefused, subprocess.TimeoutExpired, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            # Never include Azure CLI output, policy bodies or credentials in the API response.
            reason = f'Cannot verify Azure Policy ({type(exc).__name__}). Check the target and policy read permissions.'
        else:
            if not restriction:
                return {'requested': requested, 'resolved': 'public', 'allowed': True,
                        'reason': 'No applicable Azure Policy restriction on public network access found.'}
            reason = f'Azure Policy may restrict public network access: {restriction}.'
    return {'requested': requested, 'resolved': 'private', 'allowed': False,
            'reason': reason + ' Deployment blocked. No automatic network change.'}


def permits_public(requested, decision):
    return (requested in ('auto', 'public') and isinstance(decision, dict)
            and decision.get('requested') == requested and decision.get('resolved') == 'public'
            and decision.get('allowed') is True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--mode', required=True, choices=('auto', 'public', 'private'))
    parser.add_argument('--subscription', required=True)
    parser.add_argument('--tenant', default='')
    parser.add_argument('--group', action='append', required=True)
    args = parser.parse_args()
    print(json.dumps(resolve_network_mode(args.mode, args.subscription, args.tenant, args.group)))

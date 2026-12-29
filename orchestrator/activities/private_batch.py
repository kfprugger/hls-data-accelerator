"""Run one new, delegated private batch deployment inside the isolated ACI."""
from __future__ import annotations

import json
import os
from functools import partial
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import threading
import time
from uuid import UUID

import requests
from urllib3.exceptions import HTTPError

from activities import invoke_powershell, private_workspace
from shared.full_teardown import FABRIC, FABRIC_SKILL, AzureCliTokens, TeardownRefused
from shared.network_mode import validate_private_batch
from shared.policy_tags import user_tags

_API = FABRIC + '/v1'
_TOOLKIT = Path('/app/FabricDicomCohortingToolkit')
_VNET = 'vnet-hls-private'


class _Blocked(RuntimeError):
    """Only messages constructed here are safe to send to the operator."""


def _id(value):
    parsed = UUID(value)
    if not parsed.int:
        raise ValueError('Empty identifier')
    return str(parsed)


def _validate_inputs(config):
    for field in ('resource_group_name', 'fabric_workspace_name', 'capacity_name', 'capacity_resource_group',
                  'admin_security_group'):
        if not re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}', config[field]):
            raise _Blocked('Invalid private deployment name')
    # PowerShell treats curly quotation marks as delimiters, including inside argument literals.
    if any(re.search(r'[\x00-\x1f\u2018-\u201b]', s) for pair in user_tags(config.get('tags')).items() for s in pair):
        raise _Blocked('Invalid deployment tags')


def _config():
    config = json.loads(os.environ.pop('HLS_PRIVATE_CONFIG'))
    validate_private_batch(config)
    _validate_inputs(config)
    for field in ('expected_subscription_id', 'expected_tenant_id', 'capacity_subscription_id', 'private_operator_id'):
        config[field] = _id(config[field])
    if not re.fullmatch(r'[a-zA-Z0-9_-]{1,128}', config['instance_id']):
        raise _Blocked('Invalid deployment instance')
    vnet = (f"/subscriptions/{config['expected_subscription_id']}/resourceGroups/{config['resource_group_name']}"
            f'/providers/Microsoft.Network/virtualNetworks/{_VNET}')
    if (os.environ.get('HLS_PRIVATE_DEPLOYMENT') != '1' or os.environ.get('HLS_PRIVATE_VNET_ID', '').lower() != vnet.lower()
            or _id(os.environ['AZURE_TENANT_ID']) != config['expected_tenant_id']
            or os.environ.get('HLS_PRIVATE_LOCATION') != config['location']):
        raise _Blocked('Private runner and deployment targets do not match')
    tags = config.get('tags', {})
    if tags != user_tags(tags):
        raise _Blocked('Private batch cannot use reserved deployment tags')
    if type(config['patient_count']) is not int or not all(config.get(k) is True for k in (
        'require_bronze_clinical_fhir', 'require_bronze_imaging_dicom',
    )):
        raise _Blocked('Private batch requires both Bronze row checks and a whole patient count')
    if not (_TOOLKIT / 'Deploy-DataAgent.ps1').is_file():
        raise _Blocked('The runner image must contain the DICOM toolkit')
    config['dicom_toolkit_path'] = str(_TOOLKIT)
    # Alert and streaming parameters have no role in the batch PowerShell command.
    for field in ('alert_email', 'payer_ops_email', 'claim_event_rate_per_minute'):
        config.pop(field, None)
    return config


def _login(config):
    tenant, subscription = config['expected_tenant_id'], config['expected_subscription_id']
    with subprocess.Popen(['az', 'login', '--use-device-code', '--tenant', tenant, '-o', 'none'],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as proc:
        timer = threading.Timer(900, proc.kill)
        timer.start()
        try:
            for line in proc.stdout:
                # Never forward unfiltered CLI output to the container logs.
                code = re.search(r'\bcode\s+([A-Z0-9-]{6,20})\b', line)
                if code and re.search(r'https://(?:www\.)?(?:microsoft\.com/devicelogin|aka\.ms/devicelogin|login\.microsoft\.com/device)', line):
                    print('Sign in at https://microsoft.com/devicelogin with code', code[1], flush=True)
            if proc.wait():
                raise _Blocked('Azure device sign-in failed or expired')
        finally:
            timer.cancel()

    def az(*args):
        return subprocess.run(['az', *args], check=True, timeout=30, capture_output=True, text=True).stdout

    az('account', 'set', '--subscription', subscription)
    account = json.loads(az('account', 'show', '-o', 'json'))
    if (_id(account['tenantId']) != tenant or _id(account['id']) != subscription
            or account['user']['type'] != 'user'
            or _id(az('ad', 'signed-in-user', 'show', '--query', 'id', '-o', 'tsv').strip()) != config['private_operator_id']):
        raise _Blocked('The signed-in user, tenant or subscription does not match the deployment operator')


class _Fabric:
    def __init__(self, config, session):
        self.tokens = AzureCliTokens(_id(config['expected_subscription_id']), runner=partial(subprocess.run, timeout=30))
        self.tenant = _id(config['expected_tenant_id'])
        self.session = session
        self.session.trust_env = False

    def request(self, path, *, method='GET', body=None, statuses=(200,), base=_API, params=None):
        token = self.tokens.token(FABRIC)
        if self.tokens.tenant_id.lower() != self.tenant:
            raise _Blocked('Fabric token tenant does not match the deployment tenant')
        response = self.session.request(method, base + path, json=body, params=params, allow_redirects=False,
                                        headers={'Authorization': 'Bearer ' + token, 'x-ms-fabric-skill': FABRIC_SKILL},
                                        timeout=60)
        if response.status_code not in statuses:
            raise _Blocked(f'Fabric {method} {path} failed: HTTP {response.status_code}')
        return response

    def pages(self, path, base=_API):
        params = None
        seen = set()
        while True:
            page = self.request(path, base=base, params=params).json()
            yield from page['value']
            token = page.get('continuationToken')
            if not token and not page.get('continuationUri'):
                return
            if not token or token in seen or len(seen) >= 100:
                raise _Blocked('Incomplete Fabric inventory')
            seen.add(token)
            # Keep every page on the same verified host, even for workspace-specific endpoints.
            params = {'continuationToken': token}

    def target(self, config):
        resource = (f"/subscriptions/{_id(config['capacity_subscription_id'])}/resourceGroups/{config['capacity_resource_group']}"
                    f"/providers/Microsoft.Fabric/capacities/{config['capacity_name']}")
        matches = [c for c in self.pages('/capacities') if (c.get('azureResourceId') or '').lower() == resource.lower()]
        if len(matches) != 1 or matches[0]['state'] != 'Active' or not re.fullmatch(r'F[1-9]\d*', matches[0]['sku']):
            raise _Blocked('Select an active F capacity visible to the deployment operator')
        name = config['fabric_workspace_name'].casefold()
        if any(w['displayName'].casefold() in (name, name + '-reporting') for w in self.pages('/workspaces')):
            raise _Blocked('Private batch requires new data and reporting workspace names')
        return _id(matches[0]['id'])

    def create_workspace(self, name, capacity):
        created = self.request('/workspaces', method='POST', statuses=(201,),
                               body={'displayName': name, 'capacityId': capacity}).json()
        workspace = _id(created['id'])
        deadline = time.monotonic() + 300
        while True:
            detail = self.request('/workspaces/' + workspace).json()
            if _id(detail['id']) != workspace or detail['displayName'] != name:
                raise _Blocked('Fabric returned an unexpected workspace')
            if detail.get('capacityAssignmentProgress') == 'Completed' and _id(detail['capacityId']) == capacity:
                return workspace
            if detail.get('capacityAssignmentProgress') == 'Failed' or time.monotonic() >= deadline:
                raise _Blocked('Fabric did not confirm the requested capacity assignment')
            time.sleep(5)

    def provision_identity(self, workspace):
        path = '/workspaces/' + workspace
        response = self.request(path + '/provisionIdentity', method='POST', statuses=(200, 202))
        deadline = time.monotonic() + 600
        if response.status_code == 202:
            operation = '/operations/' + _id(response.headers['x-ms-operation-id'])
            while True:
                delay = max(1, int(response.headers.get('Retry-After', '5')))
                if time.monotonic() + delay >= deadline:
                    raise _Blocked('Workspace identity provisioning timed out')
                time.sleep(delay)
                response = self.request(operation)
                status = response.json()['status']
                if status == 'Succeeded':
                    break
                if status not in ('NotStarted', 'Running'):
                    raise _Blocked('Workspace identity provisioning failed')
        while True:
            detail = self.request(path).json()
            identity = detail.get('workspaceIdentity') or {}
            if _id(detail['id']) == workspace and identity.get('servicePrincipalId'):
                return _id(identity['servicePrincipalId'])
            if time.monotonic() >= deadline:
                raise _Blocked('Fabric did not confirm the data workspace identity')
            time.sleep(5)

    def gateway(self, config, capacity):
        body = {'type': 'VirtualNetwork', 'displayName': config['fabric_workspace_name'] + '-gateway',
                'capacityId': capacity, 'inactivityMinutesBeforeSleep': 30, 'numberOfMemberGateways': 1,
                'virtualNetworkAzureResource': {'subscriptionId': config['expected_subscription_id'],
                                                'resourceGroupName': config['resource_group_name'],
                                                'virtualNetworkName': _VNET, 'subnetName': 'snet-gateway'}}
        created = self.request('/gateways', method='POST', body=body, statuses=(201,)).json()
        if any(created.get(k) != v for k, v in body.items()):
            raise _Blocked('Fabric did not confirm the requested VNet gateway configuration')
        return _id(created['id'])


def check_fabric_target(config):
    """Read-only server preflight. Never return API bodies, tokens or CLI errors."""
    try:
        _validate_inputs(config)
        with requests.Session() as session:
            return _Fabric(config, session).target(config)
    except (requests.RequestException, subprocess.SubprocessError, OSError, TeardownRefused,
            ValueError, KeyError, TypeError, AttributeError) as exc:
        raise RuntimeError(f'Cannot verify the private Fabric target ({type(exc).__name__})') from None


def _verify_items(api, base, data, reporting, gateway):
    from activities import deploy_hds_source as hds
    from activities.private_reporting import project

    required = hds.expected_source_contract(hds.BUILD_ROOT)
    required['Environment'] = {hds.ENVIRONMENT_NAME}
    required['DataPipeline'].update(hds.REQUIRED_PIPELINES)
    for kind in ('omop', 'imaging', 'quality'):
        source = project(kind, _TOOLKIT)
        required['Lakehouse'].add(source.lakehouse)
        required['SemanticModel'].add(source.model)
        required['Report'].add(source.report)
    items = {}
    for workspace, endpoint in ((data, base), (reporting, _API)):
        for item in api.pages(f'/workspaces/{workspace}/items', endpoint):
            kind = item['type']
            if (kind in ('SemanticModel', 'Report')) == (workspace == reporting):
                items[kind, item['displayName']] = item['id']
    for kind, names in required.items():
        for name in names:
            if (kind, name) not in items:
                raise _Blocked(f'Missing required {kind}: {name}')
    for name in required['SemanticModel']:
        model = _id(items['SemanticModel', name])
        bindings = list(api.pages(f'/workspaces/{reporting}/items/{model}/connections'))
        if (len(bindings) != 1 or bindings[0].get('connectivityType') != 'VirtualNetworkGateway'
                or bindings[0].get('gatewayId') != gateway):
            raise _Blocked(f'Unverified reporting gateway for {name}')


def _progress(record):
    # The PowerShell activity logs full arguments and command output. Emit only known markers.
    line = record.getMessage()
    step = invoke_powershell.STEP_BANNER_RE.match(line.strip())
    if step:
        print('Deploy-All: starting step', step[1], flush=True)
    elif record.msg.startswith('Still running %s') and record.args:
        quiet = int(record.args[-1])
        if quiet % 300 < 30:
            print(f'Deploy-All: waiting for PowerShell output ({quiet}s).', flush=True)
    elif poll := invoke_powershell.PIPELINE_POLL_RE.search(line):
        print(f'Deploy-All: pipeline poll at {poll[1]} minutes.', flush=True)
    elif 'HLS_GATEWAY_SETUP:' in line:
        match = re.search(r'HLS_GATEWAY_SETUP: .*?gateway ([0-9a-f-]{36})\. Server: '
                          r'([a-z0-9-]+\.z[0-9a-f]{2}\.datawarehouse\.fabric\.microsoft\.com)\. Database: ([0-9a-f-]{36})\.', line)
        if match and match[1] == os.environ['HLS_REPORTING_GATEWAY_ID']:
            print(f'HLS_GATEWAY_SETUP: In Manage connections and gateways, create an encrypted SQL Server connection '
                  f'on VNet gateway {match[1]}. Server: {match[2]}. Database: {match[3]}. Sign in with OAuth2 and grant '
                  'the deployment identity access. Waiting up to 45 minutes.', flush=True)
    return False


def _deploy(config, api):
    print('Checking the selected capacity and new workspace names.', flush=True)
    capacity = api.target(config)
    name = config['fabric_workspace_name']
    print('Creating the data workspace and provisioning its identity.', flush=True)
    data = api.create_workspace(name, capacity)
    principal = api.provision_identity(data)
    os.environ.update(HLS_PRIVATE_WORKSPACE_ID=data, HLS_PRIVATE_WORKSPACE_PRINCIPAL_ID=principal,
                      HLS_PRIVATE_TAGS=json.dumps(config.get('tags', {})))
    print(f'Enabling Private Link and denying public access to workspace {data}.', flush=True)
    private_workspace.enable_workspace(config, data)
    # Microsoft documents up to 30 minutes for workspace-level Deny to take effect.
    ready_at = time.monotonic() + 30 * 60
    print('Creating the reporting workspace and VNet gateway.', flush=True)
    reporting = api.create_workspace(name + '-reporting', capacity)
    if reporting == data:
        raise _Blocked('Reporting requires a separate workspace')
    gateway = api.gateway(config, capacity)
    os.environ.update(HLS_REPORTING_WORKSPACE_ID=reporting, HLS_REPORTING_GATEWAY_ID=gateway)
    print(f'Reporting workspace {reporting}, gateway {gateway}. Waiting for Deny propagation.', flush=True)
    time.sleep(max(0, ready_at - time.monotonic()))
    private_workspace.verify_workspace(config, data)
    print('Starting clinical and imaging batch loads and DirectQuery reporting.', flush=True)
    logger = invoke_powershell.logger
    level = logger.level
    logger.addFilter(_progress)
    logger.setLevel('INFO')
    try:
        invoke_powershell.run_deploy(config)
    finally:
        logger.setLevel(level)
        logger.removeFilter(_progress)
    print('Checking private data items, reporting items and gateway bindings.', flush=True)
    base = private_workspace.verify_workspace(config, data)
    _verify_items(api, base, data, reporting, gateway)
    private_workspace.verify_workspace(config, data)
    print('Private batch deployment completed.', flush=True)


def main():
    try:
        config = _config()
        with tempfile.TemporaryDirectory() as home, requests.Session() as session:
            os.environ.update(HOME=home, AZURE_CONFIG_DIR=str(Path(home) / '.azure'),
                              AZURE_CORE_LOGIN_EXPERIENCE_V2='off', AZURE_CORE_NO_COLOR='true',
                              AZURE_TOKEN_CREDENTIALS='AzureCliCredential')
            _login(config)
            _deploy(config, _Fabric(config, session))
        return 0
    except _Blocked as exc:
        print(f'Private batch blocked: {exc}', flush=True)
    except (OSError, HTTPError, subprocess.SubprocessError, TeardownRefused, ValueError, TypeError, KeyError,
            AttributeError, RuntimeError) as exc:
        print(f'Private batch failed ({type(exc).__name__}). Check the last deployment stage.', flush=True)
    return 1


if __name__ == '__main__':
    # ACI terminates the process tree on entrypoint exit. Leave time for the host's eight-hour cleanup.
    def _timeout(signum, frame):
        raise _Blocked('Private batch exceeded the runner deadline')

    signal.signal(signal.SIGALRM, _timeout)
    signal.alarm(7 * 3600 + 55 * 60)
    raise SystemExit(main())

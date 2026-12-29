"""Host-side bootstrap for one private batch deployment.

Stage HLS_PRIVATE_RUNNER_IMAGE by digest in a target-tenant ACR reachable
through the runner subnet's DNS and network. HLS_PRIVATE_PULL_IDENTITY must
be a dedicated, pull-only user-assigned identity in the deployment subscription.
The host never reads the registry data plane or the runner's sign-in logs.
"""
from __future__ import annotations

from contextlib import contextmanager
from functools import partial
from ipaddress import ip_address, ip_network
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from uuid import UUID, uuid4

import requests

from shared.full_teardown import ARM, AzureCliTokens, TeardownRefused
from shared.network_mode import public_ipv4, validate_private_batch
from shared.policy_tags import user_tags


_BICEP = Path(__file__).resolve().parents[2] / 'bicep'
_JUMP = 'vm-hls-jump'
_RUN_SECONDS = 8 * 3600
_PROVIDERS = ('Network', 'Compute', 'DevTestLab', 'ContainerInstance', 'ManagedIdentity',
              'ContainerRegistry', 'KeyVault', 'Storage', 'HealthcareApis', 'PowerPlatform',
              'Fabric', 'App', 'EventHub')
_REPO_PART = r'[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*'
_IMAGE = re.compile(rf'[a-z0-9]{{5,50}}\.azurecr\.io/{_REPO_PART}(?:/{_REPO_PART})*@sha256:[0-9a-f]{{64}}')
_ACI = '2023-05-01'
_DEPLOYMENT = '2022-09-01'
_POOL = '2025-03-01-preview'


def _az(*args, timeout=60):
    try:
        result = subprocess.run([shutil.which('az') or 'az', *args, '--only-show-errors', '-o', 'json'],
                                capture_output=True, encoding='utf-8', check=True, timeout=timeout)
        return json.loads(result.stdout) if result.stdout.strip() else None
    except (OSError, subprocess.SubprocessError, ValueError):
        # Neither command output nor exception strings are safe for the portal.
        raise RuntimeError(f'Private deployment: az {args[0]} {args[1]} failed or timed out.') from None


def _guid(value):
    try:
        parsed = UUID(value)
        if parsed.int:
            return str(parsed)
    except (AttributeError, TypeError, ValueError):
        pass
    raise ValueError('Private deployment requires valid Azure tenant, subscription and operator IDs.')


def _jump_size(skus):
    fallback = None
    for sku in skus:
        if sku['name'] not in ('Standard_B2s', 'Standard_B2ls_v2') or any(
                restriction['type'] != 'Zone' for restriction in sku['restrictions']):
            continue
        capabilities = {item['name']: item['value'] for item in sku['capabilities']}
        # Canonical:ubuntu-24_04-lts:minimal is an x64 Gen2 image.
        if (capabilities.get('CpuArchitectureType') == 'x64'
                and 'V2' in capabilities.get('HyperVGenerations', '').split(',')):
            if sku['name'] == 'Standard_B2s':
                return sku['name']
            fallback = sku['name']
    if fallback:
        return fallback
    raise ValueError('No eligible x64 Gen2 Standard_B2s or Standard_B2ls_v2 jump VM in the target region.')


def _check(cancelled, deadline):
    if cancelled():
        raise RuntimeError('Private deployment cancelled.')
    if time.monotonic() >= deadline:
        raise RuntimeError('Private deployment timed out.')


@contextmanager
def _cleanup(*actions):
    """Attempt each independent cleanup and preserve the deployment failure."""
    try:
        yield
    finally:
        primary = sys.exc_info()[1]
        failed = []
        for label, action in actions:
            try:
                action()
            except (RuntimeError, ValueError, KeyError, AttributeError, TypeError):
                failed.append(label)
        if failed:
            reason = f'{primary} ' if primary else ''
            raise RuntimeError(reason + 'Manual cleanup required: ' + '; '.join(failed)) from primary


class _Target:
    def __init__(self, config):
        self.sub = _guid(config['expected_subscription_id'])
        self.tenant = _guid(config['expected_tenant_id'])
        self.location = config['location']
        self.group = config['resource_group_name']
        if (config.get('network_mode') != 'private' or config.get('dicom_toolkit_path')
                or not re.fullmatch(r'[a-z][a-z0-9]{1,30}', self.location)
                or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,89}', self.group) or self.group.endswith('.')):
            raise ValueError('Invalid private deployment mode, path, resource group or region.')
        self.root = f'/subscriptions/{self.sub}/resourceGroups/{self.group}'
        self.providers = self.root + '/providers'
        self.vnet = self.providers + '/Microsoft.Network/virtualNetworks/vnet-hls-private'
        self.tags = {key: value for key, value in user_tags(config.get('tags')).items()
                     if key.lower() != 'hls-runner-owner'}
        self.image = os.getenv('HLS_PRIVATE_RUNNER_IMAGE', '')
        self.identity = os.getenv('HLS_PRIVATE_PULL_IDENTITY', '')
        if not _IMAGE.fullmatch(self.image):
            raise ValueError('Set HLS_PRIVATE_RUNNER_IMAGE to an Azure Container Registry image pinned by SHA-256 digest.')
        if not re.fullmatch(rf'/subscriptions/{self.sub}/resourceGroups/[\w().-]{{1,90}}/providers/'
                            r'Microsoft\.ManagedIdentity/userAssignedIdentities/[\w-]{3,128}',
                            self.identity, re.ASCII | re.I):
            raise ValueError('HLS_PRIVATE_PULL_IDENTITY must be a user-assigned identity in the target subscription.')
        self.tokens = AzureCliTokens(self.sub, runner=partial(subprocess.run, timeout=30))

    def arm(self, path, version='2021-04-01', *, method='GET', body=None, missing=False, create=False):
        try:
            token = self.tokens.token(ARM)
            if self.tokens.tenant_id.lower() != self.tenant:
                raise RuntimeError('Azure CLI token tenant does not match the requested tenant.')
            headers = {'Authorization': 'Bearer ' + token}
            if create:
                headers['If-None-Match'] = '*'
            with requests.request(method, f'{ARM}{path}?api-version={version}', headers=headers,
                                  json=body, timeout=45, allow_redirects=False) as response:
                status = response.status_code
                if missing and status == 404:
                    return None
                if create and status != 201:
                    raise RuntimeError(f'Cannot confirm exclusive creation of {path.rsplit("/", 1)[-1]} (HTTP {status}).')
                if status not in ((200,) if method == 'GET' else (200, 201, 202, 204)):
                    raise RuntimeError(f'Azure {method} {path.rsplit("/", 1)[-1]} failed (HTTP {status}).')
                if method == 'GET':
                    data = response.json()
                    if not isinstance(data, dict):
                        raise RuntimeError('Invalid Azure Resource Manager response.')
                    return data
        except (TeardownRefused, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
            raise RuntimeError('Cannot authenticate or read the Azure Resource Manager response.') from None

    def check(self, config):
        account = _az('account', 'show', '--subscription', self.sub)
        if (account['id'].lower() != self.sub or account['tenantId'].lower() != self.tenant
                or account['state'] != 'Enabled' or account['environmentName'] != 'AzureCloud'):
            raise ValueError('Select an enabled Azure subscription in the requested tenant.')
        # az ad signed-in-user does not accept --subscription. Keep the lookup on the selected tenant.
        self.operator = _guid(_az('rest', '--method', 'get', '--subscription', self.sub,
                                  '--url', 'https://graph.microsoft.com/v1.0/me?$select=id', '--query', 'id'))
        identity = self.arm(self.identity, '2023-01-31', missing=True)
        if (not identity or identity['id'].lower() != self.identity.lower()
                or identity['properties']['tenantId'].lower() != self.tenant or not identity['properties']['principalId']):
            raise ValueError('Cannot verify the private image pull identity in the requested tenant.')
        capacity_sub = _guid(config.get('capacity_subscription_id') or self.sub)
        if capacity_sub != self.sub:
            fabric = self.arm(f'/subscriptions/{capacity_sub}/providers/Microsoft.Fabric')
            if fabric['registrationState'] != 'Registered':
                raise ValueError('Register Microsoft.Fabric on the capacity subscription before deployment.')
        skus = _az('vm', 'list-skus', '--subscription', self.sub, '--location', self.location,
                   '--resource-type', 'virtualMachines', '--size', 'Standard_B2', '--all', timeout=120)
        self.size = _jump_size(skus)
        if self.arm(self.root, missing=True) is not None:
            raise ValueError('Private deployment requires a new resource group.')

    def register(self, cancelled):
        deadline = time.monotonic() + 900
        pending = []
        for name in _PROVIDERS:
            _check(cancelled, deadline)
            path = f'/subscriptions/{self.sub}/providers/Microsoft.{name}'
            state = self.arm(path)['registrationState']
            if state != 'Registered':
                if state != 'Registering':
                    self.arm(path + '/register', method='POST')
                pending.append(path)
        while pending:
            _check(cancelled, deadline)
            pending = [path for path in pending if self.arm(path)['registrationState'] != 'Registered']
            if pending:
                time.sleep(10)

    def deploy(self, template, cancelled, **parameters):
        deadline = time.monotonic() + 1800
        compiled = _az('bicep', 'build', '--file', str(_BICEP / f'{template}.bicep'), '--stdout')
        parameters.update(location=self.location, resourceTags=self.tags)
        path = f'{self.providers}/Microsoft.Resources/deployments/{template}'
        _check(cancelled, deadline)
        self.arm(path, _DEPLOYMENT, method='PUT', body={'properties': {
            'mode': 'Incremental', 'template': compiled,
            'parameters': {key: {'value': value} for key, value in parameters.items()},
        }})
        while True:
            deployment = self.arm(path, _DEPLOYMENT)['properties']
            state = deployment['provisioningState']
            if state == 'Succeeded':
                return deployment['outputs']
            if state in ('Failed', 'Canceled'):
                raise RuntimeError(f'Azure deployment {template} failed. Check the deployment operations in Azure.')
            if cancelled() or time.monotonic() >= deadline:
                self.arm(path + '/cancel', _DEPLOYMENT, method='POST')
                raise RuntimeError(f'Azure deployment {template} cancelled or timed out.')
            time.sleep(5)

    def runner_body(self, config, owner):
        variables = {'HLS_PRIVATE_DEPLOYMENT': '1', 'HLS_PRIVATE_VNET_ID': self.vnet,
                     'AZURE_TENANT_ID': self.tenant, 'HLS_PRIVATE_LOCATION': self.location}
        payload = dict(config, tags=self.tags, private_operator_id=self.operator)
        env = [{'name': key, 'value': value} for key, value in variables.items()]
        env.append({'name': 'HLS_PRIVATE_CONFIG', 'secureValue': json.dumps(payload, separators=(',', ':'))})
        return {
            'location': self.location, 'tags': {**self.tags, 'hls-runner-owner': owner},
            'identity': {'type': 'UserAssigned', 'userAssignedIdentities': {self.identity: {}}},
            'properties': {
                'osType': 'Linux', 'restartPolicy': 'Never',
                'subnetIds': [{'id': self.vnet + '/subnets/snet-runner'}],
                'imageRegistryCredentials': [{'server': self.image.split('/')[0], 'identity': self.identity}],
                # No listening ports, public address, mounted credentials or diagnostics sink.
                'containers': [{'name': 'runner', 'properties': {
                    'image': self.image, 'command': ['python', '-m', 'activities.private_batch'],
                    'resources': {'requests': {'cpu': 4, 'memoryInGB': 8}}, 'environmentVariables': env,
                }}],
            },
        }

    def runner(self, path, owner):
        group = self.arm(path, _ACI, missing=True)
        if group is not None and (group.get('tags') or {}).get('hls-runner-owner') != owner:
            raise RuntimeError('Cannot verify private runner ownership.')
        return group

    def remove_runner(self, path, owner):
        if self.runner(path, owner) is not None:
            self.arm(path, _ACI, method='DELETE')
            deadline = time.monotonic() + 300
            while self.runner(path, owner) is not None:
                if time.monotonic() >= deadline:
                    raise RuntimeError('Private runner deletion timed out.')
                time.sleep(5)

    def stop_pool(self):
        # A failed infra deployment may already have created a billable pool without outputs.
        path = self.providers + '/Microsoft.Resources/deployments/infra'
        deadline = time.monotonic() + 900
        deployment = self.arm(path, _DEPLOYMENT, missing=True)
        while deployment and deployment['properties']['provisioningState'] not in ('Succeeded', 'Failed', 'Canceled'):
            if time.monotonic() >= deadline:
                raise RuntimeError('Base infrastructure deployment has not settled.')
            time.sleep(10)
            deployment = self.arm(path, _DEPLOYMENT, missing=True)
        outputs = (deployment or {}).get('properties', {}).get('outputs') or {}
        registry = (outputs.get('acrName') or {}).get('value')
        registries = self.providers + '/Microsoft.ContainerRegistry/registries'
        names = [registry] if registry else _az('acr', 'list', '--subscription', self.sub,
                                               '--resource-group', self.group, '--query', '[].name')
        for name in names:
            if not re.fullmatch(r'[a-zA-Z0-9]{5,50}', name):
                raise RuntimeError('Invalid private registry name.')
            pool = f'{registries}/{name}/agentPools/hlsbuild'
            item = self.arm(pool, _POOL, missing=True)
            if not item:
                continue
            props = item['properties']
            if props['virtualNetworkSubnetResourceId'].lower() != (self.vnet + '/subnets/snet-acr').lower():
                raise RuntimeError('Unexpected private build pool subnet.')
            if props['count'] != 0:
                self.arm(pool, _POOL, method='PATCH', body={'properties': {'count': 0}})
            while props['count'] != 0 or props['provisioningState'] != 'Succeeded':
                if time.monotonic() >= deadline or props['provisioningState'] in ('Failed', 'Canceled'):
                    raise RuntimeError('Private build pool did not scale down.')
                time.sleep(10)
                props = self.arm(pool, _POOL)['properties']

    def run(self, config, progress, cancelled):
        owner = uuid4().hex
        name = 'hls-runner-' + owner
        path = self.providers + '/Microsoft.ContainerInstance/containerGroups/' + name
        body = self.runner_body(config, owner)
        deadline = time.monotonic() + 900
        _check(cancelled, deadline)
        with _cleanup((f'delete owned container group {name}', partial(self.remove_runner, path, owner)),
                      ('scale hlsbuild to zero', self.stop_pool)):
            self.arm(path, _ACI, method='PUT', create=True, body=body)
            started = False
            while True:
                _check(cancelled, deadline)
                group = self.runner(path, owner)
                if group is None:
                    raise RuntimeError('Private runner disappeared before confirmed completion.')
                props = group['properties']
                if props['provisioningState'] in ('Failed', 'Canceled'):
                    raise RuntimeError('Private runner provisioning failed. Check ACR pull permissions and subnet DNS.')
                if ((props.get('ipAddress') or {}).get('type') == 'Public'
                        or (props.get('instanceView') or {}).get('state') in ('Failed', 'Stopped')):
                    raise RuntimeError('Private runner failed or was not isolated.')
                container, = props['containers']
                current = (container['properties'].get('instanceView') or {}).get('currentState') or {}
                if current.get('state') == 'Terminated':
                    code = current.get('exitCode')
                    if type(code) is int and code == 0:
                        return
                    raise RuntimeError('Private batch did not exit successfully. Check the operator log stream.')
                if (props.get('instanceView') or {}).get('state') == 'Succeeded':
                    raise RuntimeError('Private runner stopped without a confirmed zero exit code.')
                if not started and current.get('state') == 'Running':
                    started = True
                    deadline = time.monotonic() + _RUN_SECONDS
                    progress('Sign in from a trusted terminal. Follow the runner prompts with: '
                             f'az container logs --subscription {self.sub} --resource-group {self.group} '
                             f'--name {name} --container-name runner --follow')
                time.sleep(10)


def _checked_target(config):
    try:
        target = _Target(config)
        target.check(config)
        return target
    except (KeyError, TypeError, AttributeError):
        raise ValueError('Incomplete private target configuration or Azure response.') from None


def check_target(config):
    """Read-only preflight. Do not return credentials or cache the result for execution."""
    _checked_target(config)


def run_private(config, progress, cancelled, *, operator_ip):
    """Create an isolated estate and wait for its authenticated batch runner."""
    progress('Checking the private deployment target.')
    operator_ip = public_ipv4(operator_ip)
    validate_private_batch(config)
    target = _checked_target(config)
    if cancelled():
        raise RuntimeError('Private deployment cancelled.')
    target.arm(target.root, method='PUT', create=True, body={'location': target.location, 'tags': target.tags})
    progress('Registering required Azure providers.')
    target.register(cancelled)
    progress('Creating the dedicated private network.')
    network = target.deploy('private-network', cancelled, vnetPrefix=config['private_vnet_prefix'],
                            operatorIp=operator_ip)
    if network['vnetId']['value'].lower() != target.vnet.lower():
        raise RuntimeError('Private network deployment returned an unexpected VNet.')
    progress(f'Provisioning and deallocating the {target.size} jump VM.')
    deallocate = partial(_az, 'vm', 'deallocate', '--subscription', target.sub,
                         '--resource-group', target.group, '--name', _JUMP, timeout=600)
    with _cleanup((f'deallocate {_JUMP}', deallocate)):
        jump = target.deploy('private-jump', cancelled, vnetId=target.vnet, jumpSize=target.size,
                             sshPublicKey=config['private_ssh_public_key'])
        address = ip_address(jump['privateIp']['value'])
        jump_ip = public_ipv4(jump['publicIp']['value'])
        if jump['jumpName']['value'] != _JUMP or address not in ip_network(config['private_vnet_prefix']):
            raise RuntimeError('Unexpected private jump VM or address.')
    progress('Creating a temporary private batch runner.')
    target.run(config, progress, cancelled)
    return {'resource_group_name': target.group, 'fabric_workspace_name': config['fabric_workspace_name'],
            'vnet_id': target.vnet, 'jump_name': _JUMP, 'jump_private_ip': str(address), 'jump_public_ip': jump_ip}

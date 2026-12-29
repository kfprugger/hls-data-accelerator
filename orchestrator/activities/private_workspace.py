"""Bootstrap workspace-level Private Link from the private deployment runner."""
from __future__ import annotations

import argparse
from functools import partial
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import time
from uuid import UUID

import urllib3

from shared.full_teardown import ARM, FABRIC, FABRIC_SKILL, AzureCliTokens, TeardownRefused
from shared.policy_tags import user_tags

_TEMPLATE = Path(__file__).resolve().parents[2] / 'bicep' / 'private-workspace.bicep'
_VNET = re.compile(r'/subscriptions/([0-9a-f-]{36})/resourceGroups/([\w().-]{1,90})/'
                   r'providers/Microsoft\.Network/virtualNetworks/([\w.-]{1,64})', re.I | re.ASCII)
_NETWORK = '?api-version=2024-05-01'
_POLICY = '/networking/communicationPolicy'


def _network():
    if os.environ.get('HLS_PRIVATE_DEPLOYMENT') != '1':
        raise ValueError('Private workspace operations require the private deployment runner')
    match = _VNET.fullmatch(os.environ['HLS_PRIVATE_VNET_ID'])
    if not match or match[2].endswith('.') or match[3].startswith('.'):
        raise ValueError('Invalid private VNet resource ID')
    return match[0], str(UUID(match[1])), match[2]


class _Workspace:
    def __init__(self, config, workspace_id):
        self.vnet, self.subscription, self.group = _network()
        os.environ.pop('HLS_PRIVATE_FABRIC_PE_IPS', None)
        if (str(UUID(config['expected_subscription_id'])) != self.subscription
                or config['resource_group_name'].lower() != self.group.lower()):
            raise ValueError('Private VNet is outside the deployment scope')
        self.tenant = str(UUID(config['expected_tenant_id']))
        self.workspace = str(UUID(workspace_id))
        if 'HLS_PRIVATE_WORKSPACE_ID' in os.environ and self.workspace != str(UUID(os.environ['HLS_PRIVATE_WORKSPACE_ID'])):
            raise ValueError('Unexpected private workspace')
        self.root = f'/subscriptions/{self.subscription}/resourceGroups/{self.group}/providers'
        self.path = f'/v1/workspaces/{self.workspace}'
        compact = self.workspace.replace('-', '')
        self.name = 'hls-fabric-' + compact
        self.host = f'{compact}.z{compact[:2]}.w.api.fabric.microsoft.com'
        self.http = urllib3.PoolManager()
        self.tokens = AzureCliTokens(self.subscription, runner=partial(subprocess.run, timeout=30))
        self._token(ARM)

    def _token(self, audience):
        try:
            token = self.tokens.token(audience)
        except TeardownRefused:
            raise RuntimeError(f'Cannot authenticate to {audience} for the deployment subscription') from None
        if self.tokens.tenant_id.lower() != self.tenant:
            raise ValueError('Unexpected Azure tenant')
        return token

    def request(self, path, method='GET', body=None, etag=None):
        fabric = not path.lower().startswith('/subscriptions/')
        audience = FABRIC if fabric else ARM
        host = address = audience.removeprefix('https://')
        headers = {'Authorization': 'Bearer ' + self._token(audience)}
        if fabric:
            headers['x-ms-fabric-skill'] = FABRIC_SKILL
            # Only communicationPolicy requires the global control plane (WSPL setup, Table 1).
            if path != _POLICY:
                host = self.host
                address = self.address
            path = self.path + path
        if etag:
            headers['If-Match'] = etag
        # Pin the socket to the verified address without changing TLS identity or using a proxy.
        headers['Host'] = host
        pool = self.http.connection_from_host(address, scheme='https', pool_kwargs={
            'server_hostname': host, 'assert_hostname': host,
        })
        response = pool.request(method, path, headers=headers, json=body, retries=False, redirect=False, timeout=30)
        if response.status != 200:
            raise RuntimeError(f'{method} {host}{path.split("?")[0]} failed: HTTP {response.status}')
        return response

    def verify_private_access(self):
        network = self.root + '/Microsoft.Network'
        endpoint = self.request(f'{network}/privateEndpoints/{self.name}{_NETWORK}').json()['properties']
        connection, = endpoint['privateLinkServiceConnections']
        target = connection['properties']
        service = f'{self.root}/Microsoft.Fabric/privateLinkServicesForFabric/{self.name}'
        if (endpoint['subnet']['id'].lower() != (self.vnet + '/subnets/snet-pe').lower()
                or target['privateLinkServiceId'].lower() != service.lower()
                or target['groupIds'] != ['workspace']
                or target['privateLinkServiceConnectionState']['status'] != 'Approved'):
            raise RuntimeError('Fabric private endpoint is not approved for the expected workspace and subnet')
        nic, = endpoint['networkInterfaces']
        if not re.fullmatch(re.escape(network) + r'/networkInterfaces/[\w.-]+', nic['id'], re.I):
            raise RuntimeError('Unexpected private endpoint NIC')
        configs = self.request(nic['id'] + _NETWORK).json()['properties']['ipConfigurations']
        addresses = {ip_address(c['properties']['privateIPAddress']) for c in configs}
        if not addresses or not all(a.is_private and not a.is_loopback and not a.is_link_local for a in addresses):
            raise RuntimeError('Expected private IP addresses on the Fabric endpoint NIC')
        deadline = time.monotonic() + 300
        while True:
            try:
                resolved = {ip_address(row[4][0]) for row in socket.getaddrinfo(self.host, 443, type=socket.SOCK_STREAM)}
            except socket.gaierror:
                resolved = set()
            if resolved and resolved <= addresses:
                break
            if time.monotonic() + 10 > deadline:
                raise TimeoutError('Workspace API DNS does not match the private endpoint')
            time.sleep(10)
        self.address = str(next(iter(resolved)))
        if self.request('').json()['id'].lower() != self.workspace:
            raise RuntimeError('Private API returned the wrong workspace')
        return addresses

    def policy(self):
        result = self.request(_POLICY)
        policy = result.json()
        for direction in ('inbound', 'outbound'):
            if policy[direction]['publicAccessRules']['defaultAction'] not in ('Allow', 'Deny'):
                raise RuntimeError('Unknown workspace network policy')
        return policy, result.headers.get('ETag')

    def verify_deny(self, expected=None):
        policy, _ = self.policy()
        if (policy['inbound']['publicAccessRules']['defaultAction'] != 'Deny'
                or (expected is not None and policy != expected)):
            raise RuntimeError('Workspace network policy does not match the requested Deny policy')
        addresses = self.verify_private_access()
        os.environ['HLS_PRIVATE_FABRIC_PE_IPS'] = ','.join(sorted(map(str, addresses)))
        return f'https://{self.host}/v1'


def verify_workspace(config: dict, workspace_id: str) -> str:
    """Read-only check of Deny, endpoint binding, DNS and authenticated private access."""
    return _Workspace(config, workspace_id).verify_deny()


def enable_workspace(config: dict, workspace_id: str) -> str:
    """Return the verified private API base. Never undo Deny on failure."""
    ws = _Workspace(config, workspace_id)
    params = {'vnetId': ws.vnet, 'workspaceId': ws.workspace, 'location': config['location'],
              'tags': user_tags(config.get('tags'))}
    deployment = subprocess.run([
        'az', 'deployment', 'group', 'create', '--subscription', ws.subscription, '--resource-group', ws.group,
        '--name', ws.name, '--template-file', str(_TEMPLATE), '--parameters',
        json.dumps({k: {'value': v} for k, v in params.items()}), '--only-show-errors', '-o', 'none',
    ], capture_output=True, timeout=1200)
    if deployment.returncode:
        raise RuntimeError(f'Workspace Private Link deployment failed; inspect ARM deployment {ws.name}')
    ws.verify_private_access()
    policy, etag = ws.policy()
    rules = policy['inbound']['publicAccessRules']
    if rules['defaultAction'] != 'Deny':
        if not etag or etag == '*':
            raise RuntimeError('Missing workspace network policy ETag')
        rules['defaultAction'] = 'Deny'
        ws.request(_POLICY, 'PUT', policy, etag='"' + etag.strip('"') + '"')
    return ws.verify_deny(policy)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['enable'])
    parser.add_argument('--workspace', required=True)
    args = parser.parse_args()
    _, subscription, group = _network()
    config = {'expected_subscription_id': subscription, 'resource_group_name': group,
              'expected_tenant_id': os.environ['AZURE_TENANT_ID'], 'location': os.environ['HLS_PRIVATE_LOCATION'],
              'tags': json.loads(os.getenv('HLS_PRIVATE_TAGS', '{}'))}
    print(enable_workspace(config, args.workspace))


if __name__ == '__main__':
    main()

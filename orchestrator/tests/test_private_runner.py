"""Exercise private runner boundaries without an Azure account or cloud writes."""
from __future__ import annotations

from base64 import b64encode
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from activities import private_runner as private


SUB = '11111111-1111-4111-8111-111111111111'
TENANT = '22222222-2222-4222-8222-222222222222'
OPERATOR = '33333333-3333-4333-8333-333333333333'
GROUP = f'/subscriptions/{SUB}/resourceGroups/rg-new'
ROOT = GROUP + '/providers'
VNET = ROOT + '/Microsoft.Network/virtualNetworks/vnet-hls-private'
MI = f'/subscriptions/{SUB}/resourceGroups/rg-stage/providers/Microsoft.ManagedIdentity/userAssignedIdentities/pull'
IMAGE = 'stage01.azurecr.io/hls/sandbox@sha256:' + 'a' * 64
POOL = ROOT + '/Microsoft.ContainerRegistry/registries/acrnew/agentPools/hlsbuild'
CONFIG = {'network_mode': 'private', 'resource_group_name': 'rg-new', 'expected_subscription_id': SUB,
          'expected_tenant_id': TENANT, 'location': 'westus2', 'fabric_workspace_name': 'ws-new',
          'private_vnet_prefix': '10.52.0.0/16',
          'private_ssh_public_key': 'ssh-ed25519 ' + b64encode(b'\0\0\0\x0bssh-ed25519\0\0\0 ' + b'x' * 32).decode(),
          'capacity_subscription_id': SUB, 'capacity_name': 'fabric01', 'capacity_resource_group': 'rg-cap',
          'admin_security_group': 'sg-clinical', 'patient_count': 100, 'tags': {'owner': 'clinical'},
          'skip_fabric': True, 'skip_rti_phase2': True, 'skip_phase7': True, 'skip_activator': True,
          'skip_data_agents': True, 'skip_ontology': True, 'skip_device_assoc': True}


def sku(name, generation='V1,V2', arch='x64', restricted=False):
    return {'name': name, 'restrictions': [{'type': 'Location'}] if restricted else [],
            'capabilities': [{'name': 'CpuArchitectureType', 'value': arch},
                             {'name': 'HyperVGenerations', 'value': generation}]}


class PrivateRunnerTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {'HLS_PRIVATE_RUNNER_IMAGE': IMAGE, 'HLS_PRIVATE_PULL_IDENTITY': MI}))
        self.enterContext(patch.object(subprocess, 'run', side_effect=self.az))
        self.enterContext(patch.object(requests, 'request', side_effect=self.request))
        self.enterContext(patch.object(private.time, 'sleep', side_effect=self.sleep))
        self.enterContext(patch.object(private.time, 'monotonic', side_effect=lambda: self.clock))
        self.clock = 0
        self.progress = []
        self.calls = []
        self.changes = []
        self.group_exists = False
        self.create_status = 201
        self.identity_tenant = self.account_tenant = self.token_tenant = TENANT
        self.skus = [sku('Standard_B1s'), sku('Standard_B2ls_v2'), sku('Standard_B2s')]
        self.provider_registered = False
        self.jump_state = 'Succeeded'
        self.deleted = False
        self.runner = None
        self.states = [{'state': 'Running'}, {'state': 'Terminated', 'exitCode': 0}]
        self.count = 1
        self.pool_reads = 0
        self.infra_outputs = {'acrName': {'value': 'acrnew'}}
        self.replace_owner = self.delete_fails = self.deallocate_fails = False

    def sleep(self, seconds):
        self.clock += seconds
        self.assertLess(self.clock, 3000, 'unexpected polling loop')

    def az(self, args, **kwargs):
        self.assertGreater(kwargs['timeout'], 0)
        cmd = ' '.join(args[1:3])
        self.calls.append(cmd)
        if cmd != 'bicep build':
            self.assertEqual(args[args.index('--subscription') + 1], SUB)
        if cmd == 'account show':
            result = {'id': SUB, 'tenantId': self.account_tenant, 'state': 'Enabled', 'environmentName': 'AzureCloud'}
        elif cmd == 'account get-access-token':
            result = {'tenant': self.token_tenant, 'accessToken': 'offline-only'}
        elif cmd == 'rest --method':
            self.assertEqual(args[args.index('--method') + 1], 'get')
            self.assertEqual(args[args.index('--url') + 1], 'https://graph.microsoft.com/v1.0/me?$select=id')
            result = OPERATOR
        elif cmd == 'vm list-skus':
            result = [item for item in self.skus if item['name'].startswith(args[args.index('--size') + 1])]
        elif cmd == 'bicep build':
            result = {'template': Path(args[args.index('--file') + 1]).stem}
        elif cmd == 'vm deallocate':
            self.assertIn('vm-hls-jump', args)
            self.changes.append('deallocate')
            if self.deallocate_fails:
                raise subprocess.CalledProcessError(1, args, stderr='sensitive diagnostic')
            result = None
        elif cmd == 'acr list':
            result = ['acrnew']
        else:
            self.fail(f'unexpected CLI command: {cmd}')
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(result))

    def request(self, method, url, **kwargs):
        self.assertFalse(kwargs['allow_redirects'])
        self.assertGreater(kwargs['timeout'], 0)
        self.assertTrue(url.startswith(private.ARM + '/subscriptions/' + SUB + '/'))
        path = url.removeprefix(private.ARM).split('?')[0]
        if method != 'GET':
            self.changes.append((method, path))
        if method == 'PUT' and (path == GROUP or '/containerGroups/' in path):
            self.assertEqual(kwargs['headers']['If-None-Match'], '*')
        status, data = self.route(method, path, kwargs['json'])
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(data).encode()
        response._content_consumed = True
        return response

    def route(self, method, path, body):
        if path == MI:
            return 200, {'id': MI, 'properties': {'tenantId': self.identity_tenant, 'principalId': OPERATOR}}
        if path == GROUP:
            if method == 'PUT':
                return self.create_status, {}
            return (200 if self.group_exists else 404), {}
        if path.startswith(f'/subscriptions/{SUB}/providers/Microsoft.'):
            if method == 'POST':
                self.provider_registered = True
                return 200, {}
            pending = path.endswith('PowerPlatform') and not self.provider_registered
            return 200, {'registrationState': 'NotRegistered' if pending else 'Registered'}
        if '/deployments/' in path:
            name = path.split('/')[-1]
            if method == 'PUT':
                props = body['properties']
                self.assertEqual(props['template']['template'], name)
                if name == 'private-network':
                    self.assertEqual(props['parameters']['operatorIp']['value'], '8.8.8.8')
                if name == 'private-jump':
                    self.size = props['parameters']['jumpSize']['value']
                return 201, {}
            state = 'Succeeded'
            if name == 'private-network':
                outputs = {'vnetId': {'value': VNET}}
            elif name == 'private-jump':
                state = self.jump_state
                outputs = {'jumpName': {'value': 'vm-hls-jump'}, 'privateIp': {'value': '10.52.3.69'},
                           'publicIp': {'value': '20.40.1.20'}}
            elif name == 'infra':
                outputs = self.infra_outputs
            else:
                self.fail(name)
            return 200, {'properties': {'outputs': outputs, 'provisioningState': state}}
        if '/containerGroups/' in path:
            if method == 'PUT':
                self.assertIn('deallocate', self.changes)
                self.runner = body
                self.name = path.rsplit('/', 1)[1]
                return 201, {}
            if method == 'DELETE':
                self.deleted = not self.delete_fails
                return (202, {}) if self.deleted else (403, {'message': 'sensitive diagnostic'})
            if self.deleted:
                return 404, {}
            tags = {} if self.replace_owner else self.runner['tags']
            current = self.states.pop(0) if len(self.states) > 1 else self.states[0]
            view = {'currentState': current, 'events': [{'message': 'sensitive diagnostic'}]}
            return 200, {'tags': tags, 'properties': {'provisioningState': 'Succeeded',
                         'containers': [{'properties': {'instanceView': view}}]}}
        if path == POOL:
            if method == 'PATCH':
                self.count = body['properties']['count']
                return 202, {}
            self.pool_reads += 1
            return 200, {'properties': {'count': self.count, 'provisioningState': 'Succeeded',
                                        'virtualNetworkSubnetResourceId': VNET + '/subnets/snet-acr'}}
        self.fail(path)

    def deploy(self, cancelled=lambda: False):
        return private.run_private(CONFIG, self.progress.append, cancelled, operator_ip='8.8.8.8')

    def test_no_wide_or_nonpublic_source_can_create_resources(self):
        for source in ('', '0.0.0.0/0', '8.8.8.8/24', '8.8.8.8,1.1.1.1', '8.8.8.8/32',
                       '10.1.2.3', '100.64.0.1', '127.0.0.1', '224.0.0.1', '169.254.169.254',
                       '168.63.129.16', '2001:4860:4860::8888', 'Internet', '*'):
            with self.subTest(source=source), self.assertRaises(ValueError):
                private.run_private(CONFIG, self.progress.append, lambda: False, operator_ip=source)
        self.assertFalse(self.calls)
        self.assertFalse(self.changes)

    def test_private_payload_exit_and_cleanup(self):
        private.check_target(CONFIG)
        self.assertEqual(self.changes, [])
        result = self.deploy()
        self.assertEqual(result['jump_private_ip'], '10.52.3.69')
        self.assertEqual(result['jump_public_ip'], '20.40.1.20')
        self.assertEqual(self.size, 'Standard_B2s')
        self.assertTrue(self.provider_registered and self.deleted)
        self.assertEqual(self.count, 0)
        self.assertGreaterEqual(self.pool_reads, 2)
        self.assertEqual(self.runner['identity'], {'type': 'UserAssigned', 'userAssignedIdentities': {MI: {}}})
        props = self.runner['properties']
        self.assertEqual(props['imageRegistryCredentials'], [{'server': 'stage01.azurecr.io', 'identity': MI}])
        self.assertEqual(props['subnetIds'], [{'id': VNET + '/subnets/snet-runner'}])
        self.assertNotIn('ipAddress', props)
        self.assertEqual(props['restartPolicy'], 'Never')
        container = props['containers'][0]['properties']
        self.assertEqual(container['command'], ['python', '-m', 'activities.private_batch'])
        self.assertEqual(container['image'], IMAGE)
        env = {v['name']: v for v in container['environmentVariables']}
        self.assertNotIn('value', env['HLS_PRIVATE_CONFIG'])
        self.assertEqual(json.loads(env['HLS_PRIVATE_CONFIG']['secureValue']), dict(CONFIG, private_operator_id=OPERATOR))
        self.assertNotIn('private_operator_id', CONFIG)
        self.assertEqual(env['HLS_PRIVATE_VNET_ID']['value'], VNET)
        self.assertNotIn('offline-only', json.dumps(self.runner))
        log = '\n'.join(self.progress)
        self.assertIn(f'az container logs --subscription {SUB} --resource-group rg-new --name {self.name} '
                      '--container-name runner --follow', log)
        self.assertNotIn('sensitive diagnostic', log)
        self.assertNotIn('container logs', self.calls)

    def test_untrusted_runner_inputs_fail_before_cloud_access(self):
        for key, value in [('HLS_PRIVATE_RUNNER_IMAGE', 'stage01.azurecr.io/hls:latest'),
                           ('HLS_PRIVATE_RUNNER_IMAGE', IMAGE.replace('azurecr.io', 'azurecr.io.invalid')),
                           ('HLS_PRIVATE_PULL_IDENTITY', MI.replace(SUB, TENANT)),
                           ('HLS_PRIVATE_PULL_IDENTITY', MI + '/../other')]:
            with self.subTest(key=key), patch.dict(os.environ, {key: value}), self.assertRaises(ValueError):
                self.deploy()
        self.assertFalse(self.calls)

    def test_target_drift_blocks_every_write_after_successful_preflight(self):
        private.check_target(CONFIG)
        for field, value in [('account_tenant', SUB), ('identity_tenant', SUB), ('token_tenant', SUB),
                             ('group_exists', True), ('skus', [sku('Standard_B1s')]),
                             ('skus', [sku('Standard_B2s', 'V1'), sku('Standard_B2ls_v2', arch='Arm64')])]:
            with self.subTest(field=field), patch.object(self, field, value), self.assertRaises((ValueError, RuntimeError)):
                self.deploy()
        self.assertFalse(self.changes)

    def test_invalid_batch_cannot_create_an_estate(self):
        with self.assertRaises(ValueError):
            private.run_private(dict(CONFIG, dicom_toolkit_path='/tmp/external'), self.progress.append,
                                lambda: False, operator_ip='8.8.8.8')
        self.assertFalse(self.changes)

    def test_group_race_never_provisions_into_existing_estate(self):
        for status in (200, 412):
            self.create_status = status
            with self.assertRaisesRegex(RuntimeError, 'exclusive creation'):
                self.deploy()
        self.assertEqual(self.changes, [('PUT', GROUP)] * 2)

    def test_restricted_preferred_size_and_partial_jump_failure(self):
        self.skus = [sku('Standard_B2s', restricted=True), sku('Standard_B2ls_v2')]
        self.jump_state = 'Failed'
        self.deallocate_fails = True
        with self.assertRaisesRegex(RuntimeError, 'private-jump failed.*deallocate vm-hls-jump') as error:
            self.deploy()
        self.assertNotIn('sensitive diagnostic', str(error.exception))
        self.assertEqual(self.size, 'Standard_B2ls_v2')
        self.assertIn('deallocate', self.changes)
        self.assertIsNone(self.runner)

    def test_missing_exit_is_not_success_and_cleanup_is_independent(self):
        self.states = [{'state': 'Terminated'}]
        self.delete_fails = True
        self.infra_outputs = None
        with self.assertRaisesRegex(RuntimeError, 'did not exit successfully.*delete owned') as error:
            self.deploy()
        self.assertNotIn('sensitive diagnostic', str(error.exception))
        self.assertEqual(self.count, 0)

    def test_nonzero_exit_cannot_complete(self):
        self.states = [{'state': 'Terminated', 'exitCode': 1}]
        with self.assertRaisesRegex(RuntimeError, 'did not exit successfully'):
            self.deploy()
        self.assertTrue(self.deleted)
        self.assertEqual(self.count, 0)

    def test_runner_replaced_never_delete_it(self):
        self.replace_owner = True
        with self.assertRaisesRegex(RuntimeError, 'ownership'):
            self.deploy()
        self.assertFalse(self.deleted)
        self.assertEqual(self.count, 0)

    def test_cancel_running_batch_and_release_resources(self):
        with self.assertRaisesRegex(RuntimeError, 'cancelled'):
            self.deploy(lambda: any('az container logs' in item for item in self.progress))
        self.assertTrue(self.deleted)
        self.assertEqual(self.count, 0)

    def test_runner_timeout_releases_resources(self):
        self.states = [{'state': 'Running'}]
        with patch.object(private, '_RUN_SECONDS', 5), self.assertRaisesRegex(RuntimeError, 'timed out'):
            self.deploy()
        self.assertTrue(self.deleted)
        self.assertEqual(self.count, 0)

from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import urllib3

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from activities import private_workspace as private


SUB = '11111111-1111-4111-8111-111111111111'
TENANT = '22222222-2222-4222-8222-222222222222'
WORKSPACE = 'ab333333-3333-4333-8333-333333333333'
OTHER = '44444444-4444-4444-8444-444444444444'
HOST = 'ab333333333343338333333333333333.zab.w.api.fabric.microsoft.com'
API = '/v1/workspaces/' + WORKSPACE
ROOT = f'/subscriptions/{SUB}/resourceGroups/rg-demo/providers'
NETWORK = ROOT + '/Microsoft.Network'
VNET = NETWORK + '/virtualNetworks/demo'
CONFIG = {'resource_group_name': 'rg-demo', 'expected_tenant_id': TENANT,
          'expected_subscription_id': SUB, 'location': 'westus2', 'tags': {'Owner': 'demo'}}
ADDRESS = '10.240.1.5'


def policy(action):
    return {'inbound': {'publicAccessRules': {'defaultAction': action}},
            'outbound': {'publicAccessRules': {'defaultAction': 'Deny'}}}


def response(body, status=200):
    return urllib3.HTTPResponse(body=json.dumps(body).encode(), status=status, headers={'ETag': 'rev1'})


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            'HLS_PRIVATE_DEPLOYMENT': '1', 'HLS_PRIVATE_VNET_ID': VNET, 'AZURE_TENANT_ID': TENANT,
            'HLS_PRIVATE_WORKSPACE_ID': WORKSPACE, 'HLS_PRIVATE_LOCATION': 'westus2',
            'HLS_PRIVATE_TAGS': '{"Owner":"demo","SecurityControl":"Ignore"}',
        }))
        self.run = self.enterContext(patch.object(subprocess, 'run', side_effect=self.az))
        self.dns = self.enterContext(patch.object(private.socket, 'getaddrinfo', return_value=[(0, 0, 0, '', (ADDRESS, 443))]))
        self.enterContext(patch.object(urllib3.HTTPSConnectionPool, 'urlopen', autospec=True, side_effect=self.send))
        self.sleep = self.enterContext(patch.object(private.time, 'sleep', side_effect=AssertionError('unexpected sleep')))
        self.operations = []
        self.replies = []
        self.tenant = TENANT
        self.approved = True

    def az(self, args, **kwargs):
        self.assertEqual(args[args.index('--subscription') + 1], SUB)
        if args[1] == 'account':
            return subprocess.CompletedProcess(args, 0, json.dumps({'tenant': self.tenant, 'accessToken': 'offline'}))
        self.parameters = json.loads(args[args.index('--parameters') + 1])
        return subprocess.CompletedProcess(args, 0)

    def send(self, pool, method, url, headers, **options):
        self.assertEqual(headers['Authorization'], 'Bearer offline')
        self.assertFalse(options['redirect'])
        self.assertFalse(options['retries'])
        path = url.split('?')[0]
        if path.startswith(NETWORK):
            if '/networkInterfaces/' in path:
                return response({'properties': {'ipConfigurations': [
                    {'properties': {'privateIPAddress': address}} for address in ('10.240.1.4', ADDRESS)]}})
            return response({'properties': {
                'networkInterfaces': [{'id': NETWORK + '/networkInterfaces/pe-nic'}],
                'subnet': {'id': VNET + '/subnets/snet-pe'},
                'privateLinkServiceConnections': [{'properties': {
                    'privateLinkServiceId': ROOT + '/Microsoft.Fabric/privateLinkServicesForFabric/hls-fabric-' + WORKSPACE.replace('-', ''),
                    'groupIds': ['workspace'],
                    'privateLinkServiceConnectionState': {'status': 'Approved' if self.approved else 'Pending'},
                }}],
            }})
        if path.startswith(API):
            self.assertEqual(headers['x-ms-fabric-skill'], 'onelake-catalog-govern-cli')
            if path.endswith('/communicationPolicy'):
                self.assertEqual(pool.host, 'api.fabric.microsoft.com')
            else:
                self.assertEqual(pool.host, ADDRESS)
                self.assertEqual(headers['Host'], HOST)
                self.assertEqual(pool.assert_hostname, HOST)
                self.assertEqual(pool.conn_kw['server_hostname'], HOST)
        else:
            self.assertEqual(pool.host, 'management.azure.com')
        self.operations.append((method, url, json.loads(options.get('body') or 'null'), headers.get('If-Match')))
        return self.replies.pop(0)

    def test_enable_checks_private_route_before_and_after_conditional_policy_write(self):
        self.replies = [response({'id': WORKSPACE}), response(policy('Allow')), response(None),
                        response(policy('Deny')), response({'id': WORKSPACE})]
        with patch.object(sys, 'argv', ['private_workspace', 'enable', '--workspace', WORKSPACE]), redirect_stdout(StringIO()) as out:
            private.main()
        self.assertEqual(out.getvalue().strip(), 'https://' + HOST + '/v1')
        self.assertEqual(self.parameters['vnetId']['value'], VNET)
        self.assertEqual(self.parameters['tags']['value'], {'Owner': 'demo'})
        control = API + '/networking/communicationPolicy'
        self.assertEqual(self.operations, [('GET', API, None, None), ('GET', control, None, None),
                                           ('PUT', control, policy('Deny'), '"rev1"'),
                                           ('GET', control, None, None), ('GET', API, None, None)])

    def test_read_only_recheck_requires_live_deny_and_private_access(self):
        self.replies = [response(policy('Allow')), response(policy('Deny')), response({'id': WORKSPACE})]
        with self.assertRaisesRegex(RuntimeError, 'Deny'):
            private.verify_workspace(CONFIG, WORKSPACE)
        self.assertEqual(private.verify_workspace(CONFIG, WORKSPACE), 'https://' + HOST + '/v1')
        self.assertEqual(os.environ['HLS_PRIVATE_FABRIC_PE_IPS'], '10.240.1.4,10.240.1.5')
        self.assertTrue(all(op[0] == 'GET' for op in self.operations))
        self.assertTrue(all(c.args[0][1] == 'account' for c in self.run.call_args_list))

    def test_existing_deny_is_idempotent_and_dns_propagation_is_bounded(self):
        self.sleep.side_effect = None
        self.dns.side_effect = [[], self.dns.return_value, self.dns.return_value]
        self.replies = [response({'id': WORKSPACE}), response(policy('Deny')),
                        response(policy('Deny')), response({'id': WORKSPACE})]
        self.assertEqual(private.enable_workspace(CONFIG, WORKSPACE), 'https://' + HOST + '/v1')
        self.assertTrue(all(op[0] == 'GET' for op in self.operations))
        self.sleep.assert_called_once_with(10)

    def test_scope_and_runner_gate_before_writes(self):
        for key, value in [('HLS_PRIVATE_DEPLOYMENT', '0'), ('HLS_PRIVATE_VNET_ID', VNET + '/../../other'),
                           ('HLS_PRIVATE_WORKSPACE_ID', OTHER), ('HLS_PRIVATE_VNET_ID', VNET.replace(SUB, OTHER))]:
            with patch.dict(os.environ, {key: value}), self.assertRaises(ValueError):
                private.enable_workspace(CONFIG, WORKSPACE)
        self.run.assert_not_called()
        self.tenant = OTHER
        with self.assertRaisesRegex(ValueError, 'tenant'):
            private.enable_workspace(CONFIG, WORKSPACE)
        self.assertEqual(self.run.call_count, 1)

    def test_reject_unapproved_or_mixed_dns_before_sending_fabric_token(self):
        self.approved = False
        with self.assertRaisesRegex(RuntimeError, 'approved'):
            private.enable_workspace(CONFIG, WORKSPACE)
        self.approved = True
        self.dns.return_value.append((0, 0, 0, '', ('10.240.1.9', 443)))
        with patch.object(private.time, 'monotonic', side_effect=[0, 301]), self.assertRaisesRegex(TimeoutError, 'DNS'):
            private.enable_workspace(CONFIG, WORKSPACE)
        self.assertFalse(self.operations)

    def test_stale_readback_or_lost_private_access_stops_without_rollback(self):
        for final in ([response(policy('Allow'))], [response(policy('Deny')), response({}, 403)]):
            self.operations.clear()
            self.replies = [response({'id': WORKSPACE}), response(policy('Allow')), response(None), *final]
            with self.assertRaises(RuntimeError):
                private.enable_workspace(CONFIG, WORKSPACE)
            self.assertNotIn('HLS_PRIVATE_FABRIC_PE_IPS', os.environ)
            self.assertEqual([op[2] for op in self.operations if op[0] == 'PUT'], [policy('Deny')])

    def test_wrong_workspace_or_redirect_never_sets_deny(self):
        for reply in (response({'id': OTHER}), response({}, 307)):
            self.replies = [reply]
            with self.assertRaises(RuntimeError):
                private.enable_workspace(CONFIG, WORKSPACE)
        self.assertTrue(all(op[0] == 'GET' for op in self.operations))

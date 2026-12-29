from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from activities import deploy_hds_source as hds, private_batch as batch


SUB, TENANT, OPERATOR, CAPSUB, CAP, DATA, REPORTING, PRINCIPAL, GATEWAY, OPERATION, MODEL = (
    str(UUID(int=n)) for n in range(1, 12)
)
API = 'https://api.fabric.microsoft.com/v1'
PRIVATE = f'https://{UUID(DATA).hex}.z00.w.api.fabric.microsoft.com/v1'
VNET = f'/subscriptions/{SUB}/resourceGroups/rg-example/providers/Microsoft.Network/virtualNetworks/vnet-hls-private'
CAPACITY = f'/subscriptions/{CAPSUB}/resourceGroups/rg-cap/providers/Microsoft.Fabric/capacities/examplecap'
KEY = Ed25519PublicKey.from_public_bytes(bytes(range(32))).public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode()
CONFIG = {
    'network_mode': 'private', 'instance_id': 'P123-20261215', 'fabric_workspace_name': 'example',
    'location': 'westus2', 'capacity_subscription_id': CAPSUB, 'capacity_resource_group': 'rg-cap',
    'capacity_name': 'examplecap', 'expected_subscription_id': SUB, 'expected_tenant_id': TENANT,
    'private_operator_id': OPERATOR, 'resource_group_name': 'rg-example', 'admin_security_group': 'sg-example',
    'private_vnet_prefix': '10.82.0.0/16',
    'private_ssh_public_key': KEY, 'tags': {'owner': 'example'}, 'patient_count': 5,
    'skip_fabric': True, 'skip_rti_phase2': True, 'skip_phase7': True, 'skip_activator': True,
    'skip_data_agents': True, 'skip_ontology': True, 'skip_device_assoc': True,
    'require_bronze_clinical_fhir': True, 'require_bronze_imaging_dicom': True,
}


def response(body, status=200, **headers):
    return SimpleNamespace(json=lambda: body, status_code=status, headers=headers)


class PrivateBatchTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            'HLS_PRIVATE_CONFIG': json.dumps(CONFIG), 'HLS_PRIVATE_DEPLOYMENT': '1', 'AZURE_TENANT_ID': TENANT,
            'HLS_PRIVATE_LOCATION': 'westus2', 'HLS_PRIVATE_VNET_ID': VNET, 'AZURE_CONFIG_DIR': '/original-profile',
        }))
        self.toolkit = self.enterContext(patch.object(Path, 'is_file', return_value=True))
        self.enterContext(patch.object(batch.threading, 'Timer'))
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.clock = 0
        self.enterContext(patch.object(batch.time, 'monotonic', side_effect=lambda: self.clock))
        self.enterContext(patch.object(batch.time, 'sleep', side_effect=self.advance))
        self.popen = self.enterContext(patch.object(subprocess, 'Popen'))
        proc = self.popen.return_value.__enter__.return_value
        proc.stdout = ['Open https://microsoft.com/devicelogin and enter code ABC123DEF to sign in.\n', 'secret-cli-output\n']
        proc.wait.return_value = 0
        self.enterContext(patch.object(subprocess, 'run', side_effect=self.az))
        self.account = {'tenantId': TENANT, 'id': SUB, 'user': {'type': 'user'}}
        self.operator = OPERATOR
        self.token_tenant = TENANT
        self.http = self.enterContext(patch.object(batch.requests.Session, 'request', side_effect=self.request))
        self.capacity = {'azureResourceId': CAPACITY.upper(), 'id': CAP, 'state': 'Active', 'sku': 'F64'}
        self.existing = []
        self.created = {}
        self.identity_status = 'Succeeded'
        self.gateway_id = GATEWAY
        self.missing = None
        self.events = []
        self.enterContext(patch.object(batch.private_workspace, 'enable_workspace', side_effect=self.enable))
        self.verify = self.enterContext(patch.object(batch.private_workspace, 'verify_workspace', side_effect=self.verify_deny))
        self.run_deploy = self.enterContext(patch.object(batch.invoke_powershell, 'run_deploy', side_effect=self.deploy))
        self.enterContext(patch.object(hds, 'expected_source_contract', side_effect=lambda root: {
            'Lakehouse': {'healthcare1_msft_bronze', 'healthcare1_msft_silver'}, 'DataPipeline': set(),
            'SemanticModel': {'healthcare1_msft_cma_semantic_model'}, 'Report': {'healthcare1_msft_cma_report'},
        }))

    def advance(self, seconds):
        self.clock += seconds
        self.assertLess(self.clock, 3600)

    def az(self, args, **opts):
        self.assertTrue(opts['capture_output'])
        self.assertLessEqual(opts['timeout'], 30)
        if args[1:3] == ['account', 'set']:
            self.assertEqual(args[3:], ['--subscription', SUB])
            self.profile = Path(os.environ['AZURE_CONFIG_DIR'])
            self.assertNotEqual(self.profile, Path('/original-profile'))
            output = ''
        elif args[1:3] == ['account', 'show']:
            output = json.dumps(self.account)
        elif args[1:4] == ['ad', 'signed-in-user', 'show']:
            output = self.operator
        else:
            self.assertEqual(args[1:3], ['account', 'get-access-token'])
            self.assertEqual(args[args.index('--subscription') + 1], SUB)
            output = json.dumps({'tenant': self.token_tenant, 'accessToken': 'secret-token'})
        return subprocess.CompletedProcess(args, 0, output)

    def request(self, method, url, *, json, headers, allow_redirects, timeout, params):
        self.assertEqual(headers['x-ms-fabric-skill'], 'onelake-catalog-govern-cli')
        self.assertFalse(allow_redirects)
        self.assertLessEqual(timeout, 60)
        if url == API + '/capacities':
            return response({'value': [self.capacity]})
        if url == API + '/workspaces' and method == 'GET':
            if not params:
                return response({'value': [], 'continuationToken': 'more', 'continuationUri': 'https://invalid.test'})
            self.assertEqual(params, {'continuationToken': 'more'})
            return response({'value': self.existing})
        if url == API + '/workspaces' and method == 'POST':
            self.assertEqual(json['capacityId'], CAP)
            workspace = {'example': DATA, 'example-reporting': REPORTING}[json['displayName']]
            self.created[workspace] = dict(json, id=workspace, capacityAssignmentProgress='Completed')
            return response(self.created[workspace], 201)
        if url == API + '/workspaces/' + DATA + '/provisionIdentity':
            self.assertEqual(method, 'POST')
            return response(None, 202, **{'x-ms-operation-id': OPERATION})
        if url == API + '/operations/' + OPERATION:
            self.created[DATA]['workspaceIdentity'] = {'servicePrincipalId': PRINCIPAL}
            return response({'status': self.identity_status})
        if url in (API + '/workspaces/' + DATA, API + '/workspaces/' + REPORTING):
            if url.endswith(DATA):
                self.assertNotIn('enable', self.events)
            return response(self.created[url.rsplit('/', 1)[1]])
        if url == API + '/gateways':
            self.assertEqual(method, 'POST')
            self.assertEqual(json['virtualNetworkAzureResource'], {
                'subscriptionId': SUB, 'resourceGroupName': 'rg-example',
                'virtualNetworkName': 'vnet-hls-private', 'subnetName': 'snet-gateway',
            })
            self.assertEqual((json['type'], json['capacityId'], json['numberOfMemberGateways'],
                              json['inactivityMinutesBeforeSleep']), ('VirtualNetwork', CAP, 1, 30))
            return response(dict(json, id=GATEWAY), 201)
        if url == PRIVATE + '/workspaces/' + DATA + '/items':
            self.events.append('private items')
            inventory = {'Environment': [hds.ENVIRONMENT_NAME], 'DataPipeline': hds.REQUIRED_PIPELINES,
                         'Lakehouse': ['healthcare1_msft_bronze', 'healthcare1_msft_silver',
                                       'healthcare1_msft_gold_omop', 'healthcare1_reporting_gold']}
        elif url == API + '/workspaces/' + REPORTING + '/items':
            self.events.append('report items')
            inventory = {'SemanticModel': ['healthcare1_msft_cma_semantic_model', 'healthcare1_msft_omop_semantic_model',
                                          'ImagingReport', 'Population Health & Quality Semantic Model'],
                         'Report': ['healthcare1_msft_cma_report', 'OMOP Academic Research Dashboard', 'ImagingReport',
                                    'Population Health & Quality Dashboard']}
        elif url == f'{API}/workspaces/{REPORTING}/items/{MODEL}/connections':
            return response({'value': [{'gatewayId': self.gateway_id, 'connectivityType': 'VirtualNetworkGateway'}]})
        else:
            self.fail(f'Unexpected request: {method} {url}')
        return response({'value': [{'type': kind, 'displayName': name, 'id': MODEL}
                                   for kind, names in inventory.items() for name in names if name != self.missing]})

    def enable(self, config, workspace):
        self.assertEqual(workspace, DATA)
        self.events.append('enable')
        self.enabled_at = self.clock
        return PRIVATE

    def verify_deny(self, config, workspace):
        self.assertEqual(workspace, DATA)
        self.assertGreaterEqual(self.clock - self.enabled_at, 1800)
        self.events.append('verify')
        return PRIVATE

    def deploy(self, config):
        self.assertEqual(config['dicom_toolkit_path'], '/app/FabricDicomCohortingToolkit')
        self.assertEqual(os.environ['HLS_PRIVATE_WORKSPACE_ID'], DATA)
        self.assertEqual(os.environ['HLS_PRIVATE_WORKSPACE_PRINCIPAL_ID'], PRINCIPAL)
        self.assertEqual(os.environ['HLS_REPORTING_WORKSPACE_ID'], REPORTING)
        self.assertEqual(os.environ['HLS_REPORTING_GATEWAY_ID'], GATEWAY)
        self.assertEqual(json.loads(os.environ['HLS_PRIVATE_TAGS']), CONFIG['tags'])
        self.assertNotIn('HLS_PRIVATE_CONFIG', os.environ)
        self.events.append('deploy')
        batch.invoke_powershell.logger.error('secret-powershell-output')
        batch.invoke_powershell.logger.info('HLS_GATEWAY_SETUP: Connect to gateway %s. Server: example.z00.datawarehouse.fabric.microsoft.com. Database: %s. secret-detail', GATEWAY, MODEL)

    def test_deployment_gates_credentials_private_access_and_reporting(self):
        self.assertEqual(batch.main(), 0, self.output.getvalue())
        self.assertEqual(self.events, ['enable', 'verify', 'deploy', 'verify', 'private items', 'report items', 'verify'])
        self.assertIn('--use-device-code', self.popen.call_args.args[0])
        self.assertIn('ABC123DEF', self.output.getvalue())
        self.assertIn('example.z00.datawarehouse.fabric.microsoft.com', self.output.getvalue())
        self.assertNotIn('secret-', self.output.getvalue())
        self.assertFalse(self.profile.parent.exists())

    def test_invalid_config_never_prompts(self):
        for bad in ({'network_mode': 'public'}, {'skip_imaging': True}, {'dicom_toolkit_path': '/other'},
                    {'require_bronze_clinical_fhir': False}, {'tags': {' SECURITYCONTROL ': 'Ignore'}},
                    {'capacity_resource_group': '../other'}, {'private_operator_id': ''}, {'location': 'eastus'}):
            with self.subTest(bad=bad):
                os.environ['HLS_PRIVATE_CONFIG'] = json.dumps(dict(CONFIG, **bad))
                self.assertNotEqual(batch.main(), 0)
        self.popen.assert_not_called()
        self.http.assert_not_called()

    def test_missing_toolkit_never_prompts_or_clones(self):
        self.toolkit.return_value = False
        self.assertNotEqual(batch.main(), 0)
        self.popen.assert_not_called()
        self.http.assert_not_called()

    def test_login_failure_does_not_forward_raw_output(self):
        self.popen.return_value.__enter__.return_value.wait.return_value = 1
        self.assertNotEqual(batch.main(), 0)
        self.assertNotIn('secret-', self.output.getvalue())
        self.http.assert_not_called()

    def test_wrong_operator_or_azure_context_never_calls_fabric(self):
        for field, value in (('operator', DATA), ('token_tenant', DATA), ('account', dict(self.account, id=DATA)),
                             ('account', dict(self.account, tenantId=DATA)), ('account', dict(self.account, user={'type': 'servicePrincipal'}))):
            with self.subTest(field=field, value=value), patch.object(self, field, value):
                os.environ['HLS_PRIVATE_CONFIG'] = json.dumps(CONFIG)
                self.assertNotEqual(batch.main(), 0)
        self.http.assert_not_called()

    def test_preflight_read_only_exact_capacity_and_paginated_name_check(self):
        self.assertEqual(batch.check_fabric_target(CONFIG), CAP)
        for change in ({'state': 'Inactive'}, {'sku': 'P1'}, {'azureResourceId': CAPACITY.replace(CAPSUB, SUB)}):
            with self.subTest(change=change), patch.dict(self.capacity, change), self.assertRaises(RuntimeError):
                batch.check_fabric_target(CONFIG)
        for name in ('EXAMPLE', 'Example-Reporting'):
            self.existing = [{'displayName': name}]
            with self.assertRaises(RuntimeError):
                batch.check_fabric_target(CONFIG)
        self.assertTrue(all(call.args[0] == 'GET' for call in self.http.call_args_list))
        self.http.side_effect = batch.requests.ConnectionError('secret-operation')
        with self.assertRaises(RuntimeError) as failure:
            batch.check_fabric_target(CONFIG)
        self.assertNotIn('secret-', str(failure.exception))

    def test_failed_identity_operation_never_loads_data(self):
        self.identity_status = 'Failed'
        self.assertNotEqual(batch.main(), 0)
        self.assertFalse(self.events)
        self.run_deploy.assert_not_called()

    def test_stalled_identity_operation_times_out_before_private_link(self):
        self.identity_status = 'Running'
        self.assertNotEqual(batch.main(), 0)
        self.assertIn('provisioning timed out', self.output.getvalue())
        self.assertFalse(self.events)
        self.run_deploy.assert_not_called()

    def test_unconfirmed_deny_stops_before_load(self):
        self.verify.side_effect = RuntimeError('secret-policy-response')
        self.assertNotEqual(batch.main(), 0)
        self.run_deploy.assert_not_called()
        self.assertNotIn('secret-', self.output.getvalue())

    def test_failed_load_never_reports_success(self):
        self.run_deploy.side_effect = RuntimeError('secret-command')
        self.assertNotEqual(batch.main(), 0)
        self.assertNotIn('secret-', self.output.getvalue())
        self.assertNotIn('private items', self.events)

    def test_missing_private_data_item_blocks_completion(self):
        self.missing = 'healthcare1_msft_bronze'
        self.assertNotEqual(batch.main(), 0)
        self.assertIn(self.missing, self.output.getvalue())

    def test_missing_report_blocks_completion(self):
        self.missing = 'OMOP Academic Research Dashboard'
        self.assertNotEqual(batch.main(), 0)
        self.assertIn(self.missing, self.output.getvalue())

    def test_wrong_gateway_blocks_completion(self):
        self.gateway_id = DATA
        self.assertNotEqual(batch.main(), 0)
        self.assertIn('Unverified reporting gateway', self.output.getvalue())

    def test_deny_drift_blocks_completion(self):
        self.verify.side_effect = [PRIVATE, PRIVATE, RuntimeError('drift')]
        self.assertNotEqual(batch.main(), 0)
        self.assertIn('report items', self.events)
        self.assertNotIn('deployment completed', self.output.getvalue())

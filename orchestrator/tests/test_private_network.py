"""Evaluate the network and jump host with Bicep's offline ARM evaluator."""
from __future__ import annotations

from ipaddress import ip_network
from itertools import combinations
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[2] / 'bicep'
AZURE_DIR = Path(os.environ.get('AZURE_CONFIG_DIR', Path.home() / '.azure'))
BICEP = Path(shutil.which('bicep') or AZURE_DIR / 'bin' / ('bicep.exe' if os.name == 'nt' else 'bicep'))
PREFIX = '10.207.0.0/16'
OPERATOR_IP = '8.8.8.8'


def snapshot(template, **params):
    with TemporaryDirectory() as tmp:
        inputs = Path(tmp) / 'test.bicepparam'
        relative = Path(os.path.relpath(ROOT / f'private-{template}.bicep', tmp)).as_posix()
        inputs.write_text(f"using '{relative}'\nparam location = 'westus2'\nparam resourceTags = {{ test: 'private' }}\n"
                          + ''.join(f"param {key} = '{value}'\n" for key, value in params.items()), encoding='utf-8')
        subprocess.run([BICEP, 'snapshot', inputs, '--resource-group', 'rg-offline',
                        '--subscription-id', '11111111-1111-1111-1111-111111111111'],
                       check=True, capture_output=True, text=True, timeout=20)
        return json.loads(inputs.with_suffix('.snapshot.json').read_text(encoding='utf-8'))


@unittest.skipUnless(BICEP.is_file(), 'Bicep CLI with snapshot support required')
class PrivateNetworkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        network = snapshot('network', vnetPrefix=PREFIX, operatorIp=OPERATOR_IP)
        cls.vnet_id = network['outputs']['vnetId']
        cls.resources = {r['id']: r for r in network['predictedResources']}
        vnet = cls.resources[cls.vnet_id]['properties']
        cls.subnets = {s['name']: s['properties'] for s in vnet['subnets']}

    def test_disjoint_delegated_subnets_with_single_explicit_egress(self):
        aci = 'Microsoft.ContainerInstance/containerGroups'
        expected = {
            'snet-pe': (24, None), 'snet-jump': (28, None), 'snet-acr': (27, None),
            'snet-aci': (24, aci), 'snet-runner': (24, aci),
            'snet-aca-infra': (23, 'Microsoft.App/environments'),
            'snet-gateway': (27, 'Microsoft.PowerPlatform/vnetaccesslinks'),
        }
        self.assertEqual(self.subnets.keys(), expected.keys())
        nat, = [r for r in self.resources.values() if r['type'] == 'Microsoft.Network/natGateways']
        ip, = [r for r in self.resources.values() if r['type'] == 'Microsoft.Network/publicIPAddresses']
        self.assertEqual(nat['properties']['publicIpAddresses'], [{'id': ip['id']}])
        self.assertEqual(self.subnets['snet-pe']['privateEndpointNetworkPolicies'], 'Disabled')
        prefixes = []
        for name, subnet in self.subnets.items():
            with self.subTest(name=name):
                length, service = expected[name]
                prefix = ip_network(subnet['addressPrefix'])
                self.assertTrue(prefix.subnet_of(ip_network(PREFIX)))
                self.assertEqual(prefix.prefixlen, length)
                prefixes.append(prefix)
                self.assertEqual([d['properties']['serviceName'] for d in subnet.get('delegations', [])],
                                 [service] if service else [])
                self.assertIs(subnet['defaultOutboundAccess'], False)
                if name != 'snet-pe':
                    self.assertEqual(subnet['natGateway']['id'], nat['id'])
                    self.assertIn(subnet['networkSecurityGroup']['id'], self.resources)
        for a, b in combinations(prefixes, 2):
            self.assertFalse(a.overlaps(b), (a, b))
        common = {'Microsoft.AzureActiveDirectory', 'Microsoft.Storage'}
        for name, services in [('snet-gateway', common), ('snet-acr', common | {'Microsoft.EventHub', 'Microsoft.KeyVault'})]:
            self.assertTrue(services.issubset(e['service'] for e in self.subnets[name]['serviceEndpoints']))

    def test_invalid_ranges_fail_closed(self):
        for prefix, source in [('10.207.0.0/20', OPERATOR_IP), (PREFIX, '10.1.2.3'),
                               (PREFIX, '8.8.8.0/24'), (PREFIX, '0.0.0.0/0')]:
            with self.subTest(prefix=prefix, source=source), self.assertRaises(subprocess.CalledProcessError):
                snapshot('network', vnetPrefix=prefix, operatorIp=source)

    def test_jump_only_allows_operator_ssh_and_shuts_down_daily(self):
        jump_group = self.subnets['snet-jump']['networkSecurityGroup']
        self.assertFalse(any(s.get('networkSecurityGroup') == jump_group for n, s in self.subnets.items() if n != 'snet-jump'))
        group = self.resources[jump_group['id']]
        rules = [r['properties'] for r in group['properties']['securityRules']]
        allow, deny = sorted((r for r in rules if r['direction'] == 'Inbound'), key=lambda r: r['priority'])
        self.assertEqual((allow['access'], allow['protocol'], allow['sourceAddressPrefix'], allow['destinationPortRange']),
                         ('Allow', 'Tcp', OPERATOR_IP + '/32', '22'))
        self.assertEqual(deny['access'], 'Deny')
        for key in ('protocol', 'sourceAddressPrefix', 'sourcePortRange', 'destinationAddressPrefix', 'destinationPortRange'):
            self.assertEqual(deny[key], '*')

        key_data = 'ssh-ed25519 offline-snapshot'
        jump = snapshot('jump', vnetId=self.vnet_id, jumpSize='Standard_B2s', sshPublicKey=key_data)
        resources = {r['id']: r for r in jump['predictedResources']}
        vm, = [r for r in resources.values() if r['type'] == 'Microsoft.Compute/virtualMachines']
        self.assertEqual(jump['outputs']['jumpName'], vm['name'])
        profile = vm['properties']['osProfile']
        self.assertNotIn('adminPassword', profile)
        self.assertIs(profile['linuxConfiguration']['disablePasswordAuthentication'], True)
        self.assertEqual(profile['linuxConfiguration']['ssh']['publicKeys'],
                         [{'path': f"/home/{profile['adminUsername']}/.ssh/authorized_keys", 'keyData': key_data}])
        interface, = vm['properties']['networkProfile']['networkInterfaces']
        config, = resources[interface['id']]['properties']['ipConfigurations']
        self.assertEqual(vm['properties']['hardwareProfile']['vmSize'], 'Standard_B2s')
        ip, = [r for r in resources.values() if r['type'] == 'Microsoft.Network/publicIPAddresses']
        self.assertNotIn(ip['id'], self.resources)
        self.assertEqual(config['properties']['publicIPAddress']['id'], ip['id'])
        self.assertEqual(ip['sku']['name'], 'Standard')
        self.assertEqual(ip['properties']['publicIPAllocationMethod'], 'Static')
        self.assertEqual(ip['properties']['publicIPAddressVersion'], 'IPv4')
        self.assertEqual(config['properties']['subnet']['id'], self.vnet_id + '/subnets/snet-jump')
        schedule, = [r['properties'] for r in resources.values() if r['type'] == 'Microsoft.DevTestLab/schedules']
        self.assertEqual(schedule['targetResourceId'], vm['id'])
        self.assertEqual((schedule['status'], schedule['taskType']), ('Enabled', 'ComputeVmShutdownTask'))
        self.assertRegex(schedule['dailyRecurrence']['time'], r'^([01]\d|2[0-3])[0-5]\d$')

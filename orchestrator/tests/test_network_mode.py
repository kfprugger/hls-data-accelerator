from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from shared import network_mode as network


SUB = '11111111-1111-1111-1111-111111111111'
TENANT = '22222222-2222-2222-2222-222222222222'
SCOPE = '/subscriptions/' + SUB
ROOT = Path(__file__).resolve().parents[2]
DEFINITION = '/providers/Microsoft.Authorization/policyDefinitions/storage'
INITIATIVE = '/providers/Microsoft.Authorization/policySetDefinitions/landing-zone'
ALIAS = 'Microsoft.Storage/storageAccounts/publicNetworkAccess'
DENY = {'if': {'allOf': [{'field': 'type', 'equals': 'Microsoft.Storage/storageAccounts'},
                         {'field': ALIAS, 'notEquals': 'Disabled'}]}, 'then': {'effect': 'Deny'}}


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.assignment = {'scope': SCOPE, 'policyDefinitionId': DEFINITION}
        self.pages = [{'value': [{'properties': self.assignment}]}]
        self.rules = {DEFINITION: {'policyRule': DENY}}

    def get(self, url):
        path = url.removeprefix(network.ARM).split('?')[0]
        if path == SCOPE + '/providers/Microsoft.Authorization/policyAssignments':
            return self.pages.pop(0)
        return {'properties': self.rules[path]}

    def decide(self, mode='auto', cardio=False):
        groups = network.deployment_groups({'resource_group_name': 'rg-demo', 'fabric_workspace_name': 'demo',
                                            'deploy_cardiology': cardio})
        with patch.object(network, '_inventory', lambda sub, tenant, groups: network._restriction(sub, groups, self.get)):
            return network.resolve_network_mode(mode, SUB, TENANT, groups)

    def test_firewall_default_action_deny_modify_and_reverse_rules(self):
        for alias in ('Microsoft.Storage/storageAccounts/networkAcls.defaultAction',
                      'Microsoft.ContainerRegistry/registries/networkRuleSet.defaultAction'):
            for value in ('Deny', 'Allow'):
                for rule in (
                    {'if': {'field': alias, 'notEquals': value}, 'then': {'effect': 'Deny'}},
                    {'if': {'field': 'location', 'equals': 'eastus'}, 'then': {'effect': 'Modify',
                     'details': {'operations': [{'operation': 'addOrReplace', 'field': alias, 'value': value}]}}},
                ):
                    with self.subTest(rule=rule):
                        self.rules[DEFINITION] = {'policyRule': rule}
                        self.pages = [{'value': [{'properties': self.assignment}]}]
                        self.assertEqual(self.decide('public')['allowed'], value == 'Allow')

    def test_cardio_group_scope_and_base_only_exclusion(self):
        for binding in ({'scope': SCOPE + '/resourceGroups/rg-demo-cardio'},
                        {'notScopes': [SCOPE + '/resourceGroups/rg-demo']}):
            for cardio in (True, False):
                self.pages = [{'value': [{'properties': {**self.assignment, **binding}}]}]
                self.assertEqual(self.decide(cardio=cardio)['allowed'], not cardio)

    def test_public_allowed_only_with_complete_inventory(self):
        for mode in ('auto', 'public'):
            self.pages = [{'value': []}]
            result = self.decide(mode)
            self.assertTrue(result['allowed'])
            self.assertEqual(result['resolved'], 'public')
            for invalid in ({}, {'value': None}, {'value': [{}]}, {'value': [], 'nextLink': 'https://example.invalid/'}):
                self.pages = [invalid]
                self.assertFalse(self.decide(mode)['allowed'])

    def test_private_never_requires_credentials_or_silently_falls_back(self):
        with patch.object(network, '_inventory') as read:
            decision = network.resolve_network_mode('private', SUB, TENANT, ['rg-demo'])
            self.assertFalse(decision['allowed'])
            self.assertEqual(decision['resolved'], 'private')
            with self.assertRaises(ValueError):
                network.resolve_network_mode('unknown', SUB, TENANT, ['rg-demo'])
            read.assert_not_called()

    def test_inherited_deny_on_second_page_blocks_explicit_public(self):
        self.assignment['scope'] = '/providers/Microsoft.Management/managementGroups/root'
        self.pages.insert(0, {'value': [], 'nextLink': network.ARM + SCOPE + '/providers/Microsoft.Authorization/policyAssignments?next=2'})
        result = self.decide('public')
        self.assertFalse(result['allowed'])
        self.assertEqual(result['resolved'], 'private')
        self.assertIn(DEFINITION, result['reason'])

    def test_public_projected_resource_tag_excludes_only_matching_network_rules(self):
        field = "[concat('tags[', parameters('AllowedTagName'), ']')]"
        group = "[resourceGroup().tags[parameters('AllowedTagName')]]"
        for kind in ('Microsoft.Storage/storageAccounts', 'Microsoft.KeyVault/vaults'):
            for key, value, expression, allowed in (
                ('SecurityControl', 'Ignore', field, True),
                ('SecurityControl', 'Ignore', "tags['SecurityControl']", True),
                ('SecurityControl', 'Ignore', 'tags[SecurityControl]', True),
                ('SecurityControl', 'Audit', field, False),
                ('Owner', 'Ignore', field, False),
                ('SecurityControl', 'Ignore', "[concat('tags[other', parameters('AllowedTagName'), ']')]", False),
                ('SecurityControl', 'Ignore', None, False),
            ):
                with self.subTest(kind=kind, key=key, value=value, expression=expression):
                    exempt = [{'value': group, 'equals': "[parameters('AllowedTagValue')]"}]
                    if expression:
                        exempt.append({'field': expression, 'equals': "[parameters('AllowedTagValue')]"})
                    alias = kind + '/publicNetworkAccess'
                    rule = {'if': {'allOf': [{'field': 'type', 'equals': kind},
                                             {'field': alias, 'notEquals': 'Disabled'},
                                             {'not': {'anyOf': exempt}}]},
                            'then': {'effect': 'Modify', 'details': {'operations': [
                                {'operation': 'addOrReplace', 'field': alias, 'value': 'Disabled'}]}}}
                    self.assignment['policyDefinitionId'] = INITIATIVE
                    self.rules[INITIATIVE] = {'policyDefinitions': [
                        {'policyDefinitionId': DEFINITION, 'parameters': {'AllowedTagName': {'value': key},
                         'AllowedTagValue': {'value': "[parameters('expected')]"}}}]}
                    self.assignment['parameters'] = {'expected': {'value': value}}
                    self.rules[DEFINITION] = {'policyRule': rule}
                    self.pages = [{'value': [{'properties': self.assignment}]}]
                    self.assertEqual(self.decide('public', cardio=True)['allowed'], allowed)

    def test_tagged_resource_does_not_override_other_deny_or_untagged_resource(self):
        rule = {'if': {'allOf': [*DENY['if']['allOf'], {'field': 'tags[SecurityControl]', 'notEquals': 'Ignore'}]},
                'then': DENY['then']}
        self.rules[DEFINITION] = {'policyRule': rule}
        self.assertTrue(self.decide('public')['allowed'])
        other = DEFINITION + 'other'
        self.rules[other] = {'policyRule': DENY}
        self.pages = [{'value': [{'properties': self.assignment},
                                 {'properties': {**self.assignment, 'policyDefinitionId': other}}]}]
        self.assertIn(other, self.decide('public')['reason'])
        rule['if']['allOf'][0] = {'field': 'type', 'equals': 'Microsoft.App/containerApps'}
        rule['if']['allOf'][1] = {'field': 'Microsoft.App/containerApps/publicNetworkAccess', 'notEquals': 'Disabled'}
        self.pages = [{'value': [{'properties': self.assignment}]}]
        self.assertFalse(self.decide('public')['allowed'])

    def test_initiative_effect_binding_and_modify_with_tag_condition(self):
        self.assignment.update(policyDefinitionId=INITIATIVE, parameters={'enforcement': {'value': 'Modify'}})
        self.rules[INITIATIVE] = {'policyDefinitions': [
            {'policyDefinitionId': DEFINITION, 'parameters': {'effect': {'value': "[parameters('enforcement')]"}}}]}
        self.rules[DEFINITION] = {'parameters': {'effect': {'defaultValue': 'Audit'}}, 'policyRule': {
            'if': {'field': "tags['SecurityControl']", 'notEquals': 'Ignore'},
            'then': {'effect': "[parameters('effect')]", 'details': {'operations': [
                {'operation': 'addOrReplace', 'field': ALIAS, 'value': 'Disabled'}]}}}}
        self.assertEqual(self.decide()['resolved'], 'private')
        self.assignment['parameters']['enforcement']['value'] = 'Disabled'
        self.pages = [{'value': [{'properties': self.assignment}]}]
        self.assertTrue(self.decide()['allowed'])

    def test_initiative_reads_effective_member_version_and_bound_alias(self):
        self.assignment.update(policyDefinitionId=INITIATIVE, effectiveDefinitionVersion='1.0.0')
        self.rules[INITIATIVE + '/versions/1.0.0'] = {'policyDefinitions': [{
            'policyDefinitionId': DEFINITION, 'definitionVersion': '2.*.*',
            'effectiveDefinitionVersion': '2.1.0', 'parameters': {'alias': {'value': ALIAS}},
        }]}
        self.rules[DEFINITION] = {'policyRule': {**DENY, 'then': {'effect': 'Audit'}}}
        self.rules[DEFINITION + '/versions/2.1.0'] = {'policyRule': {
            'if': {'field': "[parameters('alias')]", 'equals': 'Enabled'}, 'then': {'effect': 'deny'}}}
        result = self.decide('public')
        self.assertIn(DEFINITION, result['reason'])
        self.assertFalse(result['allowed'])

    def test_initiative_uses_pinned_preview_without_falling_back_to_latest(self):
        self.assignment['policyDefinitionId'] = INITIATIVE
        child = {'policyDefinitionId': DEFINITION, 'definitionVersion': '3.*.*-preview',
                 'effectiveDefinitionVersion': '3.0.0-preview'}
        self.rules[INITIATIVE] = {'policyDefinitions': [child]}
        preview = DEFINITION + '/versions/3.0.0-preview'
        self.rules[preview] = {'policyRule': {**DENY, 'then': {'effect': 'Audit'}}}
        self.assertTrue(self.decide('public')['allowed'])
        self.rules[preview] = {'policyRule': DENY}
        self.pages = [{'value': [{'properties': self.assignment}]}]
        self.assertIn(DEFINITION, self.decide('public')['reason'])
        del child['effectiveDefinitionVersion']
        self.pages = [{'value': [{'properties': self.assignment}]}]
        self.assertFalse(self.decide('public')['allowed'])

    def test_unresolved_version_does_not_use_latest_definition(self):
        self.assignment['definitionVersion'] = '1.*.*'
        self.rules[DEFINITION] = {'policyRule': {**DENY, 'then': {'effect': 'Audit'}}}
        self.assertFalse(self.decide()['allowed'])

    def test_scopes_and_audit_do_not_force_private(self):
        self.pages = [{'value': [{'properties': {**self.assignment, **change}} for change in (
            {'scope': SCOPE + '/resourceGroups/other'}, {'notScopes': [SCOPE + '/resourceGroups/RG-DEMO']},
            {'enforcementMode': 'DoNotEnforce'}, {'policyDefinitionId': DEFINITION + 'audit'},
            {'policyDefinitionId': DEFINITION + 'unrelated'}, {'policyDefinitionId': DEFINITION + 'reverse'},
        )]}]
        self.rules[DEFINITION + 'audit'] = {'policyRule': {**DENY, 'then': {'effect': 'Audit'}}}
        self.rules[DEFINITION + 'unrelated'] = {'policyRule': {**DENY, 'if': {'allOf': [
            {'field': 'type', 'equals': 'Microsoft.Sql/servers'}, {'field': ALIAS, 'equals': 'Enabled'}]}}}
        self.rules[DEFINITION + 'reverse'] = {'policyRule': {**DENY, 'if': {'field': ALIAS, 'equals': 'Disabled'}}}
        self.assertTrue(self.decide()['allowed'])

    def test_denied_definition_timeout_and_wrong_tenant_block_without_leaking_errors(self):
        for error in (PermissionError('sensitive'), subprocess.TimeoutExpired('sensitive', 1)):
            with patch.object(network, '_inventory', side_effect=error):
                decision = network.resolve_network_mode('auto', SUB, TENANT, ['rg-demo'])
                self.assertFalse(decision['allowed'])
                self.assertNotIn('sensitive', decision['reason'])
        with patch.object(network, 'AzureCliTokens') as tokens, patch.object(network.requests, 'get') as get:
            tokens.return_value.tenant_id = SUB
            self.assertFalse(network.resolve_network_mode('public', SUB, TENANT, ['rg-demo'])['allowed'])
            get.assert_not_called()
        self.rules.clear()
        self.assertFalse(self.decide()['allowed'])


@unittest.skipUnless(shutil.which('pwsh'), 'PowerShell required')
class DirectDeploymentTests(unittest.TestCase):
    def test_private_stops_before_writes_in_direct_scripts_and_preflight(self):
        # Explicit private must stop without even selecting an Azure CLI account.
        for script, args in [('Deploy-All.ps1', '-ExpectedTenantId ' + TENANT + ' -FabricWorkspaceName demo -Location eastus'),
                             ('phase-1/deploy-fhir.ps1', '-InfraOnly'), ('Preflight-Check.ps1', '-SkipImaging')]:
            with self.subTest(script=script):
                code = 'function az { throw "unexpected cloud command: $args" }; '
                result = subprocess.run(['pwsh', '-NoProfile', '-NonInteractive', '-Command',
                    code + f'& ./{script} -NetworkMode private -ExpectedSubscriptionId {SUB} {args}'],
                    cwd=ROOT, capture_output=True, text=True, timeout=20)
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0, output)
                self.assertNotIn('unexpected cloud command', output)
                if script == 'Preflight-Check.ps1':
                    payload = json.loads(result.stdout[result.stdout.index('{\n'):])
                    self.assertFalse(payload['network_mode']['allowed'])
                    self.assertFalse(payload['passed'])
                else:
                    self.assertIn('private -> private', output)

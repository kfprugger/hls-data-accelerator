from __future__ import annotations

import base64
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch

from activities import deploy_hds_source as hds
from activities import private_reporting as reporting
from shared.onelake_client import OneLakeClient

DATA = 'ab000000-0000-0000-0000-000000000001'
REPORTS = 'bc000000-0000-0000-0000-000000000002'
GATEWAY = 'cd000000-0000-0000-0000-000000000003'
SQL = 'de000000-0000-0000-0000-000000000004'
CONNECTION = 'ef000000-0000-0000-0000-000000000005'
MODEL = 'fa000000-0000-0000-0000-000000000006'
REPORT = 'aa000000-0000-0000-0000-000000000007'
SERVER = 'tenant-workspace.zab.datawarehouse.fabric.microsoft.com'
DETAILS = {'type': 'SQL', 'path': f'{SERVER};{SQL}'}
VNET = {'id': CONNECTION, 'gatewayId': GATEWAY, 'connectivityType': 'VirtualNetworkGateway',
        'credentialDetails': {'credentialType': 'OAuth2', 'connectionEncryption': 'Encrypted'},
        'connectionDetails': DETAILS}
ENV = {'HLS_PRIVATE_DEPLOYMENT': '1', 'HLS_PRIVATE_WORKSPACE_ID': DATA,
       'HLS_REPORTING_WORKSPACE_ID': REPORTS, 'HLS_REPORTING_GATEWAY_ID': GATEWAY,
       'HLS_PRIVATE_FABRIC_PE_IPS': '10.1.0.15,10.1.0.17'}


def parts(definition):
    return {p['path']: base64.b64decode(p['payload']) for p in definition['parts']}


@patch.dict(os.environ, ENV)
class PrivateReportingTests(unittest.TestCase):
    def setUp(self):
        self.dns = self.enterContext(patch('shared.onelake_client.socket.getaddrinfo',
                                           return_value=[(2, 1, 6, '', ('10.1.0.17', 0))]))

    def test_refuses_mixed_dns_answers_before_data_transfer_or_gateway_setup(self):
        self.dns.return_value.append((2, 1, 6, '', ('203.0.113.100', 0)))
        with self.assertRaisesRegex(RuntimeError, 'private endpoint'):
            OneLakeClient(object())
        fabric = Mock()
        fabric.find_item.return_value = {'id': SQL}
        fabric.call.return_value = {'properties': {'sqlEndpointProperties': {'id': SQL, 'connectionString': SERVER}}}
        with self.assertRaisesRegex(RuntimeError, 'private endpoint'):
            reporting.PrivateReporting.from_env().publish(fabric, reporting.project('quality'))
        fabric.request_raw.assert_not_called()
        fabric.create_item.assert_not_called()

    def test_public_by_default_private_rejects_mismatched_target(self):
        os.environ.pop('HLS_PRIVATE_DEPLOYMENT')
        self.assertEqual(OneLakeClient(object())._base_path('data', 'gold'),
                         'https://onelake.dfs.fabric.microsoft.com/data/gold.Lakehouse')
        with self.assertRaises(ValueError):
            reporting.PrivateReporting.from_env()
        os.environ['HLS_PRIVATE_DEPLOYMENT'] = '1'
        with self.assertRaises(ValueError):
            reporting.PrivateReporting.from_env(REPORTS)
        for key, value in [('HLS_REPORTING_WORKSPACE_ID', DATA), ('HLS_REPORTING_GATEWAY_ID', ''),
                           ('HLS_PRIVATE_WORKSPACE_ID', ''), ('HLS_PRIVATE_DEPLOYMENT', 'yes')]:
            with self.subTest(key=key), patch.dict(os.environ, {key: value}), self.assertRaises(ValueError):
                reporting.PrivateReporting.from_env()

    def test_private_upload_uses_workspace_scoped_address_and_ids(self):
        uploader = OneLakeClient(object())
        with self.assertRaises(ValueError):
            uploader._base_path(REPORTS, SQL)
        with (patch('shared.onelake_client.shutil.which', return_value='azcopy'),
              patch('shared.onelake_client.subprocess.run') as run, tempfile.TemporaryDirectory() as root):
            run.return_value.returncode = 0
            hds._upload_source_payload(uploader, 'display-name', Path(root), SQL)
            self.assertEqual(run.call_args.args[0][3],
                             f"https://{DATA.replace('-', '')}.zab.dfs.fabric.microsoft.com/{DATA}/{SQL}/Files/hds-build-artifacts")

    def test_canonical_models_use_only_zoned_sql_with_preserved_queries(self):
        for name, count, table in [('omop', 11, 'person'), ('quality', 23, 'agg_quality_summary'), ('cma', 18, 'cost')]:
            with self.subTest(project=name):
                source = reporting.project(name)
                definition = parts(reporting.direct_query_definition(source.model_dir, SERVER, SQL))
                text = '\n'.join(data.decode() for path, data in definition.items() if path.endswith('.tmdl'))
                self.assertEqual(text.count('mode: directQuery'), count)
                self.assertNotIn('directLake', text)
                self.assertNotIn('expressionSource:', text)
                self.assertIn(f'Item="{table}"', text)
                if name == 'quality':
                    self.assertIn("measure 'Quality Rate'", text)
                self.assertIn(f'Sql.Database("{SERVER}", "{SQL}")', text)
                self.assertNotIn('__SQL_ENDPOINT__', text)
                self.assertNotIn('nkhahdl5to4ezo6p5bg76flepa-', text)
                report = parts(reporting.report_definition(source.report_dir, MODEL))
                self.assertIn('report.json' if name == 'cma' else 'definition/report.json', report)
                self.assertEqual(json.loads(report['definition.pbir'])['datasetReference'],
                                 {'byConnection': {'connectionString': f'semanticmodelid={MODEL}'}})

    def test_private_quality_notebook_uses_runner_lakehouses_only_in_its_workspace(self):
        notebook = (reporting.ROOT / 'phase-5/materialize_claims_quality.py').read_text()
        config = {'workspace_id': DATA, 'silver_id': SQL, 'gold_id': MODEL}
        code = compile(notebook.replace('PRIVATE_CONFIG = None', f'PRIVATE_CONFIG = {config!r}'), 'quality', 'exec')
        utils = MagicMock()
        utils.fabric.resolve_workspace_id.return_value = DATA
        utils.runtime.context = {'currentWorkspaceId': DATA}
        utils.conf.get.return_value = 'https://runtime.dfs.fabric.microsoft.com'
        spark = MagicMock()
        class BeforeSpark(Exception):
            pass
        spark.SparkSession.builder.getOrCreate.side_effect = BeforeSpark()
        modules = {'pyspark': MagicMock(), 'pyspark.sql': spark, 'pyspark.sql.types': MagicMock(),
                   'pyspark.sql.readwriter': MagicMock(), 'notebookutils': utils}
        with patch.dict(sys.modules, modules), patch('requests.get') as get, redirect_stdout(io.StringIO()):
            namespace = {}
            with self.assertRaises(BeforeSpark):
                exec(code, namespace)
            for layer, item in [('SILVER', SQL), ('GOLD', MODEL)]:
                self.assertEqual(namespace[layer + '_BASE'], f'abfss://{DATA}@runtime.dfs.fabric.microsoft.com/{item}/Tables')
            utils.runtime.context = {'currentWorkspaceId': REPORTS}
            with self.assertRaisesRegex(ValueError, 'private workspace'):
                exec(code, {})
            get.assert_not_called()
            utils.credentials.getToken.assert_not_called()

    def test_imaging_uses_physical_table_and_rejects_unknown_source(self):
        with tempfile.TemporaryDirectory() as root:
            directory = reporting.project('imaging', Path(root)).model_dir
            tables = directory / 'definition/tables'
            tables.mkdir(parents=True)
            (directory / 'definition.pbism').write_text('{}')
            (tables.parent / 'expressions.tmdl').write_text('expression ReportingSource =\n\tSql.Database("old", "db")')
            (tables / 'ModalityLookup.tmdl').write_text('table ModalityLookup\n\tpartition ModalityLookup = calculated\n\t\tsource = DATATABLE("Code", STRING, {{"CT"}})')
            file = tables / 'Patient.tmdl'
            text = ('table Patient\n\tpartition Patient = entity\n\t\tmode: directLake\n\t\tsource\n'
                    '\t\t\tentityName: PatientReporting\n\t\t\tschemaName: dbo\n\t\t\texpressionSource: ReportingSource\n')
            file.write_text(text)
            converted = parts(reporting.direct_query_definition(directory, SERVER, SQL))
            self.assertIn(b'ReportingSource{[Schema="dbo",Item="PatientReporting"]}[Data]', converted['definition/tables/Patient.tmdl'])
            self.assertIn(b'DATATABLE(', converted['definition/tables/ModalityLookup.tmdl'])
            file.write_text(text.replace('ReportingSource', 'UnknownSource'))
            with self.assertRaises(ValueError):
                reporting.direct_query_definition(directory, SERVER, SQL)

    def test_hds_source_stage_publishes_both_models_without_data_workspace_writes(self):
        fabric = Mock()
        def find(workspace, name, kind):
            if kind == 'Lakehouse':
                self.assertEqual(workspace, DATA)
                return {'id': SQL}
            self.assertEqual(workspace, REPORTS)
            return {'id': MODEL if kind == 'SemanticModel' else REPORT}
        fabric.find_item.side_effect = find
        fabric.request_raw.return_value.status_code = 200
        fabric.request_raw.return_value.json.return_value = {'status': 'Online'}
        def call(method, url, body=None):
            if url == f'/workspaces/{DATA}/lakehouses/{SQL}':
                return {'properties': {'sqlEndpointProperties': {'id': SQL, 'connectionString': SERVER.replace('.zab', '')}}}
            if url == '/connections':
                return {'value': [{**VNET, 'connectivityType': 'ShareableCloud'}], 'continuationToken': '%2Fx'}
            if url == '/connections?continuationToken=%2Fx':
                return {'value': [VNET]}
            if url == f'/workspaces/{REPORTS}/items/{MODEL}/connections':
                return {'value': [VNET]}
            self.assertEqual((method, url), ('POST', f'/workspaces/{REPORTS}/semanticModels/{MODEL}/bindConnection'))
            self.assertEqual(body['connectionBinding'], {'id': CONNECTION, 'connectivityType': 'VirtualNetworkGateway', 'connectionDetails': DETAILS})
        fabric.call.side_effect = call
        result = hds._run_deployment_stage(fabric, DATA, {}, 'powerbi_deployer', hds.HDS_ROOT)
        self.assertEqual(len(result['reports']), 2)
        tables = set()
        for write in fabric.update_item_definition.call_args_list:
            workspace, item, body = write.args
            self.assertEqual(workspace, REPORTS)
            files = parts(body['definition'])
            if item == MODEL:
                for table in json.loads(files['model.bim'])['model']['tables']:
                    tables.add(table['name'])
                    self.assertIn(f'Sql.Database("{SERVER}", "{SQL}")', '\n'.join(table['partitions'][0]['source']['expression']))
            else:
                self.assertIn(MODEL.encode(), files['definition.pbir'])
                self.assertTrue(any(path.startswith('StaticResources/SharedResources/BaseThemes/') for path in files))
        self.assertIn('AppointmentDim', tables)
        self.assertIn('cost', tables)

    def test_misplaced_artifacts_cannot_pass_private_contract(self):
        fabric = Mock()
        expected = hds.expected_source_contract(hds.HDS_ROOT)
        inventory = [{'type': kind, 'displayName': name} for kind, names in expected.items() for name in names]
        inventory.append({'type': 'Environment', 'displayName': hds.ENVIRONMENT_NAME, 'id': 'env'})
        fabric.list_items.side_effect = [inventory, []]
        with self.assertRaisesRegex(RuntimeError, 'SemanticModel'):
            hds.validate_source_contract(fabric, DATA, hds.HDS_ROOT, {'status': 'Completed'})

    def test_reject_wrong_gateway_cloud_key_and_stale_readback(self):
        target = reporting.PrivateReporting.from_env()
        fabric = Mock()
        fabric.call.return_value = {'value': [{**VNET, 'gatewayId': MODEL}, {**VNET, 'connectivityType': 'ShareableCloud'},
                                               {**VNET, 'credentialDetails': {'credentialType': 'Key', 'connectionEncryption': 'Encrypted'}}]}
        with (patch.object(reporting.time, 'monotonic', side_effect=[0, 0, 2699, 2700]),
              patch.object(reporting.time, 'sleep') as sleep, redirect_stdout(io.StringIO()) as out,
              self.assertRaises(TimeoutError)):
            target._gateway_connections(fabric, {DETAILS['path']})
        sleep.assert_called_once_with(1)
        self.assertTrue(out.getvalue().startswith('HLS_GATEWAY_SETUP:'))
        self.assertIn(SERVER, out.getvalue())
        self.assertIn(SQL, out.getvalue())
        fabric.request_raw.assert_not_called()
        fabric.call.side_effect = [{'value': [VNET]}, None, {'value': [{**VNET, 'id': MODEL}]}]
        with self.assertRaisesRegex(RuntimeError, 'did not confirm'):
            target.bind(fabric, MODEL, DETAILS, CONNECTION)
        fabric.call.side_effect = [{'value': [VNET, {**VNET, 'connectivityType': 'Automatic'}]}]
        with self.assertRaisesRegex(RuntimeError, 'exactly'):
            target.bind(fabric, MODEL, DETAILS, CONNECTION)

    def test_offline_connection_fails_before_publication(self):
        target = reporting.PrivateReporting.from_env()
        fabric = Mock()
        fabric.call.side_effect = [{'value': [VNET]}, {'status': 'Offline'}]
        fabric.request_raw.return_value.status_code = 202
        fabric.request_raw.return_value.headers = {'x-ms-operation-id': MODEL}
        with self.assertRaisesRegex(RuntimeError, 'not online'):
            target._gateway_connections(fabric, {DETAILS['path']})
        fabric.create_item.assert_not_called()

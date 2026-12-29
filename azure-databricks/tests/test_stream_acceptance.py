"""Exercise the deployment scripts and validator without a Databricks workspace."""

import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml


ROOT = Path(__file__).resolve().parents[1] / "implementation"
RESOURCES = ROOT / "bundle/resources"
SPEC = importlib.util.spec_from_file_location("validate", ROOT / "scripts/07-validate-deployment.py")
validate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(validate)


class DeploymentTests(unittest.TestCase):
    def deploy(self, existing=False, failure=""):
        # Step 05 clears the local bundle cache, so run both scripts in a disposable tree.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bundle").mkdir()
            (root / "scripts").mkdir()
            calls = root / "calls"
            env = dict(PATH=os.environ["PATH"], ENVIRONMENT="dev", WAREHOUSE_ID="warehouse",
                       HLS_NONINTERACTIVE="1", EVENTHUB_NAMESPACE="hub", CALLS=str(calls),
                       EXISTING="1" if existing else "0", FAILURE=failure)
            for script in ("05-deploy-bundle.sh", "06-run-and-gate.sh"):
                path = shutil.copy(ROOT / "scripts" / script, root / "scripts")
                result = subprocess.run(["bash", "-c", r'''
                    sleep() { echo wait >> "$CALLS"; }
                    databricks() {
                        case "$1 $2" in
                            'bundle validate'|'bundle plan') return 0 ;;
                            'bundle summary') echo '{}' ;;
                            'jobs list')
                                if [[ $EXISTING == 1 ]]; then
                                    echo '[{"job_id":42,"settings":{"name":"[dev user] hls-stream-to-gold"}}]'
                                else echo '[]'; fi ;;
                            'api get')
                                if [[ $3 == */jobs/get\?* ]]; then
                                    echo '{"job_id":42,"settings":{"schedule":{"pause_status":"UNPAUSED","timezone_id":"UTC"}}}'
                                else echo '{"runs":[]}'; fi ;;
                            'pipelines list-pipelines') echo '[]' ;;
                            'api post') echo "$5" >> "$CALLS" ;;
                            'bundle deploy') echo "$*" >> "$CALLS" ;;
                            'bundle run')
                                echo "${!#}" >> "$CALLS"
                                if [[ ${!#} == hls_stream_freshness_gate && -n $FAILURE ]] && ! grep -q '^wait$' "$CALLS"; then
                                    echo "$FAILURE" >&2; return 1
                                fi ;;
                            *) echo "unexpected: $*" >&2; return 1 ;;
                        esac
                    }
                    source "$1"
                ''', "bash", path], env=env, text=True, capture_output=True, timeout=10)
                if result.returncode:
                    break
            events = calls.read_text().splitlines()
            self.assertNotIn("UNPAUSED", "\n".join(events))
            return result, ["deploy" if e.startswith("bundle deploy ") else e for e in events]

    def test_first_deploy_runs_gates_then_creates_genie_without_enabling_schedule(self):
        result, events = self.deploy()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(events, ["deploy", "hls_batch_medallion", "hls_stream_freshness_gate", "deploy"])

    def test_redeploy_pauses_existing_timer_before_deploy_and_checkpoint_retry(self):
        result, events = self.deploy(existing=True, failure="telemetry: no Bronze events ingested")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(events[0]), {"job_id": 42, "new_settings": {
            "schedule": {"pause_status": "PAUSED", "timezone_id": "UTC"}}})
        self.assertEqual(events[1:], ["deploy", "hls_batch_medallion", "hls_stream_freshness_gate",
                                      "wait", "hls_stream_freshness_gate", "deploy"])

    def test_failed_gate_blocks_genie_deploy(self):
        result, events = self.deploy(failure="claims: deduplication failed")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(events, ["deploy", "hls_batch_medallion", "hls_stream_freshness_gate"])


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.job = yaml.safe_load((RESOURCES / "jobs.yml").read_text())["resources"]["jobs"]["hls_stream_freshness_gate"]
        self.alert = yaml.safe_load((RESOURCES / "sql.yml").read_text())["resources"]["alerts"]["hls_clinical_alert"]
        self.active = []
        self.age = 15

    def cli(self, service, action, *args):
        if service == "jobs":
            return {"list": [{"job_id": 42, "settings": self.job}], "get": {"settings": self.job},
                    "list-runs": self.active}[action]
        if service == "pipelines":
            return [{"name": p["name"], "state": "IDLE"} for p in
                    yaml.safe_load((RESOURCES / "pipelines.yml").read_text())["resources"]["pipelines"].values()]
        if service == "alerts-v2":
            return [self.alert]
        if service == "api" and args[0].endswith("/published"):
            return {"revision_create_time": 1}
        if service == "api":
            return {"dashboards": [{"display_name": d["display_name"], "dashboard_id": key} for key, d in
                    yaml.safe_load((RESOURCES / "dashboards.yml").read_text())["resources"]["dashboards"].items()]}
        raise AssertionError(service)

    def sql(self, statement, warehouse):
        if "external_locations" in statement:
            return [["hls_dev_fhir_export", "true"], ["hls_dev_dicom_output", "true"]]
        if "LEFT ANTI JOIN" in statement:
            return [["0"]]
        if "ingested_at" in statement:
            return [["2", str(self.age)]]
        if "DISTINCT event_key" in statement:
            return [["2", "2"]]
        return [["1"]]

    def check(self, *failures):
        argv = ["validate", "--namespace", "dev", "--warehouse-id", "warehouse", "--json"]
        with patch.object(validate, "cli", self.cli), patch.object(validate, "sql", self.sql), \
                patch.object(sys, "argv", argv), patch("sys.stdout", new_callable=io.StringIO) as output:
            status = validate.main()
        checks = json.loads(output.getvalue())["checks"]
        self.assertEqual([c["name"] for c in checks if c["status"] == "fail"], list(failures), checks)
        self.assertEqual(status, int(bool(failures)))

    def test_bundle_accepts_fresh_ingestion_with_both_schedules_paused(self):
        self.assertEqual(self.alert["schedule"]["pause_status"], "PAUSED")
        self.assertEqual(self.job["schedule"]["pause_status"], "PAUSED")
        self.check()

    def test_paused_job_still_requires_fresh_ingestion(self):
        self.age = 16
        self.check("stream_telemetry", "stream_claims")

    def test_wrong_or_missing_schedule_and_unsafe_backpressure_fail(self):
        for settings in ({"schedule": {"pause_status": "UNPAUSED"}}, {"schedule": {}},
                         {"queue": {"enabled": True}}, {"max_concurrent_runs": 2}):
            with self.subTest(settings=settings), patch.dict(self.job, settings):
                self.check("stream_job_backpressure")
        self.active = [{"run_id": 1, "state": {"life_cycle_state": "QUEUED"}}]
        self.check("stream_job_backpressure")

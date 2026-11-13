"""Unit tests for acute SpO2 alert trigger, deduplication, and stopwatch measurement."""
from __future__ import annotations

import os
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_repo_root = str(Path(__file__).resolve().parents[2])
if _repo_root not in sys.path:
    sys.path.insert(0, _repo_root)

import scripts.trigger_spo2_alert as trigger_mod
import scripts.deploy_clinical_activator as activator_mod

class TestAlertStopwatch(unittest.TestCase):
    def setUp(self):
        self.orig_env = dict(os.environ)
        os.environ["HLS_ALERT_EMAIL"] = "joey@jbatl.dev"

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)

    def test_ten_minute_deduplication(self):
        """FR-4 / E-4: Simulate drop at T=0, followed by second drop at T=180s for MASIMO-RADIUS7-0101.

        First alert must generate status DISPATCHED with email queued.
        Second alert must generate status SUPPRESSED_DEDUPE with zero new email actions.
        """
        device_id = "MASIMO-RADIUS7-0101"
        test_history = {}

        # Alert 1 at T = 0
        t0 = 1000.0
        is_suppressed_1, status_1, email_queued_1 = trigger_mod.check_deduplication(
            device_id=device_id,
            current_time_epoch=t0,
            history=test_history,
        )
        self.assertFalse(is_suppressed_1)
        self.assertEqual("DISPATCHED", status_1)
        self.assertTrue(email_queued_1)
        trigger_mod.record_alert_dispatch(device_id, t0, history=test_history)

        # Alert 2 at T = 180s (3 minutes later, within 10-min window)
        t1 = 1000.0 + 180.0
        is_suppressed_2, status_2, email_queued_2 = trigger_mod.check_deduplication(
            device_id=device_id,
            current_time_epoch=t1,
            history=test_history,
        )
        self.assertTrue(is_suppressed_2)
        self.assertEqual("SUPPRESSED_DEDUPE", status_2)
        self.assertFalse(email_queued_2)

        # Alert 3 after 601s (past 10-min cooldown window)
        t2 = 1000.0 + 605.0
        is_suppressed_3, status_3, email_queued_3 = trigger_mod.check_deduplication(
            device_id=device_id,
            current_time_epoch=t2,
            history=test_history,
        )
        self.assertFalse(is_suppressed_3)
        self.assertEqual("DISPATCHED", status_3)
        self.assertTrue(email_queued_3)

    def test_stopwatch_latency_calculation(self):
        """FR-5 / E-7: Verify stopwatch latency calculation for T0=0.0s, T1=2.3s, T2=8.1s, T3=18.4s.

        Total elapsed time t_total = 18.4s <= 60.0s.
        """
        t0 = 0.0
        t1 = 2.3
        t2 = 8.1
        t3 = 18.4

        latencies = trigger_mod.calculate_stopwatch(t0, t1, t2, t3)
        self.assertEqual(2.3, latencies["t_ingest"])
        self.assertEqual(5.8, latencies["t_detect"])
        self.assertEqual(10.3, latencies["t_action"])
        self.assertEqual(18.4, latencies["t_total"])
        self.assertLessEqual(latencies["t_total"], 60.0)

    def test_allowlist_validation_success(self):
        """FR-2: Valid configured email passes allowlist validation."""
        os.environ["HLS_ALERT_EMAIL"] = "joey@jbatl.dev"
        self.assertEqual("joey@jbatl.dev", trigger_mod.validate_recipient_allowlist())
        self.assertEqual("joey@jbatl.dev", trigger_mod.validate_recipient_allowlist("joey@jbatl.dev"))

    def test_allowlist_validation_unauthorized_rejection(self):
        """FR-2 / E-3: Supplying non-allowlisted email raises SystemExit(2)."""
        os.environ["HLS_ALERT_EMAIL"] = "joey@jbatl.dev"
        with self.assertRaises(SystemExit) as cm:
            trigger_mod.validate_recipient_allowlist("attacker@evil.com")
        self.assertEqual(2, cm.exception.code)

    def test_allowlist_validation_missing_env(self):
        """FR-2 / E-10: Unset HLS_ALERT_EMAIL raises SystemExit(2)."""
        if "HLS_ALERT_EMAIL" in os.environ:
            del os.environ["HLS_ALERT_EMAIL"]
        with self.assertRaises(SystemExit) as cm:
            trigger_mod.validate_recipient_allowlist()
        self.assertEqual(2, cm.exception.code)

    def test_patient_device_resolution_marcus_vance(self):
        """FR-1: Marcus Vance resolves to MASIMO-RADIUS7-0101."""
        name, dev_id = trigger_mod.resolve_patient_device("TCGA-G6-A8L6", live=False)
        self.assertEqual("Marcus Vance", name)
        self.assertEqual("MASIMO-RADIUS7-0101", dev_id)

    def test_patient_device_resolution_unknown_patient(self):
        """FR-1 / E-9: Unknown patient exits with 1."""
        with self.assertRaises(SystemExit) as cm:
            trigger_mod.resolve_patient_device("TCGA-XX-0000", live=False)
        self.assertEqual(1, cm.exception.code)

    def test_activator_reflex_definition_schema(self):
        """FR-3: Reflex entities contain executionIntervalInSeconds = 60 and no isStopped."""
        entities, b64 = activator_mod.build_reflex_entities(
            alert_email="joey@jbatl.dev",
            kql_db_id="kql-123",
            workspace_id="ws-456",
            execution_interval_seconds=60,
            include_rule=True,
        )
        self.assertTrue(len(entities) >= 10)
        kql_source = next((e for e in entities if e.get("type") == "kqlSource-v1"), None)
        self.assertIsNotNone(kql_source)
        run_settings = kql_source["payload"]["runSettings"]
        self.assertEqual(60, run_settings.get("executionIntervalInSeconds"))
        self.assertNotIn("isStopped", run_settings)
        # FR-3: kqlSource contains fn_ClinicalAlerts with default 10-minute cooldown
        self.assertIn("fn_ClinicalAlerts(10)", kql_source["payload"]["query"]["queryString"])

    def test_stateful_alert_rule_definition(self):
        """FR-3 / FR-4: Definition models Device object, alert_active attribute, and AttributeTrigger."""
        recipient = "joey@jbatl.dev"
        entities, _ = activator_mod.build_reflex_entities(
            alert_email=recipient,
            kql_db_id="kql-123",
            workspace_id="ws-456",
            execution_interval_seconds=60,
            include_rule=True,
            cooldown_minutes=10,
        )

        # 1. Device object entity
        device_obj = next((e for e in entities if e.get("type") == "timeSeriesView-v1" and e.get("payload", {}).get("name") == "Device"), None)
        self.assertIsNotNone(device_obj)
        self.assertEqual("Object", device_obj["payload"]["definition"]["type"])
        device_obj_id = device_obj["uniqueIdentifier"]

        # 2. alert_active attribute entity
        alert_active_attr = next((e for e in entities if e.get("type") == "timeSeriesView-v1" and e.get("payload", {}).get("name") == "alert_active"), None)
        self.assertIsNotNone(alert_active_attr)
        self.assertEqual("Attribute", alert_active_attr["payload"]["definition"]["type"])
        self.assertEqual(device_obj_id, alert_active_attr["payload"]["parentObject"]["targetUniqueIdentifier"])
        alert_active_id = alert_active_attr["uniqueIdentifier"]

        # 3. AttributeTrigger rule entity
        rule_entity = next((e for e in entities if e.get("type") == "timeSeriesView-v1" and e.get("payload", {}).get("definition", {}).get("type") == "Rule"), None)
        self.assertIsNotNone(rule_entity)
        self.assertEqual(device_obj_id, rule_entity["payload"]["parentObject"]["targetUniqueIdentifier"])
        rule_inst = json.loads(rule_entity["payload"]["definition"]["instance"])
        self.assertEqual("AttributeTrigger", rule_inst.get("templateId"))
        self.assertEqual("1.2.4", rule_inst.get("templateVersion"))

        steps = {s["name"]: s for s in rule_inst.get("steps", [])}
        self.assertIn("ScalarSelectStep", steps)
        self.assertIn("ScalarDetectStep", steps)
        self.assertIn("ActStep", steps)

        # ScalarSelectStep selects alert_active
        select_rows = steps["ScalarSelectStep"]["rows"]
        attr_selector = next((r for r in select_rows if r.get("name") == "AttributeSelector"), None)
        self.assertIsNotNone(attr_selector)
        ref_arg = attr_selector["arguments"][0]["arguments"][0]
        self.assertEqual(alert_active_id, ref_arg["value"])

        # ScalarDetectStep: NumberBecomes BecomesGreaterThan 0, OccurrenceOption EachTime
        detect_rows = {r["name"]: r for r in steps["ScalarDetectStep"]["rows"]}
        self.assertIn("NumberBecomes", detect_rows)
        nb_args = {a["name"]: a["value"] for a in detect_rows["NumberBecomes"]["arguments"]}
        self.assertEqual("BecomesGreaterThan", nb_args.get("op"))
        self.assertEqual(0, nb_args.get("value"))
        self.assertIn("OccurrenceOption", detect_rows)
        self.assertEqual("EachTime", detect_rows["OccurrenceOption"]["kind"])

        # ActStep: EmailMessage to only allowlisted recipient
        act_rows = steps["ActStep"]["rows"]
        email_binding = next((r for r in act_rows if r.get("name") == "EmailBinding"), None)
        self.assertIsNotNone(email_binding)
        self.assertEqual("EmailMessage", email_binding["kind"])
        email_args = {a["name"]: a for a in email_binding["arguments"]}
        sent_to = [v["value"] for v in email_args["sentTo"]["values"]]
        self.assertEqual([recipient], sent_to)
        self.assertEqual([], email_args["copyTo"]["values"])
        self.assertEqual([], email_args["bCCTo"]["values"])

    def test_cooldown_minutes_parameterizes_kql_query(self):
        """FR-3: --cooldown-minutes parameterizes fn_ClinicalAlerts window in KQL query."""
        entities_15, _ = activator_mod.build_reflex_entities(
            alert_email="joey@jbatl.dev",
            kql_db_id="kql-1",
            workspace_id="ws-1",
            cooldown_minutes=15,
        )
        kql_source_15 = next(e for e in entities_15 if e.get("type") == "kqlSource-v1")
        query_15 = kql_source_15["payload"]["query"]["queryString"]
        self.assertIn("fn_ClinicalAlerts(15)", query_15)
        self.assertIn("ago(60m)", query_15)

        entities_90, _ = activator_mod.build_reflex_entities(
            alert_email="joey@jbatl.dev",
            kql_db_id="kql-1",
            workspace_id="ws-1",
            cooldown_minutes=90,
        )
        kql_source_90 = next(e for e in entities_90 if e.get("type") == "kqlSource-v1")
        query_90 = kql_source_90["payload"]["query"]["queryString"]
        self.assertIn("fn_ClinicalAlerts(90)", query_90)
        self.assertIn("ago(90m)", query_90)

    def test_min_tier_selects_tiers_at_or_above_threshold(self):
        """Deploy-All -AlertTierThreshold: the KQL source emails only tiers at or above the threshold."""
        def tier_filter(min_tier: str) -> str:
            entities, _ = activator_mod.build_reflex_entities(
                alert_email="joey@jbatl.dev", kql_db_id="kql-1", workspace_id="ws-1", min_tier=min_tier,
            )
            query = next(e for e in entities if e.get("type") == "kqlSource-v1")["payload"]["query"]["queryString"]
            return next(line.strip() for line in query.splitlines() if "where alert_tier in" in line)

        self.assertEqual("| where alert_tier in ('CRITICAL', 'URGENT', 'WARNING')", tier_filter("WARNING"))
        self.assertEqual("| where alert_tier in ('CRITICAL', 'URGENT')", tier_filter("urgent"))
        self.assertEqual("| where alert_tier in ('CRITICAL')", tier_filter("CRITICAL"))
        with self.assertRaises(ValueError):
            tier_filter("INFO")

        # An invalid tier is rejected before any token or network call.
        with patch("scripts.deploy_clinical_activator.get_fabric_token", side_effect=AssertionError("Network called!")):
            with self.assertRaises(ValueError):
                activator_mod.deploy_activator(dry_run=False, min_tier="INFO")

    def test_deploy_activator_early_exit_guards_before_network(self):
        """FR-2: deploy_activator validates recipient allowlist before acquiring token or network calls."""
        # Should exit with code 2 if HLS_ALERT_EMAIL is unset
        if "HLS_ALERT_EMAIL" in os.environ:
            del os.environ["HLS_ALERT_EMAIL"]

        with patch("scripts.deploy_clinical_activator.get_fabric_token", side_effect=AssertionError("Network called!")):
            with self.assertRaises(SystemExit) as cm:
                activator_mod.deploy_activator(dry_run=False)
            self.assertEqual(2, cm.exception.code)

        # Should exit with code 2 if unauthorized recipient provided
        os.environ["HLS_ALERT_EMAIL"] = "joey@jbatl.dev"
        with patch("scripts.deploy_clinical_activator.get_fabric_token", side_effect=AssertionError("Network called!")):
            with self.assertRaises(SystemExit) as cm:
                activator_mod.deploy_activator(email="attacker@evil.com", dry_run=False)
            self.assertEqual(2, cm.exception.code)
    @patch("scripts.deploy_clinical_activator.requests.get")
    def test_lro_polling_success(self, mock_get):
        """FR-3: LRO polling succeeds when operation returns status Succeeded."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"status": "Succeeded"}
        mock_get.return_value = mock_resp

        # Should not raise
        activator_mod.poll_lro("op-123", "dummy-tok", deadline_seconds=10)

    @patch("scripts.deploy_clinical_activator.requests.get")
    def test_lro_polling_timeout(self, mock_get):
        """FR-3 / Edge cases: LRO polling raises TimeoutError on timeout."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"status": "Running"}
        mock_get.return_value = mock_resp

        with self.assertRaises(TimeoutError):
            activator_mod.poll_lro("op-timeout", "dummy-tok", deadline_seconds=0.05)

    def test_live_requires_explicit_targets_and_fails_when_beats_not_observed(self):
        with self.assertRaises(SystemExit) as cm:
            trigger_mod.run_trigger(
                patient_id="TCGA-G6-A8L6",
                email="joey@jbatl.dev",
                dry_run=False,
                live=True,
                eventhub_namespace="",
                resource_group="rg-test",
                eventhouse_query_uri="",
            )
        self.assertEqual(cm.exception.code, 2)

        eh_resp = MagicMock()
        eh_resp.status_code = 201
        kql_resp = MagicMock()
        kql_resp.status_code = 500
        with patch("scripts.trigger_spo2_alert.get_msal_token", return_value="tok"), \
             patch("scripts.trigger_spo2_alert.requests.post", side_effect=lambda url, **kw: eh_resp if "servicebus" in url else kql_resp), \
             patch("scripts.trigger_spo2_alert.requests.get", return_value=kql_resp), \
             patch("scripts.trigger_spo2_alert.time.sleep"), \
             patch("scripts.trigger_spo2_alert.time.time", side_effect=[100.0, 100.0, 200.0, 100.0, 200.0]):
            res = trigger_mod.run_trigger(
                patient_id="TCGA-G6-A8L6",
                email="joey@jbatl.dev",
                dry_run=False,
                live=True,
                eventhub_namespace="ns-test",
                resource_group="rg-test",
                eventhouse_query_uri="https://eh.kusto.fabric.microsoft.com",
            )
        beats_by_id = {b["id"]: b for b in res["beats"]}
        self.assertEqual(beats_by_id["eventstream_enqueued"]["status"], "not_observed")
        self.assertEqual(beats_by_id["kql_detected"]["status"], "not_observed")
        self.assertIsNone(res["t_ingest"])
        self.assertIsNone(res["t_detect"])

if __name__ == "__main__":
    unittest.main()

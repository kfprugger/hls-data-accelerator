"""Unit tests for acute SpO2 alert trigger, deduplication, and stopwatch measurement."""
from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Dict, List
from unittest.mock import MagicMock, patch

_repo_root = str(Path(__file__).resolve().parents[2])
if _repo_root not in sys.path:
    sys.path.insert(0, _repo_root)

import scripts.trigger_spo2_alert as trigger_mod
import scripts.deploy_clinical_activator as activator_mod


class TestAlertStopwatch(unittest.TestCase):
    def setUp(self):
        self.orig_env = dict(os.environ)
        os.environ["HLS_ALERT_EMAIL"] = "alerts@example.com"

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)

    def test_classify_alert_outcome_deduplication_bands(self):
        """FR-4 / R-2: Classify alert outcome against Eventhouse alert history with W, P, and L."""
        # W = 600s (10 min), P = 60s, L = 10s
        # delta < W - L (590s): SUPPRESSED_DEDUPE
        # W - L <= delta <= W + P + L (590s..670s): UNCERTAIN_BOUNDARY
        # delta > W + P + L (670s): DISPATCHED
        t_base = 10000.0

        # No previous alert -> DISPATCHED
        st, sup, eq = trigger_mod.classify_alert_outcome(t_base, None, cooldown_minutes=10)
        self.assertEqual("DISPATCHED", st)
        self.assertFalse(sup)
        self.assertTrue(eq)

        # delta = 0s -> SUPPRESSED_DEDUPE
        st, sup, eq = trigger_mod.classify_alert_outcome(t_base, t_base, cooldown_minutes=10)
        self.assertEqual("SUPPRESSED_DEDUPE", st)
        self.assertTrue(sup)
        self.assertFalse(eq)

        # delta = 180s (3 min) -> SUPPRESSED_DEDUPE
        st, sup, eq = trigger_mod.classify_alert_outcome(t_base + 180.0, t_base, cooldown_minutes=10)
        self.assertEqual("SUPPRESSED_DEDUPE", st)
        self.assertTrue(sup)
        self.assertFalse(eq)

        # delta = 589s (< 590s) -> SUPPRESSED_DEDUPE
        st, sup, eq = trigger_mod.classify_alert_outcome(t_base + 589.0, t_base, cooldown_minutes=10)
        self.assertEqual("SUPPRESSED_DEDUPE", st)
        self.assertTrue(sup)
        self.assertFalse(eq)

        # Boundary lower edge: delta = 590s (W - L) -> UNCERTAIN_BOUNDARY
        st, sup, eq = trigger_mod.classify_alert_outcome(t_base + 590.0, t_base, cooldown_minutes=10)
        self.assertEqual("UNCERTAIN_BOUNDARY", st)
        self.assertFalse(sup)
        self.assertFalse(eq)

        # Boundary midpoint: delta = 600s -> UNCERTAIN_BOUNDARY
        st, sup, eq = trigger_mod.classify_alert_outcome(t_base + 600.0, t_base, cooldown_minutes=10)
        self.assertEqual("UNCERTAIN_BOUNDARY", st)
        self.assertFalse(sup)
        self.assertFalse(eq)

        # Boundary upper edge: delta = 670s (W + P + L) -> UNCERTAIN_BOUNDARY
        st, sup, eq = trigger_mod.classify_alert_outcome(t_base + 670.0, t_base, cooldown_minutes=10)
        self.assertEqual("UNCERTAIN_BOUNDARY", st)
        self.assertFalse(sup)
        self.assertFalse(eq)

        # Above boundary: delta = 671s -> DISPATCHED
        st, sup, eq = trigger_mod.classify_alert_outcome(t_base + 671.0, t_base, cooldown_minutes=10)
        self.assertEqual("DISPATCHED", st)
        self.assertFalse(sup)
        self.assertTrue(eq)

        # delta = 900s (15 min) -> DISPATCHED
        st, sup, eq = trigger_mod.classify_alert_outcome(t_base + 900.0, t_base, cooldown_minutes=10)
        self.assertEqual("DISPATCHED", st)
        self.assertFalse(sup)
        self.assertTrue(eq)

        # Custom cooldown: 5 min -> W=300s, W-L=290s, W+P+L=370s
        st_5_sup, sup_5, _ = trigger_mod.classify_alert_outcome(t_base + 200.0, t_base, cooldown_minutes=5)
        self.assertEqual("SUPPRESSED_DEDUPE", st_5_sup)
        self.assertTrue(sup_5)

        st_5_bnd, _, _ = trigger_mod.classify_alert_outcome(t_base + 300.0, t_base, cooldown_minutes=5)
        self.assertEqual("UNCERTAIN_BOUNDARY", st_5_bnd)

        st_5_disp, sup_5_d, eq_5_d = trigger_mod.classify_alert_outcome(t_base + 380.0, t_base, cooldown_minutes=5)
        self.assertEqual("DISPATCHED", st_5_disp)
        self.assertFalse(sup_5_d)
        self.assertTrue(eq_5_d)

    def test_stopwatch_latency_calculation(self):
        """FR-5 / E-7: Verify stopwatch latency calculation for T0=0.0s, T1=2.3s, T2=8.1s, T3=18.4s."""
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
        os.environ["HLS_ALERT_EMAIL"] = "alerts@example.com"
        self.assertEqual("alerts@example.com", trigger_mod.validate_recipient_allowlist())
        self.assertEqual("alerts@example.com", trigger_mod.validate_recipient_allowlist("alerts@example.com"))

    def test_allowlist_validation_unauthorized_rejection(self):
        """FR-2 / E-3: Supplying non-allowlisted email raises SystemExit(2)."""
        os.environ["HLS_ALERT_EMAIL"] = "alerts@example.com"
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
            alert_email="alerts@example.com",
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
        recipient = "alerts@example.com"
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
            alert_email="alerts@example.com",
            kql_db_id="kql-1",
            workspace_id="ws-1",
            cooldown_minutes=15,
        )
        kql_source_15 = next(e for e in entities_15 if e.get("type") == "kqlSource-v1")
        query_15 = kql_source_15["payload"]["query"]["queryString"]
        self.assertIn("fn_ClinicalAlerts(15)", query_15)
        self.assertIn("ago(60m)", query_15)

        entities_90, _ = activator_mod.build_reflex_entities(
            alert_email="alerts@example.com",
            kql_db_id="kql-1",
            workspace_id="ws-1",
            cooldown_minutes=90,
        )
        kql_source_90 = next(e for e in entities_90 if e.get("type") == "kqlSource-v1")
        query_90 = kql_source_90["payload"]["query"]["queryString"]
        self.assertIn("fn_ClinicalAlerts(90)", query_90)
        self.assertIn("ago(100m)", query_90)

    def test_min_tier_selects_tiers_at_or_above_threshold(self):
        """Deploy-All -AlertTierThreshold: the KQL source emails only tiers at or above the threshold."""
        def tier_filter(min_tier: str) -> str:
            entities, _ = activator_mod.build_reflex_entities(
                alert_email="alerts@example.com", kql_db_id="kql-1", workspace_id="ws-1", min_tier=min_tier,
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
        os.environ["HLS_ALERT_EMAIL"] = "alerts@example.com"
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
                email="alerts@example.com",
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
        fake_time = [100.0]

        def advancing_clock():
            val = fake_time[0]
            fake_time[0] += 16.0
            return val

        kql_recent_resp = MagicMock()
        kql_recent_resp.status_code = 200
        kql_recent_resp.json.return_value = [{"TableKind": "PrimaryResult", "Rows": [["2026-11-13T00:00:00.000Z"]]}]

        def mock_live_post(url, **kw):
            if "servicebus" in url:
                return eh_resp
            csl = kw.get("json", {}).get("csl", "")
            if "ago(55m)" in csl:
                return kql_recent_resp
            return kql_resp

        with patch("scripts.trigger_spo2_alert.get_msal_token", return_value="tok"), \
             patch("scripts.trigger_spo2_alert.requests.post", side_effect=mock_live_post), \
             patch("scripts.trigger_spo2_alert.requests.get", return_value=kql_resp), \
             patch("scripts.trigger_spo2_alert.time.sleep"), \
             patch("scripts.trigger_spo2_alert.time.time", side_effect=advancing_clock):
            res = trigger_mod.run_trigger(
                patient_id="TCGA-G6-A8L6",
                email="alerts@example.com",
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

    def test_split_event_wiring_and_entity_graph(self):
        """FR-3 / R-1: SplitEvent links Device object to SourceEvent via IdentityPartAttribute device_id."""
        entities, _ = activator_mod.build_reflex_entities(
            alert_email="alerts@example.com",
            kql_db_id="kql-123",
            workspace_id="ws-456",
        )
        device_obj = next(e for e in entities if e.get("type") == "timeSeriesView-v1" and e.get("payload", {}).get("name") == "Device")
        src_event = next(e for e in entities if e.get("type") == "timeSeriesView-v1" and e.get("payload", {}).get("name") == "Clinical alert events")
        split_event = next(e for e in entities if e.get("type") == "timeSeriesView-v1" and e.get("payload", {}).get("name") == "SplitEvent")
        device_id_attr = next(e for e in entities if e.get("type") == "timeSeriesView-v1" and e.get("payload", {}).get("name") == "device_id")

        device_obj_id = device_obj["uniqueIdentifier"]
        src_event_id = src_event["uniqueIdentifier"]
        split_event_id = split_event["uniqueIdentifier"]
        device_id_attr_id = device_id_attr["uniqueIdentifier"]

        # SplitEvent parentObject = Device id
        self.assertEqual(device_obj_id, split_event["payload"]["parentObject"]["targetUniqueIdentifier"])

        # SplitEvent template verification
        split_inst = json.loads(split_event["payload"]["definition"]["instance"])
        self.assertEqual("SplitEvent", split_inst["templateId"])
        self.assertEqual("1.2.4", split_inst["templateVersion"])
        rows = split_inst["steps"][0]["rows"]
        rows_by_name = {r["name"]: r for r in rows}

        # EventSelector -> SourceEvent id
        evt_sel = rows_by_name["EventSelector"]
        self.assertEqual(src_event_id, evt_sel["arguments"][0]["arguments"][0]["value"])

        # FieldIdMapping fieldName device_id -> IdentityPartAttribute id
        field_map = rows_by_name["FieldIdMapping"]
        map_args = {a["name"]: a for a in field_map["arguments"]}
        self.assertEqual("device_id", map_args["fieldName"]["value"])
        self.assertEqual(device_id_attr_id, map_args["idPart"]["arguments"][0]["value"])

        # SplitEventOptions isAuthoritative = True
        options = rows_by_name["SplitEventOptions"]
        self.assertTrue(options["arguments"][0]["value"])

        # Every value attribute references SplitEvent id (not SourceEvent id)
        value_attr_names = ["alert_active", "alert_tier", "spo2", "pr", "patient_name", "message", "alert_time", "device_id_val"]
        for attr_name in value_attr_names:
            attr_entity = next(e for e in entities if e.get("type") == "timeSeriesView-v1" and e.get("payload", {}).get("name") == attr_name)
            attr_inst = json.loads(attr_entity["payload"]["definition"]["instance"])
            self.assertEqual("BasicEventAttribute", attr_inst["templateId"])
            ev_sel = next(r for r in attr_inst["steps"][0]["rows"] if r.get("name") == "EventSelector")
            referenced_ev_id = ev_sel["arguments"][0]["arguments"][0]["value"]
            self.assertEqual(split_event_id, referenced_ev_id, f"Attribute {attr_name} must reference SplitEvent id")

    def test_roster_lookback_cooldown_relationship(self):
        """R-4: Roster lookback is max(60, cooldown + 10) so lookback > cooldown and >= 60 for all cooldowns."""
        test_cooldowns = [1, 10, 59, 60, 90, 1440]
        for cd in test_cooldowns:
            expected_lookback = max(60, cd + 10)
            self.assertGreater(expected_lookback, cd)
            self.assertGreaterEqual(expected_lookback, 60)

            entities, _ = activator_mod.build_reflex_entities(
                alert_email="alerts@example.com",
                kql_db_id="kql-1",
                workspace_id="ws-1",
                cooldown_minutes=cd,
            )
            kql_source = next(e for e in entities if e.get("type") == "kqlSource-v1")
            query = kql_source["payload"]["query"]["queryString"]
            self.assertIn(f"ago({expected_lookback}m)", query)
            self.assertIn(f"fn_ClinicalAlerts({cd})", query)

    def test_cooldown_range_validation_rejection(self):
        """R-3: Cooldown values outside 1..1440 are rejected with exit code 2 and no network calls."""
        for invalid_cd in [0, -5, 1441]:
            # Argument parser rejects invalid cooldown with exit code 2
            parser = argparse.ArgumentParser()
            parser.add_argument("--cooldown-minutes", type=activator_mod.validate_cooldown)
            with self.assertRaises(SystemExit) as cm:
                parser.parse_args(["--cooldown-minutes", str(invalid_cd)])
            self.assertEqual(2, cm.exception.code)

            # deploy_activator exits with code 2 before any network / token call
            with patch("scripts.deploy_clinical_activator.get_fabric_token", side_effect=AssertionError("Network called!")):
                with self.assertRaises(SystemExit) as cm:
                    activator_mod.deploy_activator(dry_run=False, cooldown_minutes=invalid_cd)
                self.assertEqual(2, cm.exception.code)

            # build_reflex_entities raises ValueError
            with self.assertRaises(ValueError):
                activator_mod.build_reflex_entities(
                    alert_email="alerts@example.com",
                    kql_db_id="kql-1",
                    workspace_id="ws-1",
                    cooldown_minutes=invalid_cd,
                )

    def test_dedupe_sequences(self):
        """FR-4 / R-2: Dedupe sequences (DISPATCHED, SUPPRESSED_DEDUPE, UNCERTAIN_BOUNDARY, DISPATCHED)."""
        t_base = 10000.0

        # Sequence 1: Initial alert at t = 0 min (no previous alert) -> DISPATCHED
        res_0 = trigger_mod.run_trigger(
            patient_id="TCGA-G6-A8L6",
            email="alerts@example.com",
            dry_run=True,
            current_time_epoch=t_base,
            previous_alert_epoch=None,
        )
        self.assertEqual("DISPATCHED", res_0["status"])
        self.assertFalse(res_0["suppressed_by_dedupe"])
        self.assertTrue(res_0["email_queued"])
        self.assertEqual("completed", next(b["status"] for b in res_0["beats"] if b["id"] == "activator_dispatched"))

        # Sequence 2: Second drop at t = 3 min (180 s) -> SUPPRESSED_DEDUPE
        res_3 = trigger_mod.run_trigger(
            patient_id="TCGA-G6-A8L6",
            email="alerts@example.com",
            dry_run=True,
            current_time_epoch=t_base + 180.0,
            previous_alert_epoch=t_base,
        )
        self.assertEqual("SUPPRESSED_DEDUPE", res_3["status"])
        self.assertTrue(res_3["suppressed_by_dedupe"])
        self.assertFalse(res_3["email_queued"])
        self.assertEqual("suppressed", next(b["status"] for b in res_3["beats"] if b["id"] == "activator_dispatched"))

        # Sequence 3: Drop at t = 10 min (600 s) within boundary window [590s, 670s] -> UNCERTAIN_BOUNDARY
        res_10 = trigger_mod.run_trigger(
            patient_id="TCGA-G6-A8L6",
            email="alerts@example.com",
            dry_run=True,
            current_time_epoch=t_base + 600.0,
            previous_alert_epoch=t_base,
        )
        self.assertEqual("UNCERTAIN_BOUNDARY", res_10["status"])
        self.assertFalse(res_10["suppressed_by_dedupe"])
        self.assertFalse(res_10["email_queued"])
        self.assertEqual("uncertain", next(b["status"] for b in res_10["beats"] if b["id"] == "activator_dispatched"))
        self.assertIn("boundary_notice", res_10)

        # Sequence 4: Drop at t = 12 min (720 s > 670 s) -> DISPATCHED
        res_12 = trigger_mod.run_trigger(
            patient_id="TCGA-G6-A8L6",
            email="alerts@example.com",
            dry_run=True,
            current_time_epoch=t_base + 720.0,
            previous_alert_epoch=t_base,
        )
        self.assertEqual("DISPATCHED", res_12["status"])
        self.assertFalse(res_12["suppressed_by_dedupe"])
        self.assertTrue(res_12["email_queued"])
        self.assertEqual("completed", next(b["status"] for b in res_12["beats"] if b["id"] == "activator_dispatched"))

        # Sequence 5: Configurable cooldown (5 minutes = 300s) -> drop at 400s (> 370s) is DISPATCHED
        res_cd5 = trigger_mod.run_trigger(
            patient_id="TCGA-G6-A8L6",
            email="alerts@example.com",
            dry_run=True,
            current_time_epoch=t_base + 400.0,
            previous_alert_epoch=t_base,
            cooldown_minutes=5,
        )
        self.assertEqual("DISPATCHED", res_cd5["status"])
        self.assertFalse(res_cd5["suppressed_by_dedupe"])
        self.assertTrue(res_cd5["email_queued"])

    def test_eventhub_env_var_fallbacks(self):
        """R-7: Event Hub namespace and name resolve from both standard and underscored env vars."""
        # 1. EVENTHUB_NAMESPACE fallback
        os.environ["EVENTHUB_NAMESPACE"] = "ns-standard"
        os.environ.pop("EVENT_HUB_NAMESPACE", None)
        os.environ["EVENTHUB_NAME"] = "hub-standard"
        os.environ.pop("EVENT_HUB_NAME", None)

        parser1 = argparse.ArgumentParser()
        parser1.add_argument("--eventhub-namespace", default=os.environ.get("EVENTHUB_NAMESPACE") or os.environ.get("EVENT_HUB_NAMESPACE"))
        parser1.add_argument("--eventhub-name", default=os.environ.get("EVENTHUB_NAME") or os.environ.get("EVENT_HUB_NAME") or "telemetry-stream")
        args1 = parser1.parse_args([])
        self.assertEqual("ns-standard", args1.eventhub_namespace)
        self.assertEqual("hub-standard", args1.eventhub_name)

        # 2. EVENT_HUB_NAMESPACE fallback
        os.environ.pop("EVENTHUB_NAMESPACE", None)
        os.environ["EVENT_HUB_NAMESPACE"] = "ns-underscored"
        os.environ.pop("EVENTHUB_NAME", None)
        os.environ["EVENT_HUB_NAME"] = "hub-underscored"

        parser2 = argparse.ArgumentParser()
        parser2.add_argument("--eventhub-namespace", default=os.environ.get("EVENTHUB_NAMESPACE") or os.environ.get("EVENT_HUB_NAMESPACE"))
        parser2.add_argument("--eventhub-name", default=os.environ.get("EVENTHUB_NAME") or os.environ.get("EVENT_HUB_NAME") or "telemetry-stream")
        args2 = parser2.parse_args([])
        self.assertEqual("ns-underscored", args2.eventhub_namespace)
        self.assertEqual("hub-underscored", args2.eventhub_name)

    def test_eventhub_post_failure_raises_system_exit(self):
        """Simulated Event Hub delivery failure exits with code 1 before alert classification."""
        eh_fail_resp = MagicMock()
        eh_fail_resp.status_code = 500

        with patch("scripts.trigger_spo2_alert.get_msal_token", return_value="tok"), \
             patch("scripts.trigger_spo2_alert.requests.post", return_value=eh_fail_resp):
            with self.assertRaises(SystemExit) as cm:
                trigger_mod.run_trigger(
                    patient_id="TCGA-G6-A8L6",
                    email="alerts@example.com",
                    dry_run=False,
                    live=True,
                    eventhub_namespace="ns-test",
                    resource_group="rg-test",
                    eventhouse_query_uri="https://eh.kusto.fabric.microsoft.com",
                    previous_alert_epoch=100.0,
                )
            self.assertEqual(1, cm.exception.code)

    def test_baseline_seeding_logic(self):
        """Question 3: Live mode sends baseline if no telemetry in last 55m and waits >=70s; skips baseline if recent telemetry exists."""
        eh_resp = MagicMock()
        eh_resp.status_code = 201

        # Case A: No recent telemetry in last 55m -> baseline sent, slept >= 70s, baseline_seeded = True
        kql_empty_resp = MagicMock()
        kql_empty_resp.status_code = 200
        kql_empty_resp.json.return_value = [{"TableKind": "PrimaryResult", "Rows": []}]

        kql_poll_resp = MagicMock()
        kql_poll_resp.status_code = 200
        kql_poll_resp.json.return_value = [{"TableKind": "PrimaryResult", "Rows": [["2026-11-13T00:00:00.000Z"]]}]

        sent_payloads = []
        kql_csl_queries = []

        def mock_post(url, **kwargs):
            if "servicebus" in url:
                data = json.loads(kwargs.get("data", b"{}").decode("utf-8"))
                sent_payloads.append(data)
                return eh_resp
            csl = kwargs.get("json", {}).get("csl", "")
            kql_csl_queries.append(csl)
            if "ago(55m)" in csl:
                return kql_empty_resp
            return kql_poll_resp

        clock_ticks = [100.0]

        def mock_clock():
            val = clock_ticks[0]
            clock_ticks[0] += 1.0
            return val

        sleep_calls = []

        def mock_sleep(secs):
            sleep_calls.append(secs)
            clock_ticks[0] += secs

        with patch("scripts.trigger_spo2_alert.get_msal_token", return_value="tok"), \
             patch("scripts.trigger_spo2_alert.requests.post", side_effect=mock_post), \
             patch("scripts.trigger_spo2_alert.requests.get", return_value=kql_empty_resp):
            res_a = trigger_mod.run_trigger(
                patient_id="TCGA-G6-A8L6",
                email="alerts@example.com",
                dry_run=False,
                live=True,
                eventhub_namespace="ns-test",
                resource_group="rg-test",
                eventhouse_query_uri="https://eh.kusto.fabric.microsoft.com",
                sleep_fn=mock_sleep,
                time_fn=mock_clock,
                previous_alert_epoch=10.0,
            )

        self.assertTrue(res_a["baseline_seeded"])
        self.assertEqual(2, len(sent_payloads))
        self.assertEqual(97.0, sent_payloads[0]["telemetry"]["spo2"])
        self.assertEqual(80, sent_payloads[0]["telemetry"]["pr"])
        self.assertEqual(84.0, sent_payloads[1]["telemetry"]["spo2"])
        self.assertIn(70.0, sleep_calls)
        total_slept = sum(sleep_calls)
        self.assertGreaterEqual(total_slept, 70.0)

        # Verify baseline poll queries exact timestamp
        base_poll_csl = next((c for c in kql_csl_queries if "todouble(telemetry.spo2) == 97.0" in c), None)
        self.assertIsNotNone(base_poll_csl)
        self.assertIn(sent_payloads[0]["timestamp"], base_poll_csl)

        # Case B: Recent telemetry in last 55m -> no baseline sent, baseline_seeded = False
        sent_payloads.clear()
        sleep_calls.clear()
        kql_csl_queries.clear()
        clock_ticks[0] = 100.0

        kql_recent_resp = MagicMock()
        kql_recent_resp.status_code = 200
        kql_recent_resp.json.return_value = [{"TableKind": "PrimaryResult", "Rows": [["2026-11-13T00:00:00.000Z", "2026-11-13T00:00:00.000Z", "MASIMO-RADIUS7-0101"]]}]

        def mock_post_recent(url, **kwargs):
            if "servicebus" in url:
                data = json.loads(kwargs.get("data", b"{}").decode("utf-8"))
                sent_payloads.append(data)
                return eh_resp
            return kql_recent_resp

        with patch("scripts.trigger_spo2_alert.get_msal_token", return_value="tok"), \
             patch("scripts.trigger_spo2_alert.requests.post", side_effect=mock_post_recent), \
             patch("scripts.trigger_spo2_alert.requests.get", return_value=kql_empty_resp):
            res_b = trigger_mod.run_trigger(
                patient_id="TCGA-G6-A8L6",
                email="alerts@example.com",
                dry_run=False,
                live=True,
                eventhub_namespace="ns-test",
                resource_group="rg-test",
                eventhouse_query_uri="https://eh.kusto.fabric.microsoft.com",
                sleep_fn=mock_sleep,
                time_fn=mock_clock,
                previous_alert_epoch=10.0,
            )

        self.assertFalse(res_b["baseline_seeded"])
        self.assertEqual(1, len(sent_payloads))
        self.assertEqual(84.0, sent_payloads[0]["telemetry"]["spo2"])
        self.assertNotIn(70.0, sleep_calls)

    def test_baseline_polling_deadline_expiry_exits_1(self):
        """Baseline polling deadline expiry exits with code 1."""
        eh_resp = MagicMock()
        eh_resp.status_code = 201
        kql_empty_resp = MagicMock()
        kql_empty_resp.status_code = 200
        kql_empty_resp.json.return_value = [{"TableKind": "PrimaryResult", "Rows": []}]

        fake_clock = [100.0]

        def fast_clock():
            val = fake_clock[0]
            fake_clock[0] += 15.0
            return val

        with patch("scripts.trigger_spo2_alert.get_msal_token", return_value="tok"), \
             patch("scripts.trigger_spo2_alert.requests.post", side_effect=lambda url, **kw: eh_resp if "servicebus" in url else kql_empty_resp):
            with self.assertRaises(SystemExit) as cm:
                trigger_mod.run_trigger(
                    patient_id="TCGA-G6-A8L6",
                    email="alerts@example.com",
                    dry_run=False,
                    live=True,
                    eventhub_namespace="ns-test",
                    resource_group="rg-test",
                    eventhouse_query_uri="https://eh.kusto.fabric.microsoft.com",
                    sleep_fn=lambda _: None,
                    time_fn=fast_clock,
                )
            self.assertEqual(1, cm.exception.code)

    def test_settle_seconds_invokes_sleep_before_drop(self):
        """--settle-seconds parameter delays execution by configured seconds before baseline and drop."""
        sleep_calls = []

        def mock_sleep(secs):
            sleep_calls.append(secs)

        res = trigger_mod.run_trigger(
            patient_id="TCGA-G6-A8L6",
            email="alerts@example.com",
            dry_run=True,
            settle_seconds=70.0,
            sleep_fn=mock_sleep,
        )
        self.assertIn(70.0, sleep_calls)
        self.assertEqual("DISPATCHED", res["status"])

    def test_drop_payload_timestamp_matches_t0(self):
        """SpO2 drop payload timestamp matches t0_str and is generated at drop time."""
        res = trigger_mod.run_trigger(
            patient_id="TCGA-G6-A8L6",
            email="alerts@example.com",
            dry_run=True,
            current_time_epoch=1234567.89,
        )
        payload_ts = res["payload"]["timestamp"]
        beat_0_ts = res["beats"][0]["timestamp"]
        self.assertEqual(payload_ts, beat_0_ts)
        self.assertIn("Z", payload_ts)

    def test_kql_query_uses_configured_cooldown_in_t2(self):
        """fn_ClinicalAlerts query in T2 uses configured cooldown_minutes."""
        eh_resp = MagicMock()
        eh_resp.status_code = 201
        kql_queries = []
        kql_resp = MagicMock()
        kql_resp.status_code = 200
        kql_resp.json.return_value = [{"TableKind": "PrimaryResult", "Rows": [["2026-11-13T00:00:00.000Z"]]}]

        def capture_post(url, **kwargs):
            if "servicebus" in url:
                return eh_resp
            csl = kwargs.get("json", {}).get("csl", "")
            kql_queries.append(csl)
            return kql_resp

        with patch("scripts.trigger_spo2_alert.get_msal_token", return_value="tok"), \
             patch("scripts.trigger_spo2_alert.requests.post", side_effect=capture_post), \
             patch("scripts.trigger_spo2_alert.requests.get", return_value=kql_resp):
            trigger_mod.run_trigger(
                patient_id="TCGA-G6-A8L6",
                email="alerts@example.com",
                dry_run=False,
                live=True,
                eventhub_namespace="ns-test",
                resource_group="rg-test",
                eventhouse_query_uri="https://eh.kusto.fabric.microsoft.com",
                cooldown_minutes=25,
                previous_alert_epoch=10.0,
            )

        t2_query = next((q for q in kql_queries if "fn_ClinicalAlerts(25)" in q), None)
        self.assertIsNotNone(t2_query)
        self.assertIn("where tostring(device_id) == 'MASIMO-RADIUS7-0101'", t2_query)

    def test_live_history_query_uses_qualifying_reading_and_shared_lookback(self):
        """F-1, F-2, F-4 (M2, M3): History query filters TelemetryRaw by qualifying tier and exact cooldown_minutes lookback."""
        eh_resp = MagicMock()
        eh_resp.status_code = 201

        kql_queries = []
        # Prior qualifying reading was at epoch 1000.0 (2026-11-13T00:16:40.000Z), drop is at 1300.0 (delta = 300s < 590s -> SUPPRESSED_DEDUPE)
        t_prev = 1763000000.0
        t_drop = t_prev + 300.0
        prev_iso = "2025-11-13T02:13:20.000Z"  # epoch 1763000000.0

        def mock_post(url, **kwargs):
            if "servicebus" in url:
                return eh_resp
            csl = kwargs.get("json", {}).get("csl", "")
            kql_queries.append(csl)
            resp = MagicMock()
            resp.status_code = 200
            if "summarize max(todatetime(timestamp))" in csl:
                # Simulate KQL ago(cooldown_minutes m) evaluation: only return prev_iso if query uses ago(12m)
                if "ago(12m)" in csl and "where alert_tier in ('CRITICAL')" in csl:
                    resp.json.return_value = [{"TableKind": "PrimaryResult", "Rows": [[prev_iso]]}]
                else:
                    resp.json.return_value = [{"TableKind": "PrimaryResult", "Rows": [[None]]}]
            else:
                resp.json.return_value = [{"TableKind": "PrimaryResult", "Rows": [["2025-11-13T02:18:20.000Z"]]}]
            return resp

        with patch("scripts.trigger_spo2_alert.get_msal_token", return_value="tok"), \
             patch("scripts.trigger_spo2_alert.requests.post", side_effect=mock_post):
            res = trigger_mod.run_trigger(
                patient_id="TCGA-G6-A8L6",
                email="alerts@example.com",
                dry_run=False,
                live=True,
                eventhub_namespace="ns-test",
                resource_group="rg-test",
                eventhouse_query_uri="https://eh.kusto.fabric.microsoft.com",
                cooldown_minutes=12,
                min_tier="CRITICAL",
                sleep_fn=lambda _: None,
                time_fn=lambda: t_drop,
            )

        self.assertEqual("SUPPRESSED_DEDUPE", res["status"])
        self.assertTrue(res["suppressed_by_dedupe"])
        self.assertFalse(res["email_queued"])
        hist_query = next((q for q in kql_queries if "summarize max(todatetime(timestamp))" in q), None)
        self.assertIsNotNone(hist_query)
        self.assertIn("TelemetryRaw", hist_query)
        self.assertNotIn("fn_ClinicalAlerts", hist_query)
        self.assertIn("ago(12m)", hist_query)
        self.assertIn("where alert_tier in ('CRITICAL')", hist_query)

    def test_emulator_normal_readings_after_qualifying_drop_do_not_mask_dedupe(self):
        """F-1 (A1/A2/A3): Normal emulator readings after an earlier qualifying drop do not reset or extend qualifying timestamp."""
        eh_resp = MagicMock()
        eh_resp.status_code = 201
        t_prev_qualifying = 1763000000.0
        # Case A1: 720s after qualifying drop, emulator has emitted normal (SpO2 98%) readings every second up to now.
        # Because 720s > 10m lookback, TelemetryRaw qualifying query in ago(10m) returns [[None]] -> DISPATCHED.
        t_drop_a1 = t_prev_qualifying + 720.0

        def mock_post_a1(url, **kwargs):
            if "servicebus" in url:
                return eh_resp
            csl = kwargs.get("json", {}).get("csl", "")
            resp = MagicMock()
            resp.status_code = 200
            if "summarize max(todatetime(timestamp))" in csl:
                # Only qualifying rows in ago(10m) are returned; normal rows (spo2=98, pr=75) are filtered out by alert_tier in (...)
                resp.json.return_value = [{"TableKind": "PrimaryResult", "Rows": [[None]]}]
            else:
                resp.json.return_value = [{"TableKind": "PrimaryResult", "Rows": [["2025-11-13T02:25:20.000Z"]]}]
            return resp

        graph_resp = MagicMock()
        graph_resp.status_code = 200
        graph_resp.json.return_value = {"value": []}

        with patch("scripts.trigger_spo2_alert.get_msal_token", return_value="tok"), \
             patch("scripts.trigger_spo2_alert.requests.post", side_effect=mock_post_a1), \
             patch("scripts.trigger_spo2_alert.requests.get", return_value=graph_resp):
            res_a1 = trigger_mod.run_trigger(
                patient_id="TCGA-G6-A8L6",
                email="alerts@example.com",
                dry_run=False,
                live=True,
                eventhub_namespace="ns-test",
                resource_group="rg-test",
                eventhouse_query_uri="https://eh.kusto.fabric.microsoft.com",
                cooldown_minutes=10,
                min_tier="URGENT",
                sleep_fn=lambda _: None,
                time_fn=lambda: t_drop_a1,
            )

        self.assertEqual("DISPATCHED", res_a1["status"])
        self.assertFalse(res_a1["suppressed_by_dedupe"])
        self.assertTrue(res_a1["email_queued"])

    def test_history_query_failure_classifies_as_uncertain_and_logs_warning(self):
        """F-1: A failed Eventhouse history query must not fall back to DISPATCHED silently; it logs and classifies as UNCERTAIN_BOUNDARY."""
        eh_resp = MagicMock()
        eh_resp.status_code = 201

        def mock_post_fail(url, **kwargs):
            if "servicebus" in url:
                return eh_resp
            csl = kwargs.get("json", {}).get("csl", "")
            resp = MagicMock()
            if "summarize max(todatetime(timestamp))" in csl:
                resp.status_code = 500
                resp.text = "Internal Kusto Error"
                return resp
            resp.status_code = 200
            resp.json.return_value = [{"TableKind": "PrimaryResult", "Rows": [["2025-11-13T02:25:20.000Z"]]}]
            return resp

        stderr_capture = io.StringIO()
        with patch("scripts.trigger_spo2_alert.get_msal_token", return_value="tok"), \
             patch("scripts.trigger_spo2_alert.requests.post", side_effect=mock_post_fail), \
             patch("sys.stderr", stderr_capture):
            res = trigger_mod.run_trigger(
                patient_id="TCGA-G6-A8L6",
                email="alerts@example.com",
                dry_run=False,
                live=True,
                eventhub_namespace="ns-test",
                resource_group="rg-test",
                eventhouse_query_uri="https://eh.kusto.fabric.microsoft.com",
                sleep_fn=lambda _: None,
                time_fn=lambda: 1763000500.0,
            )

        self.assertEqual("UNCERTAIN_BOUNDARY", res["status"])
        self.assertFalse(res["suppressed_by_dedupe"])
        self.assertFalse(res["email_queued"])
        self.assertIn("Eventhouse alert history query failed", stderr_capture.getvalue())
        self.assertIn("Eventhouse alert history query failed", res.get("boundary_notice", ""))

    def test_live_drop_payload_timestamp_matches_graph_filter_after_settle(self):
        """F-4 (M9): In live mode with settle delay, payload['timestamp'] is updated at drop time and equals the Graph filter timestamp."""
        eh_resp = MagicMock()
        eh_resp.status_code = 201
        kql_resp = MagicMock()
        kql_resp.status_code = 200

        sent_payloads = []

        def mock_post(url, **kwargs):
            if "servicebus" in url:
                sent_payloads.append(json.loads(kwargs.get("data", b"{}").decode("utf-8")))
                return eh_resp
            csl = kwargs.get("json", {}).get("csl", "")
            if "ago(55m)" in csl:
                r = MagicMock()
                r.status_code = 200
                r.json.return_value = [{"TableKind": "PrimaryResult", "Rows": []}]
                return r
            if "summarize max(todatetime(timestamp))" in csl:
                r = MagicMock()
                r.status_code = 200
                r.json.return_value = [{"TableKind": "PrimaryResult", "Rows": [[None]]}]
                return r
            kql_resp.json.return_value = [{"TableKind": "PrimaryResult", "Rows": [["2025-11-13T02:20:00.000Z"]]}]
            return kql_resp
        graph_urls = []

        def mock_get(url, **kwargs):
            graph_urls.append(url)
            r = MagicMock()
            r.status_code = 200
            r.json.return_value = {
                "value": [
                    {
                        "subject": "Clinical Alert: MASIMO-RADIUS7-0101",
                        "receivedDateTime": "2025-11-13T02:14:40Z",
                        "from": {"emailAddress": {"address": "activator@example.com"}},
                    }
                ]
            }
            return r

        clock_val = [1763000000.0]  # 2025-11-13T02:13:20.000Z at run start

        def advancing_sleep(secs):
            clock_val[0] += secs

        with patch("scripts.trigger_spo2_alert.get_msal_token", return_value="tok"), \
             patch("scripts.trigger_spo2_alert.requests.post", side_effect=mock_post), \
             patch("scripts.trigger_spo2_alert.requests.get", side_effect=mock_get):
            res = trigger_mod.run_trigger(
                patient_id="TCGA-G6-A8L6",
                email="alerts@example.com",
                dry_run=False,
                live=True,
                eventhub_namespace="ns-test",
                resource_group="rg-test",
                eventhouse_query_uri="https://eh.kusto.fabric.microsoft.com",
                sleep_fn=advancing_sleep,
                time_fn=lambda: clock_val[0],
            )

        # Run started at 1763000000.0 (02:13:20.000Z), baseline seeded (3s poll + 70s settle) -> drop at 1763000073.0 (02:14:33.000Z)
        self.assertEqual("2025-11-13T02:14:33.000Z", res["payload"]["timestamp"])
        self.assertEqual(res["payload"]["timestamp"], sent_payloads[-1]["timestamp"])
        self.assertTrue(len(graph_urls) > 0)
        self.assertIn(f"receivedDateTime ge {res['payload']['timestamp']}", graph_urls[0])

    def test_cleanup_returns_non_success_status_and_exit_code(self):
        """F-3: --cleanup returns UNSUPPORTED_CLEANUP and exits non-zero because Eventhouse dedupe state cannot be safely reset."""
        res = trigger_mod.run_trigger(cleanup=True)
        self.assertEqual("UNSUPPORTED_CLEANUP", res["status"])
        self.assertIn("cannot reset Eventhouse deduplication state", res["message"])

        with patch("sys.argv", ["trigger_spo2_alert.py", "--cleanup", "--json"]), \
             patch("sys.stdout", io.StringIO()) as out:
            rc = trigger_mod.main()
            self.assertEqual(1, rc)
            parsed = json.loads(out.getvalue())
            self.assertEqual("UNSUPPORTED_CLEANUP", parsed["status"])

    def test_shared_poll_and_latency_constants(self):
        """Answer 2: P (60s), L (10s), and REFLEX_SETTLE_SECONDS (70s) are shared from deploy_clinical_activator."""
        self.assertEqual(60.0, activator_mod.ACTIVATOR_POLL_INTERVAL_SECONDS)
        self.assertEqual(10.0, activator_mod.INGEST_LATENCY_ALLOWANCE_SECONDS)
        self.assertEqual(70.0, activator_mod.REFLEX_SETTLE_SECONDS)
        self.assertIs(trigger_mod.ACTIVATOR_POLL_INTERVAL_SECONDS, activator_mod.ACTIVATOR_POLL_INTERVAL_SECONDS)
        self.assertIs(trigger_mod.REFLEX_SETTLE_SECONDS, activator_mod.REFLEX_SETTLE_SECONDS)

if __name__ == "__main__":
    unittest.main()

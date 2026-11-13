"""Tests for Phase 5 Population Health & Quality data model, dimensions, and relationships."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import unittest

PHASE5_DIR = Path(__file__).resolve().parents[1]
TMDL_DIR = PHASE5_DIR / "cms-quality-report/Population Health & Quality Dashboard.SemanticModel/definition"


def _load_materialize_module():
    module_name = "materialize_claims_quality_under_test"
    spec = importlib.util.spec_from_file_location(module_name, PHASE5_DIR / "materialize_claims_quality.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _parse_tmdl_relationships(tmdl_path: Path) -> list[dict[str, str]]:
    rels = []
    current: dict[str, str] = {}
    for line in tmdl_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("relationship "):
            if current:
                rels.append(current)
            current = {"name": line.split(maxsplit=1)[1]}
        elif line.startswith("fromColumn:"):
            current["fromColumn"] = line.split(":", 1)[1].strip()
        elif line.startswith("toColumn:"):
            current["toColumn"] = line.split(":", 1)[1].strip()
    if current:
        rels.append(current)
    return rels


class ClaimsQualityDataModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mcq = _load_materialize_module()

    def test_dim_hcc_unique_and_count_equals_distinct_codes(self):
        """Rayfi-F2: dim_hcc must be keyed by hcc_code with exactly one row per code."""
        mappings = self.mcq.HCC_MAPPINGS
        distinct_codes_in_mappings = {m[2] for m in mappings}
        self.assertEqual(len(distinct_codes_in_mappings), 19)

        # Baseline logic resulted in 23 rows for 19 codes because of alternate names
        baseline_rows = list({(m[2], m[3], m[4], m[5]) for m in mappings})
        self.assertEqual(len(baseline_rows), 23, "Baseline produced 23 rows for 19 keys")

        # Repaired row builder must produce exactly 19 unique rows
        hcc_rows = self.mcq.build_dim_hcc_rows()
        self.assertEqual(len(hcc_rows), 19)

        # Every code in dim_hcc must be unique and match the distinct codes in mappings
        codes = [r[0] for r in hcc_rows]
        self.assertEqual(len(codes), len(set(codes)))
        self.assertEqual(set(codes), distinct_codes_in_mappings)

        # Canonical names must be assigned
        for hcc_code, hcc_name, coef, group in hcc_rows:
            self.assertEqual(hcc_name, self.mcq.HCC_CANONICAL_NAMES[hcc_code])
            self.assertIsInstance(coef, float)
            self.assertTrue(group)

    def test_dim_patient_unique_and_covers_all_sources(self):
        """Rayfi-F1: dim_patient row-building logic must deduplicate and cover all patient IDs."""
        agg_quality_measures = [{"patient_id": "pt-01"}, {"patient_id": "pt-02"}, {"patient_id": "pt-01"}]
        fact_claim = [{"patient_id": "pt-02"}, {"patient_id": "pt-03"}]
        care_gaps = [{"patient_id": "pt-04"}]
        agg_medication_adherence = [{"patient_id": "pt-01"}, {"patient_id": "pt-03"}]
        agg_risk_scores = [{"patient_id": "pt-02"}]
        revenue_opportunity = [{"patient_id": "pt-05"}]
        readmission_risk_scores = [{"patient_id": "pt-04"}]
        agg_high_cost_claimants = [{"patient_id": "pt-05"}]
        fact_patient_hcc = [{"patient_id": "pt-03"}]
        silver_patient = [("pt-06",), ("pt-01",)]

        all_input_pids = {"pt-01", "pt-02", "pt-03", "pt-04", "pt-05", "pt-06"}

        patient_rows = self.mcq.build_dim_patient_rows(
            agg_quality_measures,
            fact_claim,
            care_gaps,
            agg_medication_adherence,
            agg_risk_scores,
            revenue_opportunity,
            readmission_risk_scores,
            agg_high_cost_claimants,
            fact_patient_hcc,
            silver_patient,
            None,  # Handles empty/missing sources safely
            [],
        )

        extracted_pids = [r[0] for r in patient_rows]
        # Must be strictly unique
        self.assertEqual(len(extracted_pids), len(set(extracted_pids)))
        # Must cover all input patient IDs
        self.assertEqual(set(extracted_pids), all_input_pids)
        # Must be sorted
        self.assertEqual(extracted_pids, sorted(all_input_pids))

    def test_tmdl_relationships_one_side_is_unique_key(self):
        """Rayfi-F1: Every relationship's one side (toColumn) must be a verified unique-key table."""
        relationships_file = TMDL_DIR / "relationships.tmdl"
        self.assertTrue(relationships_file.exists(), f"Missing {relationships_file}")

        rels = _parse_tmdl_relationships(relationships_file)
        self.assertGreaterEqual(len(rels), 8, "Expected at least 8 relationships in PHQ model")

        # Verified unique keys by construction
        valid_one_sides = {
            "dim_patient.patient_id",
            "dim_diagnosis.icd_code",
            "dim_hcc.hcc_code",
            "agg_risk_scores.patient_id",
        }

        for rel in rels:
            to_col = rel["toColumn"]
            self.assertIn(
                to_col,
                valid_one_sides,
                f"Relationship {rel['name']} targets '{to_col}' which is NOT a unique-key column",
            )
            # Crucially: agg_quality_measures.patient_id must NOT be the one side
            self.assertNotEqual(
                to_col,
                "agg_quality_measures.patient_id",
                f"Relationship {rel['name']} targets non-unique agg_quality_measures.patient_id",
            )

    def test_dim_patient_tmdl_and_registration(self):
        """dim_patient table TMDL exists, Direct Lake partition configured, and referenced in model."""
        dim_patient_file = TMDL_DIR / "tables/dim_patient.tmdl"
        self.assertTrue(dim_patient_file.exists(), f"Missing {dim_patient_file}")

        tmdl_content = dim_patient_file.read_text(encoding="utf-8")
        self.assertIn("table dim_patient", tmdl_content)
        self.assertIn("mode: directLake", tmdl_content)
        self.assertIn("entityName: dim_patient", tmdl_content)
        self.assertIn("column patient_id", tmdl_content)

        model_file = TMDL_DIR / "model.tmdl"
        model_content = model_file.read_text(encoding="utf-8")
        self.assertIn("ref table dim_patient", model_content)
        self.assertIn('"dim_patient"', model_content)

        # Check Python materializer schema registration
        self.assertIn("dim_patient", self.mcq.TABLES)
        self.assertIn("dim_patient", self.mcq.ALLOW_EMPTY_TABLES)
        self.assertIn("dim_patient", self.mcq.EXPECTED_TABLE_SCHEMAS)


if __name__ == "__main__":
    unittest.main()

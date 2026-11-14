from __future__ import annotations

import contextlib
import importlib.util
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock

PHASE5_DIR = Path(__file__).resolve().parents[1]


def load_materialize_module(script_path: Path | None = None):
    """Load materialize_claims_quality.py as a module under test."""
    target_path = script_path or (PHASE5_DIR / "materialize_claims_quality.py")
    module_name = "materialize_claims_quality_under_test"
    sys.modules.pop(module_name, None)
    spec = importlib.util.spec_from_file_location(module_name, target_path)
    if spec is None or spec.loader is None:
        raise AssertionError(f"Could not load {target_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


class MaterializeDimPatientTests(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = load_materialize_module()
        self.mod.F = MagicMock()
        self.addCleanup(sys.modules.pop, "materialize_claims_quality_under_test", None)

    def test_missing_table_is_skipped_and_listed(self) -> None:
        """Case (a): A missing table is skipped and listed in output, and dim_patient is built from other tables."""
        mock_spark = MagicMock()

        class FakeAnalysisException(Exception):
            def getErrorClass(self):
                return "TABLE_OR_VIEW_NOT_FOUND"

        mock_care_gaps = MagicMock()
        mock_care_gaps.columns = ["patient_id"]
        mock_care_gaps.select.return_value.filter.return_value.distinct.return_value.collect.return_value = [
            ("patient_1",),
            ("patient_2",),
        ]

        def fake_table(table_name):
            if "agg_quality_measures" in table_name:
                raise FakeAnalysisException("Table not found: agg_quality_measures")
            if "care_gaps" in table_name:
                return mock_care_gaps
            return MagicMock(columns=[])

        mock_spark.read.format.return_value.table.side_effect = fake_table

        mock_df = MagicMock()
        mock_spark.createDataFrame.return_value = mock_df
        mock_df.withColumn.return_value = mock_df

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rows = self.mod.materialize_dim_patient(
                mock_spark,
                "gold",
                patient_source_tables=["agg_quality_measures", "care_gaps"],
            )

        output = stdout.getvalue()
        self.assertIn("agg_quality_measures", output)
        self.assertIn("Skipping missing table", output)
        self.assertIn("Skipped missing patient source tables: agg_quality_measures", output)
        self.assertEqual(rows, [("patient_1",), ("patient_2",)])
        mock_df.write.format.return_value.mode.return_value.option.return_value.saveAsTable.assert_called_once_with(
            "gold.dim_patient"
        )

    def test_read_error_on_existing_table_fails_and_names_table(self) -> None:
        """Case (b): A read error on an existing table fails the run and names the table."""
        mock_spark = MagicMock()

        mock_spark.read.format.return_value.table.side_effect = RuntimeError(
            "Simulated I/O disk failure reading delta log"
        )

        with self.assertRaises(RuntimeError) as ctx:
            self.mod.materialize_dim_patient(
                mock_spark,
                "gold",
                patient_source_tables=["agg_quality_measures"],
            )

        self.assertIn("agg_quality_measures", str(ctx.exception))
        self.assertIn("Failed to read patient source table", str(ctx.exception))

    def test_count_error_fails_the_run(self) -> None:
        """Case (c): A count error fails the run and names the table."""
        mock_spark = MagicMock()

        mock_df = MagicMock()
        mock_df.columns = ["patient_id"]
        # Empty rows collected so patient_rows remains empty
        mock_df.select.return_value.filter.return_value.distinct.return_value.collect.return_value = []
        mock_df.count.side_effect = RuntimeError("Simulated count failure")

        mock_spark.read.format.return_value.table.return_value = mock_df

        with self.assertRaises(RuntimeError) as ctx:
            self.mod.materialize_dim_patient(
                mock_spark,
                "gold",
                patient_source_tables=["fact_claim"],
            )

        self.assertIn("fact_claim", str(ctx.exception))
        self.assertIn("Failed to count rows", str(ctx.exception))

    def test_missing_table_error_class_is_skipped(self) -> None:
        """Spark AnalysisException with TABLE_OR_VIEW_NOT_FOUND error class is skipped."""
        mock_spark = MagicMock()

        class FakeAnalysisException(Exception):
            def getErrorClass(self):
                return "TABLE_OR_VIEW_NOT_FOUND"

        mock_spark.read.format.return_value.table.side_effect = FakeAnalysisException(
            "Table not found"
        )

        mock_df = MagicMock()
        mock_spark.createDataFrame.return_value = mock_df
        mock_df.withColumn.return_value = mock_df

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rows = self.mod.materialize_dim_patient(
                mock_spark,
                "gold",
                patient_source_tables=["agg_quality_measures"],
            )

        output = stdout.getvalue()
        self.assertIn("agg_quality_measures", output)
        self.assertIn("Skipping missing table", output)
        self.assertIn("Skipped missing patient source tables: agg_quality_measures", output)
        self.assertEqual(rows, [])

    def test_read_non_missing_error_fails_and_no_table_written(self) -> None:
        """Read non-missing error raises RuntimeError naming table and writes no table."""
        mock_spark = MagicMock()

        class FakePermissionException(Exception):
            def getErrorClass(self):
                return "INSUFFICIENT_PERMISSIONS"

        mock_spark.read.format.return_value.table.side_effect = FakePermissionException(
            "User does not have permission on table"
        )
        mock_df = MagicMock()
        mock_df.withColumn.return_value = mock_df
        mock_spark.createDataFrame.return_value = mock_df

        with self.assertRaises(RuntimeError) as ctx:
            self.mod.materialize_dim_patient(
                mock_spark,
                "gold",
                patient_source_tables=["agg_quality_measures"],
            )

        self.assertIn("agg_quality_measures", str(ctx.exception))
        mock_df.write.format.return_value.mode.return_value.option.return_value.saveAsTable.assert_not_called()

    def test_missing_table_path_not_found_is_skipped(self) -> None:
        """Spark AnalysisException with PATH_NOT_FOUND (OneLake read route) is skipped."""
        mock_spark = MagicMock()

        class FakePathNotFoundException(Exception):
            def getErrorClass(self):
                return "PATH_NOT_FOUND"

        mock_spark.read.format.return_value.table.side_effect = FakePathNotFoundException(
            "[PATH_NOT_FOUND] Path does not exist: abfss://.../agg_medication_adherence"
        )

        mock_df = MagicMock()
        mock_spark.createDataFrame.return_value = mock_df
        mock_df.withColumn.return_value = mock_df

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rows = self.mod.materialize_dim_patient(
                mock_spark,
                "gold",
                patient_source_tables=["agg_medication_adherence"],
            )

        output = stdout.getvalue()
        self.assertIn("agg_medication_adherence", output)
        self.assertIn("Skipping missing table", output)
        self.assertIn("Skipped missing patient source tables: agg_medication_adherence", output)
        self.assertEqual(rows, [])

    def test_invalid_delta_folder_without_delta_log_fails(self) -> None:
        """DELTA_TABLE_NOT_FOUND (existing directory lacking _delta_log) fails and is not skipped."""
        mock_spark = MagicMock()

        class FakeDeltaTableNotFoundException(Exception):
            def getErrorClass(self):
                return "DELTA_TABLE_NOT_FOUND"

        mock_spark.read.format.return_value.table.side_effect = FakeDeltaTableNotFoundException(
            "Delta table does not exist"
        )
        mock_df = MagicMock()
        mock_spark.createDataFrame.return_value = mock_df

        with self.assertRaises(RuntimeError) as ctx:
            self.mod.materialize_dim_patient(
                mock_spark,
                "gold",
                patient_source_tables=["empty_folder"],
            )

        self.assertIn("empty_folder", str(ctx.exception))
        self.assertIn("Failed to read patient source table", str(ctx.exception))
        mock_df.write.format.return_value.mode.return_value.option.return_value.saveAsTable.assert_not_called()

    def test_action_time_lost_data_file_fails(self) -> None:
        """Action-time failure (e.g. deleted Parquet data file) fails and names the table."""
        mock_spark = MagicMock()

        mock_df = MagicMock()
        mock_df.columns = ["patient_id"]
        mock_df.select.return_value.filter.return_value.distinct.return_value.collect.side_effect = (
            RuntimeError("java.io.FileNotFoundException: lost parquet file")
        )
        mock_spark.read.format.return_value.table.return_value = mock_df

        mock_out = MagicMock()
        mock_spark.createDataFrame.return_value = mock_out

        with self.assertRaises(RuntimeError) as ctx:
            self.mod.materialize_dim_patient(
                mock_spark,
                "gold",
                patient_source_tables=["lost_file_table"],
            )

        self.assertIn("lost_file_table", str(ctx.exception))
        self.assertIn("Failed to read patient source table", str(ctx.exception))
        mock_out.write.format.return_value.mode.return_value.option.return_value.saveAsTable.assert_not_called()


if __name__ == "__main__":
    unittest.main()

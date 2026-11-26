import base64
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "phase-4"))
from build_ontology_v2 import build_ontology_v2_parts  # noqa: E402
from ontology_v2_graph import build_graph_definition, sql_endpoint_id  # noqa: E402

SOURCE = {"workspace_id": "ws-id", "workspace_name": "med-test", "lakehouse_id": "lh-id", "lakehouse_name": "gold_lh"}


class OntologyV2BuilderTests(unittest.TestCase):
    def test_clinical_device_ontology_generates_v2_tmdl_parts(self):
        res = build_ontology_v2_parts(
            ontology_name="ClinicalDeviceOntology",
            sql_endpoint="test.datawarehouse.fabric.microsoft.com",
            sql_endpoint_id="11111111-2222-3333-4444-555555555555",
            source=SOURCE,
            pinned_at_utc="2026-11-26T00:00:00.000000Z",
            include_fhir=True,
            include_dicom=True,
            include_telemetry=True,
            include_gold=False,
        )
        self.assertEqual(res["entityCount"], 9)
        self.assertEqual(res["tableCount"], 8)
        self.assertEqual(res["relationshipCount"], 7)
        self.assertEqual(res["goldEntityCount"], 0)
        paths = {p["path"]: base64.b64decode(p["payload"]).decode("utf-8") for p in res["parts"]}
        self.assertIn("database.tmdl", paths)
        self.assertIn("compatibilityLevel: 1000000", paths["database.tmdl"])
        self.assertIn("model.tmdl", paths)
        self.assertIn("ref namespace default", paths["model.tmdl"])
        self.assertIn("expressions.tmdl", paths)
        self.assertIn('Sql.Database("test.datawarehouse.fabric.microsoft.com", "11111111-2222-3333-4444-555555555555")', paths["expressions.tmdl"])
        for ent in ("Patient", "Encounter", "Condition", "MedRequest", "Observation", "ImagingStudy", "Device", "DeviceAssoc", "DeviceTelemetry"):
            self.assertIn(f"entities/{ent}.tmdl", paths)
        self.assertIn("rules/HypoxemiaTelemetryRule.tmdl", paths)
        # Without these the portal marks every entity Ineligible and data agents cannot resolve
        # the underlying source (microsoft/skills-for-fabric#107).
        patient = paths["tables/PatientOntology.tmdl"]
        for annotation in ("ONT_WorkspaceId = ws-id", "ONT_ItemId = lh-id", "ONT_ItemKind = Lakehouse",
                           "ONT_ItemName = gold_lh", "ONT_WorkspaceName = med-test",
                           "ONT_SqlEndpoint = test.datawarehouse.fabric.microsoft.com",
                           "ONT_SqlDatabase = gold_lh", "ONT_PinnedAtUtc = 2026-11-26T00:00:00.000000Z"):
            self.assertIn(f"\t\tannotation {annotation}\n", patient)

    def test_device_payer_ontology_includes_17_entities_and_15_relationships(self):
        res = build_ontology_v2_parts(
            ontology_name="DevicePayerOntology",
            sql_endpoint="gold.datawarehouse.fabric.microsoft.com",
            sql_endpoint_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            source=SOURCE,
            include_fhir=True,
            include_dicom=True,
            include_telemetry=True,
            include_gold=True,
        )
        self.assertEqual(res["entityCount"], 17)
        self.assertEqual(res["tableCount"], 16)
        self.assertEqual(res["relationshipCount"], 15)
        self.assertEqual(res["goldEntityCount"], 8)
        paths = {p["path"]: base64.b64decode(p["payload"]).decode("utf-8") for p in res["parts"]}
        for ent in ("Claim", "Payer", "Diagnosis", "PatientDiagnosis", "MedAdherence", "CareGap", "PatientRisk", "HighCostClaimant"):
            self.assertIn(f"entities/{ent}.tmdl", paths)
        self.assertIn("entityRelationship hasClaim", paths["entityRelationships.tmdl"])
        self.assertIn("entityRelationship hasCareGap", paths["entityRelationships.tmdl"])

    def test_device_payer_graph_joins_every_bound_relationship_on_entity_keys(self):
        # Data agents answer ontology questions through the companion GraphModel; an edge that
        # joins the wrong columns hydrates silently but returns no paths.
        res = build_ontology_v2_parts(
            ontology_name="DevicePayerOntology",
            sql_endpoint="gold.datawarehouse.fabric.microsoft.com",
            sql_endpoint_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            source=SOURCE,
            include_fhir=True,
            include_dicom=True,
            include_telemetry=True,
            include_gold=True,
        )
        parts = {p["path"]: base64.b64decode(p["payload"]).decode("utf-8") for p in res["parts"]}
        self.assertEqual(sql_endpoint_id(parts), "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
        graph = build_graph_definition(parts, "ws", "lh")
        nodes = {n["alias"]: n for n in graph["graphType.json"]["nodeTypes"]}
        edges = {e["edgeTypeAlias"]: e for e in graph["graphDefinition.json"]["edgeTables"]}
        sources = {d["name"]: d["properties"]["path"] for d in graph["dataSources.json"]["dataSources"]}
        # DeviceTelemetry has no backing table, so 16 of 17 entities and every relationship materialize.
        self.assertEqual(len(nodes), 16)
        self.assertNotIn("DeviceTelemetry", nodes)
        self.assertEqual(len(edges), 15)
        self.assertEqual(nodes["DeviceAssoc"]["primaryKeyProperties"], ["associationId"])
        linked = edges["linkedToDevice"]
        self.assertEqual(sources[linked["dataSourceName"]], "abfss://ws@onelake.dfs.fabric.microsoft.com/lh/Tables/DeviceAssociation")
        self.assertEqual((linked["sourceNodeKeyColumns"], linked["destinationNodeKeyColumns"]), (["id"], ["device_ref"]))
        covered = edges["coveredBy"]
        self.assertEqual(sources[covered["dataSourceName"]].rsplit("/", 1)[-1], "fact_claim")
        self.assertEqual(covered["destinationNodeKeyColumns"], ["coverage_id"])
        self.assertEqual(build_graph_definition(parts, "ws", "lh", "dbo")["dataSources.json"]["dataSources"][0]["properties"]["path"].split("/Tables/")[1].split("/")[0], "dbo")


if __name__ == "__main__":
    unittest.main()

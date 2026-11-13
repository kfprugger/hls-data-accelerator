import { describe, it, expect } from "vitest";
import {
  getStageKeyForPhase,
  calculateEta,
  CANONICAL_STAGE_KEYS,
  type StageEtaEntry,
} from "./stageMapping";

describe("stageMapping - getStageKeyForPhase", () => {
  it("maps Synthetic FHIR Demo Enrichment to phase_1_fhir (R-5)", () => {
    expect(getStageKeyForPhase("Synthetic FHIR Demo Enrichment")).toBe("phase_1_fhir");
  });

  it("does not match bare enrichment (R-5)", () => {
    expect(getStageKeyForPhase("enrichment")).toBeNull();
  });

  it("reconciles Phase 2: Fabric RTI to phase_2_rti_ingest (R-5)", () => {
    expect(getStageKeyForPhase("Phase 2: Fabric RTI")).toBe("phase_2_rti_ingest");
    expect(getStageKeyForPhase("Phase 2: Fabric RTI Ingest")).toBe("phase_2_rti_ingest");
  });

  it("reconciles Shared HDS Infrastructure to phase_1_base_infra (R-5)", () => {
    expect(getStageKeyForPhase("Shared HDS Infrastructure")).toBe("phase_1_base_infra");
    expect(getStageKeyForPhase("Phase 1: Shared HDS Infrastructure")).toBe("phase_1_base_infra");
  });

  it("reconciles FHIR Infrastructure Scaffold to phase_1_fhir (R-5)", () => {
    expect(getStageKeyForPhase("FHIR Infrastructure Scaffold")).toBe("phase_1_fhir");
    expect(getStageKeyForPhase("Phase 1: FHIR Infrastructure Scaffold")).toBe("phase_1_fhir");
  });

  it("distinguishes Phase 2 Data Agents from Phase 4 Ontology-Aware Data Agents (R-6)", () => {
    expect(getStageKeyForPhase("Phase 2: Data Agents")).toBe("phase_2_agents");
    expect(getStageKeyForPhase("Phase 4: Ontology-Aware Data Agents")).toBe("phase_4_agents");
    expect(getStageKeyForPhase("Phase 4: Data Agents")).toBe("phase_4_agents");
  });

  it("maps all canonical stage keys to themselves", () => {
    for (const key of CANONICAL_STAGE_KEYS) {
      expect(getStageKeyForPhase(key)).toBe(key);
    }
  });

  it("maps add-ons accurately", () => {
    expect(getStageKeyForPhase("Add-on: Databricks")).toBe("addon_databricks");
    expect(getStageKeyForPhase("Add-on: Cardiology")).toBe("addon_cardiology");
    expect(getStageKeyForPhase("Add-on: Rayfin")).toBe("addon_rayfin");
    expect(getStageKeyForPhase("databricks")).toBe("addon_databricks");
    expect(getStageKeyForPhase("cardiology")).toBe("addon_cardiology");
    expect(getStageKeyForPhase("rayfin")).toBe("addon_rayfin");
  });
});

describe("stageMapping - calculateEta (R-7)", () => {
  it("returns zero when not running", () => {
    const res = calculateEta({
      isRunning: false,
      activePhases: [{ phase: "Phase 1: Fabric Workspace", status: "running" }],
      stageEtas: {},
    });
    expect(res.etaMinutes).toBe(0);
    expect(res.etaLearnedRuns).toBe(0);
  });

  it("accumulates medians of pending stages in addition to running stage", () => {
    const stageEtas: Record<string, StageEtaEntry> = {
      phase_1_workspace: { median_minutes: 2.0, sample_count: 5 },
      phase_1_base_infra: { median_minutes: 10.0, sample_count: 5 },
      phase_1_fhir: { median_minutes: 20.0, sample_count: 8 },
    };

    const activePhases = [
      { phase: "Phase 1: Fabric Workspace", status: "succeeded" },
      { phase: "Phase 1: Base Azure Infrastructure", status: "running" },
      { phase: "Synthetic FHIR Demo Enrichment", status: "pending" },
    ];

    // Running phase: phase_1_base_infra (median 10.0 min) -> 10.0 * 0.65 = 6.5 min
    // Pending phase: phase_1_fhir (median 20.0 min) -> 20.0 min
    // Succeeded phase: ignored
    // Total remaining = 6.5 + 20.0 = 26.5 min -> rounded to 27 min
    const res = calculateEta({
      isRunning: true,
      activePhases,
      stageEtas,
      elapsedMinutes: 5,
    });

    expect(res.etaMinutes).toBe(27);
    expect(res.etaLearnedRuns).toBe(8);
  });

  it("uses step weight fallback for pending stages without learned samples", () => {
    const stageEtas: Record<string, StageEtaEntry> = {
      phase_1_workspace: { median_minutes: 2.0, sample_count: 5 },
    };

    const activePhases = [
      { phase: "Phase 1: Fabric Workspace", status: "running" },
      { phase: "Custom Step Without Etas", status: "pending" },
    ];

    const fallbackWeights: Record<string, number> = {
      "Custom Step Without Etas": 15,
    };

    const res = calculateEta({
      isRunning: true,
      activePhases,
      stageEtas,
      elapsedMinutes: 1,
      getStepWeightFallback: (phase) => fallbackWeights[phase] ?? 5,
    });

    // Running: 2.0 * 0.65 = 1.3 min
    // Pending: fallback weight 15 min
    // Total = 16.3 min -> 16 min
    expect(res.etaMinutes).toBe(16);
    expect(res.etaLearnedRuns).toBe(5);
  });
});

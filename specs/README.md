# HLS Data Accelerator Component Specification

Status: Draft · Date: 2026-11-13
Repo roots: `.` (this repository)

## Problem

Deploying connected healthcare data platforms across Azure and Microsoft Fabric is fragmented and prone to integration drift. Developers and clinical engineering teams typically assemble disparate, siloed prototypes: a standalone FHIR server, an isolated DICOM PACS viewer, an independent streaming telemetry dashboard, or disconnected Power BI reports. The seams between these systems—data normalization, real-time ingestion, multimodal linkage, governed semantic modeling, and agentic workflows—are fragile and frequently fail in production.

Existing reference architectures suffer from several critical shortcomings:
1. **Scattered Control Planes:** Azure infrastructure, Fabric items, and Databricks workspaces require separate command-line invocations without unified preflight validation, structured progress streaming, or reliable continuation mechanisms.
2. **Fragile Data Seams:** Ingestion pipelines fail silently on schema mismatches, duplicate dimensions, missing location participants, and concurrent lakehouse writes.
3. **Weak Operational Verification:** Deployments routinely report success when cloud resources are provisioned, even though underlying Direct Lake semantic models, Data Agents, or Eventstreams remain empty, unconfigured, or unqueryable.
4. **Coarse-Grained Teardown:** Cleanup scripts frequently leave behind orphaned companion items or risk deleting shared Fabric capacities and hosting infrastructure.

This specification defines the complete, verified component architecture of the HLS Data Accelerator as unified by the November 2026 review. Success is measured by fail-closed preflight checks, zero swallowed pipeline errors, end-to-end API verification of rendered surfaces, robust multi-tenant hosted execution, and deterministic, ownership-pinned resource teardown.

| Shortcoming / Failure Mode | Addressing Components | Verification Command / Check |
|---|---|---|
| **1. Scattered Control Planes** | Component 1 (`Deploy-All.ps1`), Component 2 (`Preflight-Check.ps1`), Component 10 (`orchestrator/local_server.py`), Component 11 (`orchestrator-ui/`), Component 12 (`hosted/`) | `pwsh -NoProfile -File ./setup-prereqs.ps1 -CheckOnly`<br>`PYTHONPATH=orchestrator python3 -m unittest discover -s orchestrator/tests -p "test_local_server_*.py"` |
| **2. Fragile Data Seams** | Component 3 (`fhir-loader`, `synthea`), Component 4 (`dicom-loader`, `hds-source`), Component 5 (Fabric IQ Ontology v2 TMDL), Component 7 (CMS Quality Measures), Component 8 (Payer RTI) | `python3 -m unittest discover -s fhir-loader/tests`<br>`python3 -m unittest discover -s synthea/tests`<br>`python3 -m unittest discover -s dicom-loader/tests`<br>`python3 -m unittest phase-2/tests/test_seed_cma_sdoh.py`<br>`python3 -m unittest orchestrator/tests/test_ontology_v2.py`<br>`python3 -m unittest orchestrator/tests/test_cma_model.py` |
| **3. Weak Operational Verification** | Component 6 (`eval/deployment_eval_harness.py`), Component 9 (`scripts/trigger_spo2_alert.py`), Component 15 (Milestone Tickets) | `python3 -m unittest eval/test_deployment_eval_harness.py`<br>`python3 -m unittest orchestrator/tests/test_alert_stopwatch.py`<br>`python3 -m unittest orchestrator/tests/test_data_agent_qa.py`<br>`python3 -m unittest azure-databricks/implementation/tests/test_onelake_interop_proof.py` |
| **4. Coarse-Grained Teardown** | Component 14 (`Teardown-All.ps1`, `orchestrator/shared/full_teardown.py`) | `pwsh -NoProfile -File ./Teardown-All.ps1 -Plan`<br>`PYTHONPATH=orchestrator python3 -m unittest orchestrator/tests/test_full_teardown.py` |
---

## Goals / Non-goals

### Goals
- **Unified Healthcare Control Plane:** Provide a single local and hosted control plane (`Deploy-All.ps1`, FastAPI `orchestrator/local_server.py`, and React UI `orchestrator-ui/`) managing end-to-end deployment across clinical FHIR, DICOM imaging, streaming vitals, CMS quality measures, and payer operations.
- **Fail-Closed Verification:** Enforce deterministic preflight checks (`Preflight-Check.ps1`), pipeline row-count gates, and automated post-deployment evaluation (`eval/deployment_eval_harness.py`) validating that Direct Lake models, Data Agents, and Eventstreams actually serve data.
- **Governed Semantic Intelligence:** Replace retired legacy schemas with Fabric IQ Ontology v2 TMDL (`phase-4/build_ontology_v2.py`, `phase-4/deploy-ontology.ps1`) backed by Direct Lake tables.
- **Resilient Continuation & Phase Recovery:** Support targeted phase continuation (`-Phase2`, `-Phase3`, `-Phase4`, `-Phase5`, `-Phase7`) with strict isolation, skipping succeeded steps only when live prerequisites are verified.
- **Secure Multi-Tenant Hosting:** Provide an enterprise Azure Container Apps gateway (`hosted/gateway/`) and per-user isolated sandboxes (`hosted/sandbox/`) with tenant-level OpenID discovery, single device-code sign-in, AES-256-GCM auth seals, and cross-sandbox history synchronization.
- **Modular Add-on Ecosystem:** Enable clean post-deployment addition of Azure Databricks AI/BI Lakeview dashboards (`azure-databricks/`), Project Rayfin clinical imaging applications (`rayfin-imaging/`), and Caldova cardiology care coordination without invalidating core platform status.
- **Safe, Pinned Teardown:** Deliver subscription-pinned, ownership-aware teardown (`Teardown-All.ps1`, `orchestrator/shared/full_teardown.py`) that purges deployment-bound front ends, Databricks UC objects, and Fabric items without disrupting shared capacities.

### Non-goals
- **Production PHI Hosting:** This accelerator is strictly designed for synthetic Synthea data and re-tagged public TCIA imaging. It is not a HIPAA-certified production PHI landing zone.
- **Medical Device Certification:** The platform and associated triage tools are demonstration accelerators, not software as a medical device (SaMD) or clinical decision-support products.
- **Direct Workspace Private Link (WSPL) Automation:** Automated provisioning of Fabric Workspace Private Link endpoints under default-deny VNet policies remains an opt-in infrastructure phase requiring customer network coordination.
- **Universal Multi-Replica State Synchronization:** Caldova cardiology platform state operates as an in-process singleton, requiring single-replica container deployment.

---

## Journeys

### Journey 1: Full Automated Healthcare Estate Deployment
- **Given** an authorized operator with Contributor and User Access Administrator roles on an Azure subscription, an active Microsoft Fabric F-SKU capacity (F2 or higher), and an Entra ID admin security group.
- **When** the operator runs `pwsh -NoProfile -File ./Deploy-All.ps1 -FabricWorkspaceName 'med-prod' -Location 'westus2' -AdminSecurityGroup 'HlsAdmins' -RunEval`.
- **Then** `Preflight-Check.ps1` validates local tools and cloud quotas; Phase 1 provisions Azure Health Data Services and starts HDS source compilation in parallel; Synthea bundles and re-tagged The Cancer Imaging Archive (TCIA) DICOM studies are ingested; Phase 2 provisions Azure Event Hubs, Masimo device telemetry emulators, Fabric Eventstreams, and KQL tables; Phase 3 builds multimodal imaging indexes; Phase 4 publishes Fabric IQ Ontology v2 TMDL items and binds Data Agents; Phase 5 deploys bedside Activator alert reflexes; Phase 6 materializes 23 Centers for Medicare & Medicaid Services (CMS) quality measure tables; Phase 7 launches payer claim streams and scoring; and `eval/deployment_eval_harness.py` proves all semantic models, agents, and event flows operational with exit code 0.

### Journey 2: Continuation and Phase Recovery
- **Given** a previous deployment where Phase 1 and Phase 2 completed successfully, but downstream steps were halted due to an external network interruption.
- **When** the operator restarts deployment using `-Phase2` or selects "Resume run" in the web UI.
- **Then** the deployment engine inspects runtime deployment state JSON files and verifies live cloud prerequisites. In the CLI, `-Phase2` executes Phase 2 (Fabric Real-Time Intelligence enrichment, DICOM shortcut, Healthcare Data Solutions pipelines, and Data Agents) and exits before Phase 3. Resuming downstream phases requires targeted phase switches (`-Phase3`, `-Phase4`, `-Phase5`, `-Phase7`) or the web UI continuation endpoints (`/api/deploy/{instance_id}/continue-failed`). Bedside Activator alerts run only during full deployments or standalone `-Phase4`.

### Journey 3: Hosted Sandbox Lifecycle and Authentication
- **Given** an approved Microsoft employee navigating to `https://hls.jbatl.dev`.
- **When** the user authenticates via Microsoft Entra ID OIDC through `hls-gateway`.
- **Then** the gateway evaluates the boolean admission rule: admitted iff `(tid, oid)` or `(tid, email)` is in `HLS_ALLOWED_USERS`, or home `tid` is in `HLS_ALLOWED_TENANTS`. Access admits Microsoft corporate accounts (tenant `72f988bf-86f1-41af-91ab-2d7cd011db47`) plus three operator accounts (`joey@brakekat.com`, `joey@jbatl.dev`, `jbrakefield@microsoft.com`). B2B guest accounts in the tenant are not admitted because `tid` is the home tenant. The gateway provisions an internal sandbox `hls-sbx-{user.key}` mounting `/data` and `/data-share`; the user clicks the green "Open Microsoft device sign-in" button to complete single device-code authentication; the sandbox delegates credentials to Az PowerShell and seals the token cache with AES-256-GCM; past run history matching the target tenant and subscription is imported read-only from shared storage; and an idle reaper deletes the container when gateway traffic is stale (> 120 minutes idle) and active runs equal zero, or when unreachable beyond the idle limit with unknown activity (unknown activity with recent reachability fails closed).
---

## Design

### Architecture Overview

```text
[ Data Producers ]
  ├── Synthea Generator ─────────> Azure Health Data Services (FHIR R4) ───> $export ──> ADLS Gen2
  ├── TCIA Cancer Imaging ───────> DICOM Loader (re-tagged .dcm) ───────────> DICOMweb ──> ADLS Gen2
  ├── Masimo Pulse Oximeter ─────> Azure Event Hubs (telemetry-stream) ────> Eventstream ──> Eventhouse (KQL)
  └── CMS Claim Emulator ────────> Azure Event Hubs (claim-stream) ────────> Eventstream ──> Eventhouse (KQL)
                                                                                               │
[ Microsoft Fabric Medallion Architecture ]                                                    │
  ├── OneLake Shortcuts ─────────> Bronze Lakehouse (Raw FHIR, DICOM, Dynamics Outreach)       │
  ├── HDS 1.4.0 DataPipelines ───> Silver Lakehouse (Normalized Clinical FHIR & Imaging)       │
  ├── Spark & Direct Lake ───────> Gold Lakehouses (OMOP, CMA, SDOH, CMS Quality Measures)     │
  ├── Fabric IQ Ontology v2 ─────> TMDL Entity Bindings (ClinicalDeviceOntology, DevicePayer)   │
  └── Semantic Layer & UX ───────> Power BI Direct Lake Reports, OHIF Viewer, Rayfin Apps      │
                                                                                               │
[ Intelligence & Operational Action ]                                                          │
  ├── Fabric Data Agents ────────> Patient 360, Clinical Triage, Graph Agent (Fabric MCP) <────┘
  ├── Data Activator ────────────> Bedside SpO2 Reflexes & Payer Worklists (fn_ClinicalAlerts)
  └── Orchestrator Control ──────> FastAPI Backend (:7071) + React M3 UI + ACA Gateway (:443)
```

---

### Component 1: Base Deployment Orchestration (`Deploy-All.ps1`)
- **Purpose**: Provides unified, modular automation for provisioning and configuring all Azure and Fabric resources across clinical, telemetry, imaging, ontology, and quality measure tiers.
- **Entry Points**:
  - `Deploy-All.ps1`: Primary end-to-end automation script.
  - `deploy-fabric-rti.ps1`: Fabric Eventhouse, Eventstream, and KQL deployment engine.
  - `phase-1/deploy.ps1`: Base Azure foundation and storage deployment.
  - `phase-1/deploy-fhir.ps1`: FHIR service and Synthea ingestion pipeline.
  - `phase-2/deploy-data-agents.ps1`: Clinical Data Agent publication.
  - `phase-4/deploy-ontology.ps1`: Fabric IQ Ontology deployment.
  - `phase-5/materialize_claims_quality.py`: Spark quality measure computation.
  - `phase-7/deploy-payer-rti.ps1`: Payer streaming infrastructure.
- **Inputs and Configuration**:
  - Required: `-FabricWorkspaceName`, `-Location`, `-AdminSecurityGroup` (unless `-Teardown` or continuation).
  - Mode switches: `-ScaffoldingOnly`, `-Teardown`, `-RunEval`.
  - Continuation switches: `-Phase2`, `-Phase3`, `-Phase4`, `-Phase5`, `-Phase7`.
  - Granular skips: `-SkipBaseInfra`, `-SkipFhir`, `-SkipDicom`, `-SkipFabric`, `-SkipSynthea`, `-SkipImaging`, `-SkipOntology`, `-SkipActivator`, `-SkipQualityMeasures`, `-SkipPhase7`, `-SkipPayerRti`, `-SkipPayerActivator`, `-SkipOpsAgent`, `-SkipDeviceAssoc`, `-SkipRtiPhase2`, `-SkipHdsPipelines`, `-SkipHdsSource`, `-SkipDataAgents`.
- **Behavior Contract**:
  1. Validates all Azure CLI and Fabric prerequisites before mutating any resources via `Preflight-Check.ps1`.
  2. Emits structured phase boundary events `@@PHASE|<id>|<label>|<stepCount>@@` consumed by UI and streaming logs.
  3. Launches HDS source deployment (`orchestrator/activities/deploy_hds_source.py`) in parallel with base Azure infrastructure to minimize deployment duration.
  4. Retries transient Fabric 403 `RequestDeniedByInboundPolicy` and 429 throttling errors with exponential backoff (`Test-P5FabricTransientError`).
  5. **Phase Switch Isolation**:
     - Bedside Activator (Phase 5 Step 9) runs only during full platform deployments or as the terminal step of standalone `-Phase4`. It does not run under `-Phase2`, `-Phase3`, `-Phase5`, or `-Phase7`.
     - `-Phase3` sets `$SkipPhase7 = $true`, preventing Phase 7 execution during imaging-only runs.
     - CLI switch `-Phase2` executes Phase 2 (Fabric RTI enrichment, DICOM shortcut, HDS pipelines, and Data Agents), then exits before Phase 3. It does not resume Phase 3 through Phase 7.
  6. **Evaluation Alignment**: Passes the seeded device-association count to `eval/deployment_eval_harness.py` via `--expected-device-associations`: 100, or 115 with `-SeedTcgaCohort`. It also passes `--resource-group` and `--subscription`. `-DeviceCount` sizes only the telemetry emulator; it does not change the expected count.
  7. Supports clean, pinned teardown deleting created Azure resource groups and Fabric items (`-Teardown`).
- **Verification Commands**:
  - Script AST syntax check: `pwsh -NoProfile -Command "[System.Management.Automation.Language.Parser]::ParseFile('Deploy-All.ps1', [ref]\$null, [ref]\$errors); if (\$errors) { throw \$errors }"`
  - Deploy-All AST tests (bedside activator guard, `-Phase3` Phase 7 skip, phase-switch evaluation, eval argument bindings, expected device count): `pwsh -NoProfile -File ./test_deploy_logic.ps1`
  - Parallel HDS logic test: `pwsh -NoProfile -File ./test_parallel_hds_deployment.ps1`
  - Retry logic verification: `pwsh -NoProfile -File ./test_phase6_retry_logic.ps1`
- **Known Limits**: Requires an active Fabric capacity (F2 or higher); capacity pausing blocks pipeline execution.
- **Status**: Production deployment engine. Phase switch isolation and eval argument alignment verified.

---

### Component 2: Environment Preflight & Toolchain Bootstrapping (`Preflight-Check.ps1`, `setup-prereqs.ps1`)
- **Purpose**: Validates local and cloud prerequisites non-destructively and provisions reproducible runtime environments for local development and hosted sandboxes.
- **Entry Points**:
  - `Preflight-Check.ps1`: Standalone preflight validation script.
  - `setup-prereqs.ps1`: Windows and macOS/Linux PowerShell toolchain bootstrapper.
  - `setup-prereqs.sh`: Bash bootstrapping wrapper.
  - `utilities/check_repository_data.py`: Pre-push git hook validating that no datasets or PHI are committed.
- **Inputs and Configuration**:
  - `-FabricWorkspaceName`, `-Location`, `-AdminSecurityGroup`, `-SkipImaging`, `-CheckOnly`.
  - Toolchain lockfiles: `orchestrator/requirements.lock`, `utilities/repository-data-requirements.lock`.
- **Behavior Contract**:
  1. Validates Azure CLI login, active tenant/subscription context, RBAC permissions, Entra group existence, Fabric capacity assignment, and required Fabric tenant switches.
  2. Emits a deterministic JSON result `{passed, checks, failures, warnings}` to stdout; exits with code 0 on pass, code 1 on failure. This JSON payload and exit code form the machine-readable contract consumed by the UI and local server (`run_preflight`). Note that `Deploy-All.ps1` preflight calls `exit 1` directly without emitting machine-readable JSON.
  3. **FabricDicomCohortingToolkit Auto-Clone Rule**: When Phase 3 imaging is required (`-not $SkipImaging -and ($Phase2 -or $Phase3 -or (-not $Phase4 -and -not $Phase5 -and -not $Phase7))`), `Preflight-Check.ps1` resolves the sibling path `../FabricDicomCohortingToolkit` and automatically clones `https://github.com/kfprugger/FabricDicomCohortingToolkit.git` if absent. If imaging is skipped, the toolkit repo is neither checked nor cloned.
  4. Pre-push hook: Configures `.githooks/pre-push` to run `utilities/check_repository_data.py`, blocking commits containing staged Parquet, Delta, or Synthea files.
- **Verification Commands**:
  - Parse verification: `pwsh -NoProfile -Command "[System.Management.Automation.Language.Parser]::ParseFile('Preflight-Check.ps1', [ref]\$null, [ref]\$errors); if (\$errors) { throw \$errors }"`
  - Toolchain check: `pwsh -NoProfile -File ./setup-prereqs.ps1 -CheckOnly`
- **Known Limits**: Windows on ARM64 requires Python 3.13 x64 under emulation due to pre-compiled `cryptography` wheel constraints.
- **Status**: Production toolchain standard. Downstream toolkit auto-clone aligned with `AGENTS.md`.

---

### Component 3: FHIR Foundation, Loader & Device Associations (`phase-1/`, `fhir-loader/`, `create-device-associations.py`)
- **Purpose**: Provisions Azure Health Data Services, generates synthetic longitudinal patient cohorts, loads FHIR R4 resource bundles with resilient HTTP retries, applies demo clinical enrichment, and associates patients with telemetry hardware.
- **Entry Points**:
  - `phase-1/deploy-fhir.ps1`: Azure FHIR service provisioning and export trigger.
  - `fhir-loader/load_fhir.py`: Multi-threaded FHIR bundle loader.
  - `synthea/apply_demo_enrichment.py`: Deterministic demo enrichment engine.
  - `create-device-associations.py`: FHIR `Device` resource generator and patient association linker.
- **Inputs and Configuration**:
  - `FHIR_SERVICE_URL`, `RESOURCE_GROUP`, `PATIENT_COUNT` (default 100), `TCGA_COHORT_COUNT` (15), `--as-of`, `--no-capacity-resume`.
- **Behavior Contract**:
  1. FHIR Provisioning: Creates Azure Health Data Services workspace and FHIR R4 service configured with managed identity RBAC.
  2. **Resilient HTTP Loader**: `fhir-loader/load_fhir.py` loads Synthea transaction bundles using `requests.Session` configured with `urllib3.util.retry.Retry`, retrying HTTP status codes `[429, 500, 502, 503, 504]` and transient connection errors with exponential backoff.
  3. **Enriched Synthetic Appointments**: `synthea/apply_demo_enrichment.py` seeds deterministic payer coverage, appointments, care encounters, conditions, and medication requests. All synthetic appointments carry a valid `Location` participant/reference to guarantee non-null `LocationKey` in downstream Healthcare Data Solutions (HDS) Provider Organization Analytics (POA) models.
  4. **Device Associations**: `create-device-associations.py` associates all 100 devices (`DEVICE_COUNT = 100`) with Masimo Radius-7 pulse-oximeters, cycling existing patients if needed so that no telemetry device is orphaned. No unmonitored cohort reserve exists in code.
- **Verification Commands**:
  - FHIR loader tests: `python3 -m unittest discover -s fhir-loader/tests`
  - Synthea enrichment tests: `python3 -m unittest discover -s synthea/tests`
- **Known Limits**: Server-side `$export` from FHIR service requires ADLS Gen2 storage with Storage Blob Data Contributor RBAC.
- **Status**: Production foundation. Session Retry on 429/503 and appointment Location verified.

---

### Component 4: DICOM Imaging & Healthcare Data Solutions (HDS 1.4.0) (`dicom-loader/`, `hds-source/`, `vendor/microsoft-hds/1.4.0/`)
- **Purpose**: Re-tags and ingests public The Cancer Imaging Archive (TCIA) cancer imaging studies, links them to FHIR patients via `ImagingStudy`, and deploys Microsoft Healthcare Data Solutions (HDS 1.4.0) medallion lakehouses (Bronze, Silver, Gold Observational Medical Outcomes Partnership [OMOP], Provider Organization Analytics [POA], Care Management Analytics [CMA]).
- **Entry Points**:
  - `dicom-loader/load_dicom.py`: TCIA study download, re-tagging, ADLS upload, and FHIR `ImagingStudy` creator.
  - `hds-source/Deploy-HdsSource.ps1`: Standalone HDS source build and deployment automation.
  - `orchestrator/activities/deploy_hds_source.py`: Orchestrator HDS background deployment activity.
  - `vendor/microsoft-hds/1.4.0/`: Vendored Microsoft Healthcare Data Solutions source assets and schemas.
  - `phase-2/seed_cma_sdoh.py`: SDOH demographic data seeder.
  - `phase-2/cma-report/`: Tokenized Care Management Analytics (CMA) TMDL model and PBIR report.
- **Inputs and Configuration**:
  - `-FabricWorkspaceName`, `-ValidateOnly`, `-ContractOnly`.
  - Spark Runtime: Fabric Runtime 1.3 (Spark 3.5).
  - Storage: OneLake shortcuts mapped to ADLS Gen2 `dcm` and `export` containers.
- **Behavior Contract**:
  1. **Strict Vendor Preservation**: Vendored Microsoft HDS 1.4.0 source code remains strictly unmodified under `vendor/microsoft-hds/1.4.0/`. Patched wheels and notebooks compile cleanly into temporary `.hds-build/1.4.0/`.
  2. **Direct Lake CMA Deployment**: CMA semantic model and report deploy directly from tokenized TMDL/PBIR (`phase-2/cma-report/`), substituting `__SQL_ENDPOINT__` and `__DATABASE_NAME__` with target CMA Gold lakehouse connection properties, bypassing deprecated vendor deployers.
  3. **Relational SDOH Seeding**: Seeds SDOH demographic tables into Gold lakehouse with one row per county/measure and subcategory key in `category_id`.
  4. Direct Lake shortcuts expose raw DICOM `.dcm` files and FHIR NDJSON files directly into Bronze Lakehouse without copying.
- **Verification Commands**:
  - DICOM loader tests: `python3 -m unittest discover -s dicom-loader/tests`
  - HDS source deployment tests: `python3 -m unittest tests.test_deploy_hds_source`
  - SDOH seeder tests: `python3 -m unittest phase-2/tests/test_seed_cma_sdoh.py`
- **Known Limits**: Fabric workspace must use Fabric Spark Runtime 1.3; Runtime 2.0 requires explicit downgrade.
- **Status**: Production medallion tier. Direct TMDL/PBIR deployment active.

---

### Component 5: Fabric IQ Ontology v2 TMDL (`phase-4/build_ontology_v2.py`, `phase-4/deploy-ontology.ps1`)
- **Purpose**: Generates and deploys Fabric IQ Ontology v2 items using Tabular Model Definition Language (TMDL), replacing the deprecated v1 JSON schema and establishing Direct Lake entity bindings over Gold Lakehouse tables.
- **Entry Points**:
  - `phase-4/build_ontology_v2.py`: TMDL generation compiler.
  - `phase-4/deploy-ontology.ps1`: Fabric REST API ontology publication script.
- **Inputs and Configuration**:
  - `-FabricWorkspaceName`, `-OntologyName` (`ClinicalDeviceOntology` or `DevicePayerOntology`), `-IncludeFhir`, `-IncludeDicom`, `-IncludeTelemetry`, `-IncludeGold`, `-ReplaceExisting`.
- **Behavior Contract**:
  1. `phase-4/build_ontology_v2.py` generates TMDL items: `database.tmdl` along with table, entity, and relationship TMDL files.
  2. Partitions use `mode: directLake` with `expressionSource: DatabaseQuery` binding to `dbo` lakehouse tables.
  3. Entities specify `backingTable`, `keyProperty`, and typed properties with deterministic UUIDv5 lineage tags.
  4. `ClinicalDeviceOntology` defines clinical core entities (Patient, Device, Encounter, Condition, MedicationRequest, Observation, ImagingStudy, DeviceAssociation). `DevicePayerOntology` adds Gold claims and payer entities (Claim, Payer, Diagnosis, PatientDiagnosis, MedAdherence, CareGap, PatientRisk, HighCostClaimant).
  5. `phase-4/deploy-ontology.ps1` publishes items via Fabric REST API (`/v1/workspaces/{id}/items`) with base64-encoded TMDL parts. This replaces the deprecated Fabric IQ v1 JSON ontology schema with declarative TMDL items and Direct Lake partition bindings.
- **Verification Commands**:
  - Ontology v2 unit tests: `python3 -m unittest orchestrator/tests/test_ontology_v2.py`
  - Script AST parse: `pwsh -NoProfile -Command "[System.Management.Automation.Language.Parser]::ParseFile('phase-4/deploy-ontology.ps1', [ref]\$null, [ref]\$errors); if (\$errors) { throw \$errors }"`
- **Known Limits**: Graph visualization in Fabric portal preview depends on tenant-level preview enablement.
- **Status**: Production ontology tier. Fully conforms to Fabric IQ v2 TMDL specification.

---

### Component 6: Fabric Data Agents & API-First Evaluation Harness (`phase-2/deploy-data-agents.ps1`, `eval/`)
- **Purpose**: Configures natural-language Fabric Data Agents grounded on lakehouses and ontologies, and provides an automated post-deployment evaluation harness proving that user-facing surfaces serve real data.
- **Entry Points**:
  - `phase-2/deploy-data-agents.ps1`: Data Agent creation and schema binding.
  - `eval/deployment_eval_harness.py`: Automated surface verification harness.
  - `eval/surface_checks.py`: Direct Lake DAX and KQL query probes.
  - `eval/graph_agent_check.py`: Ontology graph agent verification.
  - `eval/operations_agent_check.py`: Healthcare operations agent verification.
- **Inputs and Configuration**:
  - Harness flags: `--workspace`, `--json-out`, `--skip` (`agents`, `reports`, `rti`), `--no-capacity-resume`, `--expected-device-associations`.
  - Agent parameters: `-IncludeDicomImaging`, `-ReplaceExisting`.
- **Behavior Contract**:
  1. Deploys Patient 360, Clinical Triage, and Graph Data Agents with structured system instructions, schema bindings, and few-shot examples.
  2. Protocol Compliance: Data Agent evaluation queries agents via standard Fabric Model Context Protocol (MCP) JSON-RPC (`tools/list` and `tools/call`), avoiding deprecated OpenAI Assistants endpoints.
  3. Dynamic Capacity Resolution: Derives capacity ARM ID via Azure Resource Graph and auto-resumes paused capacity before evaluation unless `--no-capacity-resume` is supplied. The capacity check is SKU-agnostic (supporting any paid F-SKU F2 or higher), resuming whichever capacity backs the workspace.
  4. Surface Probes: Probes DAX expressions against Direct Lake models, checks Eventstream node status and event freshness in `TelemetryRaw` and `claims_events`, and verifies device association counts.
- **Verification Commands**:
  - Evaluation harness test suite: `python3 -m unittest eval/test_deployment_eval_harness.py`
  - Data agent QA tests: `python3 -m unittest orchestrator/tests/test_data_agent_qa.py`
- **Known Limits**: Agent polling can take up to 4 minutes per question during cold start on F2 capacities.
- **Status**: Production evaluation standard. MCP protocol compliance and dynamic device counts active.

---

### Component 7: Population Health & CMS Quality Measures (`phase-5/materialize_claims_quality.py`, `phase-5/cms-quality-report/`)
- **Purpose**: Computes 23 CMS quality measure tables, HCC risk adjustments, star ratings, and medication adherence facts via PySpark, and exposes a Direct Lake Power BI report.
- **Entry Points**:
  - `phase-5/materialize_claims_quality.py`: PySpark quality calculation script.
  - `phase-5/cms-quality-report/`: TMDL semantic model and PBIR report definitions.
- **Inputs and Configuration**:
  - Executed on Fabric Spark pool against Gold CMA Lakehouse.
  - Model: `Population Health & Quality Dashboard.SemanticModel`.
  - Report: `Population Health & Quality Dashboard.Report`.
- **Behavior Contract**:
  1. Materializes 23 Gold Delta tables into `healthcare1_msft_gold_cma`.
  2. Card Visual Safety: All 13 KPI cards across report pages project scalar DAX measures from `_Measures` table, preventing `Invalid Date` visual rendering crashes.
  3. **Relational Model Integrity**:
     - Semantic model relationships use a unique `dim_patient` table as the one-side in 1-to-many relationships (preventing fan-out multiplication errors from non-unique `agg_quality_measures.patient_id`).
     - `dim_hcc` contains exactly one unique row per `hcc_code`.
- **Verification Commands**:
  - Quality report tests: `python3 -m unittest orchestrator/tests/test_cma_model.py`
- **Known Limits**: Requires clinical Synthea and claim emulator tables populated prior to running materialization.
- **Status**: Production population health tier. Unique patient and HCC dimension keys verified.

---

### Component 8: Payer Real-Time Intelligence (RTI) Phase 7 (`phase-7/deploy-payer-rti.ps1`, `phase-7/claim-emulator/`)
- **Purpose**: Ingests streaming synthetic medical claims, evaluates real-time fraud and utilization scores, populates KQL tables, and powers Healthcare Operations Agents.
- **Entry Points**:
  - `phase-7/deploy-payer-rti.ps1`: Payer RTI deployment script.
  - `phase-7/claim-emulator/claim_emulator.py`: Claims generator application.
  - `phase-7/agent-grounding-backfills.ps1`: Claim summary and agent grounding seeder.
- **Inputs and Configuration**:
  - Event Hub: `claim-stream`.
  - Claim emulator: Container instance `claim-emulator-grp` emitting 120 claims/min.
  - Eventstream: `ClaimsRTIStream` routing to Eventhouse table `claims_events`.
- **Behavior Contract**:
  1. Provisions dedicated Azure Event Hub `claim-stream` and claim emulator ACI.
  2. Deploys Fabric Eventstream `ClaimsRTIStream` isolated from device telemetry stream (each topology owns its own `DefaultStream`).
  3. Ingests claims into Eventhouse KQL database, computing rolling utilization, readmission likelihood, and fraud flags.
  4. Backfills claim grounding summaries for Healthcare Operations Agent.
- **Verification Commands**:
  - Python compile check: `python3 -m py_compile phase-7/claim-emulator/claim_emulator.py`
  - Script AST parse: `pwsh -NoProfile -Command "[System.Management.Automation.Language.Parser]::ParseFile('phase-7/deploy-payer-rti.ps1', [ref]\$null, [ref]\$errors); if (\$errors) { throw \$errors }"`
- **Known Limits**: Continuous claim streaming accrues Event Hub and Eventhouse capacity consumption; stop emulator when demo concludes.
- **Status**: Production payer streaming tier.

---

### Component 9: Real-Time Alerts & Data Activator Reflexes (`scripts/deploy_clinical_activator.py`, `scripts/trigger_spo2_alert.py`)
- **Purpose**: Configures Fabric Data Activator Reflex items monitoring live KQL telemetry for SpO2 drops and vital anomalies, and provides automated alert trigger and stopwatch timing.
- **Entry Points**:
  - `scripts/deploy_clinical_activator.py`: Reflex definition compiler and deployer.
  - `scripts/trigger_spo2_alert.py`: SpO2 vital drop injector and stopwatch timer.
- **Inputs and Configuration**:
  - `--email`, `HLS_ALERT_EMAIL`, `EVENT_HUB_NAMESPACE` (parameter in `scripts/trigger_spo2_alert.py`; note `EVENTHUB_NAMESPACE` used in other scripts), `EVENTHOUSE_QUERY_URI`.
  - Reflex polling interval: 60 seconds (`executionIntervalInSeconds = 60`).
- **Behavior Contract**:
  1. Deploys `ClinicalAlertActivator` Reflex item using `kqlSource-v1` querying `fn_ClinicalAlerts(10)` for CRITICAL and URGENT SpO2 alerts. The reflex evaluates every 60 seconds (`executionIntervalInSeconds = 60`). Note: Fabric Activator does not enforce repeat suppression or cooldown logic in its rule or KQL query; repeat drops for a sustained low-SpO2 device match on consecutive evaluations.
  2. `scripts/trigger_spo2_alert.py` injects synthetic pulse oximeter drops into Event Hubs and records end-to-end delivery latency. Enforces a 10-minute deduplication window (`DEDUPE_COOLDOWN_SECONDS = 600` in `scripts/trigger_spo2_alert.py:42`) per device ID at the script level to prevent repeated alert injections from the same test runner; this does not gate Fabric Activator email dispatches. (Note: `Deploy-All.ps1:221` includes an `AlertCooldownMinutes` parameter defaulting to 15, but it is not passed to the clinical activator.) Delivery of Activator emails to `@jbatl.dev` addresses is currently blocked because `jbatl.dev` lacks MX and SPF records in public DNS.
  3. Execution boundary: Bedside activator is deployed during full platform runs or as the terminal step of standalone `-Phase4` only. It does not run under `-Phase2`, `-Phase3`, `-Phase5`, or `-Phase7`.
  4. **Databricks Alert Path**: An alternative clinical alert path exists in `azure-databricks/implementation/bundle/resources/sql.yml` and `src/silver_realtime.py`. It creates a Databricks SQL alert evaluating `clinical_alert_candidates` every 15 minutes, with a 15-minute suppression window (`retrigger_seconds: 900`) driven by `silver_realtime.py:155` (`is_in_cooldown`). Deciding whether Fabric Activator or Databricks SQL Alerts is the canonical alerting engine is an escalation item.
- **Verification Commands**:
  - Alert stopwatch tests: `python3 -m unittest orchestrator/tests/test_alert_stopwatch.py`
- **Known Limits**: Email dispatch requires tenant Exchange Online connector permissions and recipient consent; external recipients require tenant admin allowlisting.
- **Status**: Production alerting subsystem. Boundary isolation enforced.

---

### Component 10: Local Orchestrator Backend & Process Engine (`orchestrator/local_server.py`, `orchestrator/activities/`)
- **Purpose**: FastAPI web service providing local and hosted control plane: deployment execution, process supervision, streaming logs via SSE, preflight validation, SQLite persistence, and continuation logic.
- **Entry Points**:
  - `orchestrator/local_server.py`: Primary FastAPI application.
  - `orchestrator/activities/invoke_powershell.py`: Process supervisor and structured log parser.
  - `orchestrator/activities/addons.py`: Add-on background task runner.
  - `orchestrator/shared/database.py`: SQLite deployment registry.
  - `orchestrator/shared/hosted.py`: Hosted authentication and sandbox helpers.
- **Inputs and Configuration**:
  - Port: 7071 (hardcoded in `orchestrator/local_server.py:4161`).
  - Directories: `HLS_DATA_DIR` (defaults to `data/` if present, otherwise `.`), `HLS_SHARED_DATA_DIR` (`/data-share` in hosted), `AZURE_CONFIG_DIR`. Database file is `$HLS_DATA_DIR/orchestrator.db`; state file is `$HLS_DATA_DIR/orchestrator.state.json`.
  - API endpoints: `POST /api/deploy/start`, `POST /api/deploy/preflight`, `POST /api/deploy/{instance_id}/continue-failed` (resume generic failed run), `POST /api/deploy/{instance_id}/continue-phase7` (Phase 7 resume), `POST /api/deploy/{instance_id}/addons/databricks/continue` (Databricks add-on resume), `POST /api/deploy/{id}/cancel`, `GET /api/deploy/{id}/logs/stream`, `GET /api/stage-etas`.
- **Behavior Contract**:
  1. **Process Supervision & POSIX Cancellation**: Spawns `Deploy-All.ps1` in an isolated process session. On POSIX, launches with `start_new_session=True`; cancellation (`POST /api/deploy/{id}/cancel`) sends SIGTERM/SIGKILL to the entire process group via `os.killpg(os.getpgid(proc.pid), ...)`.
  2. **Robust Preflight Parsing**: `run_preflight` parses the final JSON document from PowerShell stdout and logs structured parse failures cleanly.
  3. **Stage-ETA Memory**: Computes per-stage median durations from successful runs (up to 20 samples per stage). Local runs store samples in runtime file `$HLS_DATA_DIR/stage_eta_samples.json`; hosted runs pool sample files read-only across sandboxes via `HLS_SHARED_DATA_DIR`. When >=3 samples exist for a given stage, the per-stage median replaces hardcoded estimates. Exposed via `GET /api/stage-etas`.
  4. **Shared Volume (`/data-share`) Architecture & Isolation**: Hosted Container App environments mount a shared Azure Files volume (`/data-share` via `HLS_SHARED_DATA_DIR`). Each feature has strict access rules: (a) Stage-ETA memory pools peer sandbox sample files read-only, while each sandbox writes its own sample file atomically (`stage_eta_{name}_{pid}.json`); (b) Database history import (`database.py:657-753`) imports prior run records read-only, strictly matching target `tenant_id` and `subscription_id`; (c) Rayfin imaging seed cache (`addons.py:838-842`) reads pre-built pipeline caches read-only when `HLS_HOSTED=1`, verified never to read in non-hosted environments. Replacing this shared mutable volume with a read-only snapshot or centralized metadata service is an escalation item.
  5. SQLite resilience: Operates locally with WAL mode in container temp storage to eliminate SMB locks; atomically snapshots database to `/data/orchestrator.db`.
- **Verification Commands**:
  - Backend unit tests: `PYTHONPATH=orchestrator python3 -m unittest discover -s orchestrator/tests -p "test_local_server_*.py"`
- **Known Limits**: Single deployment run per sandbox at a time; concurrent runs in the same sandbox are rejected.
- **Status**: Production backend engine. Process group cancellation, stage-ETA memory, and preflight parser active.

---

### Component 11: Orchestrator Web User Interface (`orchestrator-ui/`)
- **Purpose**: Responsive Material 3 single-page application providing guided deployment wizard, interactive preflight validation, real-time phase monitoring, and history tracking.
- **Entry Points**:
  - `orchestrator-ui/src/pages/DeployWizard.tsx`: Deployment wizard page.
  - `orchestrator-ui/src/pages/PhaseMonitor.tsx`: Progress monitor and streaming log viewer.
  - `orchestrator-ui/src/pages/Preflight.tsx`: Prerequisite validation page.
  - `orchestrator-ui/src/components/HostedSignIn.tsx`: Device-code authentication flyout component.
- **Inputs and Configuration**:
  - Build tool: Vite + React 18 + TypeScript + Emotion.
  - Serves from `/` on orchestrator port 7071 (or gateway domain).
- **Behavior Contract**:
  1. Wizard flow: Connect -> Configure -> Validate -> Review -> Deploy.
  2. **Device Sign-in Control**: Displays "Open Microsoft device sign-in" as a green button (`orchestrator-ui/src/components/HostedSignIn.tsx`) with one-click code copy and warning-colored token reissue button.
  3. Preflight errors: Displays clean error messages extracted from FastAPI 422 bodies via `errorMessageFromBody` rather than `[object Object]`.
  4. Stage progress: Consumes SSE stream (`/api/deploy/{id}/logs/stream`) rendering real-time phase markers `@@PHASE|<Phase>|<Label>|<StepCount>@@` and stage ETAs.
- **Verification Commands**:
  - UI build: `cd orchestrator-ui && npm run build`
- **Known Limits**: Build requires Node.js 18+; UI dist is served statically by FastAPI.
- **Status**: Production web UI. Device sign-in button and error formatting active.

---

### Component 12: Hosted Orchestrator & Gateway Architecture (`hosted/gateway/`, `hosted/sandbox/`, `hosted/infra/`, `hosted/Deploy-HostedOrchestrator.ps1`)
- **Purpose**: Enterprise multi-tenant hosting architecture running the orchestrator inside Azure Container Apps behind an authenticating reverse proxy gateway.
- **Entry Points**:
  - `hosted/gateway/app.py`: Gateway FastAPI web service and reverse proxy.
  - `hosted/gateway/policy.py`: Access rules, allowlist evaluation, and reaper calculations.
  - `hosted/gateway/lifecycle.py`: Container Apps sandbox manager.
  - `hosted/sandbox/Dockerfile`: Hardened sandbox container image definition.
  - `hosted/sandbox/entrypoint.sh`: Sandbox initialization script and hotfix unpacker.
  - `hosted/infra/main.bicep`: Infrastructure as Code ARM template.
  - `hosted/Deploy-HostedOrchestrator.ps1`: Operator release and deployment automation.
  - `hosted/HostedDeployHelper.psm1`: Profile and domain resolution helpers.
  - `hosted/profiles/jbatl.psd1`: JBATL reference deployment profile.
  - `hosted/profiles/example.psd1`: Template deployment profile.
- **Inputs and Configuration**:
  - Public URL: `https://hls.jbatl.dev`.
  - Resource group: `rg-hls-deployer` (westus2).
  - Gateway: `hls-gateway` with external HTTPS ingress and custom domain.
  - Sandboxes: `hls-sbx-{user.key}` (where `user.key` is first 12 hex chars of SHA256(`tid:oid`)), 2 vCPU / 4 GiB, max 5 concurrent.
  - Access policy parameters: `-AllowedDomains`, `-AllowedUsers`, `-AllowedTenants`, or profile PSD1 file.
- **Behavior Contract**:
  1. **Access Policy**: Admission evaluates the boolean rule: user is admitted iff `((tid, oid) in HLS_ALLOWED_USERS or (tid, email) in HLS_ALLOWED_USERS or tid in HLS_ALLOWED_TENANTS)`. Because `tid` is the home tenant, B2B guest accounts are not admitted through a tenant entry. The reference deployment at `https://hls.jbatl.dev` admits Microsoft employees (accounts authenticated in home tenant `72f988bf-86f1-41af-91ab-2d7cd011db47`) plus 3 explicit operator accounts (`joey@brakekat.com`, `joey@jbatl.dev`, `jbrakefield@microsoft.com` via `HLS_ALLOWED_USERS`). Self-hosters run `hosted/Deploy-HostedOrchestrator.ps1` from their own fork and approve their own domains via `-AllowedDomains` (which resolves each domain to its tenant GUID via OpenID discovery at deploy time), `-AllowedTenants`, or `-AllowedUsers`. Forks receive no default allowlist; Joey's values are an explicit JBATL profile. Fresh deployments refuse empty allowlists. Note that the runtime gateway enforces tenant and user lists; there is no gateway runtime domain rule.
  2. Header sanitization: Strips incoming `x-hls-*` headers and injects trusted identity headers (`x-hls-user-email`, `x-hls-user-oid`, `x-hls-user-tid`, `x-hls-gateway-key`).
  3. Single device-code sign-in: Spawns `az login --use-device-code` in sandbox; automatically delegates token context to Az PowerShell, eliminating double login.
  4. Auth seal: Encrypts MSAL refresh tokens and subscription profiles to `/data/.encrypted-azure-auth.bin` using AES-256-GCM with a 256-bit key derived via HKDF-SHA256 from `HLS_GATEWAY_KEY` and the user's `tid:oid`.
  5. **Security Model & Shared Storage**: Every sandbox mounts the entire `sandboxes` Azure Files share at `/data-share` (in addition to its own user-key subdirectory at `/data`). Cross-user isolation of history files relies on application code (peer SQLite databases are inspected read-only, importing only for a verified matching tenant+subscription), while Azure credentials are sealed with the per-sandbox key. This shared volume visibility is a known architectural limit.
  6. **Hosted-Only Seed Cache**: In hosted mode (`HLS_HOSTED=1`), Rayfin imaging seeds the OneLake patient imaging cohort from a pre-built cache on `/data-share`. Non-hosted runs always download and convert on the fly (verified by unit test `test_rayfin_imaging_uses_internal_cache_only_when_hosted_and_falls_back_to_on_the_fly_pipeline`).
  7. Idle reaper: Background task evicts sandboxes after 120 minutes of inactivity when active deployment runs equal zero. When reachability is unknown (sandbox unreachable, status not available, or `last_activity` is `None`), the reaper evaluates grace periods (15 minutes) and `active_runs`; if reachability cannot be determined and grace expires with zero runs, it evicts (fail-closed reaper).
- **Verification Commands**:
  - Gateway unit tests: `PYTHONPATH=. pytest hosted/gateway/tests`
  - Hosted deploy tests: `PYTHONPATH=. pytest hosted/tests`
  - Bicep validation: `az bicep build --file hosted/infra/main.bicep --outfile /tmp/hls-hosted-main.json`
- **Known Limits**: Cold-start sandbox provisioning takes 30–60 seconds; storage share is shared across sandboxes.
- **Status**: Production hosted infrastructure. Profile-based deployment and domain resolution active.

---

### Component 13: Optional Add-ons Architecture (Databricks, Rayfin Applications & Cardiology)
- **Purpose**: Extends core HLS deployment with Azure Databricks Lakeview analytics, Rayfin clinical web applications, and Caldova cardiology clinical decision support.
- **Entry Points**:
  - `orchestrator/activities/addons.py`: Add-on execution runner.
  - `azure-databricks/implementation/scripts/`: Databricks foundation, bundle, and validation scripts.
  - `azure-databricks/implementation/bundle/databricks.yml`: Databricks Asset Bundle definition.
  - `azure-databricks/implementation/bundle/resources/dashboards.yml`: AI/BI Lakeview dashboards definition.
  - `rayfin-imaging/`: Multimodal pathology and radiology viewer app.
  - `rayfin-health-command-center/`: Hospital operations command center app.
  - `rayfin-clinical-triage-app/`: Real-time bedside triage app.
- **Inputs and Configuration**:
  - Add-on toggles: `deploy_databricks`, `deploy_rayfin_apps`, `deploy_cardiology`.
  - Serialized execution order: `cardiology` -> `rayfin` -> `databricks` (dict insertion order in `orchestrator/activities/addons.py:25-33`, verified by `test_addons.py`).
  - Environment variable: `WARDFLOW_ROOT`.
- **Behavior Contract**:
  1. Post-completion independence: Add-ons execute only after core Phases 1–7 complete; add-on failures do not invalidate the core deployment.
  2. **WARDFLOW_ROOT Resolver**: Resolves via `WARDFLOW_ROOT` env var, then sibling directory `../wardflow`, then legacy developer path `/git/worktrees/wardflow-jb-dev` (`orchestrator/activities/addons.py:943-946`). If WardFlow is absent, Rayfin skips the persona app with an informational warning and proceeds; cardiology fails fast with an actionable error naming `WARDFLOW_ROOT`.
  3. **Databricks Alert Recipient**: If the alert recipient is not a registered workspace user, Databricks drops the recipient, deploys the alert in `PAUSED` status, and surfaces a run warning.
  4. Rayfin imaging cache: Non-hosted runs (`HLS_HOSTED=0`) always download and convert imaging slides on the fly; hosted runs (`HLS_HOSTED=1`) read from the shared cache on `/data-share`.
  5. Rayfin publishable keys: Client-side keys (`publishable_key` in `rayfin.yml`) are stripped by `orchestrator/activities/addons.py:1180-1184` for fresh deployments.
- **Verification Commands**:
  - Add-on runner tests: `python3 -m unittest orchestrator/tests/test_addons.py`
  - Databricks interop tests: `pytest azure-databricks/implementation/tests/test_onelake_interop_proof.py`
- **Known Limits**: Total runtime is cumulative (15–25 minutes); cardiology requires private WardFlow source repository.
- **Status**: Production add-on subsystem. WARDFLOW_ROOT resolver and Databricks alert warnings active.

---

### Component 14: Comprehensive Multi-Tenant Teardown Engine (`Teardown-All.ps1`, `orchestrator/shared/full_teardown.py`)
- **Purpose**: Deterministic, subscription-pinned teardown of Azure, Fabric, and Databricks resources created by a deployment, protecting shared infrastructure.
- **Entry Points**:
  - `Teardown-All.ps1`: Interactive and headless operator CLI script.
  - `orchestrator/shared/full_teardown.py`: Core ownership-aware planning and deletion engine.
  - `orchestrator/shared/teardown_scan.py`: Candidate discovery and filtering.
- **Inputs and Configuration**:
  - `-SubscriptionId`: Deployment subscription. Required unless `HLS_SUBSCRIPTION_ID` or the deployment state file supplies it; the script aborts if none resolve (default az account subscription is never used). `-ExpectedTenantId` (fails closed on mismatch), `-FabricWorkspaceName`, `-ResourceGroupName`, `-Plan` (dry-run preview), `-Force` (skips confirmation prompt).
- **Behavior Contract**:
  1. Pinning & safety: Refuses execution if subscription or tenant mismatch; protected resource types (such as `Microsoft.Fabric/capacities` and `rg-hls-deployer`) are never deleted.
  2. Ordered teardown: Front-end Rayfin apps -> Databricks Unity Catalog objects -> Fabric connections -> Workspace identity -> Fabric workspace -> Front-end RGs -> Main RG.
  3. **Orphaned Companion Cleanup**: Deletes orphaned companion items (`UserDataFunction` and `SQLDatabase`) for all known Rayfin apps (`KNOWN_RAYFIN_APPS`) even if the parent `AppBackend` was deleted previously.
  4. Capacity preservation: Teardown cleans items but does not pause or delete the shared Fabric capacity.
- **Verification Commands**:
  - Teardown unit tests: `python3 -m unittest orchestrator/tests/test_full_teardown.py`
  - Parse verification: `pwsh -NoProfile -Command "[System.Management.Automation.Language.Parser]::ParseFile('Teardown-All.ps1', [ref]\$null, [ref]\$errors); if (\$errors) { throw \$errors }"`
- **Known Limits**: Lakehouse/Eventhouse endpoints must be reachable to discover TDS/Eventhouse-only front ends; provide explicit `-FrontEndResourceGroup` if capacity is paused during teardown.
- **Status**: Operational teardown engine. Rayfin orphan companion cleanup active.

---

### Component 15: Public Milestone Tickets & Roadmap (`specs/tickets/BOARD.md`, tickets 001–013)
- **Purpose**: Modular capability milestones demonstrating zero-copy data virtualization, multimodal clinical imaging, and governed AI-assisted data retrieval across Fabric and Databricks.
- **Entry Points**:
  - `specs/tickets/BOARD.md`: Roadmap tracking board.
  - `specs/tickets/001-local-demo-dataset/`: Local demo dataset ticket assets.
  - `specs/tickets/002-tcga-synthetic-ingest/`: TCGA synthetic ingest ticket assets.
  - `specs/tickets/003-zero-copy-proof/`: Zero-copy virtualization proof ticket assets.
  - `specs/tickets/004-realtime-alert-stopwatch/`: Real-time alert stopwatch ticket assets.
  - `specs/tickets/005-data-agent-qa/`: Data agent Q&A ticket assets.
  - `specs/tickets/006-phi-persona-views/`: Role-based PHI persona views ticket assets.
  - `specs/tickets/007-standards-view/`: Standards interoperability view ticket assets.
  - `specs/tickets/008-imaging-hero/`: Multimodal imaging hero ticket assets.
  - `specs/tickets/009-plain-language-copy/`: Plain language clinical copy ticket assets.
  - `specs/tickets/010-databricks-interop/`: Azure Databricks lakehouse interop ticket assets.
  - `specs/tickets/011-demo-packaging/`: Presentation assets and packaging ticket assets.
  - `specs/tickets/012-orchestrator-wiring/`: Orchestrator add-on wiring ticket assets.
  - `specs/tickets/013-data-agent-live-fix/`: Data agent live fix ticket assets.
- **Milestone Overview**:
  - `001-local-demo-dataset`: 15 deterministic synthetic patient Parquet files across clinical, genomics, and imaging silos with exact schema compatibility for DuckDB and Direct Lake.
  - `002-tcga-synthetic-ingest`: Seeds multimodal records into clinical FHIR, DICOM imaging metadata, and genomic variants without altering baseline Synthea configurations (`synthea/seed_tcga_cohort.py`).
  - `003-zero-copy-proof`: Demonstrates clinical triage and imaging analytics reading identical Delta tables in OneLake without copying.
  - `004-realtime-alert-stopwatch`: Emits device telemetry drops to Azure Event Hubs and measures latency through Fabric Activator alerts within a 60-second bounded window (NFR-1 budget; `scripts/trigger_spo2_alert.py`).
  - `005-data-agent-qa`: Exposes natural-language query endpoints over Lakehouse tables with schema validation (`scripts/verify_data_agent_qa.py`).
  - `006-phi-persona-views`: Enforces OneLake data access security, permitting clinical detail to nurse personas while masking direct identifiers and restricting PACS shortcuts for researcher personas (`scripts/manage_researcher_persona.py`).
  - `007-standards-view`: Validates deterministic mapping from HL7 FHIR and DICOM PS 3.10 formats into flattened Lakehouse silver tables.
  - `008-imaging-hero`: Renders synchronized CT slices, pathology slides, and genomic mutation panels side-by-side in Rayfin frontend views.
  - `009-plain-language-copy`: Formats clinical and technical diagnostic messages into clinician-ready terminology.
  - `010-databricks-interop`: Confirms Azure Databricks Serverless compute queries identical OneLake Delta Lake tables using registered Unity Catalog external locations (`azure-databricks/implementation/scripts/09-onelake-interop-proof.py`).
  - `011-demo-packaging`: Automated presentation assets and talk tracks for 60-second and 5-minute technical demonstrations.
  - `012-orchestrator-wiring`: Integrates CLI demonstration tools from tickets 002, 004, 006, and 010 into the automated deployment orchestrator.
  - `013-data-agent-live-fix`: Migrates Data Agent evaluation to standard Fabric MCP JSON-RPC protocol.
- **Verification Commands**:
  - Multi-ticket unit tests:
    ```bash
    python3 -m unittest \
      synthea/tests/test_seed_tcga_cohort.py \
      orchestrator/tests/test_alert_stopwatch.py \
      orchestrator/tests/test_phi_persona.py \
      azure-databricks/implementation/tests/test_onelake_interop_proof.py
    ```
- **Known Limits**: Activator email dispatch requires tenant Exchange Online connector permissions; interactive MFA gate applies to persona denial tests in strict tenants; video rendering produces silent presentation track.
- **Status**: Public milestone framework. Roadmap tracking board maintained in `specs/tickets/BOARD.md`.

---

## Alternatives

### 1. Monolithic Procedural PowerShell vs Modular Orchestration
- **Alternative**: Maintain a single large monolithic PowerShell script without a REST backend or modular activity runners.
- **Why it lost**: Monolithic scripts cannot support web UI progress streaming (SSE), cross-sandbox history sharing, hotfix archive injection, or fine-grained phase continuations.

### 2. Fabric Ontology v1 JSON Schema vs Ontology v2 TMDL
- **Alternative**: Continue using Microsoft Fabric Ontology v1 JSON schema definitions.
  - **Why it lost**: Fabric IQ retired v1 JSON ontology APIs in favor of Tabular Model Definition Language (TMDL). TMDL enables version-controlled, declarative entity and relationship definitions with Direct Lake partition bindings (replacing deprecated v1 JSON APIs).

### 3. Container App Device Login vs Stored Service Principal Secrets
- **Alternative**: Require hosted portal users to supply long-lived Azure Service Principal client secrets.
- **Why it lost**: Storing external customer credentials introduces unacceptable security risk and credential management overhead. Single-device-code authentication with AES-256-GCM auth seals isolates credentials to ephemeral user sandboxes.

---

## Risks

| Risk | Severity | Impact | Mitigation |
|---|---|---|---|
| **Shared SMB Share Isolation** | High | Multi-user sandboxes mount the shared `sandboxes` volume at `/data-share`. Malicious or buggy container code could attempt cross-tenant file inspection. | Sandboxes run as non-root UID/GID 10001; peer SQLite databases are opened read-only; history import runs only when target tenant ID and subscription ID match; Azure credentials are encrypted with per-sandbox keys derived from `HLS_GATEWAY_KEY` and user `tid:oid`. |
| **Fabric Capacity Billing Spike** | Medium | Continuous streaming telemetry and high-frequency claim generation accrue capacity consumption charges on paid Fabric F-SKUs. | Emulators are deployed as Azure Container Instances that can be stopped immediately; eval harness supports `--no-capacity-resume` to prevent unintended auto-resuming. |
| **Transient Cloud API Throttling** | Medium | Fabric REST API returns 403 `RequestDeniedByInboundPolicy` or 429 throttling during rapid resource provisioning. | `Deploy-All.ps1` and `orchestrator/activities/deploy_hds_source.py` implement exponential backoff retry loops (`Test-P5FabricTransientError`). |
| **Orphaned Compute Resources** | Medium | Front-end web apps or Databricks Unity Catalog bindings left behind after workspace deletion accrue storage and hosting costs. | `Teardown-All.ps1` executes dependency-ordered teardown, specifically purging orphaned companion items (`UserDataFunction`, `SQLDatabase`) for all `KNOWN_RAYFIN_APPS`. |

---

## Decisions & Assumptions

| ID | Decision or assumption | Why | By |
|---|---|---|---|
| D1 | Access to `https://hls.jbatl.dev` evaluates the boolean rule: admitted iff `((tid, oid) in HLS_ALLOWED_USERS or (tid, email) in HLS_ALLOWED_USERS or tid in HLS_ALLOWED_TENANTS)`. Admits `@microsoft.com` accounts in home tenant `72f988bf-86f1-41af-91ab-2d7cd011db47` plus 3 operator accounts (`joey@brakekat.com`, `joey@jbatl.dev`, `jbrakefield@microsoft.com`). B2B guests are not admitted via tenant entry. | Restricts reference deployment to verified organization members while supporting operators. | Joey / Lead |
| D2 | Self-hosted deployments approve their own tenants/domains via `-AllowedDomains`, `-AllowedUsers`, or profile PSD1 files; forks receive no default allowlist. | Ensures forks fail closed without inheriting hardcoded operator identities. | Joey / Lead |
| D3 | Fabric IQ Ontology uses v2 TMDL format (`phase-4/build_ontology_v2.py`) with Direct Lake partitions. | Replaces deprecated Fabric IQ v1 JSON ontology schema and aligns with Fabric IQ GA platform standards. | Lead |
| D4 | Bedside Activator alerts run only on full platform or standalone `-Phase4` runs (`-Phase2` executes Phase 2 and exits before Phase 3). | Prevents alert configuration runs during imaging-only (`-Phase3`) or quality-only (`-Phase5`) runs. | Lead |
| D5 | Teardown preserves Fabric capacities without pausing them. | Capacities are shared across workspaces; pausing capacity could disrupt external workloads. | Joey / Lead |
| D6 | Non-hosted Rayfin imaging runs always download and convert slides on the fly (`HLS_HOSTED=0`). | Protects private internal cache locations while keeping public accelerator fully functional. | Joey / Lead |
| D7 | Databricks alert recipient dropped if not a workspace user, with alert left PAUSED and warning displayed. | Prevents Databricks Asset Bundle deployment failure on external email addresses. | Lead |
| D8 | Process group cancellation on POSIX (`start_new_session=True` + `os.killpg`). | Ensures child PowerShell processes terminate completely when cancelled from web UI. | Lead |

---

## Open questions

*(None. All product decisions, allowlist configurations, and architectural boundaries were settled in the review triage).*

---

## Implementation plan

- `specs/README.md` (create): Full component specification following EGM spec standard §3.
- `README.md` (modify): Link `specs/README.md` in Operations references and top-level navigation.
- `hosted/README.md` (modify): Correct storage mount description (`/data-share`), state cross-sandbox security model, and verify allowlist parameters.

---

## Verification

Execute the following offline commands from the repository root to verify syntax, contracts, and component integrity:

### 1. PowerShell Script AST Checks
```bash
pwsh -NoProfile -Command "
  \$scripts = @(
    'Deploy-All.ps1',
    'Preflight-Check.ps1',
    'setup-prereqs.ps1',
    'Teardown-All.ps1',
    'deploy-fabric-rti.ps1',
    'phase-1/deploy.ps1',
    'phase-1/deploy-fhir.ps1',
    'phase-2/deploy-data-agents.ps1',
    'phase-4/deploy-ontology.ps1',
    'phase-7/deploy-payer-rti.ps1',
    'hosted/Deploy-HostedOrchestrator.ps1'
  )
  foreach (\$s in \$scripts) {
    \$errors = \$null
    [System.Management.Automation.Language.Parser]::ParseFile(\$s, [ref]\$null, [ref]\$errors)
    if (\$errors) { throw \"Syntax error in \$(\$s): \$errors\" }
  }
  Write-Host 'All PowerShell scripts parsed cleanly.' -ForegroundColor Green
"
pwsh -NoProfile -File ./test_deploy_logic.ps1
```

### 2. Infrastructure as Code (Bicep) Validation
```bash
az bicep build --file hosted/infra/main.bicep --outfile /tmp/hls-hosted-main.json
```

### 3. Hosted Gateway & Deployment Unit Tests
```bash
PYTHONPATH=. pytest hosted/gateway/tests
PYTHONPATH=. pytest hosted/tests
```

### 4. Orchestrator Backend & Add-on Tests
```bash
PYTHONPATH=orchestrator python3 -m unittest orchestrator/tests/test_addons.py
PYTHONPATH=orchestrator python3 -m unittest orchestrator/tests/test_full_teardown.py
PYTHONPATH=orchestrator python3 -m unittest orchestrator/tests/test_ontology_v2.py
PYTHONPATH=orchestrator python3 -m unittest orchestrator/tests/test_alert_stopwatch.py
PYTHONPATH=orchestrator python3 -m unittest orchestrator/tests/test_phi_persona.py
```

### 5. Multi-Ticket Roadmap Milestone Tests
```bash
python3 -m unittest \
  synthea/tests/test_seed_tcga_cohort.py \
  azure-databricks/implementation/tests/test_onelake_interop_proof.py
```

### 6. React Web UI Build Verification
```bash
cd orchestrator-ui && npm run build
```

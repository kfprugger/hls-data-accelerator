# HLS Data Accelerator Component Specification

Status: Needs decision · Date: 2026-11-13
Repo roots: `.` (this repository)

## Problem

Deploying connected healthcare data platforms across Azure and Microsoft Fabric is fragmented and prone to integration drift. Developers and clinical engineering teams typically assemble disparate prototypes: a standalone FHIR server, an isolated DICOM PACS viewer, an independent streaming telemetry dashboard, or disconnected Power BI reports. The seams between these systems—data normalization, real-time ingestion, multimodal linkage, governed semantic modeling, and agentic workflows—are fragile and frequently fail in production.

Existing reference architectures suffer from several critical shortcomings:
1. **Scattered Control Planes:** Azure infrastructure, Fabric items, and Databricks workspaces require separate command-line invocations without unified preflight validation, structured progress streaming, or reliable continuation mechanisms.
2. **Fragile Data Seams:** Ingestion pipelines fail silently on schema mismatches, duplicate dimensions, missing location participants, and concurrent lakehouse writes.
3. **Weak Operational Verification:** Deployments routinely report success when cloud resources are provisioned, even though underlying Direct Lake semantic models, Data Agents, or Eventstreams remain empty, unconfigured, or unqueryable.
4. **Coarse-Grained Teardown:** Cleanup scripts frequently leave behind orphaned companion items or risk deleting shared Fabric capacities and hosting infrastructure.

This specification defines the complete, verified component architecture of the HLS Data Accelerator as unified by the November 2026 review. Success is measured by fail-closed preflight checks, zero swallowed pipeline errors, end-to-end API verification of rendered surfaces, isolated multi-tenant hosted execution, and deterministic, ownership-pinned resource teardown.

| Shortcoming / Failure Mode | Addressing Components | Verification Reference |
|---|---|---|
| **1. Scattered Control Planes** | Component 1 (`Deploy-All.ps1`), Component 2 (`Preflight-Check.ps1`), Component 10 (`orchestrator/local_server.py`), Component 11 (`orchestrator-ui/`), Component 12 (`hosted/`) | See [Verification §1, §3, §4, §6](#verification) |
| **2. Fragile Data Seams** | Component 3 (`fhir-loader`, `synthea`), Component 4 (`dicom-loader`, `hds-source`), Component 5 (Fabric IQ Ontology v2 TMDL), Component 7 (CMS Quality Measures), Component 8 (Payer RTI) | See [Verification §4, §5](#verification) |
| **3. Weak Operational Verification** | Component 6 (`eval/deployment_eval_harness.py`), Component 9 (`scripts/trigger_spo2_alert.py`), Component 15 (Milestone Tickets) | See [Verification §4, §5, §6](#verification) |
| **4. Coarse-Grained Teardown** | Component 14 (`Teardown-All.ps1`, `orchestrator/shared/full_teardown.py`) | See [Verification §1, §4](#verification) |

---

## Goals / Non-goals

### Goals
- **Unified Healthcare Control Plane:** Provide a single local and hosted control plane (`Deploy-All.ps1`, FastAPI `orchestrator/local_server.py`, and React UI `orchestrator-ui/`) managing end-to-end deployment across clinical FHIR, DICOM imaging, streaming vitals, CMS quality measures, and payer operations.
- **Fail-Closed Verification:** Enforce deterministic preflight checks (`Preflight-Check.ps1`), pipeline row-count gates (`-RequireBronzeClinicalFhir`, `-RequireBronzeImagingDicom`), and post-deployment evaluation (`eval/deployment_eval_harness.py` when `-RunEval` is passed) validating that Direct Lake models, Data Agents, and Eventstreams serve live data.
- **Governed Semantic Intelligence:** Replace retired legacy schemas with Fabric IQ Ontology v2 TMDL (`phase-4/build_ontology_v2.py`, `phase-4/deploy-ontology.ps1`) backed by Direct Lake tables.
- **Resilient Continuation & Phase Recovery:** Support targeted phase continuation (`-Phase2`, `-Phase3`, `-Phase4`, `-Phase5`, `-Phase7`) with strict isolation, skipping succeeded steps only when live prerequisites are verified. CLI switch `-Phase5` executes Phase 6 CMS quality measures.
- **Secure Multi-Tenant Hosting:** Provide an Azure Container Apps gateway (`hosted/gateway/`) and per-user isolated sandboxes (`hosted/sandbox/`) with tenant-level OpenID discovery, single device-code sign-in, AES-256-GCM auth seals, and cross-sandbox history synchronization.
- **Modular Add-on Ecosystem:** Enable clean post-deployment addition of Azure Databricks AI/BI Lakeview dashboards (`azure-databricks/`), Project Rayfin clinical imaging applications (`rayfin-imaging/`), and Caldova cardiology clinical decision support without invalidating core platform status.
- **Safe, Pinned Teardown:** Deliver subscription-pinned, ownership-aware teardown (`Teardown-All.ps1`, `orchestrator/shared/full_teardown.py`) that purges deployment-bound front ends, Databricks UC objects, and Fabric items without disrupting shared capacities.

### Non-goals
- **Production PHI Hosting:** This accelerator is strictly designed for synthetic Synthea data and re-tagged public TCIA imaging. It is not a HIPAA-certified production PHI landing zone.
- **Medical Device Certification:** The platform and associated triage tools are demonstration accelerators, not software as a medical device (SaMD) or clinical decision-support products.
- **Direct Workspace Private Link (WSPL) Automation:** Automated provisioning of Fabric Workspace Private Link endpoints under default-deny VNet policies remains an opt-in infrastructure phase requiring customer network coordination.
- **Universal Multi-Replica State Synchronization:** Caldova cardiology platform state operates as an in-process singleton, requiring single-replica container deployment.

---

## Journeys

### Journey 1: Full Automated Healthcare Estate Deployment
- **Given** an authorized operator with Contributor and User Access Administrator roles on an Azure subscription, an active Microsoft Fabric F-SKU capacity (F2 or higher), an Entra ID admin security group, sibling checkouts `../FabricDicomCohortingToolkit` (and `../wardflow` when cardiology is deployed), and network access to GitHub.
- **When** the operator runs `pwsh -NoProfile -File ./Deploy-All.ps1 -FabricWorkspaceName 'med-prod' -Location 'westus2' -AdminSecurityGroup 'HlsAdmins' -RunEval`.
- **Then** `Preflight-Check.ps1` validates local tools and cloud quotas; Phase 1 provisions Azure Health Data Services and starts HDS source compilation in parallel; Synthea bundles and re-tagged The Cancer Imaging Archive (TCIA) DICOM studies are ingested; Phase 2 provisions Azure Event Hubs, Masimo device telemetry emulators, Fabric Eventstreams, and KQL tables; Phase 3 deploys DICOM shortcuts and HDS medallion pipelines; Phase 4 publishes Fabric IQ Ontology v2 TMDL items and binds Data Agents; Phase 5 deploys bedside Activator alert reflexes; Phase 6 materializes 23 Centers for Medicare & Medicaid Services (CMS) quality measure tables; Phase 7 launches payer claim streams and scoring; and optional `eval/deployment_eval_harness.py` validates operational surfaces.

### Journey 2: Continuation and Phase Recovery
- **Given** a previous deployment where Phase 1 and Phase 2 completed successfully, but downstream steps were halted due to an external network interruption.
- **When** the operator restarts deployment using a targeted phase switch (`-Phase3`, `-Phase4`, `-Phase5`, `-Phase7`) or selects "Resume run" via `/api/deploy/{instance_id}/continue-failed` in the web UI.
- **Then** the deployment engine inspects runtime deployment state JSON files and verifies live cloud prerequisites. In the CLI, `-Phase2` re-executes Phase 2 (Fabric Real-Time Intelligence enrichment) and Phase 3 HDS pipelines, exiting before downstream steps; Data Agents are skipped under `-Phase2` unless `-SkipOntology` is passed because `ClinicalDeviceOntology` deploys in Phase 4. Resuming downstream phases requires targeted phase switches (`-Phase3` for imaging toolkit, `-Phase4` for ontology and bedside Activator, `-Phase5` for CMS quality measures, `-Phase7` for payer RTI) or the web UI continuation endpoints.

### Journey 3: Hosted Sandbox Lifecycle and Authentication
- **Given** an approved user navigating to `https://hls.jbatl.dev`.
- **When** the user authenticates via Microsoft Entra ID OIDC through `hls-gateway` with authority `https://login.microsoftonline.com/organizations`.
- **Then** the gateway evaluates the boolean admission rule: admitted iff `(tid, oid)` or `(tid, email)` is in `HLS_ALLOWED_USERS`, or home `tid` is in `HLS_ALLOWED_TENANTS`. Because authority is `/organizations`, `tid` is the authenticating home tenant. Reference deployment access admits accounts whose home tenant is the Microsoft corporate tenant `72f988bf-86f1-41af-91ab-2d7cd011db47` (microsoft.com work accounts), plus three named operator accounts. B2B guest accounts are not admitted through a tenant entry. Self-hosters approve domains with `-AllowedDomains` (domain resolves to a tenant via OpenID discovery at deploy time; approving a domain admits that whole tenant; consumer Microsoft-account tenants are refused). An unreachable sandbox records `unreachable_since` and evicts only after that timestamp exceeds `HLS_IDLE_MINUTES` (default 120m); unknown activity fails closed by retaining the sandbox.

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
- **Phase Execution & Switch Mapping**:
  | Phase | Script Label | Contents | CLI Switch | Entry Script |
  |---|---|---|---|---|
  | 1 | Data Fabric Foundation | Azure foundation, Health Data Services, FHIR ingestion, Bronze Lakehouse, HDS Source Deploy | *(default)* | `phase-1/deploy.ps1`, `phase-1/deploy-fhir.ps1` |
  | 2 | Active Patient Telemetry | Event Hubs, Masimo pulse oximeter emulator, Eventhouse, Eventstream, KQL tables | `-Phase2` *(partial)* | `deploy-fabric-rti.ps1` |
  | 3 | HDS Bridge + Row Gates | OneLake DICOM shortcut, HDS pipelines (FHIR & DICOM silver/gold tables), Cohorting Agent, DICOM Viewer | `-Phase2` *(pipelines)*, `-Phase3` *(toolkit)* | `Deploy-All.ps1`, `FabricDicomCohortingToolkit/Deploy-DataAgent.ps1` |
  | 4 | Semantic Intelligence & UX | Fabric IQ Ontology v2 TMDL (`ClinicalDeviceOntology`), Data Agent ontology binding | `-Phase4` | `phase-4/deploy-ontology.ps1` |
  | 5 | Bedside Alerting & Action | Fabric Data Activator Bedside SpO2 reflex (`fn_ClinicalAlerts`) | `-Phase4` *(terminal step)* | `scripts/deploy_clinical_activator.py` |
  | 6 | Population Health & Quality | 23 CMS quality measure tables, Power BI Direct Lake report | `-Phase5` | `phase-5/materialize_claims_quality.py` |
  | 7 | Payer RTI & Ops | Claim Event Hub, claim emulator, ClaimsRTIStream, Eventhouse `claims_events`, agent backfills | `-Phase7` | `phase-7/deploy-payer-rti.ps1` |
- **Inputs and Configuration**:
  - Required: `-FabricWorkspaceName`, `-Location`, `-AdminSecurityGroup` (unless `-Teardown` or continuation).
  - Mode switches: `-ScaffoldingOnly`, `-Teardown`, `-RunEval`.
  - Continuation switches: `-Phase2`, `-Phase3`, `-Phase4`, `-Phase5`, `-Phase7`.
  - Demonstration parameters: `-SeedTcgaCohort <bool>` (default `$false`), `-DeviceCount <int>`, `-PatientCount <int>`.
  - Alert parameters: `-AlertEmail <string>`, `-AlertCooldownMinutes <int>` (default 10), `-AlertTierThreshold <string>` (`WARNING`, `URGENT`, `CRITICAL`; default `URGENT`), `-PayerOpsEmail <string>`.
  - Row-count gates: `-RequireBronzeClinicalFhir`, `-RequireBronzeImagingDicom`.
  - Identity & Subscription guards: `-ExpectedSubscriptionId`, `-ExpectedTenantId`.
  - Granular skips: `-SkipBaseInfra`, `-SkipFhir`, `-SkipDicom`, `-SkipFabric`, `-SkipSynthea`, `-SkipImaging`, `-SkipOntology`, `-SkipActivator`, `-SkipQualityMeasures`, `-SkipPhase7`, `-SkipPayerRti`, `-SkipPayerActivator`, `-SkipOpsAgent`, `-SkipDeviceAssoc`, `-SkipRtiPhase2`, `-SkipHdsPipelines`, `-SkipHdsSource`, `-SkipDataAgents`.
- **Behavior Contract**:
  1. Validates all Azure CLI and Fabric prerequisites before mutating any resources via `Preflight-Check.ps1`.
  2. Emits structured phase boundary events `@@PHASE|<id>|<label>|<stepCount>@@` consumed by UI and streaming logs.
  3. Launches HDS source deployment (`orchestrator/activities/deploy_hds_source.py`) in parallel with base Azure infrastructure to minimize deployment duration.
  4. Retries transient Fabric 403 (policy-denied or message-only Forbidden, not AuthorizationFailed) and 429/5xx errors via `Test-P5FabricTransientError` with linear backoff (15s × attempt, cap 90s). Generic steps use exponential backoff (10s × 2^n, cap 120s).
  5. **Phase Switch Isolation**:
     - Bedside Activator runs during full platform deployments or as the terminal step of standalone `-Phase4`. It does not run under `-Phase2`, `-Phase3`, `-Phase5`, or `-Phase7`.
     - `-Phase3` sets `$SkipPhase7 = $true`, preventing Phase 7 execution during imaging-only runs.
     - CLI switch `-Phase2` executes Phase 2 RTI enrichment and Phase 3 HDS pipelines, then exits before downstream steps. Data Agents run under `-Phase2` only when `-SkipOntology` is passed; otherwise they defer to `-Phase4`.
     - CLI switch `-Phase5` executes Phase 6 CMS Quality & Claims, skipping Phases 1–5 and 7.
  6. **Evaluation Alignment**: Opt-in switch `-RunEval` executes `eval/deployment_eval_harness.py`. Evaluation passes `--expected-device-associations` (100, or 115 with `-SeedTcgaCohort $true`), `--resource-group`, and `--subscription`. Evaluation failure emits a warning and does not block deployment completion.
  7. **Teardown Delegation**: `-Teardown` delegates directly to `Teardown-All.ps1` with `-FabricWorkspaceName`, `-ResourceGroupName`, `-SubscriptionId $ExpectedSubscriptionId`, and `-ExpectedTenantId $ExpectedTenantId -Force`.
- **Verification Commands**: See [Verification §1](#1-powershell-script-ast-checks).
- **Known Limits**: Requires an active Fabric capacity (F2 or higher); capacity pausing blocks pipeline execution.
- **Status**: Implemented. Verified by [Verification §1](#1-powershell-script-ast-checks). Open: none.

---

### Component 2: Environment Preflight & Toolchain Bootstrapping (`Preflight-Check.ps1`, `setup-prereqs.ps1`)
- **Purpose**: Validates local and cloud prerequisites non-destructively and provisions reproducible runtime environments for local development and hosted sandboxes.
- **Entry Points**:
  - `Preflight-Check.ps1`: Standalone preflight validation script.
  - `setup-prereqs.ps1`: Windows and macOS/Linux PowerShell toolchain bootstrapper.
  - `setup-prereqs.sh`: Bash bootstrapping wrapper.
  - `utilities/check_repository_data.py`: Pre-push git hook validating that no datasets or PHI are committed.
- **Inputs and Configuration**:
  - `Preflight-Check.ps1`: `-FabricWorkspaceName`, `-Location`, `-AdminSecurityGroup`, `-SkipImaging`, phase switches (`-Phase2`, `-Phase3`, `-Phase4`, `-Phase5`, `-Phase7`), `-CapacityName`, `-DicomToolkitPath`.
  - `setup-prereqs.ps1`: `-CheckOnly`.
  - Toolchain lockfiles: `orchestrator/requirements.lock`, `utilities/repository-data-requirements.lock`.
- **Behavior Contract**:
  1. Validates Azure CLI login, active tenant/subscription context, RBAC permissions, Entra group existence, Fabric capacity assignment, and required Fabric tenant switches.
  2. Emits a deterministic JSON result `{passed, checks, failures, warnings}` to stdout; exits with code 0 on pass, code 1 on failure. This JSON payload and exit code form the machine-readable contract consumed by the UI and local server (`run_preflight`). Note that `Deploy-All.ps1` preflight calls `exit 1` directly without emitting machine-readable JSON.
  3. **FabricDicomCohortingToolkit Auto-Clone Rule**: When Phase 3 imaging is required (`-not $SkipImaging -and ($Phase2 -or $Phase3 -or (-not $Phase4 -and -not $Phase5 -and -not $Phase7))`), `Preflight-Check.ps1` checks for `Deploy-DataAgent.ps1` at `../FabricDicomCohortingToolkit`. If absent, it clones repository `https://github.com/kfprugger/FabricDicomCohortingToolkit.git` (default branch, unpinned). If the target directory already exists with content but lacks `Deploy-DataAgent.ps1`, preflight refuses to clone and records a failure. Any git clone failure records a failure, causing preflight to exit 1. If imaging is skipped, the toolkit repo is neither checked nor cloned.
  4. Pre-push hook: Configures `.githooks/pre-push` to run `utilities/check_repository_data.py`, blocking commits containing staged Parquet, Delta, or Synthea files.
- **Verification Commands**: See [Verification §1](#1-powershell-script-ast-checks).
- **Known Limits**: Windows on ARM64 requires Python 3.13 x64 under emulation due to pre-compiled `cryptography` wheel constraints.
- **Status**: Implemented. Verified by [Verification §1](#1-powershell-script-ast-checks). Open: none.

---

### Component 3: FHIR Foundation, Loader & Device Associations (`phase-1/`, `fhir-loader/`, `create-device-associations.py`)
- **Purpose**: Provisions Azure Health Data Services, generates synthetic longitudinal patient cohorts, loads FHIR R4 resource bundles with resilient HTTP retries, applies demo clinical enrichment, and associates patients with telemetry hardware.
- **Entry Points**:
  - `phase-1/deploy-fhir.ps1`: Azure FHIR service provisioning and export trigger.
  - `fhir-loader/load_fhir.py`: Multi-threaded FHIR bundle loader.
  - `synthea/apply_demo_enrichment.py`: Deterministic demo enrichment engine.
  - `create-device-associations.py`: FHIR `Device` resource generator and patient association linker.
- **Inputs and Configuration**:
  - `FHIR_SERVICE_URL`, `RESOURCE_GROUP`, `PATIENT_COUNT` (default 100), `TCGA_COHORT_COUNT` (15), `-SeedTcgaCohort <bool>`, `--as-of`, `--no-capacity-resume`.
- **Behavior Contract**:
  1. FHIR Provisioning: Creates Azure Health Data Services workspace and FHIR R4 service configured with managed identity RBAC.
  2. **Resilient HTTP Loader**: `fhir-loader/load_fhir.py` loads Synthea transaction bundles using `requests.Session` configured with `urllib3.util.retry.Retry`, retrying HTTP status codes `[429, 500, 502, 503, 504]` and transient connection errors with exponential backoff.
  3. **Enriched Synthetic Appointments**: `synthea/apply_demo_enrichment.py` seeds deterministic payer coverage, appointments, care encounters, conditions, and medication requests. All synthetic appointments carry a valid `Location` participant/reference to guarantee non-null `LocationKey` in downstream Healthcare Data Solutions (HDS) Provider Organization Analytics (POA) models.
  4. **Device Associations**: `create-device-associations.py` associates all 100 base devices (`DEVICE_COUNT = 100`) with Masimo Radius-7 pulse-oximeters (`MASIMO-RADIUS7-0001` through `MASIMO-RADIUS7-0100`), cycling existing patients if needed so that no telemetry device is orphaned. When `-SeedTcgaCohort $true` is supplied, 15 additional devices (`MASIMO-RADIUS7-0101` through `MASIMO-RADIUS7-0115`) are provisioned and linked via `synthea/seed_tcga_cohort.py` (`generate_cohort_resources` and `build_device_association`), pairing Marcus Vance (`TCGA-G6-A8L6`) with `MASIMO-RADIUS7-0101` and subsequent patients with `0102`..`0115`, yielding 115 total device associations. `Deploy-All.ps1` sizes the emulator via `-DeviceCount` (defaulting to 115 with `-SeedTcgaCohort $true`, else 100) and passes `--expected-device-associations` to the evaluation harness.
- **Verification Commands**: See [Verification §4, §5](#4-orchestrator-backend-add-on-quality-model-tests).
- **Known Limits**: Server-side `$export` from FHIR service requires ADLS Gen2 storage with Storage Blob Data Contributor RBAC.
- **Status**: Implemented. Verified by [Verification §4, §5](#4-orchestrator-backend-add-on-quality-model-tests). Open: none.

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
- **Verification Commands**: See [Verification §4, §5](#4-orchestrator-backend-add-on-quality-model-tests).
- **Known Limits**: Fabric workspace must use Fabric Spark Runtime 1.3; Runtime 2.0 requires explicit downgrade.
- **Status**: Implemented. Verified by [Verification §4, §5](#4-orchestrator-backend-add-on-quality-model-tests). Open: none.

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
- **Verification Commands**: See [Verification §1, §4](#1-powershell-script-ast-checks).
- **Known Limits**: Graph visualization in Fabric portal preview depends on tenant-level preview enablement.
- **Status**: Implemented. Verified by [Verification §4](#4-orchestrator-backend-add-on-quality-model-tests). Open: none.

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
  - Harness flags: `--workspace`, `--json-out`, `--skip` (`reports`, `agents`, `rti`, `deployment`, `browser`), `--no-capacity-resume`, `--expected-device-associations`, `--resource-group`, `--subscription`, `--capacity-id`.
  - Agent parameters: `-IncludeDicomImaging`, `-ReplaceExisting`.
- **Behavior Contract**:
  1. Deploys Patient 360, Clinical Triage, and Graph Data Agents with structured system instructions, schema bindings, and few-shot examples.
  2. Protocol Compliance: Data Agent evaluation queries agents via standard Fabric Model Context Protocol (MCP) JSON-RPC (`tools/list` and `tools/call`), avoiding deprecated OpenAI Assistants endpoints.
  3. Dynamic Capacity Resolution: Derives capacity ARM ID via Azure Resource Graph and auto-resumes paused capacity before evaluation unless `--no-capacity-resume` is supplied. The capacity check is SKU-agnostic (supporting any paid F-SKU F2 or higher), resuming whichever capacity backs the workspace.
  4. Surface Probes: Probes DAX expressions against Direct Lake models, checks Eventstream node status and event freshness in `TelemetryRaw` and `claims_events`, and verifies device association counts.
- **Verification Commands**: See [Verification §4](#4-orchestrator-backend-add-on-quality-model-tests).
- **Known Limits**: Agent polling can take up to 4 minutes per question during cold start on F2 capacities.
- **Status**: Implemented. Verified by [Verification §4](#4-orchestrator-backend-add-on-quality-model-tests). Open: none.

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
     - Semantic model relationships use a unique `dim_patient` dimension table as the one-side in 1-to-many relationships (preventing fan-out multiplication errors from non-unique `agg_quality_measures.patient_id`).
     - `dim_patient` is materialized by `phase-5/materialize_claims_quality.py` as the distinct union of non-empty patient IDs extracted across seven patient-level tables (`agg_quality_measures`, `care_gaps`, `agg_medication_adherence`, `agg_risk_scores`, `readmission_risk_scores`, `agg_high_cost_claimants`, and `fact_claim`). If `dim_patient` is empty while any patient-level fact table contains rows, the pipeline raises a `RuntimeError`.
     - `dim_hcc` contains exactly one unique row per `hcc_code` (19 codes) built via `build_dim_hcc_rows(HCC_MAPPINGS, HCC_CANONICAL_NAMES)` with canonical names, coefficients, and hierarchy groups.
- **Verification Commands**: See [Verification §4](#4-orchestrator-backend-add-on-quality-model-tests).
- **Known Limits**: Requires clinical Synthea and claim emulator tables populated prior to running materialization.
- **Status**: Implemented. Verified by [Verification §4](#4-orchestrator-backend-add-on-quality-model-tests). Open: none.

---

### Component 8: Payer Real-Time Intelligence (RTI) Phase 7 (`phase-7/deploy-payer-rti.ps1`, `phase-7/claim-emulator/`)
- **Purpose**: Ingests streaming synthetic medical claims, evaluates real-time fraud and utilization scores, populates KQL tables, and powers Healthcare Operations Agents.
- **Entry Points**:
  - `phase-7/deploy-payer-rti.ps1`: Payer RTI deployment script.
  - `phase-7/claim-emulator/claim_emulator.py`: Claims generator application.
  - `phase-7/agent-grounding-backfills.ps1`: Claim summary and agent grounding seeder.
- **Inputs and Configuration**:
  - Event Hub: `claim-stream`.
  - Claim emulator: Container instance `claim-emulator-grp` emitting `-ClaimEventRatePerMinute` claims/min (default 60; configurable via `CLAIM_EVENT_RATE_PER_MINUTE`).
  - Eventstream: `ClaimsRTIStream` routing to Eventhouse table `claims_events`.
- **Behavior Contract**:
  1. Provisions dedicated Azure Event Hub `claim-stream` and claim emulator ACI.
  2. Deploys Fabric Eventstream `ClaimsRTIStream` isolated from device telemetry stream (each topology owns its own `DefaultStream`).
  3. Ingests claims into Eventhouse KQL database, computing rolling utilization, readmission likelihood, and fraud flags.
  4. Backfills claim grounding summaries for Healthcare Operations Agent via `phase-7/agent-grounding-backfills.ps1`.
- **Verification Commands**: See [Verification §1, §5](#1-powershell-script-ast-checks).
- **Known Limits**: Continuous claim streaming accrues Event Hub and Eventhouse capacity consumption; stop emulator when demo concludes.
- **Status**: Implemented. Verified by [Verification §1, §5](#1-powershell-script-ast-checks). Open: none.

---

### Component 9: Real-Time Alerts & Data Activator Reflexes (`scripts/deploy_clinical_activator.py`, `scripts/trigger_spo2_alert.py`)
- **Purpose**: Configures Fabric Data Activator Reflex items monitoring live KQL telemetry for SpO2 drops and vital anomalies, and provides automated alert trigger and stopwatch timing.
- **Entry Points**:
  - `scripts/deploy_clinical_activator.py`: Reflex definition compiler and deployer (authoritative in repository).
  - `scripts/trigger_spo2_alert.py`: SpO2 vital drop injector and stopwatch timer.
- **Inputs and Configuration**:
  - `--workspace`, `--email`, `HLS_ALERT_EMAIL`, `--cooldown-minutes` (valid range 1..1440, default 10; passed from `Deploy-All.ps1` via `-AlertCooldownMinutes`, default 10), `--settle-seconds` (delay in seconds before baseline and drop, default 0; orchestrator passes 70 after fresh Reflex deploy), `--min-tier` (`WARNING`, `URGENT`, `CRITICAL`; default `URGENT`; passed from `Deploy-All.ps1` via `-AlertTierThreshold`, default `URGENT`), `EVENTHUB_NAMESPACE` (or `EVENT_HUB_NAMESPACE`), `EVENTHUB_NAME` (or `EVENT_HUB_NAME`; default `telemetry-stream`), `RESOURCE_GROUP`, `EVENTHOUSE_QUERY_URI`.
  - Reflex polling interval: 60 seconds (`executionIntervalInSeconds = 60`).
  - Canonical KQL function: `fabric-rti/kql/03-clinical-alert-functions.kql` (enriched in `deploy-fabric-rti.ps1` Phase 2b).
- **Behavior Contract**:
  1. **Stateful Reflex Design**: `scripts/deploy_clinical_activator.py` builds a stateful Reflex rule using Microsoft Learn Method 2 (`Device` object grouping and `alert_active` transition `BecomesGreaterThan 0`). The KQL source queries `fn_ClinicalAlerts(cooldown_minutes)` filtered to tiers at or above `--min-tier`, joined with a `TelemetryRaw` roster lookback (`max(60, cooldown_minutes + 10)m`) to project one row per device with `alert_active` (`iff(isnotempty(alert_tier), 1, 0)`), `alert_tier` (coalesced to `'NORMAL'`), `spo2`, and `pr`. The Reflex entity graph defines a `Device` object view keyed by `device_id` (`IdentityPartAttribute`), a `SplitEvent` event view mapping events to `Device`, and an `AttributeTrigger` evaluating `alert_active` rising transitions. Actions send email alerts through tenant notification connectors to validated recipients with a per-device cooldown window (`cooldown_minutes`, default 10 minutes).
  2. **Eventhouse Alert Classification & Baseline Telemetry**: Deduplication is classified from Eventhouse alert history rather than local state. `scripts/trigger_spo2_alert.py` queries `fn_ClinicalAlerts` to retrieve the latest alert timestamp for the device. It classifies the drop as `SUPPRESSED_DEDUPE` (delta < W - L), `DISPATCHED` (delta > W + P + L or no prior alert), or `UNCERTAIN_BOUNDARY` (W - L <= delta <= W + P + L), where W is the cooldown window (`cooldown_minutes * 60`), P is the Activator polling cycle (60s), and L is the ingestion latency allowance (10s). The drop is always transmitted to Eventstream regardless of deduplication state so downstream tables receive continuous telemetry. Before injecting a drop, the script checks `TelemetryRaw` for recent telemetry on the device within 55 minutes (`ago(55m)`). If absent, it seeds a normal baseline reading (`spo2` 97.0%, `pr` 80) via Event Hub (15s timeout; exits 1 on failure), polls KQL up to a 30s deadline matching the exact timestamp until queryable, and pauses 70 seconds ($P + L$) before the SpO2 drop.
  3. Execution boundary: Bedside activator is deployed during full platform runs or as the terminal step of standalone `-Phase4` only. It does not run under `-Phase2`, `-Phase3`, `-Phase5`, or `-Phase7`.
  4. **Databricks Alert Path**: An alternative clinical alert path exists in `azure-databricks/implementation/bundle/resources/sql.yml` and `azure-databricks/implementation/bundle/src/silver_realtime.py`. It creates a Databricks SQL alert evaluating `clinical_alert_candidates` every 5 minutes (`0 0/5 * * * ?`) over a 15-minute lookback window, with 900s (`retrigger_seconds: 900`) re-notification interval and 15-minute tumbling window cooldown in `silver_realtime.py`. Fabric Activator is canonical for the core HLS deployment path per Decision D9 (see [AlertEngine](#alertengine)).
- **Verification Commands**: See [Verification §4](#4-orchestrator-backend-add-on-quality-model-tests).
- **Known Limits**: Email dispatch requires that the recipient email domain accepts external mail and that the tenant Exchange Online connector has required dispatch permissions.
- **Status**: Implemented. Verified by [Verification §4](#4-orchestrator-backend-add-on-quality-model-tests). Open: none (Fabric Activator is canonical for core HLS path per D9; Databricks SQL Alerts provide optional lakehouse alerting; see [AlertEngine](#alertengine)).

---

### Component 10: Local Orchestrator Backend & Process Engine (`orchestrator/local_server.py`, `orchestrator/activities/`)
- **Purpose**: FastAPI web service providing local and hosted control plane: deployment execution, process supervision, streaming logs via SSE, preflight validation, SQLite persistence, and continuation logic.
- **Entry Points**:
  - `orchestrator/local_server.py`: Primary FastAPI application.
  - `orchestrator/activities/invoke_powershell.py`: Process supervisor and structured log parser.
  - `orchestrator/activities/addons.py`: Add-on background task runner.
  - `orchestrator/shared/database.py`: SQLite deployment registry.
  - `orchestrator/shared/hosted.py`: Hosted authentication and sandbox helpers.
  - `orchestrator/shared/runtime_paths.py`: Runtime persistent paths resolution.
- **Inputs and Configuration**:
  - Port: `PORT` environment variable, default 7071.
  - Directories: `DATA_DIR` defaults to `orchestrator/` (overridden by `HLS_DATA_DIR`), `HLS_SHARED_DATA_DIR` (`/data-share` in hosted), `AZURE_CONFIG_DIR`. Database file is `$HLS_DATA_DIR/orchestrator.db`; state file is `$HLS_DATA_DIR/.orchestrator-state.json`.
  - API endpoints: `POST /api/deploy/start`, `POST /api/deploy/preflight`, `POST /api/deploy/{instance_id}/continue-failed` (resume generic failed run), `POST /api/deploy/{instance_id}/continue-phase7` (Phase 7 resume), `POST /api/deploy/{instance_id}/addons/databricks/continue` (Databricks add-on resume), `POST /api/deploy/{id}/cancel`, `GET /api/deploy/{id}/logs/stream`, `GET /api/stage-etas`.
- **Behavior Contract**:
  1. **Process Supervision & Process-Group Cancel Guards**: Spawns `Deploy-All.ps1` in an isolated process session (`start_new_session=True` on POSIX). Cancellation (`POST /api/deploy/{id}/cancel`) or server shutdown invokes `_kill_process_group(pid, grace_seconds)`. The cancel guard checks `pgid = os.getpgid(pid)`; it refuses to kill if `pgid == os.getpgrp()` (the server's own process group) or if `pgid != pid` (the process does not lead its group). It sends `SIGTERM` via `os.killpg(pgid, signal.SIGTERM)`, waits up to `grace_seconds` (1.0s on cancel, 0.5s on shutdown) verifying liveness with `_is_process_group_alive`, and escalates to `SIGKILL` via `os.killpg(pgid, signal.SIGKILL)` if the process group remains alive.
  2. **Preflight Output Parsing**: `run_preflight` parses the final JSON document from PowerShell stdout and logs structured parse failures cleanly.
  3. **Stage-ETA Learning & Pooling**: Implemented in `orchestrator/shared/stage_eta.py` and exposed via `GET /api/stage-etas`. The backend records durations of succeeded phases and add-ons in `$HLS_DATA_DIR/stage_eta_samples.json` (constant `SAMPLES_FILENAME = "stage_eta_samples.json"`), keeping up to 20 samples per stage (`MAX_SAMPLES_PER_STAGE = 20`). Writes are atomic via temporary files (`stage_eta_*.tmp`) and `os.replace`. Hosted sandboxes pool peer samples read-only by scanning subdirectories in `HLS_SHARED_DATA_DIR` (`peer_dir / "stage_eta_samples.json"`), skipping peer files exceeding 512 KiB (`MAX_PEER_FILE_BYTES = 512 * 1024`). This pooling provides cold-start stage duration estimates for newly provisioned sandboxes. When a stage has at least 3 samples (`min_samples = 3`), the per-stage median replaces hardcoded estimates in the deploy monitor.
  4. **Shared Volume (`/data-share`) Architecture & Isolation**: Hosted Container App environments mount a shared Azure Files volume (`/data-share` via `HLS_SHARED_DATA_DIR`). Strict access rules govern shared storage: (a) Stage-ETA memory pools peer sandbox sample files read-only, while each sandbox writes only to its own atomic file; (b) Database history import inspects peer SQLite databases read-only, importing records only when the target `tenant_id` and `subscription_id` match; (c) Rayfin imaging seed cache reads pre-built pipeline caches read-only when `HLS_HOSTED=1`, and never reads in non-hosted environments. The shared mutable volume is documented as an open architectural question (see [DataShare](#datashare)).
  5. SQLite resilience: Operates locally with WAL mode in container temp storage to eliminate SMB locks; atomically snapshots database to `/data/orchestrator.db`.
- **Verification Commands**: See [Verification §4](#4-orchestrator-backend-add-on-quality-model-tests).
- **Known Limits**: Single deployment run per sandbox at a time; concurrent runs in the same sandbox are rejected.
- **Status**: Implemented. Verified by [Verification §4](#4-orchestrator-backend-add-on-quality-model-tests). Open: DataShare (shared mutable /data-share volume trade-off; see [DataShare](#datashare)).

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
  2. **Device Sign-in Control**: Displays "Next: Copy code & open Microsoft sign-in" as a primary button that copies the user code and opens Microsoft sign-in in a new tab, with a separate "Copy code" button, an outlined warning-colored "Request new token" button to restart pending sign-in if the code is rejected, "Refresh sign-in status", and "Sign out of Azure tools".
  3. Preflight errors: Displays clean error messages extracted from FastAPI 422 bodies via `errorMessageFromBody` rather than `[object Object]`.
  4. Stage progress: Consumes SSE stream (`/api/deploy/{id}/logs/stream`) rendering real-time phase markers `@@PHASE|<Phase>|<Label>|<StepCount>@@` and stage ETAs.
- **Verification Commands**: See [Verification §6](#6-frontend-web-ui-app-verifications).
- **Known Limits**: Build requires Node.js 18+; UI dist is served statically by FastAPI.
- **Status**: Implemented. Verified by [Verification §6](#6-frontend-web-ui-app-verifications). Open: none.

---

### Component 12: Hosted Orchestrator & Gateway Architecture (`hosted/gateway/`, `hosted/sandbox/`, `hosted/infra/`, `hosted/Deploy-HostedOrchestrator.ps1`)
- **Purpose**: Multi-tenant hosting architecture running the orchestrator inside Azure Container Apps behind an authenticating reverse proxy gateway.
- **Entry Points**:
  - `hosted/gateway/app.py`: Gateway FastAPI web service and reverse proxy.
  - `hosted/gateway/policy.py`: Access rules, allowlist evaluation, and reaper calculations.
  - `hosted/gateway/lifecycle.py`: Container Apps sandbox manager.
  - `hosted/sandbox/Dockerfile`: Hardened sandbox container image definition.
  - `hosted/sandbox/entrypoint.sh`: Sandbox initialization script and hotfix unpacker.
  - `hosted/infra/main.bicep`: Infrastructure as Code ARM template.
  - `hosted/Deploy-HostedOrchestrator.ps1`: Operator release and deployment automation.
  - `hosted/HostedDeployHelper.psm1`: Profile and domain resolution helpers.
  - `hosted/profiles/example.psd1`: Template deployment profile. Operator profiles stay outside Git (`.gitignore` excludes every other `hosted/profiles/*.psd1`).
- **Inputs and Configuration**:
  - Public URL: `https://hls.jbatl.dev`.
  - Resource group: `rg-hls-deployer` (westus2).
  - Gateway: `hls-gateway` with external HTTPS ingress and custom domain.
  - Sandboxes: `hls-sbx-{user.key}` (where `user.key` is first 12 hex chars of SHA256(`tid:oid`)), 2 vCPU / 4 GiB, max 5 concurrent.
  - `-DeploymentProfile`: A profile name resolved under `hosted/profiles/` or a path to a `.psd1` file (relative, absolute, or `~`). Operators keep their own profile outside Git, for example `~/.config/hls-hosted/profiles/<name>.psd1`; `hosted/profiles/example.psd1` is the template.
  - `-GitHubRepo`: GitHub repository (`<owner>/<repo>`), verified with `gh` admin access.
  - `-DnsZone`: Cloudflare DNS zone for automated custom domain DNS.
  - Parameterized names: `-Registry`, `-Vault`, `-Storage`, defaulting to deterministic names (`acrhls<hash>`, `kv-hls-<hash>`, `sthls<hash>`).
  - Access policy parameters: `-AllowedDomains`, `-AllowedUsers`, `-AllowedTenants`.
  - Switches: `-SkipImages`, `-SkipInfra`, `-BootstrapEntra`, `-PublishWardflowBundle`.
  - `-WardflowCommit`: 40-character commit SHA or `none`.
  - `-ImageTag`: Specific container image tag to deploy.
- **Behavior Contract**:
  1. **Access Policy**: Admission evaluates the boolean rule: user is admitted iff `((tid, oid) in HLS_ALLOWED_USERS or (tid, email) in HLS_ALLOWED_USERS or tid in HLS_ALLOWED_TENANTS)`. MSAL authority is configured as `https://login.microsoftonline.com/organizations`; because tokens issue from the user's home organization, the `tid` claim reflects the authenticating home tenant. B2B guest accounts are not admitted through a tenant entry. The reference deployment at `https://hls.jbatl.dev` admits accounts whose home tenant is the Microsoft corporate tenant `72f988bf-86f1-41af-91ab-2d7cd011db47` (microsoft.com work accounts), plus three named operator accounts via `HLS_ALLOWED_USERS`. Self-hosters run `hosted/Deploy-HostedOrchestrator.ps1` from their own fork and approve their own domains via `-AllowedDomains` (which resolves each domain to its tenant GUID via OpenID discovery at deploy time; approving a domain admits that whole tenant; consumer Microsoft accounts are refused), `-AllowedTenants` or `-AllowedUsers`. Fresh self-hosted deployments with an empty allowlist fail closed and stop. There is no gateway-side domain rule.
  2. **Allowlist Precedence & Redeploy Authority**: On redeploy, if `HLS_ALLOWED_USERS` or `HLS_ALLOWED_TENANTS` exists in the live gateway environment, the script preserves the live allowlists unless explicit `-AllowedUsers`, `-AllowedTenants`, or `-AllowedDomains` parameters are passed. Empty live allowlists are preserved. Profile `AllowedDomains` is not applied on redeploy unless `-AllowedDomains` is passed explicitly.
  3. **Gateway Registry Resolution**: The gateway extracts the container registry hostname directly from `HLS_SANDBOX_IMAGE` (`registry_server_for(settings.sandbox_image)`) instead of requiring a separate registry environment variable.
  4. **Image Tag Reuse & Rebuilds**: With `-SkipImages` and no `-ImageTag`, the script reuses the live gateway and sandbox images from the running Container Apps without rebuilding. When rebuilding, the sandbox image build uses `node:22-bookworm-slim` for the UI build stage.
  5. **WardFlow Bundling**: `-WardflowCommit none` packages an empty bundle `hls-wardflow-bundle:none` for forks without WardFlow. When bundling with `-PublishWardflowBundle`, the script packages `caldova-cardio` and `rayfin-wardflow-persona-app`, halting if either path is missing at the target commit.
  6. Header sanitization: Strips incoming `x-hls-*` headers and injects trusted identity headers (`x-hls-user-email`, `x-hls-user-oid`, `x-hls-user-tid`, `x-hls-gateway-key`).
  7. Single device-code sign-in: Spawns `az login --use-device-code` in sandbox; automatically delegates token context to Az PowerShell, eliminating double login.
  8. Auth seal: Encrypts MSAL refresh tokens and subscription profiles to `/data/.encrypted-azure-auth.bin` using AES-256-GCM with a 256-bit key derived via HKDF-SHA256 from `HLS_GATEWAY_KEY` and the user's `tid:oid`. Decryption accepts legacy v1/v2 keys (including `tid:oid`-only key) for one-time migration during `restore_azure_auth_cache`, immediately re-sealing as v3 with the gateway key and user identity.
  9. **Security Model & Shared Storage**: Every sandbox mounts the entire `sandboxes` Azure Files share at `/data-share` (in addition to its own user-key subdirectory at `/data`). Cross-user isolation of history files relies on application code (peer SQLite databases are inspected read-only, importing only for a verified matching tenant+subscription), while Azure credentials are sealed with the per-sandbox key. This shared volume visibility is a known architectural limit.
  10. **Hosted-Only Seed Cache**: In hosted mode (`HLS_HOSTED=1`), Rayfin imaging seeds the OneLake patient imaging cohort from a pre-built cache on `/data-share`. Non-hosted runs always download and convert on the fly.
  11. **Idle Reaper**: Implemented in `hosted/gateway/policy.py` (`reaper_decision`). Eviction requires both gateway traffic (`last_seen`) and sandbox activity (`last_activity`) to be older than `HLS_IDLE_MINUTES` (default 120 minutes) and zero `active_runs`. An unreachable sandbox records `unreachable_since` and is evicted only after that timestamp exceeds `HLS_IDLE_MINUTES` ("unreachable beyond idle limit"); while within the window it returns "unreachable; grace period". A malformed activity response or missing `last_activity` keeps the sandbox ("invalid activity timestamp"; fails closed).
- **Verification Commands**: See [Verification §2, §3](#2-infrastructure-as-code-bicep-validation).
- **Known Limits**: Cold-start sandbox provisioning takes 30–60 seconds; storage share is shared across sandboxes.
- **Status**: Implemented. Verified by [Verification §2, §3](#2-infrastructure-as-code-bicep-validation). Open: none.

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
  - Serialized execution order: `cardiology` -> `rayfin` -> `databricks` (`ADDON_FLAGS`).
  - Environment variable: `WARDFLOW_ROOT`.
- **Behavior Contract**:
  1. Post-completion independence: Add-ons execute only after core Phases 1–7 complete; add-on failures do not invalidate the core deployment.
  2. **WARDFLOW_ROOT Resolver**: `resolve_wardflow_root` in `orchestrator/activities/addons.py` searches in order:
     (a) `WARDFLOW_ROOT` environment variable when set (if set to an empty path, raises `RuntimeError("WARDFLOW_ROOT environment variable is set to an empty path")`; if set to a non-existent path, raises `RuntimeError` naming the variable and path);
     (b) sibling checkout `../wardflow` next to the HLS repository root;
     (c) worktree parent sibling `root.parent.parent / "wardflow"` when repository sits under `.worktrees/`;
     (d) legacy developer path `~/git/.worktrees/wardflow-jb-dev`.
     If none exist, returns `None`. When WardFlow is absent, Rayfin skips the persona app with an informational warning and proceeds; cardiology fails fast with an actionable error naming `WARDFLOW_ROOT`.
  3. **Add-on Run Warnings**: Add-on warnings are cleared at the start of each run (`state.pop("warnings", None)`). Non-fatal warnings (such as Databricks alert recipient warnings when the user is not a registered workspace user, or SpO2 alert stopwatch probe warnings) are recorded under `customStatus.addons.<name>.warnings` and surfaced in add-on status.
  4. Rayfin imaging cache: Non-hosted runs (`HLS_HOSTED=0`) always download and convert imaging slides on the fly; hosted runs (`HLS_HOSTED=1`) read from the shared cache on `/data-share`.
  5. Rayfin publishable keys: Client-side keys (`publishable_key` in `rayfin.yml`) are stripped for fresh deployments.
  6. **Rayfin Imaging Lint**: `rayfin-imaging` uses an ESLint 9 flat configuration (`rayfin-imaging/eslint.config.js`) with `@eslint/js` and `typescript-eslint`.
- **Verification Commands**: See [Verification §4, §5, §6](#4-orchestrator-backend-add-on-quality-model-tests).
- **Known Limits**: Total runtime is cumulative (15–25 minutes); cardiology requires private WardFlow source repository.
- **Status**: Implemented. Verified by [Verification §4, §5, §6](#4-orchestrator-backend-add-on-quality-model-tests). Open: none.

---

### Component 14: Multi-Tenant Teardown Engine (`Teardown-All.ps1`, `orchestrator/shared/full_teardown.py`)
- **Purpose**: Deterministic, subscription-pinned teardown of Azure, Fabric, and Databricks resources created by a deployment, protecting shared infrastructure.
- **Entry Points**:
  - `Teardown-All.ps1`: Interactive and headless operator CLI script.
  - `orchestrator/shared/full_teardown.py`: Core ownership-aware planning and deletion engine.
  - `orchestrator/shared/teardown_scan.py`: Candidate discovery and filtering.
- **Inputs and Configuration**:
  - `-SubscriptionId`: Deployment subscription. Required unless `HLS_SUBSCRIPTION_ID` or the deployment state file supplies it; the script aborts if none resolve (default az account subscription is never used).
  - `-ExpectedTenantId`: Fails closed on mismatch.
  - `-FabricWorkspaceName`, `-ResourceGroupName`.
  - `-FrontEndResourceGroup`: Explicit front-end resource group(s) to remove.
  - `-DicomViewerResourceGroup`: Dedicated DICOM viewer resource group.
  - `-NoFrontEndDiscovery`: Skip automatic front-end discovery.
  - `-SkipAzure`: Skip Azure resource group deletion.
  - `-SkipFabric`: Skip Fabric workspace deletion.
  - `-Plan`: Dry-run preview without deleting resources.
  - `-Force`: Skip interactive confirmation prompt.
- **Behavior Contract**:
  1. **Pinning & Safety**: Refuses execution if subscription or tenant mismatch. Resource groups containing a Fabric capacity are refused (`PROTECTED_TYPES = {"microsoft.fabric/capacities"}`). A group is deleted only when explicitly tied to this deployment (via tags or explicit CLI input). There is no name-based guard for `rg-hls-deployer`. `Deploy-All.ps1 -Teardown` delegates directly to `Teardown-All.ps1`.
  2. Ordered teardown: Front-end Rayfin apps -> Databricks Unity Catalog objects -> Fabric connections -> Workspace identity -> Fabric workspace -> Front-end RGs -> Main RG.
  3. **Orphaned Companion Cleanup**: Deletes orphaned companion items (`UserDataFunction` and `SQLDatabase`) for all known Rayfin apps (`KNOWN_RAYFIN_APPS`) even if the parent `AppBackend` was deleted previously.
  4. Capacity preservation: Teardown cleans items but does not pause or delete the shared Fabric capacity.
- **Verification Commands**: See [Verification §1, §4](#1-powershell-script-ast-checks).
- **Known Limits**: Lakehouse/Eventhouse endpoints must be reachable to discover TDS/Eventhouse-only front ends; provide explicit `-FrontEndResourceGroup` if capacity is paused during teardown.
- **Status**: Implemented. Verified by [Verification §1, §4](#1-powershell-script-ast-checks). Open: ESC-4 (opt-in capacity pause on teardown; see [ESC-4](#esc-4)).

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
- **Verification Commands**: See [Verification §4, §5](#4-orchestrator-backend-add-on-quality-model-tests).
- **Known Limits**: Activator email dispatch requires tenant Exchange Online connector permissions; interactive MFA gate applies to persona denial tests in strict tenants; video rendering produces silent presentation track.
- **Status**: Implemented. Verified by [Verification §4, §5](#4-orchestrator-backend-add-on-quality-model-tests). Open: none.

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
| **Shared SMB Share Isolation** | High | Multi-user sandboxes mount the shared `sandboxes` volume at `/data-share`. Malicious or buggy container code could attempt cross-tenant file inspection. | Sandboxes run as non-root UID/GID 10001; peer SQLite databases are opened read-only; history import runs only when target tenant ID and subscription ID match; Azure credentials are encrypted with per-sandbox keys derived from `HLS_GATEWAY_KEY` and user `tid:oid`. Legacy v1/v2 credentials are authenticated for one-time migration and immediately re-sealed with the v3 key. |
| **Fabric Capacity Billing Spike** | Medium | Continuous streaming telemetry and high-frequency claim generation accrue capacity consumption charges on paid Fabric F-SKUs. | Emulators are deployed as Azure Container Instances that can be stopped immediately; eval harness supports `--no-capacity-resume` to prevent unintended auto-resuming. |
| **Transient Cloud API Throttling** | Medium | Fabric REST API returns 403 `RequestDeniedByInboundPolicy` or 429 throttling during rapid resource provisioning. | `Test-P5FabricTransientError` retries transient 403, 429, and 5xx responses with linear backoff (`[Math]::Min(15 * attempt, 90)`), while generic steps use exponential backoff (`10 * 2^n`). |
| **Orphaned Compute Resources** | Medium | Front-end web apps or Databricks Unity Catalog bindings left behind after workspace deletion accrue storage and hosting costs. | `Teardown-All.ps1` executes dependency-ordered teardown, specifically purging orphaned companion items (`UserDataFunction`, `SQLDatabase`) for all `KNOWN_RAYFIN_APPS`. |

---

## Decisions & Assumptions

| ID | Decision or assumption | Why | By |
|---|---|---|---|
| D1 | Access to `https://hls.jbatl.dev` evaluates the boolean rule: admitted iff `((tid, oid) in HLS_ALLOWED_USERS or (tid, email) in HLS_ALLOWED_USERS or tid in HLS_ALLOWED_TENANTS)`. MSAL authority is `https://login.microsoftonline.com/organizations`, and `tid` reflects the authenticating home tenant. Admits accounts whose home tenant is the Microsoft corporate tenant `72f988bf-86f1-41af-91ab-2d7cd011db47` (microsoft.com work accounts), plus three named operator accounts. B2B guests are not admitted via tenant entry. | Restricts reference deployment to verified organization members while supporting operators. | human |
| D2 | Self-hosted deployments approve their own domains via `-AllowedDomains` (each domain resolves to its Entra tenant through OpenID discovery at deploy time; approving a domain admits that whole tenant; consumer Microsoft-account tenants are refused), `-AllowedTenants`, `-AllowedUsers`, or profile PSD1 files; forks receive no default allowlist. Fresh deployments with an empty allowlist stop. There is no gateway-side domain rule. | Ensures forks fail closed without inheriting hardcoded operator identities. | human |
| D3 | Fabric IQ Ontology uses v2 TMDL format (`phase-4/build_ontology_v2.py`) with Direct Lake partitions. | Replaces deprecated Fabric IQ v1 JSON ontology schema and aligns with Fabric IQ GA platform standards. | agent |
| D4 | Bedside Activator alerts run only on full platform or standalone `-Phase4` runs. CLI switch `-Phase2` executes Phase 2 RTI and Phase 3 HDS pipelines, exiting before downstream steps. CLI switch `-Phase5` executes Phase 6 CMS Quality. | Prevents alert configuration runs during imaging-only (`-Phase3`) or quality-only (`-Phase5`) runs. | agent |
| D5 | Teardown preserves Fabric capacities without pausing them. | Capacities are shared across workspaces; pausing capacity could disrupt external workloads. | human |
| D6 | Non-hosted Rayfin imaging runs always download and convert slides on the fly (`HLS_HOSTED=0`). | Protects private internal cache locations while keeping public accelerator fully functional. | human |
| D7 | Databricks alert recipient dropped if not a workspace user, with alert left PAUSED and warning displayed. | Prevents Databricks Asset Bundle deployment failure on external email addresses. | agent |
| D8 | Process group cancellation on POSIX (`start_new_session=True` + `os.killpg`). | Ensures child PowerShell processes terminate completely when cancelled from web UI. | agent |
| D9 | Alert deduplication design: Stateful Reflex in `scripts/deploy_clinical_activator.py` (`fn_ClinicalAlerts(cooldown_minutes)` KQL source, `SplitEvent` event view, `Device` object view, `AttributeTrigger` on `alert_active` transition `BecomesGreaterThan 0`, `--cooldown-minutes` defaulting to 10, and `--min-tier` defaulting to `URGENT`), while `scripts/trigger_spo2_alert.py` slides the deduplication window and seeds baseline telemetry. | Prevents repeat alert floods on sustained low-SpO2 devices while ensuring alert episodes are reliably captured. | agent |
| D10 | `dim_patient` dimension table: Built in `phase-5/materialize_claims_quality.py` as distinct union of patient IDs across seven patient-level tables (`agg_quality_measures`, `care_gaps`, `agg_medication_adherence`, `agg_risk_scores`, `readmission_risk_scores`, `agg_high_cost_claimants`, `fact_claim`), failing closed if empty while fact tables have rows. | Resolves patient fan-out by providing a unique one-side key for PHQ semantic model patient relationships. | agent |
| D11 | Stage-ETA pooling: Backend records duration of each succeeded phase and add-on in `stage_eta_samples.json` (last 20 samples per stage); hosted sandboxes pool peer files read-only from `HLS_SHARED_DATA_DIR` skipping peer files over 512 KiB; medians used per stage when that stage has at least 3 samples (`min_samples = 3`). | Replaces hardcoded estimates with empirical stage durations without cross-sandbox writes. | agent |

---

## Open questions

### AlertEngine
Fabric Activator vs Databricks SQL Alerts as the canonical clinical alert engine.
- *Status*: Fabric Activator is canonical for the core HLS deployment path per Decision D9 (60-second evaluation interval over KQL telemetry for acute bedside SpO2 drops). Databricks SQL Alerts provides optional lakehouse alerting (evaluates every 5 minutes over a 15-minute lookback with 15-minute cooldown suppression and 900s retrigger interval).
- *Recommendation*: Retain both. Maintain Fabric Activator as the canonical real-time path and Databricks SQL Alerts as the enterprise lakehouse path.

### DataShare
The shared mutable Azure Files volume `/data-share` mounted across multi-user sandboxes.
- *Status*: Open architectural question (see [Component 10](#component-10-local-orchestrator-backend-process-engine-orchestratorlocal-serverpy-orchestratoractivities)).
- *Recommendation*: Document read-only rules across sandboxes for stage-ETA pooling, history import, and Rayfin cache. Evaluate replacing shared volume with container image layers or immutable blob snapshots for multi-tenant isolation.

### ESC-4
Should teardown pause the Fabric capacity?
- *Status*: Open operational question (see [Component 14](#component-14-multi-tenant-teardown-engine-teardown-allps1-orchestratorsharedfull-teardownpy)).
- *Recommendation*: Add an opt-in `-PauseCapacity` switch to `Teardown-All.ps1`, leaving the default behavior unchanged (preserving the shared capacity without pausing it).

---

## Implementation plan

- `specs/README.md` (authoritative component spec): Comprehensive component architecture and operational contract documentation.
- `README.md`: Reference `specs/README.md` in Operations references and top-level navigation.
- `hosted/README.md`: Verify `/data-share` storage mount description, multi-tenant security boundaries, and allowlist configuration parameters.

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
pwsh -NoProfile -File ./test_parallel_hds_deployment.ps1
pwsh -NoProfile -File ./test_phase6_retry_logic.ps1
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

### 4. Orchestrator Backend, Add-on & Quality Model Tests
```bash
PYTHONPATH=orchestrator python3 -m unittest orchestrator/tests/test_addons.py
PYTHONPATH=orchestrator python3 -m unittest orchestrator/tests/test_full_teardown.py
PYTHONPATH=orchestrator python3 -m unittest orchestrator/tests/test_ontology_v2.py
PYTHONPATH=orchestrator python3 -m unittest orchestrator/tests/test_alert_stopwatch.py
PYTHONPATH=orchestrator python3 -m unittest orchestrator/tests/test_phi_persona.py
PYTHONPATH=orchestrator python3 -m unittest orchestrator/tests/test_deploy_hds_source.py
PYTHONPATH=orchestrator python3 -m unittest orchestrator/tests/test_stage_eta.py
python3 -m unittest phase-5/tests/test_claims_quality_datamodel.py
python3 -m unittest phase-2/tests/test_seed_cma_sdoh.py
```

### 5. Multi-Ticket Roadmap Milestone Tests & Interop
```bash
pytest fhir-loader/tests
python3 -m unittest synthea/tests/test_seed_tcga_cohort.py
pytest azure-databricks/implementation/tests/test_onelake_interop_proof.py
```

### 6. Frontend Web UI & App Verifications
```bash
cd orchestrator-ui && npm test
cd orchestrator-ui && npm run build
cd rayfin-imaging && npm run lint
```

# Azure Databricks migration: execution runbook and teaching notes

[Blueprint overview](../README.md) · [Component map](../COMPONENT-MAP.md) · [Deployment contract](../DEPLOYMENT-GUIDE.md)

This folder is the executable half of the blueprint. Each step below is a real command,
paired with the reasoning for why the Fabric approach does not port directly.

> [!IMPORTANT]
> This deploys a governed Databricks destination over your **existing** Azure source estate.
> It never recreates FHIR, ADLS source containers, Event Hubs entities, ACR, ACI, or Key Vault.
> The HDS/DTT deployment package is Fabric-specific; its business contracts are reimplemented
> here as Lakeflow pipelines, not lifted.

## The one idea that drives every artifact

Fabric gives you a workspace that is simultaneously the compute boundary, the storage
boundary, the governance boundary, and the item catalog. Databricks splits that into four
things you must wire yourself:

| Concern | Fabric | Databricks | Artifact here |
|---|---|---|---|
| Compute | F-SKU capacity | serverless jobs/pipelines + SQL warehouse | `scripts/04-unity-catalog-bootstrap.sh`, pipeline `serverless: true` |
| Storage identity | workspace identity | Access Connector managed identity | `bicep/databricks-foundation.bicep` |
| Governance | workspace + OneLake | Unity Catalog metastore, credential, external locations | `scripts/04-unity-catalog-bootstrap.sh`, `sql/unity_catalog_bootstrap.sql` |
| Item deployment | Fabric REST per item | Declarative Automation Bundles | `bundle/` |

Because of that split, the deployment order is not optional. Storage identity must exist
before governance; governance must exist before any pipeline can resolve a table name.

## Layout

```text
implementation/
├── env.example.sh                      # copy to env.sh, fill in, source it
├── bicep/databricks-foundation.bicep   # workspace, connector, managed container, scoped RBAC
├── sql/unity_catalog_bootstrap.sql     # catalog, schemas, grants, and volumes
├── bundle/                             # versioned pipeline, job, alert, and Genie resources
│   ├── databricks.yml
│   ├── resources/{pipelines,jobs,sql,genie}.yml
│   └── src/                            # pipeline logic and fail-closed gate notebooks
└── scripts/01..10, 99                 # deployment, MCP demo, validation, teardown
```

---

## Step 0 — Set your context

```bash
cd azure-databricks/implementation
cp env.example.sh env.sh
$EDITOR env.sh
source env.sh
```

**Teaching note.** Every value in `env.sh` except the Databricks ones is read from your
current HLS deployment. You are not choosing new source infrastructure; you are pointing
a second destination at the same sources. `STORAGE_ACCOUNT_NAME` and `EVENTHUB_NAMESPACE`
must be the live ones, or nothing downstream resolves.

## Step 1 — Preflight (mutates nothing)

```bash
./scripts/01-preflight.sh
```

Checks identity alignment, resource providers, ADLS hierarchical namespace, both source
containers, and both Event Hubs.

**Teaching note.** The Fabric preflight asked "is there an active paid F-SKU capacity?"
That question has no Databricks equivalent, so it is replaced by "is the ADLS account
hierarchical-namespace enabled, in the target region, and do both hubs exist?" Hierarchical
namespace is a hard Unity Catalog external-location requirement, and a region mismatch is
a silent egress bill rather than an error.

## Step 2 — Create the Databricks plane

```bash
./scripts/02-deploy-databricks-foundation.sh
```

Validates, shows an `az deployment group what-if` change set, asks for confirmation, then
creates the Premium workspace, the Access Connector, the `databricks-managed` container,
and scoped RBAC. Outputs land in `.state/foundation-<env>.json`.

**Teaching note on the RBAC split.** This is the most important security decision in the
migration. The connector identity gets:

- `Storage Blob Data Reader` on the **account** so `fhir-export` and `dicom-output` are ingestible
- `Storage Blob Data Contributor` on the **managed container only** so derived Delta can be written
- `Azure Event Hubs Data Receiver` on the namespace, never Data Sender

A single account-wide Contributor grant would let an analytics pipeline overwrite your FHIR
export. Fabric's trusted-workspace access hid that choice behind a workspace identity;
here you make it explicitly.

Afterwards, export the printed variables and authenticate:

```bash
export DATABRICKS_HOST="$(jq -r '.workspaceUrl.value' .state/foundation-$ENVIRONMENT.json)"
export ACCESS_CONNECTOR_ID="$(jq -r '.accessConnectorId.value' .state/foundation-$ENVIRONMENT.json)"
export MANAGED_LOCATION_URL="$(jq -r '.managedLocationUrl.value' .state/foundation-$ENVIRONMENT.json)"
export FHIR_EXPORT_URL="$(jq -r '.fhirExportUrl.value' .state/foundation-$ENVIRONMENT.json)"
export DICOM_OUTPUT_URL="$(jq -r '.dicomOutputUrl.value' .state/foundation-$ENVIRONMENT.json)"
databricks auth login --host "$DATABRICKS_HOST"
```

Without a browser, `export DATABRICKS_AUTH_TYPE=azure-cli` instead of `auth login`: the CLI then
uses tokens from the Azure CLI profile you deployed with (`az account show` must be the target
subscription), and the workspace creator is already a workspace admin.

`DATABRICKS_NAMESPACE` scopes Unity Catalog objects that live in the regional metastore. It defaults to the globally unique deployment storage-account name when available, then to `ENVIRONMENT` for manual setups that do not provide one. The hosted orchestrator sets it explicitly so separate deployments cannot reuse another estate's catalog, storage credential, or external locations.

### Step 2b — Regional metastore assignment

The hosted orchestrator checks `databricks metastores current` after foundation
deployment, discovers the account's regional metastore through the account API,
and attempts assignment using the Azure CLI Databricks-audience token. If it
cannot assign unambiguously or lacks account-admin permission, it pauses with
account-console instructions and **Continue** (24-hour deadline). Continue always
rechecks the workspace rather than trusting the button click.

For manual runs, an account admin can assign in the **account console** under
Catalog → Metastores, or use the CLI:

```bash
databricks metastores list   # pick the metastore in the workspace's region
databricks metastores assign <workspace-id> <metastore-id> hive_metastore
databricks metastores current   # confirm
```

**Teaching note.** Metastore assignment is account-scoped, not workspace-scoped.
The orchestrator never chooses between multiple matching regional metastores and
never creates or deletes a shared metastore. Provision the selected administrator
group into the Databricks account before the Unity Catalog grants in step 4.

## Step 3 — Give Databricks read-only stream access

```bash
./scripts/03-configure-eventhubs-access.sh
```

Creates consumer groups `hls-dbx-telemetry` and `hls-dbx-claims`, creates a **Listen-only**
authorization rule, asserts the rights are exactly `Listen`, stores the key in Key Vault,
and mirrors it into a Databricks secret scope.

**Teaching note.** Two traps here.

1. The existing `emulator-access` rule has `Send` and `Listen` at namespace scope. Reusing it
   would let the analytics plane inject synthetic clinical events. The script fails if the new
   policy has anything other than `Listen`.
2. Each hub needs its own consumer group. In Fabric you were forced into two Eventstreams
   because a topology owns one `DefaultStream`. In Databricks one pipeline can host both
   streams, but shared consumer groups would make the two feeds fight over offsets.

## Step 4 — Build the governance boundary

```bash
./scripts/04-unity-catalog-bootstrap.sh
```

Creates or reuses the serverless SQL warehouse needed for bootstrap, creates the storage
credential and three external locations through the Unity Catalog API, then creates the
`hls_<env>` catalog with `bronze/silver/gold/ops/meta` schemas, least-privilege grants,
two read-only source volumes, and a managed ingestion-state volume. It proves the boundary
behaves: source paths list and managed writes succeed.

**Teaching note on the OneLake replacement.** A OneLake shortcut is one object that bundles
identity, path, and access. Unity Catalog splits it into three:

1. **Storage credential** — the identity (your Access Connector)
2. **External location** — the path plus a reference to that credential
3. **External volume** — a governed, queryable handle onto that path

The source locations are created with `read_only=true`; Azure RBAC independently grants the
Access Connector read-only account access. API `skip_validation` avoids granting temporary
write/delete rights merely to satisfy Unity Catalog's create-time validation probe.

## Step 5 — Deploy workload resources as one release

```bash
./scripts/05-deploy-bundle.sh
```

Runs `bundle validate`, then `bundle plan`, asks for confirmation, then
`bundle deploy --fail-on-active-runs`, then prints the summary.
Before deployment it pauses any existing `hls-stream-to-gold` schedule and waits for active
runs and pipelines to finish. The bundle deploys the five-minute schedule **paused** on all targets.

**Teaching note on why there are five pipelines, not one.** A Lakeflow pipeline publishes into
a single catalog schema. Fabric let one workspace hold Bronze, Silver, and Gold lakehouses
together, so schema boundaries were free. Here the schema boundary is the pipeline boundary:

| Pipeline | Schema | Replaces |
|---|---|---|
| `hls-bronze-files` | `bronze` | OneLake shortcuts + HDS Bronze ingestion |
| `hls-silver-files` | `silver` | HDS clinical and imaging Silver pipelines |
| `hls-bronze-streams` | `bronze` | `MasimoTelemetryStream`, `ClaimsRTIStream` |
| `hls-silver-streams` | `silver` | enriched KQL alert functions |
| `hls-gold-products` | `gold` | OMOP analytics, quality/payer materialization |

The clinical SQL alert has its own schedule. It deploys paused even with a reviewed
`ALERT_EMAIL`. An empty address leaves it without a recipient.

The same release creates five curated Genie Agents that preserve the Fabric Data Agent domains:
Patient 360, Clinical Triage, Multi-Layer Imaging Cohort, Payer Ops Triage, and Healthcare
Graph. They use governed `agent_*` Gold products, tested SQL examples, and the existing
serverless warehouse. The graph agent is explicitly relational: Databricks has no one-to-one
Fabric IQ ontology object, so it traverses a typed edge table and never claims ontology identity.

On a fresh workspace the Genie spaces cannot be created in this step: the Gold and Silver
tables they query do not exist until Step 6 runs the pipelines. Step 5 then reports that only
the Genie spaces are pending and succeeds; any other deploy error still fails it.

Authors open **Genie Agents** in the workspace; consumers use the app switcher → **Genie One**
or a bundle-summary URL. Share `CAN RUN`, then grant `SELECT` only on the attached Unity Catalog
objects. The author supplies warehouse compute credentials, but every data query is still
authorized and attributed as the end user's Unity Catalog identity.

## Step 6 — Run the pipelines and pass the gates

```bash
./scripts/06-run-and-gate.sh
```

Runs the batch job (Bronze files → Silver files → Silver gate), then triggers
`hls-stream-to-gold` on demand (Bronze streams → Silver streams → ten-minute freshness
gate → Gold → Gold gate). If the first run only established checkpoints and ingested no
events, the script waits 30 seconds and retries once.

After the gates pass, the script redeploys the bundle to create any pending Genie spaces.
The stream schedule stays paused throughout. Run Step 7 promptly, while both feeds are fresh.

**Teaching note on why gates are jobs, not notes.** The Fabric deployment learned this the
hard way: a created Eventstream with `Running` nodes and zero fresh rows is a failure, and a
queryable semantic model with every fact table empty is a failure. So:

- `gates_silver.py` fails on empty required tables, orphan encounters, duplicate device
  associations, and a partial imaging estate (studies present, no instances joined).
- `gates_gold.py` allows an empty product **only** when its upstream Silver cohort is also
  empty, and never allows a wholly blank Gold estate.
- `gates_streams.py` fails on stale events, on Bronze-with-empty-Silver, and on row count
  not equal to distinct `event_key` count, which is how at-least-once duplication surfaces.

**Teaching note on at-least-once.** Event Hubs through the Kafka connector is at-least-once.
`silver_realtime.py` therefore builds a deterministic `event_key` (`sha2(device_id|observed_at)`),
sets a watermark, and dedupes on that key. Without it, one replay becomes one duplicate page
to a clinician.

## Step 7 — Prove the deployment, do not assume it

```bash
python3 scripts/07-validate-deployment.py --environment "$ENVIRONMENT"
python3 scripts/08-validate-genie-agents.py --environment "$ENVIRONMENT" --ask
```

Both commands are read-only. The first validates storage, Silver/Gold rows, references, stream
freshness, pipelines, and the clinical alert. The second requires all five Genie definitions,
their exact governed sources, at least five curated SQL examples each, nonempty direct SQL
baselines, and one grounded live conversation per agent. A skipped or failed check is not a pass.
Curation is deployed code; changes belong in `resources/genie.yml`, not an untracked portal draft.

### Refresh for a demo or revalidation

While the schedule is paused, dashboards and Genie use the last refresh. The validator
requires `PAUSED` and checks that the newest Bronze ingestion for each feed is no more
than 15 minutes old by default. It does not refresh data or accept stale rows.

1. Check that both Event Hubs producers are sending events. Open **Jobs & Pipelines**
   in the target workspace and select **hls-stream-to-gold** (the name may have a target prefix).
2. For one refresh, select **Run now**. Leave the schedule paused. Wait for the Gold
   gate to pass, then rerun Step 7 or refresh the dashboards.
3. Only if a live demo needs repeated refreshes, resume the existing five-minute schedule
   under **Schedules & Triggers**. Each run incurs compute charges. `max_concurrent_runs: 1`
   and disabled queueing drop overlapping ticks.
4. After the demo, select **Pause** on the same schedule. Verify **Paused** and let any
   active run finish. Pausing does not cancel a run or stop the source producers.
   A redeploy also returns the schedule to **Paused**.

## Step 8 — Demonstrate governed MCP access through APIM

The MCP demo reuses the deployed HLS provider domain instead of inventing a separate
customer dataset. It creates one bounded, aggregate-only Unity Catalog function and exposes
two new APIM paths alongside—never over—the existing Intermountain APIs:

| Path | Databricks backend | Purpose |
|---|---|---|
| `hls-uc/mcp` | `hls_<env>.ops.get_imaging_modality_counts` | deterministic P0 function call and authorization proof |
| `hls-genie/mcp` | curated HLS Multi-Layer Imaging Cohort Genie space | natural-language Genie MCP demonstration |

Run the idempotent deployment with the target Databricks workspace already selected through
`DATABRICKS_HOST` and `DATABRICKS_AUTH_TYPE`:

```bash
export ENVIRONMENT=test
export WAREHOUSE_ID=<target-hls-serving-warehouse>
export APIM_RESOURCE_GROUP=<existing-apim-resource-group>
export APIM_SERVICE_NAME=<existing-apim-name>
export APIM_BACKEND_CLIENT_ID=<apim-managed-identity-client-id>
export APIM_CALLER_CLIENT_ID=<approved-agent-runtime-client-id>
export GENIE_SPACE_ID=<imaging-cohort-genie-space-id>
export MCP_JOB_ENVIRONMENT_ID=<container-apps-environment-arm-id>
export APIM_CALLER_IDENTITY_RESOURCE_ID=<approved-runtime-identity-arm-id>
./scripts/10-deploy-mcp-demo.sh
```

The script registers the APIM managed identity in the selected workspace, grants only the
catalog/schema/table/function, Genie `CAN RUN`, and warehouse `CAN USE` privileges the two
paths need, and configures Entra-authenticated APIM routes. No PAT or subscription key is
created or persisted.

When both job variables are set, the same deployment creates two manual jobs. The meeting
operator runs each without handling a token or key:

```bash
az containerapp job start -g "$APIM_RESOURCE_GROUP" -n job-hls-uc-mcp-demo
az containerapp job start -g "$APIM_RESOURCE_GROUP" -n job-hls-genie-mcp-demo
```

The UC job prints the bounded result and correlation IDs. The Genie job asks the reviewed
imaging question, waits through warehouse startup, and prints the grounded SQL-backed answer.

From the approved managed-identity runtime, use `scripts/09-mcp-demo-client.py` with either
APIM URL. The client initializes MCP, lists tools, invokes the function, and handles the
Genie query/poll sequence. The curated Genie Agent MCP is used because its two data sources,
questions, and SQL examples are deployed code. The workspace-wide Genie One Unity Gateway
service is a separate option and must not be claimed ready without its own `EXECUTE` grant
and live tool-call proof.

For the finalized Intermountain onsite schedule:

- **11:00–12:00 (`Presentation and demonstration of MSFT/DB connections` — Jay, Joey):** run `job-hls-genie-mcp-demo` and `job-hls-uc-mcp-demo`, show anonymous `401` rejection, and explain how the pattern maps to IMH's `apim-ih-ent-eap-dev` gateway, `appi-ent-eap-dev-mcp` Application Insights logging, and Unity Catalog grants.
- **3:00–3:30 (`Foundry end-to-end capabilities (Jay), Fabric capabilities (Joey)`):** use `med-1009` in Fabric to show the provider Eventhouse baseline (`agent_ImagingModalityCounts()`), RTI/Eventstream, and where Fabric Data Agents fit as an upstream agent client in the updated architecture diagram. Keep the published Fabric Data Agent MCP call optional because a current call can fail to ground even while the direct KQL function returns CR, CT, and DX rows. Fabric and Databricks remain separate synthetic snapshots; do not compare their counts as parity.

## Teardown

```bash
DELETE_CATALOG=true DELETE_WAREHOUSE=true DELETE_FOUNDATION=true ./scripts/99-teardown.sh
```

Order: pause schedules → export final evidence → destroy bundle resources → optionally drop
the catalog, locations, credential, and bootstrap warehouse → optionally delete the workspace
and connector by the exact resource IDs recorded at creation.

**Teaching note.** All destructive flags default to `false`. Workspace deletion requires
`.state/foundation-<env>.json`; warehouse deletion requires `.state/warehouse-<env>.json`
with `created_by_bootstrap=true`. Deleting a shared metastore, credential, or storage account
by name prefix is how a demo teardown takes out someone else's environment.

## Hosted execution

Select Databricks in the orchestrator's Add-ons form, or add it from a completed
deployment. Full runs preserve `fhir-export` into `fhir-export-databricks` after the
last export and before HDS moves the source files. Add-later runs invoke
`phase-1/deploy-fhir.ps1 -ExportOnly -ExportContainerName fhir-export-databricks`.
The snapshot is in the existing storage account; full RG teardown removes it.

The orchestrator generates a private per-deployment `env.sh`, preserving
`FHIR_EXPORT_URL=abfss://fhir-export-databricks@<account>.dfs.core.windows.net` even
after reading foundation outputs. `FHIR_EXPORT_CONTAINER` controls preflight's
container check (manual default: `fhir-export`). `HLS_NONINTERACTIVE=1` explicitly
skips confirmation prompts in steps 02/05/06. Without that flag the manual review
prompts remain. `DATABRICKS_AUTH_TYPE=azure-cli` uses the signed-in user's Azure
profile; hosted bundle working copies run as that deployer, including test/prod,
rather than requiring a separate service principal. Steps 01–06 and validation 07
remain required and fail closed.


## What is still yours to decide

| Decision | Why no artifact commits to it |
|---|---|
| AI/BI dashboard layout | needs your reviewed visual and measure set |
| Ontology semantics | there is no one-to-one Fabric IQ graph; encode it in comments, constraints, metric views |
| Network isolation profile | VNet injection and private endpoints are a production profile, not a demo default |

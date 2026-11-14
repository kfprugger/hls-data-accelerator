# Changelog

## [Unreleased] — May 28, 2026

### Full component review fixes (2026-11-13–14)

- **Added** `specs/README.md`, the component specification for the deployment script, preflight, every phase, the orchestrator backend and UI, the hosted gateway and sandbox, the add-ons, teardown and the public tickets. Each component states its inputs, behavior contract, verification commands, known limits and status.
- **Added** portable hosted deployment. `hosted/Deploy-HostedOrchestrator.ps1` takes `-DeploymentProfile` (a profile name under `hosted/profiles/` or a path to a `.psd1` file; operators keep their own profile outside Git and copy `hosted/profiles/example.psd1` as the template), `-GitHubRepo` and `-DnsZone`. The registry, vault and storage names are parameters; when they are not set, the script derives deterministic names. The script checks that the signed-in `gh` user is an admin of `-GitHubRepo` instead of checking for one fixed account.
- **Added** `-AllowedDomains` to the hosted deployment script. At deploy time, the script resolves each domain to its Entra tenant through OpenID discovery and adds that tenant to `HLS_ALLOWED_TENANTS`. Approving a domain admits every account in its tenant. Consumer Microsoft-account tenants are refused.
- **Changed** the hosted allowlist defaults. A fork gets no default allowlist, and a fresh deployment with an empty allowlist stops. On a redeploy, the live gateway allowlist stays authoritative: the script keeps the live users and tenants unless you pass `-AllowedUsers`, `-AllowedTenants` or `-AllowedDomains`. A redeploy also reuses the live registry, vault, storage account and custom domain. `hosted/README.md` documents the access policy of `hls.jbatl.dev`: Microsoft employees in the Microsoft tenant plus three operator accounts.
- **Changed** the gateway to take the sandbox registry from `HLS_SANDBOX_IMAGE` instead of a fixed registry name.
- **Changed** the WardFlow bundle. It packages `caldova-cardio` and `rayfin-wardflow-persona-app`, and the build stops when either directory is missing at the target commit. `-WardflowCommit none` builds an empty bundle for forks without WardFlow. The sandbox UI build stage uses `node:22-bookworm-slim`, as the Rayfin app engines require.
- **Fixed** repeat alert emails for a device that keeps alerting. `scripts/deploy_clinical_activator.py` builds a stateful Reflex rule: the KQL source returns one row per device with `alert_active`, and the rule fires when `alert_active` becomes greater than 0. A device sends one email per alert episode; it can send another only after it has had no qualifying alert for the cooldown window. `Deploy-All.ps1` passes `-AlertCooldownMinutes` (default 10) as `--cooldown-minutes`. Before, the parameter defaulted to 15 and was never passed.
- **Fixed** `-AlertTierThreshold` having no effect. `Deploy-All.ps1` passes it as `--min-tier` (`WARNING`, `URGENT` or `CRITICAL`; default `URGENT`). Before, the Reflex source always used CRITICAL and URGENT.
- **Fixed** phase switches. `-Phase3` and `-Phase5` no longer deploy the bedside activator, and `-Phase3` skips Phase 7. The bedside activator runs on full runs and on `-Phase4`.
- **Fixed** `-RunEval` checking the wrong device count. `Deploy-All.ps1` passes the expected device associations (115 with the TCGA cohort, else 100), the resource group and the subscription to the evaluation harness.
- **Fixed** the evaluation's Eventstream gate stopping on a transient state after a capacity resume. A Failed node is terminal only when no node is creating, updating, pausing or resuming, the stream is not waiting for this run's resume, and 180 s have passed since the resume. Failures on streams that the run did not touch still stop the gate at once.
- **Fixed** patient fan-out in the Population Health & Quality model. Its patient relationships pointed to `agg_quality_measures.patient_id`, which is not unique. The six patient relationships now point to `dim_patient`, the distinct patient IDs of seven patient-level tables. Only absent optional sources are skipped and named. Missing required sources, schema drift and read/count failures stop the run before the dimension is written. Summary validation no longer replaces an unreadable table with an empty one; it initializes only genuinely absent optional tables with non-overwriting writes.
- **Fixed** duplicate `dim_hcc` keys. The table has one row per `hcc_code` (19 codes), and `run_pipeline` uses the one module-level CMS-HCC mapping list.
- **Fixed** empty `AppointmentDim.LocationKey` values in POA. Synthetic appointments carry a Location participant, and the demo bundle includes the Location resources.
- **Fixed** FHIR loader failures on throttling. All loader calls share one HTTP session that retries HTTP 429, 5xx and connection errors with backoff, and each response's status is still checked.
- **Fixed** teardown leaving companion items behind. Teardown deletes the UserDataFunction and SQL database items of every known Rayfin app, also when the app backend is already gone.
- **Fixed** preflight results lost when the script printed extra output. The backend parses the last complete JSON document in the preflight output and logs a parse failure with an excerpt.
- **Fixed** hosted deployment parsing of Azure CLI output. JSON parsing uses stdout only. Successful-command stderr is shown as a warning; failed commands retain stderr in the error instead of hiding the Azure failure behind a JSON parse error.
- **Fixed** cancellation on Linux and macOS. Each PowerShell run starts in its own process group, and cancel or shutdown stops the whole group. The kill refuses the server's own process group and runs only when the process leads its group. A finished or failed run always leaves the active-process table.
- **Added** learned stage ETAs. The backend records the duration of each succeeded phase and add-on (the last 20 per stage) in `stage_eta_samples.json` in its data directory. A hosted sandbox also reads the other sandboxes' samples read-only from `HLS_SHARED_DATA_DIR` and skips peer files over 512 KiB. `GET /api/stage-etas` returns the median of each stage that has at least 3 samples. The deploy wizard and the phase monitor use built-in estimates for the other stages.
- **Changed** the device sign-in link to a button. It copies the user code and opens the Microsoft device page in a new tab.
- **Fixed** add-on handling of a missing WardFlow checkout. All add-ons use one `WARDFLOW_ROOT` resolver. When WardFlow is missing, the rayfin add-on skips only the WardFlow persona app and deploys the three repository apps. Alert-recipient warnings show in the add-on status and clear at the start of each run.
- **Added** `npm test` to `orchestrator-ui` (Vitest 3.2.7).
- **Fixed** `rayfin-imaging` lint. The app has an ESLint 9 flat configuration, and the keyboard-handler and effect findings are fixed.
- **Fixed** the Databricks add-on alert hiding a higher tier. Cooldown applies per device and per alert tier in each 15-minute window, so a WARNING no longer suppresses a later URGENT or CRITICAL alert for the same device in that window.
- **Added** CI checks. The repository-data workflow parses the deployment scripts and runs the backend suite. The `databricks-bundle` workflow runs the Databricks implementation tests with hash-locked dependencies.
- **Fixed** Azure credential seal handling. Only the current per-sandbox key and the `HLS2` payload-v2 format are accepted; no legacy-key fallback remains. Startup removes readable legacy seals from the shared mount. Restore and cleanup preserve seals after read errors or incomplete header reads, so a temporary access failure does not delete a valid cache. Sealing and restore accept only a complete sign-in (a subscriptions profile and a non-empty refresh token), so an incomplete sign-in never replaces a valid seal or the active CLI cache. Seal writes, restore, sign-out and cleanup serialize on a lock file beside the seal, so cleanup never deletes a seal that a writer just replaced, and a directory that refuses the lock file costs only the lock timeout. The first release from this branch requires one Azure sign-in for users with older seals.
- **Fixed** alert stopwatch diagnostics. History lookback covers the cooldown, Reflex poll interval and latency allowance. Malformed or incomplete Kusto history results remain uncertain. T1 and T2 must belong to the current drop, and observed source timestamps are retained without invented fractions or local-clock substitutes. Invalid settling times fail before authentication or network access. Importing alert modules no longer changes process-wide networking.

### CMA TMDL-only deployment (2026-11-12)

- **Changed** CMA semantic-model deployment to use the repo TMDL as its only source. Python HDS deployment creates or updates the CMA model and report before the vendor Power BI deployer runs. The duplicate PowerShell CMA finalization step is removed; no model rewrite runs after enrichment. Repeat deployments retain the existing model and report IDs.
- **Removed** the duplicate CMA BIM patch helper, its tests, and its staging calls. The approved relationships remain in the canonical TMDL.
- **Fixed** CMA portability by replacing the exported SQL host and database in all 18 partitions with `__SQL_ENDPOINT__` and `__DATABASE_NAME__`. The report also receives its target workspace and semantic-model binding at deployment time.
- **Hardened** the CMA Python and PHQ PowerShell directory-to-definition builders: each supplied replacement key must match source content. A missing match stops deployment instead of leaving a stale binding.

### Demo enrichment capacity resume (2026-11-11)

- **Fixed** `synthea/apply_demo_enrichment.py` hiding a failed capacity resume. When the workspace capacity is paused, the `outreach` and `sdoh` modes resume it through ARM. The resume request ignored its exit code and had no timeout, so a denied resume waited 240 s and then reported only "Workspace must be assigned to an active Fabric capacity". The request now times out after 120 s, and a failed request stops the run with the Azure CLI error. The runner's other Azure CLI calls use the same 120 s timeout.
- **Added** `--no-capacity-resume` to `synthea/apply_demo_enrichment.py`. A resumed capacity bills until someone pauses it. With the flag, a paused capacity stops the run and stays paused. Deployments keep the default and resume the capacity, the same as `eval/deployment_eval_harness.py`.

### CMA metadata relationship join type fix (2026-11-11)

- **Fixed** the Care Management Analytics model joining `social_determinant.name` (string) to `sdoh_datasetmetadata.sdoh_datasetmetadata_id` (int64). The canonical CMA TMDL uses the int64 metadata key.
- **Fixed** the CMA model's location-to-person link: `person.location_id` is now the foreign key to `location.location_id` (the one side is the unique key). Nine fact-to-dimension links filter one way (`oneDirection`): `procedure_occurrence` and `measurement` to `person`, the three `care_plan` child tables, and the four `social_determinant` dimensions. `condition_occurrence`, `cost`, and `visit_occurrence` to `person`, and `person` to `location`, keep `bothDirections` because the report filters through them in reverse; with them one-way, every condition showed the grand-total cost. Dimension-to-dimension links (`location.zip`, the two `zip_to_fips_mapping` links) keep `bothDirections`. These relationships live in the canonical CMA TMDL.
- **Fixed** the inactive `care_plan.person_id` link. It is now active with `bothDirections`, so care-plan charts count only the patients with that care plan instead of every patient. The model's links form a tree, so no filter path is ambiguous.
- **Fixed** the repo CMA TMDL join `social_determinant.category_id` to `sdoh_category.subcategory_id`. The ETL writes the subcategory key to `category_id`, so the category-key join was the wrong grain.
- **Fixed** the repo CMA TMDL join `social_determinant.location_value` to `sdoh_fips.fips_code` instead of `zip_to_fips_mapping.zip`. The Gold ETL writes county FIPS codes into `location_value` for `%fips%` location types, so the ZIP join compared county codes to ZIP codes.
- **Fixed** the demo SDOH seed (`phase-2/seed_cma_sdoh.py`) to write the vendor Gold format that these joins expect: one row per county and measure, `location_type` `COUNTYFIPS` with the county FIPS code in `location_value`, and the subcategory key in `category_id`. The old ZIP-typed rows matched neither join. The ZIP-to-county table adds the nine Atlanta ZIPs that Synthea assigns but the table lacked; 37 of 100 med-1024 patients and 26 of 100 med-1028 patients had no SDOH values. ZIP 30316 moves to DeKalb County, which holds 84% of its land area.
- **Documented** tables left intentionally unlinked. Quality `fact_claim`, `dim_payer`, and other tables share no true keys with the model. OMOP `concept` has no link because the `concept_id` columns to join are not chosen. POA `AttributionModelDim` has no foreign key. Vendor tables regenerate on each sync, so they are not deleted. Unlinked dimensions do not break filters.

### Source-integrity CI dependency order (2026-11-10)

- **Fixed** clean-checkout TCGA cohort tests failing before metadata generation because the shared Patient 360 seeder imports `requests` and `azure-identity`. Install the existing locked backend dependencies before the Synthea suite, rather than after it. The dataset guard still runs first with its schema-only dependency set.
- **Fixed** the standards-view CLI regression depending on an untracked `rayfin-imaging/work/tables` dataset. The test now creates isolated Parquet tables and runs the CLI in a temporary layout, checking that it selects the requested patient's FHIR and DICOM mappings rather than another patient's rows.

### Daylight theme for med-1109 Rayfin Imaging & WardFlow (2026-11-10)

- **Added** Joey's **Daylight** theme variant (Direction C - Broadcast placard on warm paper) to `rayfin-imaging`, scoped exclusively to the `med-1109` Fabric workspace (`8be8f60c-dae7-4c79-9307-683c5794dcf7`) and hosting domain (`elite-otter-03514eba33-westus2.webapp.fabricapps.net`).
- **Scoped runtime mechanism**: A committed deployment-origin/workspace lookup map in `src/hooks/useTheme.ts` inspects runtime context (`window.location.hostname` or Fabric workspace ID) and applies `data-theme-variant="daylight"` to the document root element. This design survives hosted add-on reruns and full redeployments of med-1109 without requiring custom build flags. All other deployments (e.g. `med-1103a`, `elfin-field-43838dcb1c-westus2.webapp.fabricapps.net`) retain Sanjay's source theme byte-for-byte in look.
- **Styling tokens**: Warm paper (`#F4F1EA`), charcoal ink (`#1F1D1A`), gold accent marker band (`#FFB900`), ink-ruled plates (`2px solid #1F1D1A`), and hard ink offset shadows (`6px 6px 0 #1F1D1A`). Applied across the app shell, navigation, WardFlow cardiology (kpis, review rack, alerts, Masimo telemetry, EKG trace, agent loop), 2D/3D/4D imaging viewers, Patient 360, Data Map, and Ask Data Agent. High-contrast WCAG AA compliance verified across all text and dark DICOM canvases preserved within daylight ink frames.

### Caldova cardiology Rayfin Fabric app companion (2026-11-10)

- **Added** an optional cardiology Rayfin companion app. When the WardFlow bundle contains `caldova-cardio/app/rayfin/rayfin.yml`, the cardiology add-on deploys it after the Container App: it installs Rayfin CLI 1.36.2 in a per-deployment copy, provisions the item, builds the static export with the Container App URL and the app registration's client and tenant IDs, and records the hosting origin as a Rayfin redirect URI. If that origin is new, phase 8 runs again with `CardiologyRayfinOrigins`, which registers it as an SPA redirect URI and as the only cross-origin caller allowed by the Container App. Reruns pass the recorded origin to the first phase-8 deploy, so phase 8 does not remove it.
- **Added** the companion URL to the cardiology add-on resources (`rayfinUrl`) and to the Container App as `CALDOVA_RAYFIN_APP_URL`. Any failure in these steps fails the cardiology add-on. The add-on also fails if the Container App has no `CALDOVA_AUTH_CLIENT_ID`, so it never builds an unauthenticated bundle.
- **Fixed** new-instance cardiology redeployments losing the existing Rayfin origin. Without current-instance history, the add-on recovers the installed CORS origins or companion link before phase 8 reconciles its registration. An interrupted deployment can recover registered SPA origins from the existing single-tenant registration only when its estate owner tag and exact app callback match. Lookup errors, invalid origins, or an unowned registration fail before that reconciliation.
- **Fixed** cardiology add-on reruns refused by preflight when the US data-zone quota of every candidate model is in use. As phase 8 does, preflight now accepts the candidate model that the environment already runs (a `DataZoneStandard` deployment in the `cardiology-app` AI account of `rg-<workspace>-cardio`). Only a new environment or an explicitly requested model needs 50K TPM of free quota.

### Hosted sandbox hardening and add-on runtime (2026-11-07 to 2026-11-10)

- **Changed** the hosted Azure sign-in seal. The AES key now comes from the per-sandbox gateway key, with the user's `tid:oid` bound in as HKDF info. The old key came from `tid:oid` alone, so any sandbox on the shared Azure Files root could decrypt another user's refresh token. The sandbox does not read a seal written under the old key: after this update, each user signs in to Azure once, and that sign-in replaces the old seal.
- **Added** hotfix validation for hosted sandboxes. A hotfix tar in the sandbox's own `HLS_DATA_DIR` applies only when its `.hls-hotfix-commit` member equals the image's `HLS_IMAGE_COMMIT`. Any other tar is renamed `<name>.rejected` and is not unpacked. Tars in the shared root are refused. A failed unpack stops the sandbox at start. Applied tars apply again at boot while their marker matches the image.
- **Changed** the sandbox image build. `Deploy-HostedOrchestrator.ps1` archives one resolved commit and passes it as the `HLS_IMAGE_COMMIT` build argument. The Dockerfile rejects a value that is not a 40-character SHA.
- **Changed** shared run-history import. Peer snapshots open read-only (`mode=ro`), and nothing is written into a peer directory. Imported runs carry `customStatus.importedFrom`; they do not count as active runs, and restart recovery skips them. An import replaces only unknown IDs and earlier imports, never a run that this sandbox owns.
- **Fixed** continuation phase skips. The skip decision uses the latest outcome of each phase across the continuation chain, so an older failure no longer blocks a phase that a newer attempt completed.
- **Changed** Databricks metastore-pause continuations to live in `orchestrator/shared/continuations.py`, so a hot reload of `activities.addons` keeps them.
- **Fixed** the sandbox image for add-ons. The orchestrator venv installs `utilities/repository-data-requirements.lock`, so the rayfin add-on finds `pyarrow`. The image ships the repo-root `scripts/` directory, so the researcher persona, clinical activator and SpO2 stopwatch steps can run.
- **Fixed** the Databricks OneLake interop step failing with "Expected exactly one clinical_lakehouse, found 0". The step lists Fabric items again before the lookup, because the rayfin add-on creates the lakehouses later in the same run. When the Rayfin lakehouses are absent, the step is marked skipped with the reason.
- **Fixed** the rayfin add-on's Silver TCGA check. It imported a function that does not exist and queried columns that HDS Silver does not have. It now reads `identifier_string` for the GDC TCGA barcode over pyodbc and ODBC Driver 18. `04-unity-catalog-bootstrap.sh` treats `DELTA_FEATURE_DROP_FEATURE_NOT_PRESENT` as an already-dropped `catalogManaged` feature, so reruns succeed.
- **Fixed** recovered PowerShell retries counted as errors. The log classifier uses the explicit `[INFO]`, `[WARN]` and `[ERROR]` tags before keyword matches, so a recovered retry no longer forces an HDS pipeline rerun.
- **Changed** the demonstration add-on steps (ticket 012). The rayfin add-on runs TCGA cohort seeding (default on), the researcher persona (opt-in `enable_researcher_persona`), the SpO2 alert stopwatch and clinical activator (default on; needs an alert email) and Databricks interop (default on). A failed step raises with the script's error output, and a missing script raises. `Deploy-All.ps1` calls `scripts/deploy_clinical_activator.py` instead of its inline Reflex builder.
- **Added** elapsed timers to the deployment history and a final duration to the phase monitor ("Completed in", "Failed (…)", "Cancelled (…)"). A finished run uses `completedAt` or the backend `durationSeconds` before the sum of phase durations.
- **Added** a "100% synthetic / public de-identified data" badge with a HIPAA Safe Harbor note to the rayfin-imaging header.

### Az PowerShell tokens, HDS run reuse and Reflex retries (2026-11-09)

- **Changed** the Az PowerShell preflight check. When the Azure CLI is signed in and no Az context exists, the check reports "delegated to Azure CLI". When neither is signed in, it reports "Not logged in to Azure PowerShell".
- **Added** a process-scoped `Get-AzAccessToken` shim to `Deploy-All.ps1`. When the Az context is missing or belongs to another tenant, the shim gets tokens with `az account get-access-token --tenant <expected>`. It refuses a token for any other tenant.
- **Changed** `-SeedTcgaCohort` in `Deploy-All.ps1` to default to `$false`. The orchestrator passes `-SeedTcgaCohort:$true` only when the rayfin add-on will seed the TCGA cohort; Deploy-All then sizes the emulator for 115 devices instead of 100.
- **Added** `-ReseedData` and `-ReuseRunsStartedAfterUtc` to the HDS pipeline calls. A Completed Fabric pipeline run is reused only when it started after the current deployment began. `-ReseedData` never reuses a run.
- **Fixed** Reflex creation in `scripts/deploy_clinical_activator.py`. Each Fabric call is tried up to eight times on HTTP 429, a 5xx status, a 403 `RequestDeniedByInboundPolicy` response or a network error. The wait honours `Retry-After` and is capped at 60 s. Before it sends a create again, the script lists the Reflex items and reuses one that exists.
- **Changed** the ontology v1 probe in `phase-4/deploy-ontology.ps1`. An ontology counts as legacy v1 only when its `getDefinition` call succeeds and returns no `.tmdl` part. A failed probe or a failed DELETE stops the deployment. The LRO wait limit is 5 minutes.

### Continuations, LRO handling and add-on inputs (2026-10-27 to 2026-10-28)

- **Fixed** Phase 7 Eventstream and PayerOpsActivator updates. Each update polls its own LRO. A `Failed` or `Cancelled` status stops the deployment with the operation body.
- **Changed** continuation skips. A succeeded "HDS SOURCE DEPLOYMENT" or "HDS PIPELINES" phase sets `skip_hds_source`.
- **Fixed** Phase 4 Fabric REST timeouts. Each call has a 60 s timeout and is retried up to six times. On a continuation, Phase 4 skips when `ClinicalDeviceOntology` and the clinical Data Agents already exist.
- **Changed** the cardiology resource prefix. `DeployRequest` accepts 3–12 lowercase letters or digits that start with a letter, and the derived prefix is capped at 12 characters.
- **Fixed** Databricks CLI runs without tenant context. The add-on exports `ARM_TENANT_ID` from the expected tenant.
- **Added** history-backed add-on inputs. The Databricks environment and admin group, cardiology location, prefix, app and reviewer users, and chat model and version keep recent values and offer built-in suggestions.
- **Added** a region fallback. When the cardiology model quota check fails, the validation panel offers to deploy AI Foundry in the region that preflight suggests.

### Hosted sign-in and deploy wizard (2026-10-09)

- **Fixed** the device-code parser for Azure CLI 2.91. It accepts `https://login.microsoft.com/device` and returns the user code.
- **Changed** the deploy wizard. It no longer shows mock subscriptions or capacities when Azure is not signed in. It shows "Sign in to Azure to load your accessible subscriptions" or a live-scan warning.
- **Fixed** hosted sign-out with no Az context. `Disconnect-AzAccount` runs only when `Get-AzContext` returns a context, then `Clear-AzContext` runs, and sign-out returns `signed_out`.
- **Changed** the saved sign-in target. Only GUID-shaped tenant and subscription IDs persist.

### Material 3 frontend redesign (2026-10-09)

- Replaced Fluent UI components and icons with current MUI components, a restrained Material 3 Expressive theme, and platform-neutral **HLS Data Accelerator** branding. The standalone Griffel styling engine remains for feature layouts; no Fluent component dependency remains.
- Added an obvious **Sandbox & sign-in** flyout: right drawer on larger screens and full-screen sheet on phones. Authentication polling and device codes belong to a persistent provider, so hiding the flyout or changing routes does not cancel sign-in or issue duplicate login requests. Deployment tenant/subscription stays visible in the shell.
- Added **Connect → Configure → Validate → Review → Deploy**, with actual prerequisite requests, in-memory configuration drafts across navigation, explicit target review, and mandatory revalidation after configuration or deployment-account changes. Transient device-status errors retain the original session and retry rather than permit overlapping sign-ins. Aggregate prerequisite failures remain visible even without individual check rows. Existing deployment APIs and payloads are retained.
- Separated run **Progress**, **Resources**, and **Logs**; log-following is optional and scrolling up preserves manual inspection. Added responsive navigation, stacked phone configuration, desktop review panels, foldable viewport-segment styling, labelled form controls, dark/light modes and reduced-motion support.

### Hosted deployer (2026-10-08)

Users can now deploy the accelerator into their own tenant, subscription and Fabric capacity from a hosted portal instead of a local install. See `hosted/README.md`.

- **Added** `hosted/`: a gateway (`hosted/gateway`, multi-tenant Entra sign-in, allowlist of tenant/email or tenant/object-ID pairs, per-user sandbox lifecycle, streaming reverse proxy, idle reaper), the sandbox image (`hosted/sandbox`, today's backend and UI with pinned Azure CLI, Az PowerShell, Bicep, AzCopy, Node and Databricks CLI), infrastructure (`hosted/infra/main.bicep`), `hosted/Deploy-HostedOrchestrator.ps1` and the `hosted-orchestrator` GitHub Actions release over OIDC. WardFlow cardiology source ships as a data-only `hls-wardflow-bundle:<commit>` image published from the operator's machine.
- **Added** hosted mode to the backend (`HLS_HOSTED=1`): a gateway-key guard, `/api/hosted/activity` and `/api/hosted/whoami`, device-code sign-in to the user's tenant for Azure CLI and Azure PowerShell (`/api/auth/device-login`, Conditional Access blocks explained), and the built UI served from the backend. Credentials stay in the container; history, logs and state ledgers go to `HLS_DATA_DIR`, with SQLite kept on local disk and copied to the share.
- **Added** Databricks, Rayfin and cardiology add-ons as deploy-form toggles that can also be added to a completed deployment. Databricks reads a manifest-checked copy of the FHIR export (`fhir-export-databricks`, taken before HDS ingestion moves files) and pauses with instructions when it can't assign the regional metastore. Rayfin runs from per-deployment copies with per-command token audiences. Cardiology runs the pinned WardFlow scripts in seed, aggregator, Gold, app order with a selectable chat model.
- **Changed** deployments to require an explicit tenant and subscription; the BrakeKat defaults are gone from `DeployRequest`, `invoke_powershell.py` and `Deploy-All.ps1`. Linux PowerShell temp-path fixes in the phase scripts.
- **Removed** the never-used Azure Functions host (`orchestrator/function_app.py`, `host.json`, `bicep/orchestrator-infra.bicep`, the Functions-only activity modules) and the `azure-functions` packages from `requirements.txt`/`requirements.lock`.
- **Fixed** Databricks preflight rejecting a valid subscription because Azure CLI 2.91's `account list-locations` does not accept `--subscription`. Region availability now comes from the tenant-checked ARM endpoint for the deployment's explicit subscription; unsupported provider regions still fail preflight.
- **Fixed** preflight validating an unrelated capacity rather than the user's selected capacity. It now validates the requested capacity name/resource group/subscription and requested deployment tenant/subscription. Hosted CLI profiles also enable noninteractive extension installation at startup.
- **Fixed** hosted sign-in losing the deployment tenant/subscription after refresh. Non-secret target IDs are saved together in sandbox-backed history and a portal-identity-scoped tab draft; an in-progress device-code flow restores its existing code and remaining lifetime. Expired flows release the sign-in controls. Recovery stays in the authentication state owner without changing sign-in presentation.
- **Added** **Get a new code** in the pending sandbox sign-in panel. It cancels only that device-code session, checks cached credentials, then requests another code for the same tool and target. It does not sign out either Azure tool or clear their token caches; cancellation is refused for completed sign-ins and active deployments.
- **Added** automatic flyout scrolling when Azure CLI/PowerShell sign-in or code reissuance is requested, and again when its code or outcome arrives. Only the flyout moves; reduced-motion users receive instant scrolling.
- **Fixed** the hosted imaging viewer build failing because `/usr/local/bin/yarn` pointed to an uncopied `/opt/yarn-v1.22.22` directory. The image includes that pinned runtime directory and fails its build if Yarn cannot execute inside a PowerShell pipeline.
- **Fixed** continuation failing to clear a previous Databricks snapshot when AzCopy deleted parent folders concurrently with their files. Cleanup now deletes top-level ADLS directories recursively and drains root batches before verifying emptiness; initial snapshots and add-later exports use the same helper, without suppressing storage errors or weakening manifest checks.
- **Pinned** the hosted DICOM toolkit to corrected revision `9b70dec8a8ad5a29cb7255f0c0c54b7cb4204e38`, whose Yarn/Webpack viewer build uses the previously proven OHIF revision `9a2d2c3d136725b2b322a47340ecf684e55dd253`. Moving master/latest stable now use incompatible Node 24/pnpm tooling. Full viewer assets are compiled in ACR and packaged with provenance for deployment-time proxy configuration, avoiding an 8 GiB compiler heap in the 4 GiB authenticated sandbox; no viewer feature is disabled.
- **Fixed** Databricks add-later FHIR export resolving a nonexistent `properties.hostName`. The export-only path reads the AHDS service's `authenticationConfiguration.audience` using its explicit ARM API version and validates the service endpoint before exporting.
- **Fixed** add-on directory lookup appending an invalid Azure subscription argument to `az ad group show`. It now resolves the requested group through Microsoft Graph with the deployment-tenant-pinned user token. Databricks metastore discovery/assignment uses supported workspace CLI commands rather than an account-console URL returning HTML; non-JSON API failures are reported safely and preserve the manual account-admin pause path. Cardiology resolves its AHDS endpoint from the same actual audience property.
- **Changed** add-ons (Databricks, Rayfin, cardiology) no longer gate the base deployment. The base estate is validated and reported `Completed` first; selected add-ons then run in the background and report per-add-on status, and the optional capacity pause runs after they finish. Databricks identity or metastore propagation waits can no longer hold a default deployment. Running add-ons now count as active work, so the hosted idle reaper cannot delete a sandbox mid-add-on (previously add-later runs were not counted).
- **Added** Databricks admin-group provisioning through the supported external-group API (`databricks workspace-iam-v2 resolve-group-proxy`) before Unity Catalog grants. When Automatic Identity Management is off, the add-on fails with the exact account-console step. Databricks exposes no public API for that account setting (it is absent from `account settings-v2` and the CLI), and it is on by default only for accounts created after 2025-08-01.
- **Added** `GET /api/auth/live` (`orchestrator/shared/live_credentials.py`): mints a real token per deployment audience (ARM, Fabric, Graph, Storage, Databricks) through Azure CLI and Az PowerShell, requires each token's `tid` claim to equal the subscription tenant and to have at least five minutes left, and makes one read-only ARM, Fabric and Graph call. `/api/auth/context` only reports cached login state, which can pass while token minting fails. Tokens are never returned. Calls to each tool are serialized: parallel `az` token requests were measured reporting "User does not exist in MSAL token cache" for a healthy login, and racing on that cache can damage it.
- **Fixed** the Databricks bundle failing validation for `test`/`prod` targets (`mode: production` must set `workspace.root_path`) once `run_as` is removed to deploy as the signed-in user. Every production target now gets `/Workspace/Users/<user>/.bundle/${bundle.name}/${bundle.target}`.
- **Fixed** one failing add-on aborting the others and marking never-started add-ons `failed` with its error. Databricks, Rayfin and cardiology are independent; each runs and reports its own status, and the run fails at the end with every failure listed. Cancelling the deployment still stops the remaining add-ons.
- **Fixed** Databricks bundle deploys failing with `error downloading Terraform: unable to verify checksums signature: openpgp: key expired`. The sandbox pinned Databricks CLI 0.278.0, which does not recognize the bundle's `engine: direct` setting ("unknown field: engine"), so it fell back to the Terraform engine and tried to download Terraform with an expired embedded HashiCorp signing key. The sandbox now pins 1.17.0, the version the bundle was developed against, which recognizes `engine` and needs no Terraform download.
- **Fixed** Rayfin `npm ci` failures and hangs in hosted sandboxes. The image includes `build-essential`, `pkg-config` and `libsecret-1-dev` for the native `keytar` dependency, and add-on working copies now use container-local ephemeral storage (`HLS_ADDON_WORK_DIR=/tmp/hls-addons`) instead of the persistent Azure Files `/data` mount, whose SMB metadata latency left `npm ci` asleep after hundreds of MB of writes. Deployment history and logs remain on `/data`. Node stays at 20: Rayfin CLI 1.36.2 supports `>=20 <21 || >=22` and Vite needs `^20.19`; `EBADENGINE` warnings from transitive packages are not failures.
- **Fixed** fresh hosted Databricks workspaces falling into the manual metastore pause because workspace discovery invoked the optional Azure CLI `databricks` extension, whose dynamic install failed in the sandbox. Discovery now uses generic ARM resource commands; the Databricks CLI still performs the supported metastore assignment.
- **Fixed** Rayfin command-center deployment rejecting its Functions package because the required `host.json` was excluded from committed build contexts. The generated Functions host configuration is now tracked and ships in hosted add-on working copies.
- **Changed** pending device sign-in to present the Microsoft device page as the green **Next** action and the replacement-token action as a separate orange restart control.
- **Fixed** a restored, already-saved deployment target producing a misleading HTTP 409 while both Azure tools showed signed in during an active deployment. The client no longer rewrites an unchanged target, and the API treats an identical `PUT` as idempotent while continuing to reject actual target changes.
- **Fixed** repeated hosted Databricks deployments reusing metastore-global `hls_test` catalogs, storage credentials, and external locations from an earlier estate. Hosted runs now derive a deployment-scoped Databricks namespace from the globally unique FHIR storage account while retaining `dev`/`test`/`prod` as the bundle target.
- **Fixed** a fresh Databricks stream workflow failing its first freshness gate with zero Bronze rows when `starting_offsets=latest` established checkpoints at the same instant as the first triggered run. Only that exact empty-Bronze bootstrap condition waits 30 seconds and retries once; stale, empty-Silver, deduplication, and all other failures still fail closed.
- **Fixed** a successful Rayfin deployment being marked failed when `rayfin up status --json` prefixed its JSON with `[rayfin] using ambient token from RAYFIN_TOKEN`. Add-on status parsing now extracts the emitted JSON object while still rejecting output with no object.
- **Fixed** the Databricks `hls-stream-to-gold` job deploying with its 5-minute schedule `UNPAUSED` before the tables it reads exist. The batch medallion that creates `silver.device_association` only runs in step 06, so from deploy until then every scheduled run failed after about 13.5 minutes of serverless compute, forever if a step failed, and its active run made `bundle deploy --fail-on-active-runs` fail with `job ... is running`. The bundle now has `stream_schedule_pause_status` (default `PAUSED`); `06-run-and-gate.sh` sets it `UNPAUSED` in its final deploy after the gates pass, which `07-validate-deployment.py` already required.
- **Fixed** an idempotent Databricks rerun racing the already-unpaused five-minute `hls-stream-to-gold` schedule. Before `bundle deploy --fail-on-active-runs`, step 05 now pauses the existing schedule through the Jobs API and waits for active runs to finish; step 06 remains the only place that unpauses it after all gates pass.
- **Fixed** the Databricks add-on failing with `Failed to get user id for email: alerts@... (400 INVALID_PARAMETER_VALUE)`. The deployment's alert recipient is also the Fabric Activator recipient and can be any mailbox, but a Databricks alert subscription must name a workspace user. The add-on now passes it only if `databricks users list` finds it; otherwise the alert deploys paused with no recipient, which the scripts already support, and a warning is logged.
- **Fixed** `07-validate-deployment.py` failing `clinical_alert: recipients=0` on a deployment with no reviewed recipient. The bundle always deploys the alert (paused, empty subscription), but the validator only skipped when the alert was absent, so the documented "no recipient" state failed. It now reports a skip (never a pass) when the alert is paused and no `ALERT_EMAIL` was supplied, and still fails when a recipient was supplied but did not land, or when a recipient-less alert is not paused.
- **Fixed** the API-first evaluation harness failing in hosted sandboxes before it reached live checks. Its localhost orchestrator requests now carry the sandbox gateway key, preflight reuses the authenticated tenant and subscription IDs required by `DeployRequest`, and every Fabric REST/MCP request carries the owning official `x-ms-fabric-skill` telemetry (`eventstream-cli`, `eventhouse-cli`, `powerbi-report-cli` or `fabriciq`).
- **Fixed** cardiology starting with stale live telemetry after a Fabric capacity resume. Before consuming the base deployment, the add-on now resumes `MasimoTelemetryStream` from its last stopped position and waits for every source and destination to report `Running`. Cardiology still requires only a completed phases 1–7 Fabric estate; Rayfin and Databricks selection or status cannot gate it. Multi-add-on requests run cardiology first, then Rayfin, then Databricks while remaining serialized around shared Azure CLI token caches. Fabric API failures now retain their bounded response body, and pagination rejects cross-origin continuations.
- **Added** Rayfin CLI diagnostic logs to hosted add-on run logs. Each `rayfin up` writes one log under `~/.rayfin/logs`, which keeps only the newest 20 and is wiped when the sandbox image rolls out. The add-on now finds the log whose first record names its own process, copies it whole to `/data/logs/rayfin/<deployment>/`, and appends up to 2,000 lines to the deployment's run log tagged `source: rayfin-cli`. A missing or unreadable log is logged as a warning and never changes the command result.

### New-tenant deployment fixes (med-1006, 2026-10-07)

A full deployment into a brand-new Fabric tenant (Caldova, `med-1006`) exposed defaults that the BrakeKat tenant had always supplied.

- **Fixed** the HDS environment failing to publish (`EnvironmentPublishFailed`, Spark libraries `Failed`) in a new tenant. New tenants default workspaces, and so every new environment, to Fabric Runtime 2.0 (Spark 4), while HDS 1.4.0 and its pinned `environment.yml` libraries target Runtime 1.3 (Spark 3.5). `orchestrator/activities/deploy_hds_source.py` now sets the workspace default runtime and the environment's staged Spark compute to `HDS_SPARK_RUNTIME_VERSION` (1.3) before publishing, and treats a published environment on any other runtime as stale, so it is restaged and republished.
- **Fixed** the Silver FHIR reference gate rejecting Conditions that have no encounter. HDS stores an absent reference as an all-null struct, never SQL NULL, so the 60 synthetic demo-enrichment Conditions (`synthea/enrich_demo_cohort.py`, `subject` only) failed `Condition.encounter` and stopped Phase 3 before OMOP/CMA. Encounter is optional (0..1) in FHIR: `Assert-SilverFhirReferencesIntact` (`phase-2/storage-access-trusted-workspace.ps1`) now marks the Condition, Observation and Procedure encounter checks optional and flags them only when the reference carries a display, type or identifier system but no resolvable id. Required references (subject, patient, beneficiary) are still rejected when empty. `phase-2/tests/test_storage_validation_helpers.ps1` now runs under the script's `Set-StrictMode -Version Latest`, so extracted functions fail in tests as they would in a deployment.
- **Fixed** Phase 6 failing on `DevicePayerOntology` graph hydration with `JobInstanceStatusDeduped` ("A job instance of the same job type is already running"). `phase-4/deploy-ontology.ps1` polled the newest job instance rather than the one it submitted and treated `Deduped` as a failure. `Invoke-GraphModelRefresh` now polls its own job's `Location`; on `Deduped` it waits until the GraphModel has no `NotStarted`/`InProgress` refresh, then submits again (up to 3 submissions within 30 minutes) so the graph reflects every Gold table written before the call. `Failed`/`Cancelled` still fail the step.
- **Fixed** a continuation that could re-seed a populated estate. When the resource-group probe failed (`az group exists` exiting non-zero), `_cloud_state_sync` reported the group as deleted, so the live fallback never counted FHIR and read the 100-patient estate as empty; the start applied no `reuse_patients`/`skip_synthea`/`skip_dicom` and would have generated and loaded a new Synthea cohort (it was cancelled before Phase 1). A failed group probe is now unknown (`unreachable`), `_query_fhir_counts` reports `countsVerified` only when the Patient and Device counts were read (a resource group without a FHIR service counts as a verified zero), and `_apply_live_continuation_skips` refuses to start (HTTP 503, retry) when the workspace, resource group or FHIR counts cannot be verified.
- **Fixed** `eval/deployment_eval_harness.py` aborting on any estate outside BrakeKat: it checked and resumed a hard-coded capacity (`fabrjbwu2`) before resolving the workspace. It now resolves the workspace first and derives the capacity's ARM ID from the workspace's Fabric `capacityId` via Azure Resource Graph, in whichever subscription holds it (`--capacity-id` overrides).

### Fresh-workspace deployment fixes (med-1003, 2026-10-05)

A full deployment into a new workspace (`med-1003`) exposed ordering and timing assumptions that existing workspaces never hit.

- **Added** a post-deployment test plan (`eval/README.md`) and Clinical Triage test-row seeding (`rayfin-clinical-triage-app/scripts/seed_test_triage_rows.py`). A fresh deployment has no triage records, so the app had nothing to show; the script inserts one synthetic, clearly marked row per device from the latest live `fn_AlertLocationMap` alerts (all three tiers and statuses, masked patient aliases), and reruns insert nothing.
- **Fixed** HDS environment staging: a just-created Fabric environment reports publish state `Success` with nothing published, and Fabric answers an empty published or staged library list with 404 `EnvironmentLibrariesNotFound`. Staging now treats exactly that error as "no libraries" and stages and publishes; any other 404 still fails.
- **Fixed** readiness checks against lagging Lakehouse SQL endpoints. Silver tables were not yet listed after the clinical pipeline, bronze `ImagingDicom` read 0 rows over SQL for 25 minutes while its Delta log held 8,794, and the Phase 3 reporting tables stayed invisible for all 20 attempts. Readiness waits (`phase-2/storage-access-trusted-workspace.ps1` and the Phase 3 reporting gate in `Deploy-All.ps1`) now call `refreshMetadata` on the Lakehouse's SQL endpoint before each retry; a 4-second sync made the reporting tables queryable. Silver reference validation also waits (bounded, 20 minutes) until every table it checks is listed.
- **Fixed** Data Agents on a fresh workspace selecting Eventhouse functions that only Phase 7 created: the Phase 3 imaging agent selects `agent_imaging_summary` and the `agent_Imaging*` functions, and the Phase 4 Patient 360 and Clinical Triage agents select `agent_CurrentAlertSeverity`, `agent_LowOxygen`, `agent_TelemetrySevenDaySummary`, `agent_CurrentDeviceSummary` and `agent_ClinicalAggregateSummary`. `phase-7/agent-grounding-backfills.ps1` now provides `Invoke-ImagingAgentGrounding`, which Phase 3 runs before configuring its agent, and `Invoke-ClinicalAgentGrounding`, which `phase-2/deploy-data-agents.ps1` runs before selecting; Phase 7 re-runs both.
- **Fixed** Data Agent native schema selection racing the agent's first datasource sync: a just-created agent listed the Eventhouse functions 13 ms after the selection preflight read the element tree and declared `agent_ImagingModalityCounts` missing. `Set-DataAgentNativeSchemaSelection` (`utilities/data-agent-selection.ps1`, and the FabricDicomCohortingToolkit copy) now re-reads within a bounded window (`-SyncWaitSeconds`, default 300) before calling a target missing; nothing is selected until every target resolves.
- **Fixed** the Databricks destination on a fresh workspace: Genie spaces query Gold and Silver tables that only exist after Step 6, so `05-deploy-bundle.sh` succeeds when the Genie spaces are the only pending resources (any other error still fails) and `06-run-and-gate.sh` creates them after both gates pass. The README documents `DATABRICKS_AUTH_TYPE=azure-cli` for browserless runs and the account-admin CLI for metastore assignment.
- **Fixed** Phase 4 on a fresh workspace: the ontology projection notebook read Gold `fact_diagnosis` to build `FactDiagnosisOntology`, but only the Phase 6 claims materializer creates `fact_diagnosis`, so the notebook failed with `PATH_NOT_FOUND`. `DevicePayerOntology` binds the same Phase 6 Gold tables (`fact_claim`, `care_gaps`, `agg_risk_scores`, ...). `phase-5/materialize_claims_quality.py` now writes `FactDiagnosisOntology` from the final `fact_diagnosis` after validation, and Phase 6 deploys `DevicePayerOntology` and binds it to the payer agents once materialization completes; Phase 4 deploys only `ClinicalDeviceOntology`. `Add-OntologyDatasourceToAgents` moved to script scope so both phases can call it.
- **Fixed** continuation runs deploying ontologies without clinical and imaging entities. A continuation passes `-SkipFhir`/`-SkipDicom` because an earlier run already loaded that data, and Phase 4 read those switches as "family absent": the projection notebook ran with `INCLUDE_FHIR=False`/`INCLUDE_DICOM=False`, `DevicePayerOntology` dropped FHIR and DICOM entities, and the imaging cohort agent lost its clinical ontology binding. HDS creates every Silver table and the projections tolerate empty sources, so the notebook and both ontologies now always include FHIR and DICOM.
- **Fixed** auto-resume deploying the clinical agents without an ontology. A run that failed at "Phase 4: Ontology-Aware Data Agents" still listed "Phase 4: Ontology" and "Phase 4: Ontology Deployment" as succeeded, so the next start set `skip_ontology`; Deploy-All then skipped the ontology binding, redeployed Patient 360 and Clinical Triage through the no-ontology path, and skipped `DevicePayerOntology`. `local_server.py` now skips the ontology only when every ontology step and Phase 6 (which deploys `DevicePayerOntology`) succeeded.
- **Fixed** auto-resume reaching past a newer successful deployment. A default start skipped the phases that succeeded in the most recent *failed* run for the workspace, even when a later run had completed, so it could skip Phase 6 or the ontology on a whole estate. It now resumes only when the newest deployment for that workspace or resource group failed or was terminated.
- **Fixed** a failed teardown being shown as still deleting. Teardown phase reports reach the event loop via `call_soon_threadsafe`, and the final status could be written before them, so a late "Azure Resource Group running" report reset `cloudStatus` to `deleting` and the output to running. The worker now queues a sentinel behind its reports and the final status waits for it.
- **Fixed** Phase 7 `Payer Ops Triage` and `Healthcare Graph Agent` failing with `Required import part '.../kusto-MasimoEventhouse/datasource.json' contains invalid JSON`. The payload was valid JSON: Fabric rejects any imported `kusto.functions` element with that message (a reference-only import and an imported `kusto.table` are both accepted). `phase-7/deploy-payer-rti.ps1` now imports its Kusto and Gold datasources reference-only and selects their tables and functions through `Set-DataAgentNativeSchemaSelection`, then verifies draft and published selections, as `phase-2/deploy-data-agents.ps1` already did; the hydrated-tree repair and assert helpers are removed.
- **Fixed** a false "ACTION REQUIRED: AUTHORIZE DATA CONNECTION" banner after Phase 6 on a fresh workspace. The quality semantic model's DAX validation ran seconds after its definition was written and got 400; the same query returned rows minutes later with no credential change. Validation now retries for up to 5 minutes and reports the last error before asking for manual authorization.
- **Added** automatic synthetic demo enrichment to deployment: deterministic payer Coverage, Organizations, appointments, conditions, and medications are upserted before fresh-load and continuation FHIR exports; a Bronze-bound `Seed_Outreach_Demo_Sources` notebook seeds seven guarded Dynamics-style outreach tables immediately before POA ingestion; after successful CMA completion, `Seed_CMA_SDOH_Demo` runs the existing SDOH generator against CMA Gold using the format expected by the CMA TMDL. FHIR and outreach modes reuse existing patients; all three modes pin Azure CLI authentication to the deployment subscription and fail on unsuccessful writes. Generated datasets remain outside the repository.

### Unified ownership-aware teardown (2026-10-03)

- **Added** `orchestrator/shared/full_teardown.py`, the single teardown implementation used by the local API, the Durable Functions activity and `Teardown-All.ps1` (`python -m shared.full_teardown`, with `--plan` for a read-only preview). Every ARM, Graph, Fabric and Databricks token is minted for one explicit subscription; an optional expected tenant is checked before anything is deleted, so an Azure CLI or Az PowerShell default in another tenant can never become the target.
- **Added** front-end coverage: Rayfin AppBackends and their companion SQL databases and user data functions, deployment-bound Fabric connections, Databricks Unity Catalog catalogs, external locations and storage credentials bound to the deployment's access connector, the cardiology app resource group and its owner-tagged Entra app, the DICOM viewer group and the Azure-hosted orchestrator. Groups are discovered from container apps that reference the deployment's FHIR, storage, Event Hubs or Fabric endpoints and from the `hls-deployment` tag; groups holding unrelated resources are kept and reported with a reason, explicit groups with nothing tied to the deployment are refused, and any group containing a Fabric capacity refuses the whole teardown. Each run ends with a verification phase that fails if a targeted workspace or resource group still exists.
- **Changed** `POST /api/teardown/start` and `/api/teardown/batch/start` to require `subscription_id` (HTTP 400 otherwise; an invalid batch starts no job) and accept `expected_tenant_id`, `front_end_resource_groups` and `discover_front_ends`. Results land in `output.teardown` (plan, deleted, skipped, failures). Interrupted-teardown reconciliation now queries only the record's pinned subscription, skips unpinned legacy records, and no longer reports completion while another phase is unfinished. The Durable `/teardown/start` requires both `subscription_id` and `expected_tenant_id`, and its orchestrator status reflects the activity result instead of always reporting success.
- **Changed** the Teardown view to send the scanned subscription (and its tenant when known) with every job, accept extra front-end resource groups, and show all ten teardown phases plus skipped front ends and failures. `Deploy-All.ps1 -Teardown` delegates to `Teardown-All.ps1` and refuses to run without `-ExpectedSubscriptionId`.
- **Removed** `cleanup/Remove-AllResources.ps1`, `cleanup/Remove-FabricWorkspace.ps1`, `cleanup/Remove-AzureInfra.ps1` and the unused PowerShell teardown runner in `activities/invoke_powershell.py`.

### Rayfin 1.36.2 and dependency security upgrades (2026-10-02)

- **Upgraded** both Rayfin apps to Rayfin 1.36.2 (`@microsoft/rayfin-*`, `rayfin-mcp`, `fabric-user-data-functions`, plus the exact same-release `fabric-embedded-host`), installed through a one-time exception to the 7-day npm release-age policy approved for that release train only; every other changed package is older than 7 days. The command center also moves to `fabric-app-data` 1.1.0 (CLI 3.0.0), `fabric-datagrid`/`fabric-visuals` 4.1.0, Vite 7.3 and Vitest 4.1.
- **Changed** the command center's Functions to application authentication (`services.functions.auth.type: application`) with the documented `RayfinContext<AppSchema, AudienceType.Sql>`/`ctx.Tokens.Sql`/`ctx.Secrets` pattern and `[]` connections. Because SQL now sees the app identity (the AppBackend owner) for every caller, publication is authorized per person: the function reads the caller's own `SnapshotWriter` allowlist row through `ctx.getDataClient()` (read-only entity with a `claims.email` policy) and requires it to match the token's email claim; `dbo.PublishHealthSnapshot` re-checks the allowlist and records that verified email as publisher. `grant-writer.sql` now enrolls a person's email, and the new `grant-app-identity.sql` enrolls the app identity in `health_snapshot_writer`.
- **Fixed** all 126 open Dependabot alerts (2 critical, 46 high): npm lockfiles in `rayfin-health-command-center`, `rayfin-clinical-triage-app` and `orchestrator-ui`; `pydicom` 2.4.5, `requests` 2.33.0 and `cryptography` 50.0.0 in the loaders and orchestrator. `dicom-loader`, `fhir-loader` and the telemetry emulator template move from end-of-life CBL-Mariner Python 3.9 to a digest-pinned Azure Linux 3 Python 3.12 base (required by `pydicom` 2.4.5), with hash-enforced locks and an optional `PIP_INDEX_URL` build argument for networks that block PyPI.
- **Deployed** the command center to `med-0906` with Rayfin 1.36.2 (functions with `contextAudiences: ["Sql"]`, DAB config v11 with the `SnapshotWriter` read policy and unique email constraint), applied `publication.sql`, and enrolled the app identity and one writer. In-app Sync now works: version 2 was published through `publishSnapshot` by the verified writer (14 KPIs, 19 series, 16 worklist rows; integrity check clean), and `PublishHealthSnapshot` rejects an unenrolled or null publisher with 51003 without changing state or writing audit rows.
- **Fixed** caller identification for managed hosting, whose Rayfin tokens carry the email as `xms_attr.<appId>.rfn_email` instead of a top-level `email` claim (the first deployment reported `caller-identity-unavailable`); disagreeing email values are rejected.
- **Changed** the claim emulator (`phase-7/claim-emulator`) to the same Azure Linux 3 Python 3.12 base with `cryptography` 50.0.0 and `requests` 2.33.0 (its lock is not scanned by Dependabot), and aligned the tracked root `Dockerfile` with the `phase-1/deploy.ps1` template that regenerates it.
- **Deployed** the patched images to `med-0906` through ACR Tasks: `dicom-loader:v1` and `fhir-loader:v1` rebuilt (the finished one-shot jobs were not re-run; their next run pulls the patched tags); `masimo-emulator-grp` and `claim-emulator-grp` moved to the new immutable digests and verified sending telemetry and claims; and the toolkit's `hds-dicom-proxy` (FabricDicomCohortingToolkit `978794d`, `cryptography` 50.0.0) moved to a new revision with health, OHIF and DICOMweb responses unchanged (100 studies from SQL).
- **Deployed** `rayfin-clinical-triage-app` for the first time to `med-0906` (AppBackend `d0351d8a…`) on Rayfin 1.36.2; `rayfin.yml` records the protected static-asset access and the new redirect URI.

### Windows ARM and source-only HDS deployment (2026-09-29)

- Restored the three original DTT `configuration_compiler/config_files_models/env` source files and corrected case-insensitive ignore rules. Clean-checkout wheel builds now reject missing runtime modules or invalid `RECORD` entries.
- Made wheel caches depend on source contents and added deterministic content build tags without changing HDS/DTT distribution versions. Fabric environment reconciliation now detects same-version repairs against published libraries and dependency YAML, removes obsolete managed wheels, and republishes changed content.
- Standardized Windows on Python 3.13 x64, including Windows 11 ARM64 emulation, with interpreter-level checks throughout bootstrap, preflight, launch, and deployment. Added Windows-conditional dependency hashes and aligned the existing Flex Consumption Python runtime with 3.13. macOS/Linux support Python 3.13–3.14.
- Removed bundled Synthea patients and Microsoft sample datasets, cleared saved notebook outputs, and converted populated claims schema assets to empty Parquet without changing their schemas. Canonical 100-patient data is generated and validated locally before upload; reuse and infrastructure-only modes do not silently generate replacement data.
- Added ignored data destinations, a pre-push check of outgoing commit contents, and a source-only CI gate. Development-only PyArrow inspects Parquet row metadata so required empty schemas remain tracked while populated files are rejected.
- Restored six required CMA/POA report-definition and theme files that the nested `reports/` coverage exclusion hid on case-insensitive filesystems. The original Microsoft artifact manifest is enforced without removing these requirements.

### Health Command Center Fabric App
- **Added** [`rayfin-health-command-center/`](rayfin-health-command-center/), a Rayfin Fabric App that serves payer, provider, and medtech operations from one surface. A controlled sync reads the Direct Lake models over `healthcare1_reporting_gold`, masks identifiers, and writes the app's own MSSQL snapshot; the dashboard renders from that database rather than querying a model on every mount.
- **Added** three lenses over the shared Gold layer: payer claims economics with collection/denial rates, PMPM, revenue at risk and the highest-cost members; provider quality with open care gaps, RAF, readmission risk tiers and a CMS Stars gauge; and medtech imaging throughput with modality mix and DICOM instance volume.
- **Fixed** the line-of-business split to use the per-segment measures instead of grouping by `dim_payer[payer_category]`, which returns the grand total for every category because the claim-to-payer relationship is unusable in that model and would have shown identical numbers per segment.
- **Added** an explicit disconnected state: Fabric SSO is required for the protected app database and Gold sync, so a standalone browser names the reason and blanks every figure rather than rendering zeroes that read as real business results.
- **Added** the app's own Rayfin MSSQL database as the serving layer: `KpiSnapshot`, `SeriesPoint`, `WorklistRow` and `SyncRun` entities, all `@authenticated('*')`, applied to the deployed item through `rayfin up db apply`. The dashboard reads those tables; `src/lib/sync-gold.ts` is the only module that touches a semantic model, and it masks identifiers before they are written.
- **Added** an automatic first-run sync so a fresh database fills itself from Gold, plus a Sync from Gold control and a `SyncRun` provenance record that reports when the snapshot was captured and what a failure was.
- **Fixed** the template's `rayfin-client.ts`, which read `VITE_RAYFIN_BASE_URL` while `rayfin env` emits `VITE_RAYFIN_API_URL`, and typed the client against `AppSchema` so entity access is checked; also fixed `rayfin/tsconfig.json`, whose inherited `allowImportingTsExtensions` blocked `rayfin up db apply` from compiling the entities.
- **Fixed** the startup authentication race that broke the deployed app: `useSnapshot` queried the authenticated DAB endpoint before Fabric SSO completed, cached the anonymous 401, and never retried when the session arrived. Database reads and the first Gold sync are now gated on `isAuthenticated`, authentication transitions trigger the initial read, and standalone mode never calls the protected database. Two regression tests cover the pre-auth and false-to-true paths.
- **Deployed** to workspace `med-0906` as AppBackend `db1f3f55-4e7e-4b35-9c28-16a79410b64a`, live at `https://oaken-cove-7a1eb21ad7-westus2.webapp.fabricapps.net`, with all ten shipped DAX queries verified against the live models before release.
- **Changed** the serving layer to one versioned `PublishedSnapshot` plus SQL-generated `SyncRun` provenance; the legacy `KpiSnapshot`, `SeriesPoint` and `WorklistRow` tables stay registered read-only so schema apply never drops them. A trusted `publishSnapshot` function uses the on-behalf-of SQL token; only `health_snapshot_writer` members may execute the publication procedure, replacement and its audit record commit in one transaction, an expected-version check elects one concurrent winner, and denied or failed publication leaves the displayed snapshot intact.
- **Deployed** the hardened design to `med-0906` on 2026-10-02: `publication.sql` applied, one writer enrolled, `SQL_SERVER`/`SQL_DATABASE` function secrets declared and set, and version 1 published through `dbo.PublishHealthSnapshot` as that writer (14 KPIs, 19 series and 16 worklist rows, every KPI equal to the Gold models). In-app Sync stays blocked because the Rayfin backend rejects AppBackend function calls for this tenant with `FeatureNotSupported`.
- **Fixed** deployment blockers found live: unbounded `payloadJson` now uses `@text()` (a negative `max` fails schema validation); `publication.sql` adds explicit `Latin1_General_100_BIN2` collations where OPENJSON keys and `JSON_VALUE` results meet the validator's tables (error 468 on the default `SQL_Latin1_General_CP1_CI_AS`); `rayfin/tsconfig.json` keeps its build info inside `.temp/compiled` so `rayfin up` re-emits entities after clearing that folder; and `getSyncAccess` returns a non-sensitive cause code instead of an opaque error.

### Azure Databricks Destination Blueprint
- **Added** a dedicated [`azure-databricks/`](azure-databricks/) architecture and deployment package that preserves the Azure FHIR, ADLS, Event Hubs, ACR, ACI, Key Vault, managed-identity, and OHIF source estate while replacing Fabric as the governed destination.
- **Documented** the clean replacement boundary for Unity Catalog, Lakeflow, Delta medallion tables, Databricks SQL, AI/BI dashboards, Genie Agents, SQL alerts, validation, recovery, cost control, and teardown; explicitly marked Microsoft HDS/DTT deployment artifacts as Fabric-specific rather than falsely portable.
- **Added** three interactive Archify diagrams for the target system architecture, source-to-action data flow, and fail-closed deployment workflow, including showcase validation and browser evidence in light and dark themes.
- **Fixed** the Azure Databricks architecture, data-flow, and deployment-workflow diagrams so every relationship has a distinct source, target, arrowhead, and non-overlapping route.
- **Added** `azure-databricks/implementation/` migration artifacts: a Bicep foundation for the workspace, Access Connector, managed container, and least-privilege RBAC; API-assisted Unity Catalog bootstrap replacing OneLake shortcuts; a bootstrap serverless SQL warehouse; a Declarative Automation Bundle with five schema-scoped Lakeflow pipelines, ordered batch and scheduled stream-to-Gold jobs, and a cooldown-aware clinical alert; fail-closed Silver, Gold, and stream-freshness gate notebooks; and numbered preflight, deploy, run, validate, and ownership-aware teardown scripts.
- **Deployed** the package into the Brakekat `Azure-brakekat` subscription in West US 2 against the live `rg-med-0906` FHIR, ADLS, DICOM manifest, and Event Hubs sources. The live serverless workflow passed Bronze, Silver, stream freshness, Gold, and all 17 post-deployment checks after repairing fresh-workspace warehouse bootstrapping, Unity Catalog read-only location creation, managed Auto Loader state, DICOM-manifest joins, live telemetry/claims schemas, development-name validation, and the stream-before-Gold DAG.
- **Added and deployed** five Azure Databricks Genie Agents matching the Fabric Data Agent domains: Patient 360, Clinical Triage, HDS Multi-Layer Imaging Cohort, Payer Ops Triage, and Healthcare Graph. Each agent is bundle-managed, binds only curated Unity Catalog sources, and carries five reviewed sample questions plus five verified SQL examples.
- **Added** ten governed `agent_*` Gold products for patient/device summaries, current clinical triage, imaging cohorts, FHIR-derived care gaps, streaming fraud risk, high-cost trajectories, payer worklists, cross-domain context, and typed healthcare relationships; expanded Silver claim parsing to retain provider, facility, diagnosis, procedure, geospatial, event-type, and fraud-evidence fields.
- **Verified** all five live Genie conversations against direct Databricks SQL baselines: patient gender 59 female/41 male, 100 devices and 7,218,000 seven-day telemetry events, imaging CR 12/CT 88, 74,297 typed claim events with zero incomplete-schema rows, and 100 patient-device relationships. The destination validator passed 18/18 with no skips.
- **Fixed** five-minute stream scheduling so `max_concurrent_runs: 1` drops overlapping ticks instead of queueing them; the previous queue accumulated stale runs behind serverless startup. Deployment validation now fails on enabled queueing or queued runs.
- **Removed** presentation scripts, generated diagrams, B-roll assets, planning notes, temporary Azure CLI state, logs, and Python caches from the repository; deployment runbooks, validators, bundle state, ownership receipts, and executable artifacts remain. `.gitignore` now prevents those disposable files from returning during later deployments.

### Fresh Deployment Reliability
- **Added** a read-only-by-default Data Agent schema refresh utility from PR #7: preserves published Lakehouse/KQL selections and explicit column subsets, requires backups for apply, rejects missing metadata and concurrent definition changes, and verifies both draft and published selections. Payer deployment and refresh now share one native selection implementation; see [the runbook](docs/DATA-AGENT-SCHEMA-REFRESH.md).
- **Fixed** the three legacy Data Agents by replacing imported name-only/synthetic schema trees with native staging-element selection and mandatory publication/readback. Clinical Triage again queries Silver alongside telemetry; the imaging cohort agent regains its 13 Silver and 19 OMOP Gold tables. Live draft/published selections agree with no missing selected IDs, and aggregate MCP queries exercise clinical, telemetry, imaging, and restored Gold demographic grounding.
- **Fixed** the remaining PR #7 Windows/deployment issues: Synthea and DICOM blob verification counts `[].name` output instead of `length(@)` (whose parentheses break the Windows `az.cmd` wrapper) and fails on listing errors; the device-association notebook reads through `read_delta_table`; ontology deployment materializes an empty companion GraphModel before its single verified refresh and stops on terminal refresh states; `deploy-graph-model.py` resolves `az` portably and bounds LRO polling; service locks pin `pyjwt[crypto]`; Data Agent notebook replacement substitutes `MIRROR_LAKEHOUSE_ID` before `LAKEHOUSE_ID`. PR #7's tenant/subscription default changes were intentionally not adopted.
- **Fixed** Customer Insights Goal staging for HDS v1.4: the staged `goal.columnsconfig.json` (never the vendored copy) maps `Id` to `id` and `SubjectPatient` to the patient ID parsed from `subject.reference`, matching the deployed Goal Silver schema. Staging fails if the vendored mappings change, and `STAGING_PATCH_VERSION` moves to `2026-10-01.1` so cached stages rebuild with the patch.
- **Added** a mandatory evaluation-harness gate that starts both Masimo and Claims producers, resumes test Eventstreams from `Now`, and requires fresh generated-and-ingested events before any report, RTI, or agent checks. Stale backlog is reset once; partial pause transitions are awaited before resuming, and failures retain diagnostic JSON without evaluating downstream surfaces.
- **Expanded** the evaluation harness with latest deployment/preflight checks, report-specific data gates, multi-visual page validation, grounded DataAgent and Graph Agent queries, authenticated OperationsAgent evidence, and fresh Edge Work - Brakekat report/OHIF evidence for surfaces APIs cannot prove.
- **Repaired** med-0906 demo coverage with additive provenance-labeled appointments, coverage, PDC medications, SDOH indicators, and outreach events while preserving the 100 patients and ImagingStudies.
- **Fixed** POA DirectQuery date evaluation by projecting `AppointmentCreatedDay` in Power Query, preserved marketing task timestamps in staged HDS IDM configuration, and added deterministic POA demo-event materialization.
- **Populated** ontology companion GraphModels from REST definitions and verified 100 patient-device associations through the published Graph Agent MCP endpoint.
- **Repaired** OperationsAgent goals, instructions, and KQL binding and verified both agents through the dedicated authenticated conversation API without invoking actions; `HealthcareOpsAgent` remains fail-closed because the Fabric preview playbook generator has not produced a playbook.
- **Fixed** both Operations Agents against the GA schema: removed the deprecated `goals` property and the empty `playbook` object the service rejects with "No rule definitions available in the playbook.", bound exactly one `KustoDatabase` knowledge source using the KQL database item id instead of the Eventhouse item id that left `ClinicalDeteriorationMonitor` returning HTTP 500 on `getDefinition`, added a `Recipient` message destination, and replaced the silent DataAgent fallback with a definition read-back that fails closed.
- **Added** the materialized `agent_ops_stream_health` and `agent_deterioration_findings` tables plus their `agent_OperationsStreamHealth()` and `agent_DeteriorationTrend()` functions so the Operations Agent playbook generator can discover physical alert columns instead of inferring them from prose.
- **Populated** the `DeteriorationEscalation` Data Activator via the REST API during deployment, providing its required `agent_deterioration_findings` KQL data source, EventTrigger rule, and email `ActStep` instead of deploying an empty shell requiring manual portal configuration.
- **Hardened** telemetry and claims Eventstream deployment to inspect runtime topology, resume paused sources/destinations from their last checkpoints, and fail if nodes do not reach `Running` within five minutes.
- **Fixed** Microsoft HDS/DTT v1.4.0 staging so optional Azure Monitor telemetry is lazy-loaded, cached wheels are patched and validated deterministically, and offline restaging reuses verified wheel artifacts.
- **Bounded** PowerShell REST calls to prevent network interruptions from leaving deployments alive indefinitely with only quiet-heartbeat output.
- **Fixed** the UI Full preset to keep both clinical and payer Activators enabled, corrected local full-deployment progress to 16 steps and Durable progress to 12 steps, and prevented expected SQL metadata retries from terminating the blocking-error monitor.
- **Automated** Data Agent staging publication through the typed Fabric API after definition updates and ontology rebinding, including corrected payer few-shot schemas.
- **Fixed** Payer Ops Triage and Healthcare Graph Agent table selections by reconciling Fabric-hydrated datasource IDs for both MasimoEventhouse and Reporting Gold, selecting generated ancestors plus six KQL and five Lakehouse tables, republishing, and failing closed unless draft and published definitions agree.
- **Hardened** all five published Data Agents with deterministic KQL grounding for payer claims/high-cost cohorts, current device and clinical aggregates, and imaging modality/status/total counts; removed obsolete payer and stale clinical source bindings and added broad published-MCP regression coverage.
- **Fixed** empty Customer Insights deployments by provisioning the ADLS `main` shortcut, running `healthcare1_msft_customer_insights` serially after core HDS writers, patching the HDS v1.4 Goal mappings to fields present in Silver, and registering populated Delta outputs as Lakehouse tables without blocking the core deployment.
- **Completed** the full report surface by running Patient Outreach Analytics as a required post-Clinical pipeline and validating its terminal job state.
- **Replaced** the invalid readmission-alert payload with a KQL-backed Reflex over the reporting Gold Delta table.
- **Migrated** Data Agent behavioral evaluation from the retired Assistants preview API to each published agent's Fabric MCP endpoint.
- **Scoped** soft-deleted Key Vault purges to the target resource group and moved generated graph-agent instructions out of tracked source paths.
- **Fixed** ontology entity mappings by binding Patient and Device to their Silver projection tables (which do not use change data feed) and pointing all DevicePayerOntology entities at the Gold reporting lakehouse, repairing cross-lakehouse graph-edge hydration failures.
- **Updated** Data Agent bindings to use the dynamically resolved ClinicalDeviceOntology ID and explicitly select its 9 entity types, preventing empty graph queries.
- **Hardened** the Clinical Triage and Payer Ops Triage agents with instructions to correctly interpret zero-count windows and a strict priority rule enforcing raw claim volume queries.
- **Restored** multi-source reasoning in Payer Ops Triage and Healthcare Graph Agent. Gold and `DevicePayerOntology` previously had zero few-shots while both agents shared a KQL-heavy bundle, and the Graph Agent was explicitly told not to call the ontology runtime. Each source now has its own intent boundary and examples: Eventhouse for current signals, Reporting Gold for historical analytics, and ontology-first GQL for relationships and traversal. Mixed questions query sources independently, label each fact, and synthesize only at the answer layer.
- **Triggered** synchronous ontology graph hydration via `RefreshGraph` during deployment instead of requiring manual preview action.

### Canonical Synthetic Healthcare Fixture
- **Added** a deterministic 100-patient canonical FHIR fixture, manifest, checksums, explicit Masimo device assignments, and fail-closed local validator.
- **Hardened** cached loading into an authoritative FHIR replacement with exact bundle/checksum/count validation and fatal Device/Basic association failures.
- **Pinned** patient, quality, PDC, DICOM, and imaging dates to the fixture as-of contract; aligned payer RTI patient IDs to canonical FHIR UUIDs.
- **Fixed** OMOP/CMA reference gates, SDOH keys and visual names, quality semantic-model table coverage, report page visuals, clinical condition enrichment, and payer care-gap worklists.

### CMS Quality Deployment
- **Replaced** the canonical Population Health & Quality Dashboard's ten single-card pages with the five-page, 46-visual integrated layout; removed the separate executive-artifact deployment path while preserving the canonical report identity.
- **Added** a five-page Population Health & Quality Executive Dashboard with 46 KPI, chart, table, and slicer visuals consolidated across quality, claims, payer, stars, risk, readmission, and utilization workflows.
- **Added** deterministic, provenance-labeled sparse-cohort demo markers so revenue opportunity and readmission-rate visuals remain meaningful when randomized synthetic input contains no qualifying cases.
- **Fixed** invalid quality semantic-model TMDL: relationship headers, indentation, Direct Lake expression nesting, and unsupported date-part relationship behavior.
- **Fixed** the quality dashboard PBIR version metadata and Fabric long-running-operation polling so semantic model/report deployment completes reliably.
- **Hardened** completion validation to query the new quality semantic model, verify the dashboard binding, and replace stale retry failures with a successful terminal detail.
- **Fixed** quality materialization for small or sparse cohorts by allowing diagnosis and readmission tables to remain empty when the source contains no qualifying records.

### Existing Deployment Data Reseed
- **Added** an explicit **Reseed and replace data** strategy for existing completed deployments, with a permanent-replacement warning and final patient-total control.
- **Added** an authoritative `reseed_data` contract across the UI, local/Durable orchestrators, PowerShell, Bicep, and FHIR loader; reseeds now clear FHIR and stale exports before rebuilding downstream data.
- **Locked** cached canonical reseeds to their verified 100-patient fixture and kept teardown records ineligible as reseed targets.

### Zero-Data Infrastructure Scaffolding
- **Added** a locked scaffolding-only deployment preset that provisions Azure/Fabric/HDS definitions and agent shells without synthetic patients, DICOM, FHIR exports, HDS ingestion, snapshot materialization, or active data producers.
- **Hardened** local, Durable Functions, PowerShell, and UI paths to enforce the same zero-data contract, stop existing producer containers, preserve HDS source publication, and validate definitions without requiring runtime data.
- **Fixed** clinical/imaging ingest ownership and continuation behavior so explicitly disabled imaging is omitted while a completed DICOM loader can still feed imaging and OMOP on resume.
- **Fixed** scaffolding infrastructure probes leaking Azure CLI's expected “container not found” exit code, eliminating a false failure and unnecessary redeployment after successful ARM provisioning.

### Orchestrator UI, Startup, and HDS Pipeline Visibility
- **Updated** HDS pipeline monitoring/docs to show the default order: optional SDoH/claims sidecars → Clinical → required POA → optional non-blocking CMA → Imaging → OMOP → optional Customer Insights.
- **Fixed** empty Customer Insights deployments by provisioning the `customer-insights` ADLS container, a workspace-identity connection, and the required `Files/main` shortcut before the optional serialized pipeline, then registering every populated `all_entities` Delta output through a bounded repair notebook; Customer Insights failure remains a warning and cannot invalidate completed Clinical, Imaging, or OMOP paths.
- **Added** cheap `/api/live` and default `/api/health` liveness checks, with `/api/health?deep=1` reserved for auth/capacity readiness.
- **Hardened** `Start-WebUI.ps1` startup with `-SelfTest`, session-scoped backend logs, fatal backend/frontend/proxy probes, and BrakeKat Edge/Profile 2 verification guidance.
- **Fixed** successful sidecar summary parsing so continuation runs skip already completed HDS pipelines, and extended Silver imaging SQL synchronization waits to tolerate Fabric endpoint warm-up.

### Deployment Bootstrap
- **Added** automatic bootstrap for the companion `FabricDicomCohortingToolkit` repository. Deploy and UI preflight now resolve the default sibling path and clone the downstream repo when an imaging path executes the Phase 3 toolkit block.
- **Updated** Orchestrator preflight argument threading so imaging validation can pass `-Phase2`/`-Phase3`, `-DicomToolkitPath`, and imaging skip state into `Preflight-Check.ps1`.
- **Fixed** History teardown batch status hydration and replaced unreadable whole-card phase tooltips with accessible `i` popovers in the monitor UI.

### Phase 7: Payer RTI & Ops
- **Added** Phase 7 Payer RTI & Ops.
- **Added** `claim-stream`, `claim-emulator-grp`, `claims_events`, `fraud_scores`, `highcost_alerts`, `care_gap_alerts`.
- **Added** KQL functions `fn_FraudRisk`, `fn_HighCostTrajectory`, `fn_CareGapOnAlert`, `fn_PayerOpsWorklist` and agent wrappers.
- **Added** `PayerOpsActivator`, `HealthcareOpsAgent`, `Payer Ops Triage`, and `Healthcare Graph Agent` shell/manual ontology attach path.

### Phase Monitor & Gantt Matching Upgrades
- **Fixed** Gantt chart in-progress highlighting (pulsing yellow stripes) and updated slow phase threshold from `> 5m` to `> 6m` in Orchestrator UI.
- **Improved** Gantt component pattern matching logic to reliably map custom-normalized step labels and avoid name mismatches.
- **Updated** Phase Monitor complete card action button text from `"After Action Support"` to `"Post Deployment Results"`.
- **Fixed** local FastAPI server (`local_server.py`) `NameError` inside `start_teardown` endpoint by correctly handling partial vs full teardown mode evaluation.

## [Unreleased] — May 27, 2026

### Population Health & Quality Dashboard (4 New Features)
- **Renamed** "CMS Quality Scorecard" → **"Population Health & Quality Dashboard"** (10-page Power BI report)
- **Added** Star Rating Simulator (Step 8)
  - Computes weighted CMS Star Ratings from 7 eCQMs + 3 PDC measures using 2025 cut points
  - What-if simulation: "close N gaps → new star" scenarios (N=10, 25, 50, 100, 250)
  - New Gold tables: `star_rating_detail`, `star_rating_simulation`
  - New report page 7: Star Rating Simulator
- **Added** HCC Risk Adjustment / RAF Scores (Step 9)
  - CMS-HCC V28 model with ~36 SNOMED/ICD-10 → HCC condition mappings
  - Hierarchy rules (keep only most severe per disease group)
  - Demographic RAF coefficients (age/sex bands, Community Non-Dual)
  - Revenue-at-risk calculation ($1,000 PMPM benchmark)
  - New Gold tables: `dim_hcc`, `fact_patient_hcc`, `agg_risk_scores`, `agg_risk_summary`, `revenue_opportunity`
  - New report page 8: Risk Adjustment & RAF
- **Added** 30-Day Readmission Risk ML Model (Step 10)
  - Scikit-learn LogisticRegression trained on 12 features (demographics, LOS, comorbidities, prior utilization, chronic disease flags)
  - 30-day readmission labels computed from Encounter self-join
  - Risk tiers: Low (<15%), Medium (15-30%), High (≥30%)
  - Model performance transparency: AUC, accuracy, precision, recall, feature coefficients
  - New Gold tables: `readmission_risk_scores`, `readmission_risk_summary`, `readmission_model_performance`
  - New report page 9: Readmission Risk
  - **Data Activator**: Daily email alert for high-risk readmission patients
- **Added** Cost & Utilization Analytics (Step 11)
  - Standard utilization metrics: PMPM, IP/1K, ED/1K, ALOS, Bed Days/1K
  - Benchmark comparisons (PMPM $950, IP/1K 300, ED/1K 500, ALOS 5.0)
  - High-cost claimants (≥95th percentile) with condition profiles
  - Condition-specific PMPM (7 chronic conditions)
  - Payer stratification across all metrics
  - New Gold tables: `agg_utilization_summary`, `agg_utilization_by_payer`, `agg_cost_by_category`, `agg_high_cost_claimants`, `agg_condition_pmpm`
  - New report page 10: Cost & Utilization
- **Added** 31 new DAX measures (Star Rating: 4, HCC: 9, Readmission: 5, Utilization: 13) — total now 58
- **Added** 5 new semantic model relationships for cross-table analysis
- **Updated** Orchestrator UI (DeployWizard, PhaseMonitor) with new naming and expanded pattern matching
- Gold Lakehouse grows from 8 → 23 tables; PySpark notebook grows from 760 → 1,529 lines



### Phase 5: Payer-Specific Quality Stratification
- **Moved** all Phase 5 deployment artifacts under `phase-5/` to match the existing `phase-1/`, `phase-2/`, `phase-4/` convention:
  - `cms-quality-report/` → `phase-5/cms-quality-report/`
  - `fabric-rti/sql/materialize_claims_quality.py` → `phase-5/materialize_claims_quality.py`
  - Updated `Deploy-All.ps1`, `.dockerignore`, and docs to reference the new paths
- **Added** `payer_category` denormalized column on `dim_payer`, `fact_claim`, `agg_quality_measures`, `agg_quality_summary` (Medicare / Medicaid / Commercial / Uninsured / Other)
- **Added** `patient_payer` lookup in `materialize_claims_quality.py` — picks each patient's most recent active `Coverage` and propagates payer bucket to facts and quality aggregates
- **Added** `agg_quality_summary` is now computed per measure × payer_category instead of per measure only — enables side-by-side payer comparisons in Direct Lake
- **Added** 14 payer-stratified DAX measures in `_Measures` (Quality Rate / Collection Rate / Denial Rate / Total Paid / Patients Measured per payer)
- **Backwards compatible**: payer columns default to "Unknown" when Coverage data is absent; no schema-breaking changes (uses `mergeSchema` on overwrite)

## [Unreleased] — April 24, 2026

### Phase 5: CMS Quality & Claims
- **Added** Claims data generation — enabled `Claim`, `ExplanationOfBenefit`, `Coverage` FHIR resources in Synthea properties (flows through existing FHIR → HDS → Silver pipeline)
- **Added** Gold materialization notebook (`materialize_claims_quality.py`) — transforms Silver FHIR tables into star schema: `dim_payer`, `dim_diagnosis`, `fact_claim`, `fact_diagnosis`
- **Added** 7 CMS eCQM quality measures (CMS122 Diabetes HbA1c, CMS165 Blood Pressure, CMS69 BMI Screening, CMS127 Pneumococcal, CMS147 Influenza, CMS134 Diabetes Nephropathy, CMS144 Heart Failure Beta-Blocker)
- **Added** 3 HEDIS medication adherence PDC classes (PDC-DR Diabetes, PDC-RASA RAS Antagonists, PDC-STA Statins) → `agg_medication_adherence`
- **Added** Care gap identification → `care_gaps` table with recommended clinical actions
- **Added** CMS Quality Scorecard Power BI report (Direct Lake, 6 pages, 14 DAX measures)
- **Added** 5 ontology entities (Claim, Payer, Diagnosis, PatientDiagnosis, MedAdherence) + 4 relationships bound to Gold Lakehouse
- **Added** Phase 5 checkbox in Orchestrator UI (DeployWizard + mockDeployment)
- **Added** Phase 5 step in Deploy-All.ps1 (`-Phase5`, `-SkipQualityMeasures`)
- **Added** Backend orchestrator activity (`deploy_quality_measures.py`) + function_app.py wiring

## [Unreleased] — March 28, 2026

### Data Agent Lakehouse Datasource Fix
- **Fixed** `PowerBIEntityNotFound` error in Data Agent UI — lakehouse datasource `type` must be `"lakehouse_tables"` (not `"lakehouse"`), folder prefix must be `lakehouse_tables-` (not `lakehouse-`), and elements must use flat `dbo` schema → table structure without random GUIDs or wrapper grouping. Pattern now matches the working Cohorting Agent (FabricDicomCohortingToolkit).
- **Fixed** `update-agents-inline.ps1` with the same lakehouse datasource corrections

## [Unreleased] — March 26, 2026

### DICOM Loader Fixes
- **Fixed** Python 3.9 compatibility: `str | None` → `Optional[str]`, `tuple[str, str]` → `Tuple[str, str]` in `dicom_retagger.py` and `tcia_client.py`
- **Fixed** `from __future__ import annotations` position in `load_dicom.py` — must be first statement after docstring (was after imports, causing SyntaxError)
- **Fixed** `az acr build` charmap Unicode crash for DICOM loader — added `--no-logs` flag in `deploy-fhir.ps1`

### KQL Deployment
- **Fixed** KQL execution order in `deploy-fabric-rti.ps1` — TelemetryRaw table is now created **before** `fn_AlertHistoryTransform` and the AlertHistory update policy (was created after, causing `General_BadRequest` on fresh deploys)

### Phase 3: Cohorting Toolkit Integration
- **Added** Phase 3 deployment documentation for FabricDicomCohortingToolkit (imaging report, DICOM viewer, cohorting agent)
- **Added** DICOM viewer proxy RBAC requirement — Container App managed identity needs Contributor on Fabric workspace for OneLake file reads
- **Added** OHIF Viewer and TCIA to acknowledgments

### FabricDicomCohortingToolkit
- **Changed** `materialize_reporting.py` — removed all hardcoded workspace/lakehouse GUIDs; now uses `notebookutils.fabric.resolve_workspace_id()` and Fabric REST API to resolve lakehouse IDs by display name
- **Changed** `deploy-notebook.ps1` — auto-discovers OHIF Viewer URL from Azure Static Web App before uploading notebook; patches URL into notebook code at deploy time
- **Changed** Deployment order: DICOM Viewer → Notebook → Report (viewer must deploy first so its URL flows into the reporting data)

## [Unreleased] — March 14-18, 2026

### Deployment Flow
- **Added** Step 1b: Fabric workspace creation early in Phase 1 (before FHIR/DICOM)
- **Fixed** Step 2 to use `-SkipDicom` to prevent duplicate DICOM execution
- **Removed** redundant clinical pipeline trigger — imaging pipeline includes clinical data foundation
- Pipeline sequence: Imaging (includes clinical) → OMOP (was: Clinical → Imaging → OMOP)

### Data Agents
- **Fixed** invalid Observation fewshot query — changed `valueQuantity_value`/`valueQuantity_unit` to `JSON_VALUE(valueQuantity_string, '$.value')`/`JSON_VALUE(valueQuantity_string, '$.unit')`
- **Added** 2 new fewshot examples for full patient summary + demographics by device
- **Added** cross-datasource sample questions (KQL + Lakehouse + DICOM imaging) for both Patient 360 and Clinical Triage agents
- **Fixed** Data Agent portal URL format: `/dataAgents/` → `/aiskills/`

### Deployment Pipeline (Deploy-All.ps1)
- **Added** `-FabricWorkspaceName` as mandatory parameter
- **Added** `-AdminSecurityGroup` as conditionally required (not needed for `-Teardown`/`-Phase2Only`)
- **Changed** `-Location` to mandatory (no default)
- **Changed** `-ResourceGroupName` has default `rg-medtech-rti-fhir` (not mandatory)
- **Added** `-Tags` passthrough to all sub-scripts (`deploy.ps1`, `deploy-fhir.ps1`, `deploy-fabric-rti.ps1`)
- **Added** DICOM shortcut + HDS pipeline step (clinical, imaging, OMOP) in Phase2Only flow
- **Added** pre-populated Phase 2 command in HDS guidance step (auto-fills `-Location`, `-FabricWorkspaceName`, `-Tags` from Phase 1 values)
- **Added** DICOM Data Transformation modality instruction in HDS manual step
- **Fixed** Phase2Only no longer exits early — continues to DICOM shortcuts + Data Agents
- **Fixed** `DeploymentActive` error in `deploy.ps1` — waits 60s and retries
- **Fixed** `RoleAssignmentExists` error in `deploy-fhir.ps1` — treated as non-fatal, falls back to `deployment group show`
- **Fixed** Unicode encoding crash in `az acr build` — added `[Console]::OutputEncoding = UTF8`

### HDS Pipeline Integration
- **Added** OMOP pipeline (`healthcare1_msft_omop_analytics`) as Step 11 in `storage-access-trusted-workspace.ps1`
- **Added** OMOP pipeline parameter to `storage-access-trusted-workspace.ps1`
- Pipeline sequence: Clinical → Imaging → OMOP

### Fabric RTI (deploy-fabric-rti.ps1)
- **Added** `-Tags` parameter — applies tags to Event Hub namespace before enabling SAS auth
- **Added** RBAC propagation wait (60s + verification) after assigning Storage Blob Data Contributor
- **Added** storage access preflight check before shortcut creation
- **Added** 3-attempt retry with 60s wait for Bronze LH shortcut creation
- **Added** Kusto token refresh before KQL external table creation (prevents 401 after long pipeline waits)
- **Added** Workspace identity resolution via Fabric API (`provisionIdentity` → `GET /workspaces/{id}`) with `az ad sp` fallback
- **Added** detailed remediation instructions on shortcut creation failure (SP IDs, portal steps, re-run command)
- **Fixed** `/workspaces/{id}/lakehouses` → `/workspaces/{id}/items?type=Lakehouse` (deprecated endpoint)

### Cleanup (Remove-AllResources.ps1)
- **Added** `-DeleteWorkspace` parameter to delete the Fabric workspace itself
- **Added** Step 2b: deprovision workspace identity + delete Entra app registration
- **Added** `Delete Workspace:` display in teardown banner

### Documentation
- **Updated** README.md: configuration options table with Required column, pre-populated CLI examples, Deploy-All orchestrator section, cleanup section, OMOP in diagrams
- **Updated** PRD.md: OMOP pipeline in artifacts table, data flow diagram, deployment sequence, script descriptions
- **Updated** HDS-SETUP-GUIDE.md: added imaging + OMOP pipelines to artifacts table
- **Updated** all Mermaid diagrams to include OMOP pipeline flow

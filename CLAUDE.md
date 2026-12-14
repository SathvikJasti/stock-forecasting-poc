# Stock forecasting POC — project context

## What we are building (2-day POC, demo on Nov 26, 2026)
One working path: **upload files (.xlsx, .csv, .tsv, .pdf text tables, .json, .parquet) into a workspace → orchestrator → agents (MCP tool calls) → forecast → stock plan → versioned summary sheet (.xlsx) + dashboard** (v2; every file add/remove makes a new version).
The summary sheet ends with a transport recommendation: standard (truck) vs express (air), days and cost, per drug that needs reordering.

Out of scope: approvals, versioning UI, memory, prod project, auth beyond Cloud Run IAM, GxP.

## Hard rules
- **Every agent runs in its own Cloud Run service.** No two agents in one container.
- **The LLM never does arithmetic.** Forecasts come from BigQuery `AI.FORECAST` (TimesFM). Stock and transport numbers come from plain, unit-tested Python. Agents call tools and explain results.
- **US data only in anything the client sees.** Demand = CMS Medicaid State Drug Utilization Data (SDUD) for NY, NJ, CA. Stock columns are SIMULATED and must be labelled "SIMULATED". Never name the hospital calibration dataset in outputs.
- **Don't overpromise.** Transport numbers are labelled "benchmark: US national freight averages (BTS, CFS 2022)". Not quotes.
- Data passes between agents through BigQuery, keyed by `run_id`. Agents return short JSON summaries, not data. Exception (v2 what-if): `simulate_plan` / `simulate_transport` take and return rows in the call, with no writes, so the dashboard can show a scenario without touching stored runs.
- Model names, service levels, thresholds, table names, prompts: all in `config/` (`base.yaml`, `services/<svc>.yaml`, `prompts/<svc>.md`), never hard-coded (guard test in `tests/test_config.py`).
- **LLM only where it adds value.** The pipeline calls agent tools directly over MCP (0 tokens). LLM calls: header mapping for unknown layouts (cached in `layouts`), chat, reasoning over A2A.

## Stack
- Python 3.12, Google ADK (`google-adk`), A2A between services, FastAPI/uvicorn
- Gemini on Vertex AI / Gemini Enterprise Agent Platform: `MODEL_PRO` (orchestrator), `MODEL_FLASH` (agents) from config
- BigQuery (dataset `stockpoc`), BigQuery ML `AI.FORECAST` (TimesFM)
- Cloud Storage bucket `gs://$PROJECT-stockpoc` with `raw/{run_id}/` and `output/{run_id}/`
- Cloud Run (one service per agent + `ui`), Artifact Registry, Cloud Build
- openpyxl for .xlsx, pandas for parsing, pytest for tests
- UI: Streamlit (thin; will be replaced by our existing UI, so the orchestrator exposes a plain REST API)

## Services
| Service | Kind | Model | Job |
|---|---|---|---|
| `ui` | Streamlit | – | Workspaces: upload files (any accepted format) to GCS, call orchestrator REST, live step timeline, dashboard + what-if, chat, download summaries |
| `orchestrator` | ADK LlmAgent + FastAPI | MODEL_PRO | Runs the pipeline (MCP tool calls in code, 0 LLM tokens), workspaces/versions/diff, dashboard, what-if, answers chat, builds .xlsx |
| `data-steward` | ADK agent over A2A + MCP tools | MODEL_FLASH | Read Excel, map headers to schema, validate, load `demand` / `stock` |
| `forecaster` | ADK agent over A2A + MCP tools | MODEL_FLASH | `AI.FORECAST` per drug × state, 4 quarters, P10/P50/P90, backtest WAPE |
| `stock-planner` | ADK agent over A2A + MCP tools | MODEL_FLASH | Safety stock, reorder point, order qty, stockout date |
| `transport` | ADK agent over A2A + MCP tools | MODEL_FLASH | Standard vs express days/cost, recommendation |

## Repo layout
```
config/base.yaml, config/services/<svc>.yaml, config/prompts/<svc>.md   # was config/settings.yaml (removed 2026-12-03)
shared/            # schemas.py, bq.py, gcs.py, auth.py (ID tokens), logging
prep/              # one-off data prep scripts (Phase 1)
services/<name>/   # agent.py, tools.py, main.py, Dockerfile, requirements.txt, tests/
infra/             # setup.sh, deploy.sh (copies shared/ into each service, then gcloud run deploy --source)
data/demo/         # generated upload files (demand_NY.xlsx, demand_NJ.xlsx, demand_CA.xlsx, stock_levels.xlsx)
```

## BigQuery tables (dataset `stockpoc`)
- `sdud_raw` — loaded SDUD CSVs (prep only)
- `runs(run_id, created_at, status, files ARRAY<STRING>, output_uri)`
- `layouts(fingerprint, mapping JSON, created_at)` — learned file layouts
- `demand(run_id, state, drug, quarter_start DATE, units FLOAT64, prescriptions INT64, dollars FLOAT64)`
- `stock(run_id, state, drug, on_hand FLOAT64, lead_time_days INT64, current_min FLOAT64, current_max FLOAT64, unit_price FLOAT64)`
- `forecast(run_id, state, drug, quarter_start DATE, p10, p50, p90 FLOAT64, backtest_wape FLOAT64)`
- `plan(run_id, state, drug, avg_monthly_use, safety_stock, reorder_point FLOAT64, order_now BOOL, order_qty FLOAT64, stockout_date DATE)`
- `transport_benchmarks(mode, cost_per_ton_mile_usd, median_distance_mi, value_per_kg_usd, source)`
- `transport_options(run_id, state, drug, std_days, std_cost_usd, exp_days, exp_cost_usd, recommended, extra_cost_usd)`

## Formulas (stock-planner, all in config where tunable)
- Daily demand d = P50_quarter / 91; daily P90 demand d90 = P90_quarter / 91
- σ_quarter ≈ (P90 − P10) / (2 × 1.2816); σ_day = σ_quarter / √91
- Safety stock SS = z × σ_day × √L  (L = lead_time_days; z from service level, default 95% → 1.645)
- Reorder point ROP = d × L + SS
- Order-up-to S = ROP + d × review_days (default 30); order_now = on_hand ≤ ROP; order_qty = max(0, S − on_hand)
- Stockout date = as_of + on_hand / d90

## Transport (transport service)
- tons = order_qty × unit_price ÷ value_per_kg ÷ 907.185 (US short tons, matching BTS ton-miles)
- cost(mode) = tons × median_distance_mi(mode) × cost_per_ton_mile(mode)
- standard arrival = lead_time_days + ground_days(distance); express arrival = lead_time_days + air_days (default 2)
- recommend standard if standard arrival ≤ days until stockout, else express; extra_cost = exp − std

## Conventions
- Each service: `/healthz`, structured JSON logs with `run_id`, one service account.
- Calls between services use Google ID tokens (`shared/auth.py`); services deploy with `--no-allow-unauthenticated` (except `ui` for the demo).
- Tests: pure functions (policy math, transport math, header mapping validation) have pytest tests. Run `pytest` before every deploy.
- Verify any ADK/A2A or `AI.FORECAST` API against the installed version / current docs before using it; don't guess signatures.

## Confirmed in Phase 0 (2026-11-24; re-verify if versions change)
Project **`qi-ai-sbx`** (number 246427074276; org quantumintegrators.com; gcloud account sathvik.jasti@quantumintegrators.com), region `us-central1`, BigQuery location `US`. Setup/checks run from `.venv` (google-adk 2.15.0, a2a-sdk 1.3.1, google-genai 2.34.0, google-cloud-bigquery 3.47.0). The Windows `bq` wrapper needs `CLOUDSDK_PYTHON` set (setup.sh does it). No ADC on this machine: scripts use the gcloud login token (`infra/checks/_common.py`).

**Gemini models** (check_models.py PASS). They resolve ONLY in location `global` (404 in us-central1), so Vertex clients must use `location=settings.model_location`. Gemini 2.5.x and 3-pro-preview return 404.
- `MODEL_PRO` = `gemini-3.1-pro-preview`; `MODEL_FLASH` = `gemini-3.5-flash` (also available: `gemini-3-flash-preview`, `gemini-3.5-flash-lite`).
- `genai.Client(vertexai=True, project=..., location="global")`.

**AI.FORECAST** (check_forecast.py PASS, quarterly DATE series work):
```sql
SELECT * FROM AI.FORECAST(TABLE `ds.t` /* or (SELECT ...) */, data_col => 'units', timestamp_col => 'quarter_start',
  id_cols => ['state','drug'], horizon => 4, confidence_level => 0.8, model => 'TimesFM 3.0')
```
- `model` accepts exactly `TimesFM 2.0`, `TimesFM 2.5` (default), `TimesFM 3.0`; each gives different numbers. Use `TimesFM 3.0` (settings.yaml).
- Output columns: `<id_cols>`, `forecast_timestamp` (TIMESTAMP UTC), `forecast_value` (P50), `confidence_level`, `prediction_interval_lower_bound` (P10 at 0.8), `prediction_interval_upper_bound` (P90), `ai_forecast_status` (empty = OK).
- **Quantiles can cross**: with TimesFM 2.5 on toy data, lower bound > `forecast_value` in one row. Phase 3 must enforce P10 ≤ P50 ≤ P90 (clamp in SQL/Python and log the count) before writing `forecast`.

**A2A (ADK 2.15.0)** — verified locally (card fetch + `RemoteA2aAgent` round trip PASS); **Cloud Run + ID-token leg NOT yet verified** (see blockers below).
- Server: `from google.adk.a2a.utils.agent_to_a2a import to_a2a`; `app = to_a2a(agent, host=, port=, protocol=)` returns a Starlette app (run with uvicorn). On Cloud Run pass `host=<svc>-<projectnumber>.us-central1.run.app, port=443, protocol="https"` so the card advertises the right URL (project number 246427074276 for qi-ai-sbx). Add `/healthz` via `app.routes.append(Route(...))`.
- Client: `from google.adk.agents.remote_a2a_agent import RemoteA2aAgent` (re-export of `google.adk.a2a.agent._remote_a2a_agent`); `RemoteA2aAgent(name=, agent_card="<base>/.well-known/agent-card.json", httpx_client=httpx.AsyncClient(headers={"Authorization": f"Bearer {id_token}"}))`.
- Agent card path is `/.well-known/agent-card.json` (A2A v1.0, `supportedInterfaces[]`); `/.well-known/agent.json` returns 404.
- `BaseAgent` subclass: implement `_run_async_impl(self, ctx)` yielding `google.adk.events.Event`. A remote reply arrived twice in the event stream (partial + final), so de-duplicate when reading results. Runner: `google.adk.runners.Runner`, sessions: `google.adk.sessions.InMemorySessionService`.

**Permissions on qi-ai-sbx (open blocker, 2026-11-24)**: `testIamPermissions` shows the account holds only `aiplatform.endpoints.predict` and `bigquery.jobs.create` at project level. Models and `AI.FORECAST` checks PASS in qi-ai-sbx (the latter with inline data). Needs an admin to grant (project-level or on the named resources): create bucket `qi-ai-sbx-stockpoc`; create dataset `stockpoc` and tables; Artifact Registry repo `stockpoc` (create + push); create service accounts `stockpoc-<service>` + act-as; Cloud Run deploy/IAM; Cloud Build submit; and run `infra/setup.sh` IAM bindings (SA roles). All needed APIs are already enabled. Alternative: IT pre-creates these resources and names them. Check 3 (A2A on Cloud Run + ID token) waits on this; the earlier personal project `eternal-nucleus-513516-a2` is abandoned (has bucket, dataset, repo, 6 SAs with no roles; Cloud Build 403 there).

## Confirmed in Phase 1 (2026-11-24)
- SDUD CSV headers (all 33 files identical): `Utilization Type, State, NDC, Labeler Code, Product Code, Package Size, Year, Quarter, Suppression Used, Product Name, Units Reimbursed, Number of Prescriptions, Total Amount Reimbursed, Medicaid Amount Reimbursed, Non Medicaid Amount Reimbursed`. Downloaded per state-year from data.medicaid.gov (`prep/download_sdud.sh`). **`Product Name` is truncated to 10 chars** (e.g. `ATORVASTAT`); drug names in demo files are these verbatim. Suppressed rows (<11 Rx) have null units.
- Drug selection: `prep/select_drugs.py` (pandas, not BigQuery SQL): complete in all 44 quarters 2015Q1–2025Q4 in NY/NJ/CA, suppressed-Rx bound <2%; 36 candidates, top 30 by units -> `prep/output/drugs.csv`.
- CFS 2022 PUM: SCTG 21 = pharma; MODE 111 = for-hire truck, 14 = air; weights in lb, distances great-circle miles; real file column is `TEMP_CNTL_YN` (dictionary says `TEMP_CNTRL_YN`). BTS Table 3-21 truck is `U` for 2023–24, so benchmarks use 2022 for both modes (truck $0.2707, air $1.5429 per ton-mile). bts.gov returns 403 to scripts; file fetched via Wayback copy.
- `value_per_kg_usd` is pharma-wide (truck+air) so one order maps to one weight; both modes share it.
- Calibration files were not supplied: stock simulation uses `settings.yaml` defaults (`prep/output/calibration.json`, internal).
- `transport_benchmarks` not yet loaded to BigQuery (no `stockpoc` dataset access yet): `python prep/build_transport_benchmarks.py --load` when available.
- Large raw inputs (`prep/input/sdud*`, ~0.5 GB) sit in a OneDrive folder; exclude/move them.

## Phase 2 status (2026-11-24): built and tested locally, NOT deployed
- `shared/` (config, logging, auth, gcs, schemas, bq with `BigQuerySink` + `LocalSink`) and `services/data-steward/` (tools.py, agent.py, main.py, Dockerfile, 33 pytest tests, run_local.py). Run tests: `python -m pytest services/data-steward` (run per service; each has its own `tools.py`).
- **Schema change**: `demand` and `stock` have an extra `source_file STRING` column so reload = delete-then-insert by (run_id, source_file). `BigQuerySink.ensure_tables()` creates demand, stock, layouts, runs. BigQuery writes use LOAD jobs (streaming inserts would block the DELETE).
- Pipeline: detect header row (skips title rows) -> fingerprint -> known layout in `layouts` or Gemini proposes a mapping -> `check_mapping` rejects hallucinated/duplicate headers and low confidence on required fields (nothing loads, status `needs_review`) -> validate every row (quarantine with reason) -> delete+insert -> save layout. Gemini mapped all 4 demo layouts correctly; loaded values equal the prep ground truth exactly.
- Local: `STOCKPOC_SINK=local`; `python services/data-steward/run_local.py`. Deploy needs `shared/` and `config/` copied into the service dir (Dockerfile expects `/app/config/settings.yaml`). The ADK LlmAgent loop itself (Gemini calling `process_files`) is untested: needs ADC or a deployed service.

## Phase 3 status (2026-11-24): forecaster built and VERIFIED in BigQuery; NOT deployed
- IT created in qi-ai-sbx: bucket `qi-ai-sbx-stockpoc`, dataset `stockpoc` (**location us-central1**, so `bq_location: us-central1` in settings), Artifact Registry repo `stockpoc`, six `stockpoc-<service>` SAs. Our account can: create BigQuery tables, write the bucket, push to Artifact Registry, act as the SAs. It still CANNOT: `run.services.create` (Cloud Run deploy) or use Cloud Build (`gcloud builds submit` -> forbidden on bucket `qi-ai-sbx_cloudbuild`). Needs roles/run.admin (or run.developer) + Cloud Build access (Service Usage Consumer / Cloud Build Editor). A2A-on-Cloud-Run check (Phase 0 check 3) is therefore still open.
- AI.FORECAST with `TimesFM 3.0` works in us-central1 over the real `demand` table (~55 s forecast, ~45 s backtest for 90 series). Real data: run_id `run-20261124-01` (files in `gs://qi-ai-sbx-stockpoc/raw/run-20261124-01/`, loaded by `services/data-steward/run_gcs.py`): demand 3,960, stock 90, forecast 360 (90 series x 4 quarters, 2026Q1-Q4), 0 quantile crossings, median backtest WAPE 9.2% (mean 12.2%, worst CA/LORATADINE 98%). WAPE is computed in SQL and was cross-checked in Python for 3 series (identical).
- `forecast` table has an extra `quantile_adjusted BOOL` (P10/P90 clamped around P50 when AI.FORECAST crosses; SQL mirrors `tools.order_quantiles`). Backtest holds out each series' last 4 quarters.
- `infra/deploy.sh [service...]` copies shared/ + config/ into the service dir, runs pytest, deploys `stockpoc-<service>` with env A2A_HOST/PORT/PROTOCOL + Vertex vars. Untested until Cloud Run access exists.

## Phase 4 status (2026-11-24): stock-planner + transport built, tested (19 + 23 pytest), run on real BigQuery; NOT deployed
- Run `run-20261124-01`: `plan` 90 rows (6 order_now), `transport_options` 6 rows (4 express, 2 standard, all 4 express "still late"), `transport_benchmarks` 2 rows loaded (`python prep/build_transport_benchmarks.py --load`). Hand-checked 2 rows (CA BENZOYL PE, NY CLOTRIMAZO) against step-by-step arithmetic: equal to rounding.
- **Deviations from the formulas above (decided, flagged to user):**
  1. `transport.lane_distance_policy: shared_air_median` (settings.yaml): BOTH modes use the air median lane (679 mi). Per-mode medians (truck 73 mi, air 679 mi) compare different lanes and make truck 1 day vs express 2 days, so express could never win. `per_mode` is still selectable. `ground_days_by_distance` bands are an ASSUMPTION (typical LTL transit: 679 mi = 3 days) and express_days stays 2.
  2. `order_now = on_hand <= ROP and order_qty > 0`; `order_qty = 0` when not ordering (spec's max(0, S - on_hand) would give a positive qty for stock between ROP and S).
  3. `as_of` (`planner.as_of`, default null) = first day of the first forecast quarter (2026-01-01, the day after SDUD's last actuals), shared by planner and transport via `shared/asof.py`. Stockout dates are therefore in Jan 2026, not relative to today. Set `planner.as_of` to change.
  4. Extra columns: `transport_options.tons`, `days_until_stockout`, `express_still_late` (even express arrives after the stock-out).
- Planner uses next-quarter (first forecast quarter) P10/P50/P90. Shared helpers added: `BigQuerySink.query()` and `replace_run()`.

## Phase 5 status (2026-11-24): orchestrator built; full pipeline run LOCALLY through 4 A2A agents; NOT deployed
- `services/orchestrator/`: `pipeline.py` (steps in code, each an A2A call via `RemoteA2aAgent` in `a2a_client.py`; per-step status/timings in `runs.detail`), `summary.py` (openpyxl workbook, pure), `queries.py` (read-only BQ for workbook + chat tools), `agent.py` (root LlmAgent MODEL_PRO; tools build_plan, get_run_status, top_risks, drug_forecast, transport_choices, run_overview), `api.py` (REST), `service.py`, `export.py`. 16 pytest tests. NOTE: steps are sequenced in code rather than an ADK `SequentialAgent` so the REST API can report per-step progress.
- REST: `POST /runs {run_id | files}` (202), `GET /runs/{id}`, `GET /runs/{id}/summary` (signed URL if the identity can sign, else null) and `/summary/download` (authenticated bytes), `POST /chat {run_id,message,session_id?}`, `GET /healthz`. Files must be `.xlsx` under `gs://<bucket>/raw/`.
- Agent URLs: `orchestrator.agents_mode` local (ports 8101-8104, `python infra/local_agents.py`, stop with `infra/stop_local.sh`) or cloud_run (`https://stockpoc-<name>-<project_number>.<region>.run.app`, set by deploy.sh via AGENTS_MODE). Env AGENT_URL_<NAME> overrides one.
- Real local run `run-20261124-02` (raw files in gs://.../raw/run-20261124-02/): load 25.9 s, forecast 33.8, plan 11.4, transport 11.6, summary 3.7 = ~126 s wall; BigQuery: demand 3960, stock 90, forecast 360, plan 90, transport_options 6; summary at gs://.../output/run-20261124-02/summary.xlsx (3 tabs, last line of Stock plan = transport summary). Chat answered from tool results only.
- Bugs found only by running the real agent loop: ADK builds tool schemas from signatures (a `sink` param broke it: tools take only plain args now); Vertex 429 under bursts (retry/backoff in `shared/adk_model.py`); credential lookup without ADC cost ~13 s per call (cached in `shared/auth.py`, local-only issue).
- Deploy notes: orchestrator needs `--no-cpu-throttling` (pipeline runs in a background thread after POST /runs returns); ID tokens only used for https agent URLs; chat sessions are in-memory per instance (POC). Signed URLs need roles/iam.serviceAccountTokenCreator for the orchestrator SA on itself.

## Phase 6 status (2026-11-24): UI built and walked through LOCALLY; NOT deployed
- `services/ui/` (Streamlit, 18 pytest tests): AskAI-style single-user UI (no login; fixed user `UI_USER_NAME`, default "John Smith"). Left rail (New chat, Agents, Tasks, My favourites, My chats + search, Analytics, user card), greeting, composer card (text, agent selector, .xlsx attach, send), agent chip "Stock Planning Agent" (our agent replaces the mock-up's Infra/SDLC agents). Files -> `gs://<bucket>/raw/<run_id>/` (UI writes), then only orchestrator REST calls (`api_client.py`): POST /runs, poll GET /runs/{id}, GET /runs/{id}/summary/download, POST /chat. Chats live in `st.session_state` (lost on refresh / new instance; POC). `ORCHESTRATOR_URL` env (default http://localhost:8100); https => Google ID token.
- Browser walkthrough (Playwright, real agents/BQ/GCS): pick agent, attach 4 demo files, build (~100 s: load 26 s, forecast 42, plan 8, transport 10, summary 4), progress per step, download (workbook verified), chat answer from tool results. Local stack: `python infra/local_agents.py`, orchestrator `uvicorn main:app --port 8100`, UI `streamlit run app.py --server.port 8501` (all with PYTHONPATH=repo root); stop with `infra/stop_local.sh` (+ port 8501).
- `infra/deploy.sh` (never run successfully: no Cloud Run access): default order data-steward, forecaster, stock-planner, transport, orchestrator, ui; copies shared/ + config/, pytest per service, sets A2A host/Vertex envs, orchestrator `--no-cpu-throttling` + AGENTS_MODE=cloud_run, ui `--allow-unauthenticated` + ORCHESTRATOR_URL, grants run.invoker (orchestrator -> agents, ui -> orchestrator).
- Chat tool `transport_choices` now returns `standard_late_by_days` / `express_late_by_days` (pure `queries.late_by_days`, tested) so the LLM never subtracts.

## IT update (2026-11-24): Option B validated; deployment goes through GitHub Actions
- Verified present: bucket `qi-ai-sbx-stockpoc` (us-central1, writable), dataset `stockpoc` (us-central1, not US; our config already matches; writable via group gcp-ai-engineers; dataset OWNER includes `sa-cicd-deployer@qi-platform-iac-prd`, i.e. IT's CI/CD identity), Artifact Registry repo `stockpoc` (push OK), six `stockpoc-<service>` SAs (actAs OK). NOT granted to our user: Cloud Run create/deploy and Cloud Build submit (still denied), which matches IT's advice to deploy via GitHub Actions.
- UNVERIFIED (cannot read IAM policies): the roles on the six service accounts (BigQuery jobUser/dataEditor, bucket objectAdmin, aiplatform.user; run.invoker bindings are done by deploy.sh).
- Prepared (untested): `.github/workflows/deploy.yml` (Workload Identity Federation, vars `GCP_WIF_PROVIDER`, `GCP_DEPLOY_SA`), `requirements-dev.txt`, and `DEPLOY_MODE=docker` in `infra/deploy.sh` (build + push to Artifact Registry, `gcloud run deploy --image`; no Cloud Build needed). Needs from IT: GitHub repo, WIF pool/provider, deployer SA with Cloud Run admin + AR writer + actAs on the stockpoc SAs.

## Deployed (2026-11-24): all six services are on Cloud Run, but not yet usable
- IT granted our user `roles/run.developer`; `DEPLOY_MODE=docker bash infra/deploy.sh` (Docker Desktop must be running; `gcloud auth configure-docker us-central1-docker.pkg.dev` once) built, pushed and deployed stockpoc-{data-steward,forecaster,stock-planner,transport,orchestrator,ui}, all Ready, all private. URLs: `https://stockpoc-<name>-246427074276.us-central1.run.app`. Our user can call them with `gcloud auth print-identity-token`; agent cards respond. `/healthz` is reserved by Cloud Run's frontend (404 externally): use `/health` (orchestrator) or the agent card path. UI is private: `gcloud run services proxy stockpoc-ui --region us-central1 --project qi-ai-sbx --port 8080`.
- BLOCKERS (need IT, run.developer cannot do them): (1) per-service `roles/run.invoker`: orchestrator SA -> the 4 agents, ui SA -> orchestrator; (2) the stockpoc service accounts have NO BigQuery access (orchestrator 500: `bigquery.jobs.create` denied) so the Option B role bindings are missing: bigquery.jobUser (project) + bigquery.dataEditor (dataset stockpoc) + storage.objectAdmin (bucket) + aiplatform.user (project), as listed in the IT message.
- Orchestrator now returns the error text on 500s and serves `/health`.

## Deployed and verified (2026-11-25)
- IT granted the invoker bindings and the service-account roles. On Cloud Run, run `run-20261125-01`: load 43 s, forecast 67.5, plan 34.4, transport 23.3, summary 3.6 = 198 s wall (cold starts included), bigquery rows as before (demand 3960, stock 90, forecast 360, plan 90, transport 6), summary.xlsx downloads, chat answers from tools (14 s). This also verifies Phase 0 check 3: A2A between Cloud Run services with Google ID tokens works (orchestrator -> agents via RemoteA2aAgent).
- UI walkthrough via `gcloud run services proxy stockpoc-ui --region us-central1 --project qi-ai-sbx --port 8080` (UI private): upload 4 files -> progress -> download -> chat, ~140 s.
- Open: signed URLs return null (orchestrator SA lacks serviceAccountTokenCreator on itself; the authenticated /summary/download works); min-instances not set yet (cold starts; Phase 7); GitHub remote not added yet.

## v2 Phase 1 (2026-12-03): pipeline on MCP, per-service config, live progress
Context: after the Nov 26 demo we are upgrading in phases (one phase at a time, each reviewed): 1 MCP pipeline + config + progress; 2 workspaces (add/remove files, versions, diff, 3-tab UI); 3 dashboard + what-if + ask-about-chart + quality report; 4 CSV/TSV, PDF, JSON, Parquet; 5 polish.
- **Config**: `shared/config.py` `settings()` = base.yaml + every services/*.yaml when `SERVICE_NAME` is unset; else base + the service's `include:` list + its own file. `STOCKPOC_CONFIG` = config dir (a file path is accepted, its parent is used). Helpers: `service_cfg`, `table`, `table_name`, `prompt`, `retry_cfg`, `agent_url`, `service_account`. Each Dockerfile sets `STOCKPOC_CONFIG=/app/config SERVICE_NAME=<svc>`; deploy.sh copies all of `config/` and reads `service.deploy` (memory, timeout, min/max_instances, cpu_boost, cpu_throttling). Config tests: `python -m pytest tests`.
- **MCP (mcp==2.3.0, verified by `infra/checks/check_mcp.py`)**: `mcp.server.fastmcp` is GONE in 2.x; use `from mcp.server.mcpserver import MCPServer, Context`. Transport options go on `mcp.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, transport_security=TransportSecuritySettings(allowed_hosts=[<run.app host>, "localhost:*", "127.0.0.1:*"], ...))`: without allowed_hosts Cloud Run gets 421. Mount by passing a lifespan that runs `mcp.session_manager.run()` into `to_a2a(..., lifespan=)` and `app.routes.extend(mcp_app.routes)`. Path is exactly `/mcp` (`/mcp/` -> 307, breaks behind TLS). Return type `-> dict[str, Any]` gives `structured_content` (bare `dict` does not). Sync tools run in a thread (loop not blocked); progress from a thread: `anyio.from_thread.run(ctx.report_progress, done, total, msg)`. Client: `mcp.client.streamable_http.streamable_http_client(url, http_client=httpx2.AsyncClient(headers=..., timeout=...))` (httpx2, not httpx), `ClientSession.call_tool(name, args, read_timeout_seconds=float, progress_callback=)`. `ctx.info/log` are deprecated from protocol 2026-07-28: rely on progress messages.
- **Code**: `shared/mcp_tools.py` (wraps plain sync tools as MCP tools with progress + LLM usage), `shared/service_app.py` (one app: A2A + `/mcp` + `/healthz` + `/health`), `shared/progress.py` (`progress.report(msg, done, total)`, `progress.add_llm(calls, tokens)` from any tool code; ThreadPoolExecutor needs `contextvars.copy_context().run`), `services/orchestrator/mcp_client.py`. Pipeline transport: `orchestrator.pipeline_transport: mcp|a2a` (env `PIPELINE_TRANSPORT`).
- **Run events**: in-process buffer in the orchestrator (`runs.RunEvents`), persisted to `run_events` with load jobs at step/run end; `GET /runs/{id}/events?after=<seq>` -> `{run_id, status, events[seq, ts, step, sub_step, status, message, pct, seconds, llm_calls, llm_tokens], steps, llm_calls, llm_tokens}`. Orchestrator runs with `max_instances: 1` because the buffer is in memory.
- **Forecaster**: forecast and backtest are two concurrent SELECT jobs (results in BigQuery's temporary result tables) + one DELETE/INSERT with a LEFT JOIN for WAPE. Verified bit-identical to the old sequential code and to `run-20261125-01` (0 of 360 rows differ); 20.5 s vs 25.9 s on the same data.
- **Steward**: parses files in a thread pool (`steward.parse_workers`), one lookup / one Gemini call per distinct layout; counts Gemini tokens.
- **Deployed + verified on Cloud Run (2026-12-03, `DEPLOY_MODE=docker bash infra/deploy.sh` with the venv first on PATH)**: run `run-20261203-c1a` completed in ~60 s wall, 0 LLM calls, 36 run events (persisted). forecast/plan/transport_options are identical to `run-20261125-01` (0 differing rows). This also verifies MCP over Cloud Run with ID tokens (orchestrator -> agents). The `setIamPolicy` errors in deploy.sh are expected (our user lacks it; IT's invoker bindings persist across revisions).

| step (s) | Cloud Run before (11-25) | Cloud Run after | local before | local after |
|---|---|---|---|---|
| load | 43.0 | 14.9 | 25.9 | 12.5 |
| forecast | 67.5 | 22.7 | 33.8 | 23.5 |
| plan | 34.4 | 5.1 | 11.4 | 6.8 |
| transport | 23.3 | 6.4 | 11.6 | 8.6 |
| summary | 3.6 | 2.2 | 3.7 | 2.5 |
| wall | 198 | ~60 | ~126 | 66.4 |

## v2 Phase 2 (2026-12-03): workspaces, versions, diff, 3-tab UI — built and verified LOCALLY (not deployed, not committed)
- **Model**: workspace `ws-YYYYMMDD-HHMMSS-xxxx` (one per chat) holds files; file_id = sha256(bytes)[:16]; uploads at `gs://<bucket>/raw/<ws>/<file_id>__<name>`. Every add/remove → debounced (`orchestrator.workspace.debounce_s`) recompute → version n with run_id `<ws>-v<n>`; a newer change supersedes a running version (cancel check between steps). Tables: workspaces, workspace_files, versions, chat_messages, demand_staged, stock_staged, forecast_cache (schemas in shared/schemas.py).
- **Version steps**: ingest (steward MCP `ingest_file`, only pending files, parallel; file parsed once into *_staged) → assemble (`assemble_run`: one BigQuery script, later file wins on overlapping keys) → forecast (per-series cache, see below) → plan → transport → summary (workbook + `diff.py`).
- **Forecast cache**: key = (state, drug, SHA256 of that series' (quarter_start, units), model, horizon, confidence). Verified: TimesFM 3.0 gives bit-identical results per series whether forecast alone, in a subset or with all 90, and repeated runs are deterministic. 0 misses → no AI.FORECAST job at all (forecast step ~6-8 s vs ~29 s). `forecast.cache_enabled: false` restores the old path.
- **Orchestrator**: `workspaces.py` (memory mirror + BigQuery store, one MERGE per table per write round, flush at version end), `manager.py` (WorkspaceManager), `diff.py` (pure; thresholds `orchestrator.diff`), new workbook tabs What changed / Files in this version / Data quality. REST: /workspaces CRUD, /workspaces/{id}/files (POST, DELETE), /versions/{v}, /versions/{v}/summary/download, /workspaces/{id}/chat, POST /chat {workspace_id, message}. Chat tool `version_changes`.
- **UI**: left rail = workspaces from REST; tabs Files & summary (upload, file table + remove + quality report, live timeline via st.fragment, version selector, download, What changed) | Chat (persisted, "about version vN") | Dashboard (placeholder until Phase 3).
- **Verified (Playwright through the real UI, local stack, real BigQuery/GCS)**: demo workspace `ws-20261203-163824-dcb3`. v1 forecast/plan/transport = `run-20261125-01` (0 differing rows); + `data/demo/stock_levels_update.xlsx` → v2 "3 new drugs to reorder, 3 earlier stock-outs" with 90 cache hits; − demand_CA → v3 "30 series removed", 60 hits; reload after orchestrator restart restores everything. 0 LLM calls per version (known layouts); chat ~17-20 s.

| version | wall | ingest | assemble | forecast | plan | transport | summary |
|---|---|---|---|---|---|---|---|
| v1 (4 files, cache warm) | 62.5 (incl. ~9 s UI upload to GCS) | 8.8 | 6.2 | 8.1 | 6.7 | 7.4 | 2.6 |
| v2 (+ stock update) | 51.5 | 5.3 | 6.2 | 7.2 | 6.0 | 7.1 | 3.5 |
| v3 (− CA) | 43.4 | 0 | 7.2 | 8.3 | 5.4 | 7.1 | 3.2 |
Walls include the debounce and ~3 s before the first event.

## v2 Phase 3 (2026-12-03): dashboard, what-if, ask-about-chart — built and verified LOCALLY
- **Dashboard API** (`services/orchestrator/dashboard.py`, pure `compute_kpis(plan_rows, cfg)` shared with what-if): `GET /workspaces/{id}/dashboard?version=` → kpis (series, order_now, stockouts_30d, express, standard, extra_express_cost_usd, order_value_usd, median_wape), states, stockouts, transport, risks, trend (one BigQuery query for all versions: `queries.plan_rows_many`), quality, notes; `GET .../dashboard/series?state=&drug=` (history + P10/P50/P90 + WAPE). Cached per (workspace, version); ~1.5 s cold.
- **What-if** (no writes, no LLM): MCP tools stock-planner `simulate_plan(run_id, service_level, review_days, lead_time_delta_days, demand_scale)` and transport `simulate_transport(run_id, plan_rows, lead_time_delta_days)` reuse `build_plan_rows` / `build_options`; inputs cached per completed run. Limits in `config/services/stock-planner.yaml` `whatif:`. `POST /workspaces/{id}/whatif` (`whatif.py`) returns baseline/scenario/delta KPIs + `changed` rows with kind decision|quantity|date (sorted in that order). Verified: defaults reproduce the stored plan (90/90) and transport (9/9) exactly; demand +20% on demo v8 → order_now +2, express +3, order value +$4.3M. ~3.6 s round trip. Plan rows pass as JSON between orchestrator and transport here (deliberate exception to "data via BigQuery": ephemeral, ~90 rows).
- **Ask about this chart**: `POST /chat` takes `context {chart, title, rows, notes}` (rows capped by `chat.context_max_rows`, numbers rounded in the UI); prompt rule: explain only from the given data/tool results, no new arithmetic, keep caveats. Replies are stripped of an echoed "[Workspace: ...; Current run_id: ...]" prefix (`api.strip_context_echo`).
- **UI** (`services/ui/dashboard_view.py`, `dashboard_util.py`, Altair only): KPI tiles, per-state tiles, stock-out timeline (dates at P90 = "high-demand case"), forecast fan chart, transport dot plot (standard blue #2a78d6, express orange #eb6834), risks, version trend, data quality, What-if panel, Ask buttons. Vega reads bare ISO dates as UTC: use `du.chart_date` (local midnight) or dates show a day early.
- Demo numbers (ws-20261203-163824-dcb3 v8): series 90, order now 9, possible stock-outs ≤30 d 21, express 7, standard 2, extra express $167.8K, order value $12.2M, median WAPE 9.2%.

## v2 Phase 4 (2026-12-03): any-format ingestion — built and verified LOCALLY
- **Formats**: `services/data-steward/readers.py` `read_tables(name, data)` dispatches by extension: xlsx (openpyxl), csv/tsv (`csv.Sniffer`, utf-8-sig then cp1252, fallback delimiters in config), json (list of records, `{"data": [...]}` or dict of lists), parquet (pyarrow), pdf (pdfplumber `extract_tables`; tables with the same header across pages are merged and repeated header rows dropped; scanned PDFs/images are not supported and fail with a clear message). One reader output feeds the unchanged pipeline: header detection -> fingerprint -> known layout or Gemini mapping -> `check_mapping` -> validate -> stage.
- **Config**: `accepted_formats` in `config/base.yaml` is the single list used by the steward, the orchestrator URI checks and the UI uploader; `formats.*` limits (max_bytes, csv, pdf.min_rows) in `config/services/data-steward.yaml`. `ingest_file` reports `format`; Files tab shows it.
- **Fingerprints** are computed from normalised headers, so the same layout in any format is the same fingerprint: a known layout costs 0 LLM calls whatever the file type. `data/demo/formats/` (made by `prep/make_format_demos.py`): demand_NJ as .csv/.pdf/.json/.parquet, `stock_levels.tsv`, and `demand_regional.json` with different field names (region/product/period/qty), which Gemini maps once (then it is a learned layout).
- **Verified**: every format of demand_NJ stages rows with 0 diff vs the xlsx; 0 LLM calls on known layouts; mixed-format workspace `ws-20261203-202907-02fc` v1 = `run-20261125-01` (forecast/plan/transport 0 differing rows); v1 wall 65.7 s. `/chat` accepts `version` (the UI's "Ask about this chart" sends the viewed version).

## v2 Phase 5 (2026-12-03): polish and release readiness
- Guards: `tests/test_static.py` (pyflakes undefined names / redefinitions over shared/ and services/), `_compute_plan` / `_compute_transport` / `run_forecast_pipeline` tests against in-memory sinks. `README.md` (architecture, run, deploy), `docs/demo_script.md` (8-10 min stakeholder demo with fallback workspace `ws-20261203-163824-dcb3`).

## v2 deployed and verified on Cloud Run (2026-12-03)
All six services redeployed from branch `v2-workspaces-dashboard` (`DEPLOY_MODE=docker bash infra/deploy.sh`, venv first on PATH). REST scenario on Cloud Run, workspace `ws-20261203-205142-2432` ("Cloud e2e v2"):
- 4 demo xlsx → v1 completed in 52 s wall, 0 LLM calls (ingest 12.6, assemble 4.8, forecast 5.9 from cache, plan 4.8, transport 5.3, summary 2.0); forecast 360 / plan 90 / transport 6 rows = `run-20261125-01` (0 differing rows).
- + stock_levels_update.xlsx → v2 in 42 s: "3 new drugs to reorder, 3 earlier stock-outs"; "All 90 series cached — no AI.FORECAST needed".
- Dashboard 0.9 s (order now 9, express 7, extra express $167,767); what-if defaults 0 changes (2.5 s), demand +20% → order_now +2, express +3 (4 decision, 7 quantity, 79 date-only rows).
- DELETE /workspaces/{id} → 204, then 404. Remaining workspaces: Cloud e2e v2, the mixed-format one (ws-20261203-202907-02fc), the 8-version demo (ws-20261203-163824-dcb3).

## Hardening + UI-team API (2026-12-04): deployed (orchestrator + ui, commit 41d56c9) and verified on Cloud Run
- **Security scan**: no keys/tokens/SA JSON in tracked files or git history; `.env*` ignored; GitHub repo private; all services private (Cloud Run IAM), UI only public with `UI_PUBLIC=1`. 500s no longer return exception text: `{detail, error_id}` (error_id = `X-Request-ID`, full error logged); `orchestrator.expose_error_details: true` restores the text.
- **Guardrails** (`services/orchestrator/guards.py`, all limits in `orchestrator.limits`): per-caller sliding-window rate limits per bucket chat/whatif/write/read (429 + Retry-After; caller = `X-User-Id`, else ID-token email, else IP), 503 caps on concurrent chats / what-ifs, global cap on versions computing at once (`max_concurrent_versions`, others wait as pending; in `manager._work`), request size (413), upload size, files per request / per workspace, workspaces per owner (409), title / message / chat-context size, run_id regex. In-memory state is fine because the orchestrator is single-instance.
- **Chat scope** (`chat_scope.py`): each chat turn may only read its own workspace's runs (`<ws>-v<n>`) or its own v1 run; `build_plan` is refused in workspace chat; `top_risks` limit capped at 50. A test fails if a new chat tool skips the check.
- **API for the existing UI**: every route at `/v1/...` (documented) and unversioned (Streamlit). New: `GET /v1/meta` (formats, limits, what-if bounds, labels), `POST /v1/workspaces/{id}/files/upload` (multipart `files`; same object naming as the UI via `shared/uploads.py`), optional `X-User-Id` -> `workspaces.owner` (new nullable column, added by ensure_table): list filtered by owner, other owners' workspaces 404, ownerless (old) workspaces stay visible. Guide `docs/api.md`, contract `docs/openapi.json` (`python infra/export_openapi.py`; `test_openapi_up_to_date` fails when stale). `python-multipart` added to the orchestrator requirements.
- **Live verification (Cloud Run)**: IAM unchanged (no allUsers; agents <- orchestrator SA, orchestrator <- ui SA; no secrets in env). REST e2e via /v1 with X-User-Id: upload endpoint (4 demo xlsx) -> v1 completed in 47 s, 0 LLM calls; forecast 360 / plan 90 / transport 6 rows = `run-20261125-01` (0 differing rows); another user gets 404 on the workspace and its run events and does not see it in the list; dashboard, what-if (defaults 0 changes, out-of-range 400), download, 422/400 limits OK; chat answered and refused another workspace's run; 61st write in a minute -> 429 Retry-After, other users unaffected.

## Session API for the UI team (2026-12-10): built and tested LOCALLY (fakes); NOT deployed, not committed
- UI team's contract implemented in `services/orchestrator/sessions_api.py` at ROOT paths: POST /create_session, GET /list_sessions/{user_id}, GET /get_session/{user_id}/{session_id}, DELETE /delete_session/{user_id}/{session_id}, POST /query, POST /query/stream (SSE), GET /list_artifacts/{user_id}/{session_id}, GET /get_artifact/{user_id}/{session_id}/{filename}. session = workspace, user_id = owner, artifact = `summary_v<n>.xlsx` of a completed version. /query takes JSON or multipart (message and/or files); with files it waits for the new version (`orchestrator.sessions_api.wait_timeout_s`) then answers. Rate limits per user_id inside the handlers (middleware skips these paths). Docs: `docs/api.md` section 9; 8 tests in `tests/test_sessions_api.py`; real-stack check `infra/checks/e2e_sessions.py` (not yet run: gcloud login had expired).

# Stock forecasting POC

Upload demand and stock files (.xlsx, .csv, .tsv, .pdf text tables, .json, .parquet) into a workspace. Each change
(add or remove a file) builds a new version: forecast, stock plan, a summary workbook that ends with a standard
(truck) vs express (air) transport recommendation per drug that needs reordering, plus a dashboard with what-if
scenarios and chat.

Demand is real: CMS Medicaid State Drug Utilization Data (SDUD), NY / NJ / CA, 30 drugs, quarterly 2015-2025.
Stock levels, lead times, min and max are **SIMULATED** and labelled so everywhere.
Transport costs are benchmarks (US national freight averages, BTS, CFS 2022), not quotes.

## Architecture

```mermaid
flowchart LR
  UI[ui: Streamlit] -->|REST| ORCH[orchestrator: FastAPI + ADK, MODEL_PRO]
  ORCH -->|MCP tool calls, ID tokens| DS[data-steward]
  ORCH -->|MCP| FC[forecaster]
  ORCH -->|MCP| SP[stock-planner]
  ORCH -->|MCP| TR[transport]
  ORCH -. "A2A (reasoning)" .-> DS & FC & SP & TR
  UI -->|upload| GCS[(Cloud Storage raw/ output/)]
  DS --> BQ[(BigQuery stockpoc)]
  FC -->|AI.FORECAST TimesFM| BQ
  SP --> BQ
  TR --> BQ
  ORCH --> BQ
  ORCH --> GCS
  DS -. "header mapping, unknown layouts only" .-> GEM[Gemini on Vertex AI]
  ORCH -. chat .-> GEM
```

Every agent is its own Cloud Run service (`stockpoc-<name>`), private, called with Google ID tokens. The pipeline
(ingest, assemble, forecast, plan, transport, summary) is sequenced in code by the orchestrator as MCP tool calls;
agents pass data through BigQuery keyed by `run_id` and return short JSON summaries.

### Where the LLM is and is not used
- **Not used (0 tokens):** the whole pipeline, all arithmetic, the dashboard, what-if scenarios, diffs. Forecasts
  are BigQuery `AI.FORECAST` (TimesFM 3.0); stock and transport numbers are plain, unit-tested Python
  (`services/stock-planner/policy.py`, `services/transport/shipping.py`).
- **Used:** (1) the data steward asks Gemini to map headers of a layout it has never seen (checked in code, then
  cached in `layouts`, so the next file with that layout costs 0 LLM calls); (2) chat and "ask about this chart"
  (explains tool results, never computes); (3) agent reasoning over A2A.
- Every run reports its LLM call and token counts.

## Layout
```
config/base.yaml, config/services/<svc>.yaml, config/prompts/<svc>.md   # models, thresholds, tables, prompts, deploy sizes
shared/          # config, bq, gcs, auth, logging, progress, mcp_tools, service_app
services/<name>/ # agent.py, tools.py, main.py, Dockerfile, requirements.txt, tests/
prep/            # one-off data prep (SDUD, drug selection, freight benchmarks, demo files)
infra/           # setup, deploy.sh, local runners, checks
data/demo/       # upload files; data/demo/formats/ has the same data as csv/pdf/json/parquet
docs/            # demo_script.md
```
Nothing tunable is hard-coded: model names, service levels, thresholds, table names and prompts come from `config/`
(guarded by `tests/test_config.py`).

## Run locally
```
python -m venv .venv && .venv\Scripts\activate && pip install -r requirements-dev.txt
gcloud auth login <work account>
export PYTHONPATH=$PWD
python infra/local_agents.py --orchestrator                   # 4 agents on 8101-8104 + orchestrator on 8100
cd services/ui && streamlit run app.py --server.port 8501      # then open http://localhost:8501
bash infra/stop_local.sh                                       # stop everything (and the Streamlit port)
```

## Tests
```
python -m pytest tests -q                                      # config guard + pyflakes static guard
for s in data-steward forecaster stock-planner transport orchestrator ui; do python -m pytest services/$s -q; done
```
Run per service (each has its own `tools.py`). `deploy.sh` runs a service's tests before deploying it.

## Deploy (Cloud Run, project qi-ai-sbx, us-central1)
```
gcloud auth login <work account>
gcloud auth configure-docker us-central1-docker.pkg.dev       # once; Docker Desktop must run
DEPLOY_MODE=docker bash infra/deploy.sh [service ...]         # venv first on PATH; default: all six, agents first
```
`deploy.sh` copies `shared/` and `config/` into each service, runs pytest, builds and pushes the image and deploys
with the `stockpoc-<service>` service account (settings from `service.deploy` in `config/services/<svc>.yaml`).
Services are private. The `setIamPolicy` warnings are expected: IT already granted `run.invoker`
(orchestrator -> agents, ui -> orchestrator) and the service-account roles.

Open the private UI: `gcloud run services proxy stockpoc-ui --region us-central1 --project qi-ai-sbx --port 8080`,
then http://localhost:8080. Demo-day warm-up (avoids cold starts), set back to 0 afterwards:
```
for s in orchestrator data-steward forecaster stock-planner transport ui; do
  gcloud run services update stockpoc-$s --min-instances 1 --region us-central1 --project qi-ai-sbx; done
```

## REST API (orchestrator)
Integration guide for the UI team: **[docs/api.md](docs/api.md)**; contract: [docs/openapi.json](docs/openapi.json)
(regenerate with `python infra/export_openapi.py`; a test fails when it is stale); interactive: `GET /docs` on a running
orchestrator. Every route is served under the stable prefix `/v1` (unversioned aliases are kept for the Streamlit UI).

`GET /v1/meta`, `POST|GET /v1/workspaces`, `GET|PATCH|DELETE /v1/workspaces/{id}`,
`POST /v1/workspaces/{id}/files/upload` (multipart), `POST /v1/workspaces/{id}/files {gcs_uris}`,
`DELETE /v1/workspaces/{id}/files/{file_id}`, `GET /v1/workspaces/{id}/versions/{n}[/summary/download]`,
`GET /v1/workspaces/{id}/dashboard[/series]`, `POST /v1/workspaces/{id}/whatif`, `GET /v1/workspaces/{id}/chat`,
`POST /v1/chat {workspace_id, message, version?, context?}`, `GET /v1/runs/{run_id}/events?after=`, `GET /health`.

Guardrails (`services/orchestrator/guards.py`, limits in `orchestrator.limits`): per-caller rate limits (429 +
Retry-After; caller = `X-User-Id`, else the ID token's email), concurrency caps on chat / what-if (503 + Retry-After)
and on versions computing at once (the rest queue), request / upload / message / context / title size limits, caps on
workspaces per owner and files per workspace, run_id validation. 500s return a generic message plus `error_id`
(= `X-Request-ID`), and the full error is logged under that id (`orchestrator.expose_error_details: true` returns
the text instead). The optional `X-User-Id` header scopes workspaces to an end user (set by a trusted backend).

## Caveats
- Stock data is simulated from defaults in `config/`; no client stock data was used.
- SDUD product names are truncated to 10 characters by the source. Suppressed rows (<11 Rx) are excluded.
- Transport: both modes use the same median air lane (679 mi); ground transit days by distance band are an
  assumption; express is 2 days. Costs are benchmarks, not quotes.
- Stock-out dates use the high-demand case (P90) and are relative to the first forecast quarter (2026-01-01), not
  today (`planner.as_of`).
- Forecast quantiles are clamped so P10 <= P50 <= P90 when `AI.FORECAST` crosses them (`quantile_adjusted`).
- PDF ingestion reads text tables only (no scanned PDFs or images).
- Signed download links need `serviceAccountTokenCreator` for the orchestrator SA; otherwise the authenticated
  download is used.
- Not in scope: approvals, memory, auth beyond Cloud Run IAM, GxP.

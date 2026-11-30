# Stock forecasting POC

Upload Excel demand and stock files, get a forecast, a stock plan and a summary workbook that ends with a
standard (truck) vs express (air) transport recommendation per drug that needs reordering.

Demand is real: CMS Medicaid State Drug Utilization Data (SDUD), NY / NJ / CA, 30 drugs, quarterly 2015-2025.
Stock levels, lead times, min and max are **SIMULATED** and labelled so everywhere.
Transport costs are benchmarks (US national freight averages, BTS, CFS 2022), not quotes.

## Architecture

```
ui (Streamlit) -> orchestrator (REST + ADK LlmAgent, MODEL_PRO)
                      |  A2A (Google ID tokens), one Cloud Run service per agent
                      +-> data-steward  (MODEL_FLASH)  Excel -> mapped, validated rows -> demand, stock
                      +-> forecaster    (MODEL_FLASH)  BigQuery AI.FORECAST (TimesFM 3.0), P10/P50/P90, backtest WAPE
                      +-> stock-planner (MODEL_FLASH)  safety stock, reorder point, order qty, stockout date
                      +-> transport    (MODEL_FLASH)  standard vs express days and cost, recommendation
                   -> summary.xlsx in Cloud Storage
```

- Agents pass data through BigQuery (dataset `stockpoc`), keyed by `run_id`; they return short JSON summaries.
- The LLM never does arithmetic. Forecasts come from `AI.FORECAST`; stock and transport numbers come from pure,
  unit-tested Python (`services/stock-planner/policy.py`, `services/transport/shipping.py`). The LLM proposes
  header mappings (validated in code) and explains results.
- All model names, service levels and thresholds are in `config/settings.yaml`.

Layout: `config/`, `shared/` (config, bq, gcs, auth, logging), `services/<name>/`, `prep/` (one-off data prep),
`infra/` (setup, deploy, local runners), `data/demo/` (the four upload files).

## Run locally

```
python -m venv .venv && .venv\Scripts\activate && pip install -r requirements-dev.txt
gcloud auth login <work account>
python infra/local_agents.py                      # four agents on ports 8101-8104
cd services/orchestrator && uvicorn main:app --port 8100     # PYTHONPATH = repo root
cd services/ui && streamlit run app.py --server.port 8501    # PYTHONPATH = repo root
bash infra/stop_local.sh                          # stop everything
```
Tests: `python -m pytest services/<name>` (per service).

## Deploy (Cloud Run, project qi-ai-sbx, us-central1)

```
gcloud auth login <work account>
gcloud auth configure-docker us-central1-docker.pkg.dev     # once; Docker Desktop must run
DEPLOY_MODE=docker bash infra/deploy.sh [service ...]       # default: all six, agents first
```
`deploy.sh` copies `shared/` and `config/` into each service, runs pytest, builds and pushes the image, deploys with
the `stockpoc-<service>` service account. Services are private. Needed from IT (already granted): Cloud Run
developer, `run.invoker` (orchestrator -> agents, ui -> orchestrator), service-account roles for BigQuery,
bucket and Vertex AI.

Open the private UI: `gcloud run services proxy stockpoc-ui --region us-central1 --project qi-ai-sbx --port 8080`
then http://localhost:8080.

Demo-day warm-up (avoids cold starts):
```
for s in orchestrator data-steward forecaster stock-planner transport ui; do
  gcloud run services update stockpoc-$s --min-instances 1 --region us-central1 --project qi-ai-sbx; done
```
Set back to 0 afterwards to stop paying for idle instances.

## REST API (orchestrator)

`POST /runs {files|run_id}` (202), `GET /runs/{id}`, `GET /runs/{id}/summary`, `GET /runs/{id}/summary/download`,
`POST /chat {run_id, message, session_id?}`, `GET /health`.
Files must be `.xlsx` under `gs://qi-ai-sbx-stockpoc/raw/<run_id>/`.

## Caveats

- Stock data is simulated from defaults in `config/settings.yaml`; no client stock data was used.
- SDUD product names are truncated to 10 characters by the source; they are shown as given. Suppressed rows (<11 Rx) are excluded.
- Transport: both modes use the same median air lane (679 mi); ground transit days by distance band are an
  assumption; express is 2 days. Costs are benchmarks, not quotes.
- Stockout dates are relative to the first forecast quarter (2026-01-01), not today (`planner.as_of`).
- Forecast quantiles are clamped so P10 <= P50 <= P90 when `AI.FORECAST` crosses them (flagged in `quantile_adjusted`).
- Chat sessions and UI chats are in memory per instance and are lost on restart. Signed download links need
  `serviceAccountTokenCreator` for the orchestrator SA; without it the authenticated download is used.
- Not in scope: approvals, versioning, memory, auth beyond Cloud Run IAM, GxP.

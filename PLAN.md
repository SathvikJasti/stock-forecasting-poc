# Build plan — stock forecasting POC (2 days)

Read `CLAUDE.md` first. Work phase by phase; don't start a phase until the previous one's **Done when** passes.
Each phase has a prompt you can paste into Claude Code.

| Phase | When | Output | Gate |
|---|---|---|---|
| 0. Setup and checks | Day 1, 9:00–10:30 | GCP ready, APIs verified | Gemini + AI.FORECAST + ADK A2A all work |
| 1. Data prep | Day 1, 10:30–13:00 | Demo .xlsx files + benchmark table | Files open, numbers sane |
| 2. Shared lib + Data Steward | Day 1, 13:00–15:30 | `data-steward` on Cloud Run | Upload → clean rows in BigQuery |
| 3. Forecaster | Day 1, 15:30–18:00 | `forecaster` on Cloud Run | **Gate: forecasts in BigQuery by end of day 1** |
| 4. Stock Planner + Transport | Day 2, 9:00–11:00 | 2 services on Cloud Run | Plan + transport rows in BigQuery |
| 5. Orchestrator + summary sheet | Day 2, 11:00–13:00 | `orchestrator` + .xlsx | **Gate: one full run end to end by noon** |
| 6. UI + full deploy | Day 2, 13:00–15:30 | `ui` on Cloud Run | Upload → chat → download works in browser |
| 7. Demo prep | Day 2, 15:30–18:00 | Tests, README, demo script | 3 clean end-to-end runs |

If a gate slips: cut UI polish first (ADK's built-in web UI is the fallback), never the pipeline.

---

## Phase 0 — Setup and checks (≈1.5 h)

**Goal:** prove the three risky things work before writing app code.

**Build**
- `infra/setup.sh`: enable APIs (run, cloudbuild, artifactregistry, aiplatform, bigquery, storage, iam, iamcredentials); create bucket `gs://$PROJECT-stockpoc`, dataset `stockpoc`, Artifact Registry repo `stockpoc`; one service account per service with least roles (BigQuery data editor + job user, storage object admin on the bucket, Vertex AI user, run invoker where needed).
- `config/settings.yaml` with project, region, model names, service level, thresholds.
- `infra/checks/` scripts:
  1. Call `MODEL_FLASH` and `MODEL_PRO` once; print response. Confirm the exact model IDs available in our region.
  2. Run a tiny `AI.FORECAST` query on a toy table (two series, 20 points, `horizon => 4`, `confidence_level => 0.8`). Confirm output column names and whether TimesFM 3.0 is selectable.
  3. Minimal ADK A2A pair: a hello agent exposed with A2A in one Cloud Run service, called from a local `RemoteA2aAgent` with an ID token. Confirm import paths and agent-card URL for the installed ADK version.

**Done when** all three checks print success, and the confirmed model IDs, `AI.FORECAST` output columns and A2A import paths are written into `CLAUDE.md`.

**Fallback:** if A2A + ID-token auth fails after 45 min, switch to plain authenticated HTTP: each agent service exposes `POST /run`, and the orchestrator calls it from a function tool. Note the decision in `CLAUDE.md`.

**Prompt**
> Read CLAUDE.md. Do Phase 0 from PLAN.md. Create infra/setup.sh and config/settings.yaml, then write and run the three checks in infra/checks/. Verify ADK and A2A APIs against the installed google-adk version and AI.FORECAST against current BigQuery docs; don't guess signatures. Update CLAUDE.md with the confirmed model IDs, AI.FORECAST output columns and A2A import paths. Stop and report if any check fails.

---

## Phase 1 — Data prep (≈2.5 h)

**Goal:** the demo files the user will upload, plus the transport benchmark table. All one-off scripts in `prep/`.

**Inputs to download manually first** (sandbox may not reach these sites):
- CMS SDUD yearly CSVs 2015–2025 → `gs://$PROJECT-stockpoc/prep/sdud/`
- BTS/Census CFS 2022 Public Use Microdata (PUM) file + data dictionary → `prep/input/cfs/`
- BTS "Average Freight Revenue per Ton-Mile" Excel → `prep/input/bts/`
- Hospital calibration .xlsx files (internal only) → `prep/input/calibration/`

**Build**
1. `prep/load_sdud.sh`: `bq load` all SDUD CSVs into `sdud_raw` (autodetect, then fix types). Check real header names first.
2. `prep/select_drugs.sql`: states NY, NJ, CA; sum FFSU + MCOU; group by product name; keep drugs with no suppressed quarters 2015–2025 in all 3 states; take the top 30 by units. Write `prep/output/drugs.csv`.
3. `prep/build_demand_files.py`: one .xlsx per state, real quarterly units, prescriptions, dollars for the 30 drugs. Make each file look different on purpose (NY: clean headers; NJ: different header names and column order; CA: title row above the header, dates as "2024 Q3"). Save to `data/demo/`.
4. `prep/calibrate.py` (internal): from the calibration files compute (a) distribution of months-of-cover = stock ÷ average monthly use, (b) lead-time days distribution, (c) typical min and max as multiples of monthly use. Save `prep/output/calibration.json`. If parsing takes more than 45 min, use the defaults in settings.yaml and log it.
5. `prep/simulate_stock.py`: for each drug × state, with a fixed seed: on_hand = avg monthly use (last 4 quarters) × sampled months-of-cover; lead_time_days sampled; current_min/max from multiples; unit_price = dollars ÷ units. Write `data/demo/stock_levels.xlsx` with "SIMULATED" in every sheet title and a note row.
6. `prep/build_transport_benchmarks.py`: from CFS keep pharma (SCTG 21); weighted (by the weight factor) median distance for truck and air modes; value per kg = Σvalue ÷ Σweight. From BTS take the latest year's cost per ton-mile for truck and domestic air. Ground days by distance band from config. Load into `transport_benchmarks` with a `source` column.

**Done when** the 4 files in `data/demo/` open in Excel; 30 drugs × 3 states with ~40 quarters each; `transport_benchmarks` has 2 rows (truck, air) with plausible values (air cost per ton-mile several times truck); `calibration.json` never appears in `data/demo/`.

**Prompt**
> Read CLAUDE.md. Do Phase 1 from PLAN.md. Inspect the real headers of the SDUD CSVs and the CFS data dictionary before writing code. Write the prep scripts, run them, and show me: the 30 chosen drugs, a sample of each demo file, and the transport_benchmarks rows. Keep the calibration data out of data/demo and out of any output.

---

## Phase 2 — Shared lib + Data Steward (≈2.5 h)

**Goal:** an uploaded file in GCS becomes clean rows in `demand` or `stock`.

**Build**
- `shared/`: BigQuery and GCS helpers, ID-token helper, pydantic schemas for `demand` and `stock` rows, JSON logging with `run_id`.
- `services/data_steward/tools.py`:
  - `read_excel(gcs_uri)` → sheet names, detected header row, first 20 rows, header fingerprint
  - `propose_mapping(headers, sample_rows, target)` → LLM maps source headers to schema fields, with a confidence per field
  - `validate_rows(gcs_uri, mapping)` → parses all rows, checks types, negatives, unknown states, quarter format; returns counts and quarantined rows with reasons
  - `load_rows(run_id, gcs_uri, mapping)` → writes to `demand` or `stock`; saves mapping in `layouts` by fingerprint
- `agent.py`: detect whether a file is demand or stock; reuse a known layout by fingerprint; otherwise propose a mapping; validate; load; return JSON `{file, type, rows_loaded, rows_quarantined, mapping_source}`.
- `main.py`: serve the agent over A2A (or `/run` fallback). `Dockerfile`. Deploy.

**Done when** all 4 demo files load correctly via the deployed service (row counts match the files), the CA file's title row and "2024 Q3" dates are handled, and running the same file twice doesn't duplicate rows (delete-then-insert by run_id + file).

**Prompt**
> Read CLAUDE.md. Do Phase 2 from PLAN.md. Build shared/ and the data-steward service. The LLM only proposes header mappings; parsing, validation and loading are plain Python with pytest tests. Deploy to Cloud Run, then load all four files in data/demo/ through the deployed service and show me the row counts per table.

---

## Phase 3 — Forecaster (≈2.5 h) → GATE

**Goal:** `forecast` rows for every drug × state, 4 quarters ahead, with P10/P50/P90 and a backtest error.

**Build**
- `tools.py`:
  - `run_forecast(run_id)` → one `AI.FORECAST` call over `demand` for that run_id, `id_cols` = state + drug, `horizon => 4`, `confidence_level => 0.8` (lower/upper bound = P10/P90); writes `forecast`.
  - `run_backtest(run_id)` → same call on data with the last 4 quarters held out; WAPE per series; writes `backtest_wape`.
  - `forecast_summary(run_id)` → counts, median WAPE, top 5 rising drugs.
- `agent.py` calls the tools in order and returns JSON. Deploy.

**Done when** `forecast` has 30 × 3 × 4 rows for the run, every P10 ≤ P50 ≤ P90, backtest WAPE is computed for all series, and the median WAPE is reported. Record the number; we'll show it honestly in the demo.

**Prompt**
> Read CLAUDE.md. Do Phase 3 from PLAN.md. Use the AI.FORECAST signature confirmed in Phase 0. Compute the backtest in SQL or Python, not by the LLM. Deploy, run it on the run_id from Phase 2, and show me row counts, the median WAPE and 3 sample series (history + forecast band).

---

## Phase 4 — Stock Planner + Transport (≈2 h)

**Goal:** `plan` and `transport_options` rows for the run.

**Build**
- `services/stock_planner/policy.py`: the formulas in CLAUDE.md as pure functions with pytest tests (including zero demand, very high variance, on_hand above the max).
- `services/stock_planner/tools.py`: `compute_plan(run_id)` joins `forecast` + `stock`, writes `plan`.
- `services/transport/shipping.py`: transport formulas as pure functions with tests.
- `services/transport/tools.py`: `compute_transport(run_id)` for rows where `order_now` is true; writes `transport_options`.
- Each agent returns a JSON summary. Deploy both.

**Done when** the tests pass; `plan` has 90 rows; `transport_options` has a row for every `order_now` drug; at least one case recommends express (if the data gives none, report it rather than forcing one); hand-check 2 rows against a spreadsheet calculation.

**Prompt**
> Read CLAUDE.md. Do Phase 4 from PLAN.md. All maths lives in pure functions with pytest tests; the agents only call tools and summarize. Deploy both services, run them on the current run_id, and show me 5 plan rows and all transport rows, plus a hand-check of 2 rows.

---

## Phase 5 — Orchestrator + summary sheet (≈2 h) → GATE

**Goal:** one call runs the whole pipeline and returns a .xlsx.

**Build**
- `services/orchestrator/agent.py`: a SequentialAgent of the four remote agents (steward → forecaster → planner → transport), wrapped as a tool for a root LlmAgent (MODEL_PRO). The root agent handles "build the plan" and questions about the results (read-only BigQuery tools: top risks, a drug's forecast, transport choices).
- `tools.py` → `build_summary_xlsx(run_id)` with openpyxl:
  - **Tab "Stock plan":** one row per drug × state: product, state | stock on hand (SIMULATED), avg monthly use | next quarter P50, P10–P90, backtest WAPE | safety stock, reorder point, order now, order qty, stockout date | current min/max (SIMULATED) | standard days and cost, express days and cost, recommended, extra cost. **Last line:** "Transport: N by express, M by standard; extra cost of express $X (benchmark: US national freight averages)."
  - **Tab "Forecast detail":** quarter by quarter, P10/P50/P90.
  - **Tab "Sources and assumptions":** CMS SDUD, CFS 2022, BTS ton-mile table, carrier service standards; simulated-stock note; service level; formulas. No calibration dataset.
  - Freeze the header, number formats, a light fill on SIMULATED columns. Upload to `output/{run_id}/summary.xlsx` and return a signed URL.
- `api.py` (FastAPI): `POST /runs` (files already in GCS) → run_id; `GET /runs/{id}` status; `POST /chat`; `GET /runs/{id}/summary` → signed URL.

**Done when** `POST /runs` on the 4 demo files produces the .xlsx in under 5 minutes, the file opens cleanly in Excel, the last line is the transport summary, and chat answers "which drugs in NJ need express shipping and why?" using only tool results.

**Prompt**
> Read CLAUDE.md. Do Phase 5 from PLAN.md. Wire the orchestrator to the four deployed agents, build the summary .xlsx exactly as specified, expose the REST API, deploy, and run one full pipeline on the demo files. Show me the timing per step, a screenshot-equivalent dump of the first 5 rows and the last line of the Stock plan tab, and one chat answer.

---

## Phase 6 — UI + full deploy (≈2.5 h)

**Goal:** a browser demo: upload → watch progress → chat → download.

**Build**
- `services/ui/app.py` (Streamlit): multi-file uploader (.xlsx) → GCS `raw/{run_id}/` → `POST /runs`; progress per step from `GET /runs/{id}`; chat box → `POST /chat`; download button for the summary. Show a "SIMULATED stock levels" note. Calls the orchestrator with an ID token from its service account.
- `infra/deploy.sh`: copy `shared/` into each service, deploy all 6 services in order, print URLs.

**Done when** a fresh browser session can do the full flow on the deployed URL, and `deploy.sh` redeploys everything from a clean checkout.

**Prompt**
> Read CLAUDE.md. Do Phase 6 from PLAN.md. Build the Streamlit UI against the orchestrator REST API (no business logic in the UI), write infra/deploy.sh, redeploy everything, and walk through the full flow once on the deployed URL.

---

## Phase 7 — Demo prep (≈2.5 h)

**Build**
- Run the full flow 3 times; fix anything flaky (timeouts, retries on BigQuery jobs, cold starts — set `min-instances=1` on orchestrator and agents for demo day).
- `README.md`: architecture, how to deploy, how to run, data sources and caveats.
- `DEMO.md`: a 5-minute script — upload 3 differently formatted state files + stock sheet; show the Data Steward handling the CA title row; show forecasts and backtest error; open the .xlsx; read the transport last line; ask one chat question.
- A backup: a pre-generated summary.xlsx and a screen recording, in case of network trouble.

**Done when** 3 consecutive clean runs, each under 5 minutes; README and DEMO.md reviewed.

**Prompt**
> Read CLAUDE.md. Do Phase 7 from PLAN.md. Run the deployed pipeline three times end to end, fix any flakiness, set min-instances for demo day, and write README.md and DEMO.md. Report timings for all three runs.

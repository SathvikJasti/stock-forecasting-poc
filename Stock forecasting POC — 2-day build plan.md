# Stock forecasting POC — 2-day build plan

Nov 24, 2026 · @Sathvik

## Summary

In 2 days we build one working path: **upload → orchestrator → agents → forecast run → stock plan → summary sheet (.xlsx)**, with a transport recommendation as the last part of the sheet. It runs on real US public data, with simulated stock levels, so every number in the demo can be checked.

**Decisions made**

| Topic | Decision |
| --- | --- |
| Scope | Upload page + chat, orchestrator, 5 agents, .xlsx summary sheet. No approvals, versioning UI, memory or prod project. |
| Transport meaning | Option A: inbound replenishment. For each product to reorder: standard vs express shipping, days and cost, and a recommendation based on forecast demand. |
| Hosting | Every agent is its own Cloud Run service. The orchestrator calls them over A2A (agent-to-agent protocol). |
| Core stack | ADK agents, Gemini on Agent Platform, BigQuery with TimesFM (AI.FORECAST), Cloud Storage, Cloud Run. |
| Stock and demand data | Real CMS Medicaid demand for NY, NJ and CA (quarterly, public domain). Stock levels simulated from real hospital ratios and labelled as such. |
| Transport data | US only: Commodity Flow Survey 2022 (pharma shipments), BTS freight cost per ton-mile, carrier published service days. |
| UI | Simple upload page + chat. It will be replaced by our existing UI if the manager approves, so the orchestrator exposes a plain API. |
| Deadline | 2 days (Nov 26). |

## Architecture

The UI sends uploads to Cloud Storage and questions to the orchestrator. The orchestrator calls the four agents in order over A2A and writes the summary sheet back to Cloud Storage.

&#91;embedded content: POC architecture · 6 Cloud Run services\]

Every agent reads and writes BigQuery through its own tools. The Data Steward also reads the raw files from Cloud Storage. Because the UI talks to the orchestrator through a plain API, our existing UI can replace it later without changing any agent.

## Data

Everything the client sees is US data. Demand is real CMS Medicaid data for **New York, New Jersey and California**, and transport uses real US freight statistics. Stock levels are **simulated**, because no US company publishes warehouse stock. They are shaped on real hospital stock patterns and labelled "simulated" everywhere they appear.

| Data | Source | Real or simulated | What we use it for |
| --- | --- | --- | --- |
| Demand | [CMS Medicaid State Drug Utilization Data](https://www.medicaid.gov/medicaid/prescription-drugs/state-drug-utilization-data/index.html): units reimbursed and prescriptions per drug (NDC) per state per quarter | Real, public domain | Forecasting input: about 30 drugs × NY, NJ, CA, quarterly 2015–2025 (about 40 points per series) |
| Stock levels | Generated per drug × state, calibrated on a public hospital's real ratios: stock-to-use cover, lead-time spread, min/max as multiples of use | Simulated, fixed random seed so it's repeatable | Current stock on hand, supplier lead time, current min/max |
| Shipment profile | [BTS / Census Commodity Flow Survey 2022, public microdata](https://www.bts.gov/topics/commodity-flow-survey): pharmaceutical shipments (commodity code SCTG 21) with mode, weight, value, distance, temperature-controlled flag | Real, US | Typical pharma shipment distance by mode, and value per kg, which turns units into weight |
| Freight cost | [BTS average freight revenue per ton-mile](https://www.bts.gov/content/average-freight-revenue-ton-mile), by mode (air, truck, rail), published as Excel | Real, US national averages | Cost of standard (truck) vs express (air) |
| Delivery days | Carrier published service standards: ground days by distance zone, next-day and 2-day air | Real published standards, not measured transit times | Days for standard vs express |

**Files the demo uploads** (built on day 1 morning, so they look like files different people would send):

| File | Contents | Note |
| --- | --- | --- |
| `demand_NY.xlsx`, `demand_NJ.xlsx`, `demand_CA.xlsx` | Real SDUD rows for the 30 drugs | Each formatted a little differently (header names, column order) to test the Data Steward |
| `stock_levels.xlsx` | Stock on hand, supplier lead time, current min/max per drug × state | Every sheet titled "SIMULATED" |

**How the drugs are picked.** Choose about 30 high-volume drugs that appear in all three states in every quarter. CMS hides small counts for privacy, so drugs with hidden quarters are skipped. Group NDCs by drug name, so package changes over the years don't break a series.

**How the stock columns are simulated.** For each drug × state: average monthly use comes from the real SDUD data. Stock on hand = monthly use × a months-of-cover drawn from the hospital's real distribution. Lead time is drawn from the hospital's lead-time spread. Current min/max = the hospital's typical multiples of use. The hospital data is used only to set these ratios; it is never uploaded or shown.

**Download (first hour of day 1).** The SDUD yearly CSVs are large. Put them in Cloud Storage and load them into BigQuery, then filter there to NY, NJ and CA and the chosen drugs, rather than opening them in Excel. The CFS microdata file and the BTS Excel table are small. Our build sandbox can't reach these sites, so a team member downloads the files.

## Services

Six Cloud Run services, one per agent plus the UI. Each agent is an ADK agent exposed over A2A, and the orchestrator calls the other four as remote agents. Each service gets its own service account, and calls between services use Cloud Run IAM.

| Cloud Run service | Job | Tools it calls | Model | Reads / writes |
| --- | --- | --- | --- | --- |
| `ui` | Upload page + chat. Thin, and replaceable by our existing UI. | Orchestrator REST API | none | Uploads to Cloud Storage `raw/` |
| `orchestrator` | Takes the upload or question, runs the steps in order, answers in chat, returns the .xlsx link | Remote agents over A2A; `build_summary_xlsx` | Gemini Pro tier | Cloud Storage `output/` |
| `data-steward` | Reads each Excel file, maps differently formatted headers to our schema, checks rows, loads clean data | `read_excel`, `propose_mapping`, `validate_rows`, `load_to_bigquery` | Gemini 3.6 Flash | Cloud Storage `raw/` → BigQuery `consumption`, `stock`, `lead_time`, `client_params` |
| `forecaster` | Runs TimesFM per product, next 4 quarters, with a low–high range | `ai_forecast` (BigQuery AI.FORECAST), `backtest` (last 4 quarters held out) | Gemini 3.6 Flash | BigQuery `consumption` → `forecast` |
| `stock-planner` | Works out safety stock, reorder point, order quantity and stockout date | `compute_policy` (plain Python, no LLM maths) | Gemini 3.6 Flash | `forecast`, `stock`, `lead_time` → `plan` |
| `transport` | For each product to reorder: standard vs express days and cost, and a recommendation | `shipping_options`, `recommend_mode` (plain Python) | Gemini 3.6 Flash | `plan`, `transport_benchmarks` → `transport_options` |

**Shared pieces:** one Cloud Storage bucket (`raw/`, `output/`), one BigQuery dataset, one Artifact Registry repo, and Secret Manager if needed. Deploy each service with `gcloud run deploy --source`.

**Transport benchmark table.** Built once in a notebook on day 1, not at run time. For truck and air it holds: the median distance of pharma shipments (CFS 2022), cost per ton-mile (BTS), and transit days by distance band (carrier service standards). It also holds pharma value per kg from CFS, used to turn units into weight.

**Fallback if A2A is slow to wire up:** the orchestrator calls each agent service with plain authenticated HTTP from a function tool. Each agent still runs in its own container, so the requirement holds.

## Transport logic and the summary sheet

Transport answers one question for each product that needs reordering: will standard shipping arrive before we run out? If not, express is recommended, with its extra cost.

### Transport rule

1. **When we run out:** stock on hand ÷ forecast daily use. We use the high (P90) forecast, so the date is cautious.
2. **Shipment weight:** order quantity × unit price (from SDUD dollars ÷ units) ÷ pharma value per kg (CFS). This gives tons without making up pack weights.
3. **Standard option (truck):** cost = tons × median pharma truck distance × BTS truck cost per ton-mile. Arrival = supplier lead time + ground days for that distance.
4. **Express option (air):** cost = tons × distance × BTS air cost per ton-mile. Arrival = supplier lead time + 1–2 days.
5. **Recommendation:** standard if it arrives before the stockout date, otherwise express. Show the extra cost of express.

Every transport cell is labelled "benchmark: US national freight averages (BTS, CFS 2022)". These are averages across shippers, not quotes, and they don't include a cold-chain premium. The client's own carrier rate card drops into the same table later.

### Summary sheet (.xlsx)

**Tab 1: Stock plan.** One row per product. Transport sits in the last columns, and the last line of the sheet is the transport summary.

| Column group | Columns |
| --- | --- |
| Product | Code, name |
| Today | Stock on hand, average monthly use (last 4 quarters), state |
| Forecast | Next quarter likely (P50), low–high range (P10–P90), model backtest error |
| Stock plan | Safety stock, reorder point, order now (yes/no), order quantity, stockout date if no order |
| Check | Current min/max (simulated), for comparison |
| Transport (last columns) | Standard days and cost, express days and cost, recommended method, extra cost of express |
| **Last line** | "Transport: N products by express, M by standard; extra cost of express $X." |

**Tab 2: Forecast detail.** Quarter by quarter, P10 / P50 / P90 per drug and state.

**Tab 3: Sources and assumptions.** US dataset names, licences and credits only (the hospital calibration source stays internal and is not listed), run time, and every assumption (simulated stock columns, value per kg, service level, freight benchmark caveat).

## Two-day schedule

The one hard rule: a full run must work end to end by noon on day 2, even if rough. The afternoon is for the UI, fixes and rehearsal.

&#91;embedded content: 2-day schedule · 4 half-days, 2 gates\]

If a gate slips, cut polish, not the flow. The upload page can be ADK's built-in web UI if needed.

**Suggested split for three people** (adjust to your team):

- **Person 1, platform and data:** GCP setup, downloads, BigQuery tables, the SCMS benchmark notebook, then deploys.
- **Person 2, agents:** Data Steward, Forecaster, Stock Planner, Transport, then the orchestrator's A2A wiring.
- **Person 3, output and UI:** the .xlsx builder, the upload page and chat, end-to-end tests, the demo script.

**Done means:** someone uploads the NY, NJ and CA demand files and the stock sheet on the page, asks "build the stock plan" in chat, and downloads a summary sheet with a stock plan for about 30 drugs in each of the 3 states, ending with the transport line. All of this happens in under 5 minutes.

## Assumptions, risks and what we won't claim

**What we will not claim in the demo**

| Risk | Mitigation |
| --- | --- |
| A2A between Cloud Run services takes longer than expected | Check the ADK version's A2A support in the first hour. Fall back to authenticated HTTP calls; each agent still has its own container. |
| SDUD files are large, and CMS hides small counts | Load into BigQuery from Cloud Storage and filter there. Keep only drugs with no hidden quarters in all three states. |
| Quarterly data: about 40 points per series | Forecast 4 quarters ahead, not more, and show the backtest error honestly. |
| Simulated stock looks made up | Calibrate it on real hospital ratios, fix the random seed, and label it "simulated" in every file and sheet. |
| Gemini or AI.FORECAST isn't enabled in our project or region | Enable the APIs and run one test call in the first hour. |
| 2 days is tight | Gates at end of day 1 and noon on day 2; cut UI polish first. |

**What we will not claim in the demo**

- Demand is real Medicaid prescription data for NY, NJ and CA, not the client's sales. Stock levels are simulated.
- Transport costs and days are US national averages and published service standards, not carrier quotes.
- Quarterly data means quarterly planning. Weekly forecasting needs the client's weekly data.
- No regulated (GxP) use, no production hardening, no approvals in this POC.

## Sources

- [State Drug Utilization Data (CMS, Medicaid.gov)](https://www.medicaid.gov/medicaid/prescription-drugs/state-drug-utilization-data/index.html) and the [FAQ on dataset views](https://www.medicaid.gov/medicaid/prescription-drugs/state-drug-utilization-data/state-drug-utilization-data-faq/index.html)
- [State Drug Utilization Data 2025 on data.gov](https://catalog.data.gov/dataset/state-drug-utilization-data-2025): public domain
- [Commodity Flow Survey (BTS)](https://www.bts.gov/topics/commodity-flow-survey) and the [CFS FAQ on public-use fields](https://www.bts.gov/cfs/faqs)
- [Average Freight Revenue per Ton-Mile (BTS)](https://www.bts.gov/content/average-freight-revenue-ton-mile)
- [Introducing TimesFM 3.0 with multivariate forecasting in BigQuery (Google Cloud blog, Oct 2026)](https://cloud.google.com/blog/products/data-analytics/bigquery-timesfm-3-0-with-multivariate-time-series-forecasting)
- Calibration only, not shown to the client: [public oncology hospital inventory dataset (Zenodo 18851842, CC BY 4.0)](https://zenodo.org/records/18851842)

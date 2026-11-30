# Demo script (about 5 minutes)

**Before the call (10 min ahead):** `gcloud auth login`, warm services (min-instances in README), start the proxy
`gcloud run services proxy stockpoc-ui --region us-central1 --project qi-ai-sbx --port 8080`, open http://localhost:8080.
Do one dry run with the same files. Backup: `demo_backup/summary.xlsx` (pre-generated) and a screen recording.

Files: `data/demo/demand_NY.xlsx`, `demand_NJ.xlsx`, `demand_CA.xlsx`, `stock_levels.xlsx`.

## 1. Setup (30 s)
"Real US Medicaid drug utilization data for New York, New Jersey and California, 30 drugs. Stock levels are
simulated and labelled as such. Four agents, each its own Cloud Run service, coordinated by an orchestrator."

## 2. Upload (30 s)
Pick the **Stock Planning Agent**, attach all four files, send. The three state files have different layouts.

## 3. Data Steward (45 s)
While the progress shows "load": the CA file has title rows above the header and different column names. The
Data Steward finds the header row, the LLM only proposes the column mapping, and code checks it against the
real headers and validates every row. Expected: 3,960 demand rows, 90 stock rows.

## 4. Forecast (45 s)
BigQuery `AI.FORECAST` (TimesFM) per drug and state, next 4 quarters with P10/P50/P90. Backtest on the last 4
quarters: median error about 9% WAPE. No LLM arithmetic anywhere.

## 5. Plan and transport (30 s)
Safety stock, reorder point, order quantity and stockout date from plain tested Python. 6 of 90 drug-state pairs
need ordering now.

## 6. Open the workbook (60 s)
Download. Tab "Stock plan": reorders first, soonest stockout first, SIMULATED columns shaded. Read the last
line: "Transport: 4 by express, 2 by standard; extra cost of express $29,599 (benchmark: US national freight
averages)." Say: benchmarks, not quotes. Tabs 2 and 3: forecast detail, sources and assumptions.

## 7. Chat (45 s)
Ask: "Which drugs in NJ need express shipping and why?" Expect OMEPRAZOLE: 15 days to stockout, 19 days lead
time, standard 22 days (7 late), express 21 days (6 late). Numbers come from tool results, not the model.

## Likely questions
- *Why is express still late?* Lead time alone exceeds the days to stockout; transport cannot fix that, the
  order should have been placed earlier.
- *Is stock real?* No, simulated; the pipeline reads a client stock sheet in the same format.
- *Are costs quotes?* No, BTS/CFS 2022 national averages.
- *Will it scale?* Each agent scales independently on Cloud Run; data stays in BigQuery.
- *Wrong or new file layout?* Unmapped or low-confidence layouts stop with "needs review" and load nothing.

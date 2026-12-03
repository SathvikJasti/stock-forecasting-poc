# Stakeholder demo script (8-10 minutes)

Message: upload any file, get a forecast, a stock plan and a transport recommendation in about a minute, and
see exactly where AI is (and is not) used.

## Setup checklist (do 15 minutes before)
- [ ] Stack up. Local: `python infra/local_agents.py --orchestrator`, then `cd services/ui && streamlit run app.py --server.port 8501`
      (PYTHONPATH = repo root). Cloud: warm all six services (`--min-instances 1`, see README) and open
      `gcloud run services proxy stockpoc-ui --region us-central1 --project qi-ai-sbx --port 8080`.
- [ ] Warm the forecast cache: run the first four files once in a throwaway workspace (the cache is shared, so the
      demo workspace then forecasts from cache in about 8 s instead of about 30 s).
- [ ] Start the demo in a NEW workspace (new chat). Keep `ws-20261203-163824-dcb3` open in another tab as the fallback.
- [ ] Files ready in a folder: `data/demo/demand_NY.xlsx`, `demand_NJ.xlsx`, `demand_CA.xlsx`, `stock_levels.xlsx`,
      `data/demo/stock_levels_update.xlsx`, `data/demo/formats/demand_NJ.pdf`, `data/demo/formats/demand_regional.json`.
- [ ] Browser zoomed so the step timeline and the LLM-calls counter are visible.

## Steps

**1. Upload the four base files (about 1.5 min).** Pick the Stock Planning Agent, attach `demand_NY.xlsx`,
`demand_NJ.xlsx`, `demand_CA.xlsx`, `stock_levels.xlsx`.
- Say: "Real US Medicaid prescription demand for three states, 30 drugs, ten years. Stock levels are simulated and
  labelled so."
- Point at the live step timeline (ingest, assemble, forecast, plan, transport, summary) and the LLM-calls counter:
  0. "The pipeline runs as plain tool calls. No AI tokens spent; the AI only appears where it adds value."
- Say: forecasts come from BigQuery's TimesFM model, and the stock and transport numbers from tested Python, never
  from a language model.

**2. Read version 1 (1 min).** Open the summary, show the Data quality tab (rows loaded / quarantined with reasons)
and the last lines of Stock plan: standard vs express per drug that needs reordering. Download the workbook.

**3. Change the data: stock update (1 min).** Attach `stock_levels_update.xlsx`.
- Version 2 builds in about 50 s. What changed: "3 new drugs to reorder, 3 earlier stock-outs".
- Say: "Every change is a version, with a plain-language what-changed. Forecasts did not re-run: the forecast cache
  recognised that demand was unchanged (90 of 90 cache hits)."

**4. Remove a file (45 s).** Remove `demand_CA.xlsx` from the file table. Version 3: "30 series removed".
- Say: "Undo-style: add or remove any file and the plan follows." (Re-add it afterwards if you want CA back.)

**5. Dashboard and what-if (2 min).** Open the Dashboard tab. Walk the tiles: series, order now, possible
stock-outs within 30 days, express vs standard, extra express cost, median backtest WAPE (about 9%).
- What-if: demand +20%, Apply. Show the delta: more reorders, more express shipments, higher order value, and the
  changed-rows list (decision / quantity / date). Say: "About 4 seconds, no writes, no AI. It reuses the same
  planner code, and with defaults it reproduces the stored plan exactly."

**6. Ask about this chart (1 min).** On the stock-out timeline or forecast fan chart click Ask. Example: "Which
states are most exposed and why?"
- Say: "The assistant explains the numbers on the chart; it does not compute new ones."

**7. Any format (1.5 min).** Upload `formats/demand_NJ.pdf`.
- Say: "Same data as a PDF table (text PDFs; scans are not supported)." The Files table shows format `pdf` and the
  quality report; the NJ demand is identical to the Excel's, and the LLM-calls counter stays 0 because the layout is
  already known: layouts are recognised by their headers, whatever the file type.
- Now upload `formats/demand_regional.json` (different field names: region, product, period, qty). Say: "A layout
  we have never seen." The counter shows LLM calls: 1. "The AI proposed a header mapping, our code checked it
  against the real headers, and it is now learned. Upload it again and the counter is 0."

## Differentiators to name
Live step timeline; AI only where needed with a visible LLM-calls counter; forecast cache (seconds, not minutes);
versioned summaries with what-changed; what-if without AI; ask-about-chart; six file formats.

## Honest caveats (say them before you are asked)
- Stock on hand, lead times, min and max are SIMULATED. Demand is real (CMS SDUD).
- Transport costs are benchmarks: US national freight averages (BTS, CFS 2022), not quotes. Ground transit days
  are an assumption (about 3 days for the shared 679-mile lane); express is 2 days.
- Stock-out dates use the high-demand case (P90 forecast) and start from 2026-01-01, the day after the last actuals.
- Drug names are truncated to 10 characters by the source. Backtest accuracy varies by drug (median WAPE about 9%,
  a few drugs are poor).
- Not in this POC: approvals, memory, authentication beyond Cloud Run IAM, GxP.

## If something fails
- A step stalls or an upload errors: do not debug live. Switch to the pre-built workspace `ws-20261203-163824-dcb3`
  (open it from the left rail). It has versions v1 to v8, the dashboard, what-if and chat history ready: continue
  from step 5.
- Stack down: the downloaded `summary.xlsx` from the setup run and the screenshots of the dashboard are the last resort.
- A chat answer is slow (up to about 20 s): say so and carry on talking over the dashboard.

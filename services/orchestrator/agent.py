"""Root orchestrator agent (MODEL_PRO). It can start the pipeline and answer questions about a run, using read-only tools.
It never calculates: every figure it states must come from a tool result."""
from google.adk.agents import LlmAgent

from shared.adk_model import make_model

import queries
import service


def build_plan(run_id: str) -> dict:
    """Start the full pipeline (load, forecast, plan, transport, summary workbook) for the files uploaded under raw/<run_id>/.
    Returns immediately; progress is available from get_run_status."""
    try:
        r = service.start_run(run_id=run_id)
        return {"run_id": r["run_id"], "status": "started", "files": r["files"]}
    except ValueError as e:
        return {"run_id": run_id, "status": "not_started", "message": str(e)}


def get_run_status(run_id: str) -> dict:
    """Status of a run and of each of its steps, with timings."""
    r = service.store().get(run_id)
    return r or {"run_id": run_id, "status": "unknown_run"}


def top_risks(run_id: str, state: str = "", limit: int = 10) -> dict:
    """Drugs that need reordering now, soonest stockout first. state is optional: NY, NJ or CA."""
    return queries.top_risks(run_id, state, limit)


def drug_forecast(run_id: str, drug: str, state: str = "") -> dict:
    """Next-4-quarter forecast (P10/P50/P90), backtest error and stock plan for a drug (name or name prefix); state optional."""
    return queries.drug_forecast(run_id, drug, state)


def transport_choices(run_id: str, state: str = "", recommended: str = "") -> dict:
    """Standard vs express options with days, benchmark cost, days until stockout and the recommendation.
    Filters: state (NY, NJ, CA), recommended ('express' or 'standard')."""
    return queries.transport_choices(run_id, state, recommended)


def run_overview(run_id: str) -> dict:
    """Counts for a run: series, drugs to reorder, express/standard split, median backtest error."""
    return queries.run_overview(run_id)


INSTRUCTION = """You are the stock planning assistant for a US pharmacy demand and stock demo.
Every message starts with [Current run_id: ...]; use that run_id in every tool call.
Rules:
- Use tools for every fact and number. Never calculate, estimate or invent numbers; quote tool results.
- If asked to build or start the plan, call build_plan, then tell the user it is running (get_run_status shows progress).
- Demand data is real: CMS Medicaid State Drug Utilization Data for NY, NJ and CA. Stock levels, lead times, min and max are
  SIMULATED: say so whenever you discuss stock.
- Transport costs are benchmarks (US national freight averages, BTS and CFS 2022), not quotes. Say so when you give costs.
- When asked why a drug needs express, use transport_choices: explain with lead_time_days, days_until_stockout, the standard and
  express arrival days, and standard_late_by_days / express_late_by_days (already computed: quote them, never subtract yourself);
  express_still_late true means even express arrives after the stock-out.
- Product names are shortened to 10 characters by the data source; use them as given.
- Never mention tool or field names (like express_still_late) to the user; say it in plain words.
- Be concise. If a tool returns nothing, say so."""

root_agent = LlmAgent(
    name="orchestrator",
    model=make_model("MODEL_PRO"),
    description="Builds the stock plan for uploaded demand and stock files and answers questions about the results.",
    instruction=INSTRUCTION,
    tools=[build_plan, get_run_status, top_risks, drug_forecast, transport_choices, run_overview],
)

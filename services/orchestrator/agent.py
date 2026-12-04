"""Root orchestrator agent (MODEL_PRO). It can start the pipeline and answer questions about a run, using read-only tools.
It never calculates: every figure it states must come from a tool result."""
from google.adk.agents import LlmAgent

from shared.adk_model import make_model
from shared.config import prompt, service_cfg

import queries
import service
from chat_scope import build_denied, run_denied, workspace_denied


def build_plan(run_id: str) -> dict:
    """Start the full pipeline (load, forecast, plan, transport, summary workbook) for the files uploaded under raw/<run_id>/.
    Returns immediately; progress is available from get_run_status."""
    if (denied := build_denied(run_id)):
        return denied
    try:
        r = service.start_run(run_id=run_id)
        return {"run_id": r["run_id"], "status": "started", "files": r["files"]}
    except ValueError as e:
        return {"run_id": run_id, "status": "not_started", "message": str(e)}


def get_run_status(run_id: str) -> dict:
    """Status of a run and of each of its steps, with timings."""
    if (denied := run_denied(run_id)):
        return denied
    r = service.store().get(run_id)
    return r or {"run_id": run_id, "status": "unknown_run"}


def top_risks(run_id: str, state: str = "", limit: int = 10) -> dict:
    """Drugs that need reordering now, soonest stockout first. state is optional: NY, NJ or CA."""
    if (denied := run_denied(run_id)):
        return denied
    return queries.top_risks(run_id, state, max(1, min(int(limit or 10), 50)))   # LLM-supplied: capped


def drug_forecast(run_id: str, drug: str, state: str = "") -> dict:
    """Next-4-quarter forecast (P10/P50/P90), backtest error and stock plan for a drug (name or name prefix); state optional."""
    if (denied := run_denied(run_id)):
        return denied
    return queries.drug_forecast(run_id, drug, state)


def transport_choices(run_id: str, state: str = "", recommended: str = "") -> dict:
    """Standard vs express options with days, benchmark cost, days until stockout and the recommendation.
    Filters: state (NY, NJ, CA), recommended ('express' or 'standard')."""
    if (denied := run_denied(run_id)):
        return denied
    return queries.transport_choices(run_id, state, recommended)


def run_overview(run_id: str) -> dict:
    """Counts for a run: series, drugs to reorder, express/standard split, median backtest error."""
    if (denied := run_denied(run_id)):
        return denied
    return queries.run_overview(run_id)


def version_changes(workspace_id: str) -> dict:
    """What changed in the workspace's latest completed version compared with the previous completed version: headline,
    counts per change type and the changes themselves (severity, state, drug, before/after, text). Also lists the
    versions (number, status, trigger such as 'added x.xlsx')."""
    if (denied := workspace_denied(workspace_id)):
        return denied
    return queries.version_changes(service.ws_store(), workspace_id)


_svc = service_cfg("orchestrator")

root_agent = LlmAgent(
    name="orchestrator",
    model=make_model(service="orchestrator"),
    description=_svc["description"],
    instruction=prompt("orchestrator"),
    tools=[build_plan, get_run_status, top_risks, drug_forecast, transport_choices, run_overview, version_changes],
)

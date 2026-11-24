"""The pipeline: steward -> forecaster -> stock planner -> transport -> summary workbook.

Each agent step is an A2A call to a separate service (same RemoteA2aAgent class an ADK SequentialAgent would use). The steps
are sequenced here, in code, so every step has its own status and timing in `runs` (GET /runs/{id}); a SequentialAgent
would hide that. Data moves through BigQuery keyed by run_id; the agents only return short JSON summaries.
"""
import time
from typing import Awaitable, Callable

STEPS = [
    ("load", "data-steward", "Load and validate files"),
    ("forecast", "forecaster", "Forecast demand and backtest"),
    ("plan", "stock-planner", "Compute stock plan"),
    ("transport", "transport", "Compare standard vs express"),
    ("summary", None, "Build summary workbook"),
]


def step_message(step: str, run_id: str, files: list[str]) -> str:
    if step == "load":
        return f"run_id={run_id}. Process these files: " + ", ".join(files)
    return f"run_id={run_id}"


def step_ok(step: str, result: dict) -> tuple[bool, str]:
    """Did the agent's JSON summary report success? Returns (ok, message)."""
    if step == "load":
        bad = [f for f in result.get("files", []) if f.get("status") != "loaded"]
        return (not bad and result.get("status") == "ok",
                "; ".join(f"{f['file']}: {f.get('message') or f.get('status')}" for f in bad))
    return result.get("status") == "ok", result.get("message", "")


def brief(step: str, r: dict) -> dict:
    """Small per-step summary kept in the run record (no data)."""
    if step == "load":
        return {"files": [{k: f.get(k) for k in ("file", "type", "rows_loaded", "rows_quarantined", "mapping_source")}
                          for f in r.get("files", [])]}
    keys = {"forecast": ("forecast_rows", "series", "median_wape", "order_violations", "quantile_adjusted_rows"),
            "plan": ("plan_rows", "order_now", "as_of"),
            "transport": ("options", "express", "standard", "express_still_late", "extra_cost_of_express_usd")}[step]
    return {k: r.get(k) for k in keys}


class Pipeline:
    def __init__(self, store, call_agent: Callable[[str, str], Awaitable[dict]],
                 build_summary: Callable[[str], str], clock: Callable[[], float] = time.monotonic):
        self.store, self.call_agent, self.build_summary, self.clock = store, call_agent, build_summary, clock

    async def run(self, run_id: str, files: list[str]) -> dict:
        import asyncio

        steps = [{"step": s, "label": label, "agent": agent, "status": "pending", "seconds": None} for s, agent, label in STEPS]
        self.store.update(run_id, steps=steps)
        for i, (s, agent, _) in enumerate(STEPS):
            steps[i]["status"] = "running"
            self.store.update(run_id, steps=steps)
            t0 = self.clock()
            try:
                if agent:
                    result = await self.call_agent(agent, step_message(s, run_id, files))
                    ok, msg = step_ok(s, result)
                    steps[i]["result"] = brief(s, result)
                else:
                    uri = await asyncio.to_thread(self.build_summary, run_id)
                    ok, msg = True, ""
                    self.store.update(run_id, output_uri=uri)
            except Exception as e:  # noqa: BLE001 - recorded on the run, never raised to the caller
                ok, msg = False, f"{type(e).__name__}: {e}"
            steps[i]["seconds"] = round(self.clock() - t0, 1)
            steps[i]["status"] = "done" if ok else "failed"
            if not ok:
                steps[i]["message"] = msg
                self.store.update(run_id, status="failed", steps=steps)
                return self.store.get(run_id)
            self.store.update(run_id, steps=steps)
        self.store.update(run_id, status="completed", steps=steps)
        return self.store.get(run_id)

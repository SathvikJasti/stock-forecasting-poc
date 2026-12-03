"""What-if: recompute a finished version's plan and transport with other parameters. No writes, no LLM.

    run_whatif(ws_store, workspace_id, version, {"service_level": 0.99, "demand_scale": 1.2})

1. version (default: the newest completed one) -> run_id
2. stock-planner `simulate_plan` then transport `simulate_transport` over MCP (the same tested maths as the pipeline)
3. baseline = the stored plan + transport rows of the run (queries.plan_rows, the dashboard's row shape)
4. scenario rows = baseline rows with the plan/transport columns (and the overridden inputs) replaced, so ONE function,
   dashboard.compute_kpis, computes the KPIs of both; delta = scenario - baseline per numeric KPI
5. changed = rows whose order_now, order_qty (beyond whatif.qty_tolerance), stockout_date or recommended differ

Errors: LookupError (unknown workspace / version, no completed version) and ValueError (bad parameter) are the caller's
fault (404 / 400); anything else, e.g. mcp_client.ToolError, is a server error.
"""
from __future__ import annotations

import inspect
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import Any, Callable

import anyio

from shared.config import settings

PARAMS = ("service_level", "review_days", "lead_time_delta_days", "demand_scale")
PLAN_COLS = ("avg_monthly_use", "safety_stock", "reorder_point", "order_now", "order_qty", "stockout_date")
TRANSPORT_COLS = ("tons", "std_days", "std_cost_usd", "exp_days", "exp_cost_usd", "recommended", "extra_cost_usd",
                  "days_until_stockout", "express_still_late")
COMPARE = ("order_now", "order_qty", "stockout_date", "recommended")


# ----------------------------------------------------------------------------- pure helpers

def _date(v) -> date | None:
    if v is None or v == "":
        return None
    return v if isinstance(v, date) else date.fromisoformat(str(v)[:10])


def _iso(v):
    return v.isoformat() if hasattr(v, "isoformat") else v


def effective_params(params: dict | None, cfg: dict) -> dict:
    """Validated what-if parameters with the configured defaults filled in (same rules as stock-planner whatif_params)."""
    params = {k: v for k, v in (params or {}).items() if v is not None}
    unknown = set(params) - set(PARAMS)
    if unknown:
        raise ValueError(f"unknown what-if parameter(s): {sorted(unknown)}; allowed: {list(PARAMS)}")
    w, p = cfg["whatif"], cfg["planner"]
    try:
        out = {"service_level": float(params.get("service_level", p["service_level"])),
               "review_days": params.get("review_days", p["review_days"]),
               "lead_time_delta_days": params.get("lead_time_delta_days", 0),
               "demand_scale": float(params.get("demand_scale", 1.0))}
    except (TypeError, ValueError):
        raise ValueError("what-if parameters must be numbers") from None
    for k in ("review_days", "lead_time_delta_days"):
        v = out[k]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or int(v) != v:
            raise ValueError(f"{k} must be a whole number of days")
        out[k] = int(v)
    bounds = {"service_level": ("service_level_min", "service_level_max"),
              "review_days": ("review_days_min", "review_days_max"),
              "lead_time_delta_days": ("lead_time_delta_min", "lead_time_delta_max"),
              "demand_scale": ("demand_scale_min", "demand_scale_max")}
    for k, (lo, hi) in bounds.items():
        if not w[lo] <= out[k] <= w[hi]:
            raise ValueError(f"{k}={out[k]} outside the allowed range [{w[lo]}, {w[hi]}]")
    return out


def scenario_rows(baseline: list[dict], plan_rows: list[dict], transport_rows: list[dict], params: dict) -> list[dict]:
    """Baseline-shaped rows for the scenario: each baseline row (stock, forecast, price ... columns) with the plan and
    transport columns replaced by the simulated ones, lead_time_days shifted and P10/P50/P90 scaled as simulated."""
    base = {(r["state"], r["drug"]): r for r in baseline}
    trans = {(r["state"], r["drug"]): r for r in transport_rows}
    delta, scale = params["lead_time_delta_days"], params["demand_scale"]
    out = []
    for p in sorted(plan_rows, key=lambda r: (r["state"], r["drug"])):
        key = (p["state"], p["drug"])
        row = dict(base.get(key) or {"state": key[0], "drug": key[1]})
        row.update({c: p.get(c) for c in PLAN_COLS})
        row["stockout_date"] = _date(row["stockout_date"])
        t = trans.get(key) or {}
        row.update({c: t.get(c) for c in TRANSPORT_COLS})
        if row.get("lead_time_days") is not None:
            row["lead_time_days"] = max(0, row["lead_time_days"] + delta)
        if scale != 1.0:
            for c in ("p10", "p50", "p90"):
                if row.get(c) is not None:
                    row[c] = row[c] * scale
        out.append(row)
    return out


def _view(r: dict) -> dict:
    return {"order_now": bool(r.get("order_now")), "order_qty": r.get("order_qty"),
            "stockout_date": _iso(_date(r.get("stockout_date"))), "recommended": r.get("recommended")}


def changed_rows(baseline: list[dict], scenario: list[dict], qty_tolerance: float) -> list[dict]:
    """Rows whose order_now, order_qty (|diff| >= qty_tolerance), stockout_date or recommended differ.
    Each row gets `kind`: "decision" (order_now or shipping mode changed), "quantity" (order qty only) or "date"
    (only the stock-out date moved). Sorted decision -> quantity -> date, then state/drug, so the few rows that change
    what to do come first even when a demand scale moves every stock-out date."""
    rank = {"decision": 0, "quantity": 1, "date": 2}
    base = {(r["state"], r["drug"]): r for r in baseline}
    out = []
    for s in scenario:
        key = (s["state"], s["drug"])
        before, after = _view(base.get(key) or {}), _view(s)
        qb, qa = before["order_qty"] or 0.0, after["order_qty"] or 0.0
        if before["order_now"] != after["order_now"] or before["recommended"] != after["recommended"]:
            kind = "decision"
        elif abs(qa - qb) >= qty_tolerance:
            kind = "quantity"
        elif before["stockout_date"] != after["stockout_date"]:
            kind = "date"
        else:
            continue
        out.append({"state": key[0], "drug": key[1], "kind": kind, "before": before, "after": after})
    return sorted(out, key=lambda r: (rank[r["kind"]], r["state"], r["drug"]))


def kpi_delta(baseline: dict, scenario: dict) -> dict:
    """scenario - baseline for every KPI that is a number on both sides (None otherwise)."""
    def num(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool)
    out = {}
    for k in baseline.keys() | scenario.keys():
        a, b = baseline.get(k), scenario.get(k)
        out[k] = (round(b - a, 6) if isinstance(a, float) or isinstance(b, float) else b - a) if num(a) and num(b) else None
    return out


# ----------------------------------------------------------------------------- I/O

def _call_sync(call_tool: Callable[..., Any], agent: str, tool: str, args: dict) -> dict:
    r = call_tool(agent, tool, args)
    if inspect.isawaitable(r):          # e.g. mcp_client.call_tool (async)
        async def wait():
            return await r
        return anyio.run(wait)
    return r


def _default_call_tool(agent: str, tool: str, args: dict) -> dict:
    import mcp_client
    return mcp_client.call_tool_sync(agent, tool, args)


def _default_load_rows(run_id: str) -> list[dict]:
    import dashboard                     # the dashboard's own rows (queries.plan_rows)
    from shared.bq import BigQuerySink
    return dashboard.load_rows(run_id, BigQuerySink())


def _default_kpis(rows: list[dict], cfg: dict) -> dict:
    from dashboard import compute_kpis
    return compute_kpis(rows, cfg)


def resolve_version(ws_store, workspace_id: str, version: int | None) -> dict:
    if not ws_store.has(workspace_id):
        raise LookupError(f"unknown workspace {workspace_id}")
    if version is None:
        v = ws_store.latest_completed(workspace_id)
        if v is None:
            raise LookupError(f"workspace {workspace_id} has no completed version yet")
        return v
    v = ws_store.get_version(workspace_id, int(version))
    if v is None:
        raise LookupError(f"workspace {workspace_id} has no version {version}")
    if v["status"] != "completed":
        raise LookupError(f"version {version} of {workspace_id} is {v['status']}, not completed")
    return v


def run_whatif(ws_store, workspace_id: str, version: int | None, params: dict | None,
               call_tool: Callable[..., Any] | None = None, *, load_rows: Callable[[str], list[dict]] | None = None,
               kpis: Callable[[list[dict], dict], dict] | None = None, cfg: dict | None = None) -> dict:
    """Blocking (call it from a sync route / worker thread). call_tool(agent, tool, args) -> dict, sync or async
    (default mcp_client over MCP); load_rows(run_id) -> baseline rows (default dashboard.load_rows); kpis(rows, kcfg)
    (default dashboard.compute_kpis) with kcfg = orchestrator.dashboard config + as_of, exactly as the dashboard calls it."""
    cfg = cfg or settings()
    call_tool = call_tool or _default_call_tool
    load_rows = load_rows or _default_load_rows
    kpis = kpis or _default_kpis
    t0 = time.perf_counter()
    v = resolve_version(ws_store, workspace_id, version)
    run_id = v["run_id"]
    eff = effective_params(params, cfg)
    timings: dict[str, float] = {}

    def timed(name, fn, *a):
        t = time.perf_counter()
        try:
            return fn(*a)
        finally:
            timings[name] = round(time.perf_counter() - t, 3)

    with ThreadPoolExecutor(max_workers=1) as pool:      # the baseline read overlaps the two tool calls
        fut_base = pool.submit(timed, "baseline_s", load_rows, run_id)
        plan = timed("simulate_plan_s", _call_sync, call_tool, "stock-planner", "simulate_plan", {"run_id": run_id, **eff})
        trans = timed("simulate_transport_s", _call_sync, call_tool, "transport", "simulate_transport",
                      {"run_id": run_id, "plan_rows": plan["rows"],
                       "lead_time_delta_days": eff["lead_time_delta_days"]})
        baseline = fut_base.result()
    scenario = scenario_rows(baseline, plan["rows"], trans["rows"], eff)
    kcfg = {**cfg["orchestrator"]["dashboard"], "as_of": _date(plan.get("as_of"))}
    k_base, k_scen = kpis(baseline, kcfg), kpis(scenario, kcfg)
    changed = changed_rows(baseline, scenario, float(cfg["whatif"]["qty_tolerance"]))
    timings["total_s"] = round(time.perf_counter() - t0, 3)
    return {"workspace_id": workspace_id, "version": v["version"], "run_id": run_id, "as_of": plan.get("as_of"),
            "params": eff, "baseline": {"kpis": k_base}, "scenario": {"kpis": k_scen},
            "delta": {"kpis": kpi_delta(k_base, k_scen)}, "changed": changed, "timings": timings}

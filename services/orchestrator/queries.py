"""Read-only BigQuery queries: data for the summary workbook and the chat tools.
Every number the chat agent states comes from these rows (it never computes anything)."""
from shared.bq import BigQuerySink
from shared.config import settings, table
from shared.asof import resolve_as_of
from statistics import NormalDist


def _t(name: str) -> str:
    return f"`{table(name)}`"


_PLAN_SQL = """
SELECT p.state, p.drug, s.on_hand, p.avg_monthly_use, f.p10, f.p50, f.p90, f.backtest_wape, p.safety_stock, p.reorder_point,
       p.order_now, p.order_qty, p.stockout_date, s.current_min, s.current_max, s.lead_time_days,
       t.std_days, t.std_cost_usd, t.exp_days, t.exp_cost_usd, t.recommended, t.extra_cost_usd,
       t.days_until_stockout, t.express_still_late, t.tons, s.unit_price, f.quarter_start AS forecast_quarter
FROM {plan} p
JOIN {stock} s USING (run_id, state, drug)
JOIN (SELECT * FROM {forecast} WHERE run_id = @r
      QUALIFY ROW_NUMBER() OVER (PARTITION BY state, drug ORDER BY quarter_start) = 1) f USING (run_id, state, drug)
LEFT JOIN {transport} t USING (run_id, state, drug)
WHERE p.run_id = @r
"""


def plan_rows(run_id: str, sink: BigQuerySink, extra_where: str = "", **params) -> list[dict]:
    sql = _PLAN_SQL.format(plan=_t("plan"), stock=_t("stock"), forecast=_t("forecast"), transport=_t("transport_options"))
    sql += extra_where
    return sink.query(sql, r=("STRING", run_id), **params)


def plan_rows_many(run_ids: list[str], sink: BigQuerySink) -> dict[str, list[dict]]:
    """plan_rows for several runs in ONE query (dashboard version trend): run_id -> rows."""
    if not run_ids:
        return {}
    sql = (_PLAN_SQL.replace("run_id = @r", "run_id IN UNNEST(@rs)").replace("run_id=@r", "run_id IN UNNEST(@rs)")
           .replace("PARTITION BY state, drug", "PARTITION BY run_id, state, drug").replace("SELECT p.state", "SELECT p.run_id, p.state", 1)
           .format(plan=_t("plan"), stock=_t("stock"), forecast=_t("forecast"), transport=_t("transport_options")))
    out: dict[str, list[dict]] = {r: [] for r in run_ids}
    for row in sink.query(sql, rs=("ARRAY<STRING>", list(run_ids))):
        out.setdefault(row["run_id"], []).append(row)
    return out


def summary_data(run_id: str, sink: BigQuerySink | None = None) -> tuple[list[dict], list[dict], dict]:
    """(plan rows, forecast rows, meta) for the workbook."""
    sink = sink or BigQuerySink()
    s = settings()
    plan = plan_rows(run_id, sink)
    forecast = sink.query(f"SELECT state, drug, quarter_start, p10, p50, p90 FROM {_t('forecast')} WHERE run_id=@r", r=("STRING", run_id))
    bench = {r["mode"]: r for r in sink.query(f"SELECT * FROM {_t('transport_benchmarks')}")}
    t = s["transport"]
    lane = bench["air"]["median_distance_mi"] if t["lane_distance_policy"] == "shared_air_median" else None
    bands = sorted(t["ground_days_by_distance"], key=lambda b: b["max_mi"])
    note = "ground " + ", ".join(f"up to {b['max_mi']} mi = {b['days']} d" for b in bands[:-1]) + f", beyond = {bands[-1]['days']} d"
    first_q = min(r["quarter_start"] for r in forecast)
    meta = {
        "run_id": run_id, "as_of": resolve_as_of(s["planner"].get("as_of"), first_q).isoformat(),
        "service_level": s["planner"]["service_level"], "z": NormalDist().inv_cdf(s["planner"]["service_level"]),
        "review_days": s["planner"]["review_days"], "benchmark_label": s["transport"]["benchmark_label"],
        "forecast_model": s["forecast"]["model"], "express_days": t["express_days"],
        "lane_distance_mi": lane if lane is not None else bench["truck"]["median_distance_mi"],
        "lane_policy": t["lane_distance_policy"], "ground_note": note,
    }
    return plan, forecast, meta


# ----------------------------------------------------------------------------- chat tools (read-only)

def late_by_days(arrival_days, days_until_stockout) -> int:
    """Days an arrival falls after the stock-out (0 if on time or if there is no stock-out date)."""
    if arrival_days is None or days_until_stockout is None:
        return 0
    return max(0, arrival_days - days_until_stockout)


def _clean(rows: list[dict], limit: int) -> list[dict]:
    out = []
    for r in rows[:limit]:
        out.append({k: (v.isoformat() if hasattr(v, "isoformat") else (round(v, 2) if isinstance(v, float) else v))
                    for k, v in r.items()})
    return out


def top_risks(run_id: str, state: str = "", limit: int = 10, sink: BigQuerySink | None = None) -> dict:
    """Drugs that need reordering now, soonest stockout first. Optional state filter (NY, NJ, CA)."""
    sink = sink or BigQuerySink()
    where = " AND p.order_now" + (" AND p.state=@st" if state else "") + " ORDER BY p.stockout_date, p.state, p.drug"
    rows = plan_rows(run_id, sink, where, **({"st": ("STRING", state.upper())} if state else {}))
    keep = ["state", "drug", "on_hand", "lead_time_days", "reorder_point", "order_qty", "stockout_date", "recommended"]
    return {"run_id": run_id, "count": len(rows), "drugs": _clean([{k: r[k] for k in keep} for r in rows], limit)}


def drug_forecast(run_id: str, drug: str, state: str = "", sink: BigQuerySink | None = None) -> dict:
    """Next 4 quarters (P10/P50/P90), backtest WAPE and the plan for a drug (name prefix match), optionally one state."""
    sink = sink or BigQuerySink()
    ps = {"r": ("STRING", run_id), "d": ("STRING", drug.strip().upper() + "%")}
    st = " AND state=@st" if state else ""
    if state:
        ps["st"] = ("STRING", state.upper())
    fc = sink.query(f"SELECT state, drug, quarter_start, p10, p50, p90, backtest_wape FROM {_t('forecast')} "
                    f"WHERE run_id=@r AND drug LIKE @d{st} ORDER BY state, drug, quarter_start", **ps)
    plan = plan_rows(run_id, sink, f" AND p.drug LIKE @d{' AND p.state=@st' if state else ''}", **{k: v for k, v in ps.items() if k != 'r'})
    keep = ["state", "drug", "on_hand", "avg_monthly_use", "safety_stock", "reorder_point", "order_now", "order_qty", "stockout_date"]
    return {"run_id": run_id, "forecast": _clean(fc, 40), "plan": _clean([{k: r[k] for k in keep} for r in plan], 10)}


def transport_choices(run_id: str, state: str = "", recommended: str = "", sink: BigQuerySink | None = None) -> dict:
    """Transport options with the facts behind each recommendation. Filters: state, recommended ('express'|'standard')."""
    sink = sink or BigQuerySink()
    where = " AND t.recommended IS NOT NULL"
    ps = {}
    if state:
        where += " AND p.state=@st"; ps["st"] = ("STRING", state.upper())
    if recommended:
        where += " AND t.recommended=@rec"; ps["rec"] = ("STRING", recommended.lower())
    rows = plan_rows(run_id, sink, where + " ORDER BY p.state, p.drug", **ps)
    for r in rows:   # computed here so the chat agent never has to subtract
        r["standard_late_by_days"] = late_by_days(r.get("std_days"), r.get("days_until_stockout"))
        r["express_late_by_days"] = late_by_days(r.get("exp_days"), r.get("days_until_stockout"))
    keep = ["state", "drug", "lead_time_days", "order_qty", "tons", "stockout_date", "days_until_stockout", "std_days",
            "std_cost_usd", "exp_days", "exp_cost_usd", "recommended", "extra_cost_usd", "express_still_late",
            "standard_late_by_days", "express_late_by_days"]
    note = (f"{settings()['transport']['benchmark_label']}. Costs are benchmarks, not quotes. standard arrival days = supplier "
            "lead time + ground days; express = lead time + express days; standard is recommended only if it arrives on or "
            "before days_until_stockout.")
    return {"run_id": run_id, "count": len(rows), "options": _clean([{k: r[k] for k in keep} for r in rows], 30), "note": note}


def run_overview(run_id: str, sink: BigQuerySink | None = None) -> dict:
    """Counts for the run: series, reorders, transport split, median backtest WAPE."""
    sink = sink or BigQuerySink()
    rows = plan_rows(run_id, sink)
    w = sorted(r["backtest_wape"] for r in rows if r["backtest_wape"] is not None)
    med = (w[(len(w) - 1) // 2] + w[len(w) // 2]) / 2 if w else None
    return {"run_id": run_id, "series": len(rows), "order_now": sum(1 for r in rows if r["order_now"]),
            "express": sum(1 for r in rows if r["recommended"] == "express"),
            "standard": sum(1 for r in rows if r["recommended"] == "standard"),
            "median_backtest_wape": round(med, 4) if med is not None else None,
            "stock_is": "SIMULATED", "demand_source": "CMS SDUD (US Medicaid), NY/NJ/CA"}


def version_changes(ws_store, workspace_id: str, limit: int = 30) -> dict:
    """Latest completed version's diff (from the workspace store; computed in Python by diff.py) + version history."""
    if not ws_store.has(workspace_id):
        return {"workspace_id": workspace_id, "status": "unknown_workspace"}
    versions = ws_store.versions(workspace_id)
    history = [{"version": v["version"], "status": v["status"], "trigger": v["trigger"]} for v in versions[:10]]
    cur = next((v for v in versions if v["status"] == "completed"), None)
    if cur is None:
        return {"workspace_id": workspace_id, "status": "no_completed_version", "versions": history}
    d = cur.get("diff") or {}
    return {"workspace_id": workspace_id, "version": cur["version"], "run_id": cur["run_id"],
            "compared_with_version": d.get("from_version"), "first_version": bool(d.get("first_version")),
            "headline": d.get("headline"), "counts": d.get("counts"), "total_changes": d.get("total_items"),
            "changes": [{k: i.get(k) for k in ("severity", "type", "state", "drug", "text", "before", "after")}
                        for i in (d.get("items") or [])[:limit]],
            "versions": history}

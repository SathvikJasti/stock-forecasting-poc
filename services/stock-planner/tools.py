"""Stock Planner tools: read forecast + stock from BigQuery, apply policy.py (pure Python), write `plan`."""
from shared.asof import resolve_as_of
from shared.bq import BigQuerySink
from shared.config import settings
from shared.logging import get_logger

import policy

log = get_logger("stock-planner")


def _t(name: str) -> str:
    s = settings()
    return f"`{s['project']}.{s['dataset']}.{name}`"


def build_plan_rows(run_id: str, forecast_rows: list[dict], stock_rows: list[dict], cfg: dict) -> tuple[list[dict], dict]:
    """Pure join + maths: next-quarter forecast row per series x stock row -> plan rows. No I/O."""
    p = cfg["planner"]
    stock = {(r["state"], r["drug"]): r for r in stock_rows}
    fc = {(r["state"], r["drug"]): r for r in forecast_rows}
    if not fc:
        return [], {"as_of": None, "missing_stock": 0, "missing_forecast": len(stock)}
    as_of = resolve_as_of(p.get("as_of"), min(r["quarter_start"] for r in fc.values()))
    rows = []
    for key in sorted(fc.keys() & stock.keys()):
        f, s = fc[key], stock[key]
        r = policy.plan_for(s["on_hand"], s["lead_time_days"], f["p10"], f["p50"], f["p90"], as_of,
                            service_level=p["service_level"], review_days=p["review_days"],
                            quarter_days=p["quarter_days"], z_p10_p90=p["z_p10_p90"])
        rows.append({"run_id": run_id, "state": key[0], "drug": key[1], "avg_monthly_use": r["avg_monthly_use"],
                     "safety_stock": r["safety_stock"], "reorder_point": r["reorder_point"], "order_now": r["order_now"],
                     "order_qty": r["order_qty"],
                     "stockout_date": r["stockout_date"].isoformat() if r["stockout_date"] else None})
    return rows, {"as_of": as_of.isoformat(), "missing_stock": len(fc.keys() - stock.keys()),
                  "missing_forecast": len(stock.keys() - fc.keys())}


def compute_plan(run_id: str) -> dict:
    """Join next-quarter forecast with stock for the run, compute the plan, replace `plan` rows for the run."""
    return _compute_plan(run_id, BigQuerySink())


def _compute_plan(run_id: str, sink) -> dict:   # separate so the ADK tool signature stays plain (run_id only)
    forecast = sink.query(f"""SELECT state, drug, quarter_start, p10, p50, p90 FROM {_t('forecast')}
                              WHERE run_id=@run_id
                              QUALIFY ROW_NUMBER() OVER (PARTITION BY state, drug ORDER BY quarter_start) = 1""",
                          run_id=("STRING", run_id))
    stock = sink.query(f"SELECT state, drug, on_hand, lead_time_days FROM {_t('stock')} WHERE run_id=@run_id",
                       run_id=("STRING", run_id))
    if not forecast or not stock:
        return {"run_id": run_id, "status": "failed",
                "message": f"need forecast and stock rows for this run (forecast={len(forecast)}, stock={len(stock)})"}
    cfg = settings()
    rows, meta = build_plan_rows(run_id, forecast, stock, cfg)
    sink.replace_run("plan", run_id, rows)
    n_order = sum(1 for r in rows if r["order_now"])
    log.info("plan written", run_id=run_id, fields={"rows": len(rows), "order_now": n_order, **meta})
    return {"run_id": run_id, "status": "ok", "plan_rows": len(rows), "order_now": n_order, "no_order": len(rows) - n_order,
            "service_level": cfg["planner"]["service_level"], "review_days": cfg["planner"]["review_days"], **meta}

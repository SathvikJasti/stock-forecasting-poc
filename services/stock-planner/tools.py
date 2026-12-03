"""Stock Planner tools: read forecast + stock from BigQuery, apply policy.py (pure Python), write plan."""
from shared import progress
from shared.asof import resolve_as_of
from shared.bq import BigQuerySink
from shared.config import settings, table
from shared.logging import get_logger

import policy

log = get_logger("stock-planner")


def _t(name: str) -> str:
    return f"`{table(name)}`"        # logical name -> `project.dataset.table` from config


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
    """Join next-quarter forecast with stock for the run, compute the plan, replace plan rows for the run."""
    return _compute_plan(run_id, BigQuerySink())


def _read_inputs(run_id: str, sink) -> tuple[list[dict], list[dict]]:
    """(first forecast quarter per series, stock) for the run: the inputs of the stored plan."""
    forecast = sink.query(f"""SELECT state, drug, quarter_start, p10, p50, p90 FROM {_t('forecast')}
                              WHERE run_id=@run_id
                              QUALIFY ROW_NUMBER() OVER (PARTITION BY state, drug ORDER BY quarter_start) = 1""",
                          run_id=("STRING", run_id))
    stock = sink.query(f"SELECT state, drug, on_hand, lead_time_days FROM {_t('stock')} WHERE run_id=@run_id",
                       run_id=("STRING", run_id))
    return forecast, stock


def _compute_plan(run_id: str, sink) -> dict:   # separate so the ADK tool signature stays plain (run_id only)
    progress.report("Reading next-quarter forecast and stock", 0, 3)
    forecast, stock = _read_inputs(run_id, sink)
    if not forecast or not stock:
        return {"run_id": run_id, "status": "failed",
                "message": f"need forecast and stock rows for this run (forecast={len(forecast)}, stock={len(stock)})"}
    progress.report(f"Computing safety stock and reorder points for {len(forecast)} series", 1, 3)
    cfg = settings()
    rows, meta = build_plan_rows(run_id, forecast, stock, cfg)
    progress.report(f"Writing {len(rows)} plan rows", 2, 3)
    sink.replace_run("plan", run_id, rows)
    n_order = sum(1 for r in rows if r["order_now"])
    log.info("plan written", run_id=run_id, fields={"rows": len(rows), "order_now": n_order, **meta})
    return {"run_id": run_id, "status": "ok", "plan_rows": len(rows), "order_now": n_order, "no_order": len(rows) - n_order,
            "service_level": cfg["planner"]["service_level"], "review_days": cfg["planner"]["review_days"], **meta}


# ----------------------------------------------------------------------------- what-if (no writes, no LLM)

def _check_range(name: str, value, lo, hi) -> None:
    if not lo <= value <= hi:
        raise ValueError(f"{name}={value} outside the allowed range [{lo}, {hi}] (whatif in config)")


def whatif_params(cfg: dict, service_level=None, review_days=None, lead_time_delta_days=0, demand_scale=1.0) -> dict:
    """Validated effective what-if parameters: None means the configured planner value. Ranges from cfg['whatif']."""
    w, p = cfg["whatif"], cfg["planner"]
    out = {"service_level": float(p["service_level"] if service_level is None else service_level),
           "review_days": int(p["review_days"] if review_days is None else review_days),
           "lead_time_delta_days": int(lead_time_delta_days or 0),
           "demand_scale": float(1.0 if demand_scale is None else demand_scale)}
    if review_days is not None and int(review_days) != review_days:
        raise ValueError("review_days must be a whole number of days")
    if lead_time_delta_days and int(lead_time_delta_days) != lead_time_delta_days:
        raise ValueError("lead_time_delta_days must be a whole number of days")
    _check_range("service_level", out["service_level"], w["service_level_min"], w["service_level_max"])
    _check_range("review_days", out["review_days"], w["review_days_min"], w["review_days_max"])
    _check_range("lead_time_delta_days", out["lead_time_delta_days"], w["lead_time_delta_min"], w["lead_time_delta_max"])
    _check_range("demand_scale", out["demand_scale"], w["demand_scale_min"], w["demand_scale_max"])
    return out


def apply_overrides(forecast_rows: list[dict], stock_rows: list[dict], cfg: dict, params: dict) -> tuple[list[dict], list[dict], dict]:
    """Pure: copies of the inputs and cfg with the what-if parameters applied (lead time floored at 0)."""
    scale, delta = params["demand_scale"], params["lead_time_delta_days"]
    fc = [{**r, **({k: r[k] * scale for k in ("p10", "p50", "p90")} if scale != 1.0 else {})} for r in forecast_rows]
    st = [{**r, "lead_time_days": max(0, r["lead_time_days"] + delta)} for r in stock_rows]
    cfg2 = {**cfg, "planner": {**cfg["planner"], "service_level": params["service_level"],
                               "review_days": params["review_days"]}}
    return fc, st, cfg2


def simulate_plan(run_id: str, service_level: float | None = None, review_days: int | None = None,
                  lead_time_delta_days: int = 0, demand_scale: float = 1.0) -> dict:
    """What-if plan for a finished run, nothing written: the stored run's next-quarter forecast and stock with optional
    overrides (service level, review days, lead time + delta days, demand x scale) through the same maths as the plan.
    With the defaults the rows equal the stored plan. Returns {run_id, params, as_of, rows, ...}."""
    return _simulate_plan(run_id, BigQuerySink(), service_level, review_days, lead_time_delta_days, demand_scale,
                          read=_cached_inputs)


# What-if only runs on completed runs, whose forecast and stock never change: keep their inputs so each slider move costs
# no BigQuery reads (two sequential queries were ~1.5 s of a ~5 s what-if round trip).
_SIM_INPUTS: dict[str, tuple[list[dict], list[dict]]] = {}
_SIM_INPUTS_MAX = 16


def _cached_inputs(run_id: str, sink) -> tuple[list[dict], list[dict]]:
    hit = _SIM_INPUTS.get(run_id)
    if hit is None:
        hit = _read_inputs(run_id, sink)
        if hit[0] and hit[1]:
            while len(_SIM_INPUTS) >= _SIM_INPUTS_MAX:
                _SIM_INPUTS.pop(next(iter(_SIM_INPUTS)))
            _SIM_INPUTS[run_id] = hit
    return hit


def _simulate_plan(run_id: str, sink, service_level=None, review_days=None, lead_time_delta_days=0,
                   demand_scale=1.0, read=_read_inputs) -> dict:
    cfg = settings()
    params = whatif_params(cfg, service_level, review_days, lead_time_delta_days, demand_scale)
    forecast, stock = read(run_id, sink)
    if not forecast or not stock:
        raise ValueError(f"need forecast and stock rows for run {run_id} (forecast={len(forecast)}, stock={len(stock)})")
    fc, st, cfg2 = apply_overrides(forecast, stock, cfg, params)
    rows, meta = build_plan_rows(run_id, fc, st, cfg2)
    return {"run_id": run_id, "params": params, "rows": rows,
            "order_now": sum(1 for r in rows if r["order_now"]), **meta}

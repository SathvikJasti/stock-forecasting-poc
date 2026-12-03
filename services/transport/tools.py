"""Transport tools: read order_now rows from plan (+ stock, benchmarks), apply shipping.py (pure Python), write
transport_options."""
from datetime import date

from shared import progress
from shared.asof import resolve_as_of
from shared.bq import BigQuerySink
from shared.config import settings, table
from shared.logging import get_logger

import shipping

log = get_logger("transport")


def _t(name: str) -> str:
    return f"`{table(name)}`"        # logical name -> `project.dataset.table` from config


def build_options(run_id: str, plan_rows: list[dict], stock_rows: list[dict], benchmarks: dict, as_of: date,
                  tcfg: dict) -> tuple[list[dict], dict]:
    """Pure: order_now plan rows + stock (lead time, price) + benchmarks -> transport_options rows."""
    stock = {(r["state"], r["drug"]): r for r in stock_rows}
    out, skipped = [], 0
    for p in sorted(plan_rows, key=lambda r: (r["state"], r["drug"])):
        s = stock.get((p["state"], p["drug"]))
        if not p["order_now"] or p["order_qty"] <= 0:
            continue
        if s is None or s.get("unit_price") is None:
            skipped += 1                      # cannot weigh the order without a unit price
            continue
        days = (p["stockout_date"] - as_of).days if p["stockout_date"] else None
        o = shipping.transport_option(p["order_qty"], s["unit_price"], s["lead_time_days"], days, benchmarks, tcfg)
        out.append({"run_id": run_id, "state": p["state"], "drug": p["drug"], **o})
    return out, {"skipped_no_price": skipped}


def compute_transport(run_id: str) -> dict:
    """Standard vs express for every drug with order_now, recommendation, replace transport_options rows for the run."""
    return _compute_transport(run_id, BigQuerySink())


def _read_inputs(run_id: str, sink, cfg: dict) -> tuple[list[dict], dict, date | None]:
    """(stock lead time + price, benchmarks by mode, as_of) for the run, as the stored transport options use them."""
    stock = sink.query(f"SELECT state, drug, lead_time_days, unit_price FROM {_t('stock')} WHERE run_id=@run_id",
                       run_id=("STRING", run_id))
    bench_rows = sink.query(f"SELECT mode, cost_per_ton_mile_usd, median_distance_mi, value_per_kg_usd, source "
                            f"FROM {_t('transport_benchmarks')}")
    first_q = sink.query(f"SELECT MIN(quarter_start) AS q FROM {_t('forecast')} WHERE run_id=@run_id", run_id=("STRING", run_id))[0]["q"]
    as_of = resolve_as_of(cfg["planner"].get("as_of"), first_q) if first_q else None
    return stock, {r["mode"]: r for r in bench_rows}, as_of


def _compute_transport(run_id: str, sink) -> dict:   # separate so the ADK tool signature stays plain (run_id only)
    cfg = settings()
    progress.report("Reading plan, stock and freight benchmarks", 0, 3)
    plan = sink.query(f"SELECT state, drug, order_now, order_qty, stockout_date FROM {_t('plan')} WHERE run_id=@run_id",
                      run_id=("STRING", run_id))
    if not plan:
        return {"run_id": run_id, "status": "failed", "message": "no plan rows for this run_id; run the stock planner first"}
    stock, benchmarks, as_of = _read_inputs(run_id, sink, cfg)
    if not {"truck", "air"} <= benchmarks.keys():
        return {"run_id": run_id, "status": "failed", "message": "transport_benchmarks needs truck and air rows"}
    progress.report(f"Comparing standard vs express for {sum(1 for p in plan if p['order_now'])} reorders", 1, 3)
    rows, meta = build_options(run_id, plan, stock, benchmarks, as_of, cfg["transport"])
    progress.report(f"Writing {len(rows)} transport options", 2, 3)
    sink.replace_run("transport_options", run_id, [{k: v for k, v in r.items()} for r in rows])
    express = [r for r in rows if r["recommended"] == "express"]
    log.info("transport written", run_id=run_id, fields={"rows": len(rows), "express": len(express)})
    return {
        "run_id": run_id, "status": "ok", "options": len(rows), "express": len(express),
        "standard": len(rows) - len(express),
        "express_still_late": sum(1 for r in rows if r["express_still_late"]),
        "extra_cost_of_express_usd": round(sum(r["extra_cost_usd"] for r in express), 2),
        "lane_distance_policy": cfg["transport"]["lane_distance_policy"],
        "benchmark": benchmarks["truck"]["source"], "as_of": as_of.isoformat(), **meta,
    }


# ----------------------------------------------------------------------------- what-if (no writes, no LLM)

def _as_date(v) -> date | None:
    if v is None or v == "":
        return None
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v)[:10])      # JSON brings dates as ISO strings


def parse_plan_rows(plan_rows: list[dict]) -> list[dict]:
    """Plan rows as they arrive over JSON -> the types build_options expects (date, bool, float)."""
    out = []
    for r in plan_rows:
        missing = {"state", "drug", "order_now", "order_qty"} - r.keys()
        if missing:
            raise ValueError(f"plan row missing {sorted(missing)}")
        out.append({**r, "order_now": bool(r["order_now"]), "order_qty": float(r["order_qty"] or 0.0),
                    "stockout_date": _as_date(r.get("stockout_date"))})
    return out


def shift_lead_times(stock_rows: list[dict], delta: int) -> list[dict]:
    """Copies of the stock rows with lead_time_days + delta, floored at 0 (same rule as stock-planner simulate_plan)."""
    return [{**r, "lead_time_days": max(0, r["lead_time_days"] + delta)} for r in stock_rows]


def simulate_transport(run_id: str, plan_rows: list[dict], lead_time_delta_days: int = 0) -> dict:
    """What-if transport options for a finished run, nothing written: standard vs express for the given plan rows (e.g.
    from stock-planner simulate_plan) with the run's stock prices, supplier lead times + delta days and the freight
    benchmarks. With the stored plan and delta 0 the rows equal the stored transport options. Returns {run_id, rows, ...}."""
    return _simulate_transport(run_id, plan_rows, BigQuerySink(), lead_time_delta_days, read=_cached_inputs)


# What-if only runs on completed runs, whose stock, forecast start and benchmarks do not change: keep the inputs so each
# slider move costs no BigQuery reads (three sequential queries were ~2 s of a ~5 s what-if round trip).
_SIM_INPUTS: dict[str, tuple] = {}
_SIM_INPUTS_MAX = 16


def _cached_inputs(run_id: str, sink, cfg: dict) -> tuple[list[dict], dict, date | None]:
    hit = _SIM_INPUTS.get(run_id)
    if hit is None:
        hit = _read_inputs(run_id, sink, cfg)
        if hit[0] and hit[2] is not None:
            while len(_SIM_INPUTS) >= _SIM_INPUTS_MAX:
                _SIM_INPUTS.pop(next(iter(_SIM_INPUTS)))
            _SIM_INPUTS[run_id] = hit
    return hit


def _simulate_transport(run_id: str, plan_rows: list[dict], sink, lead_time_delta_days: int = 0,
                        read=_read_inputs) -> dict:
    cfg = settings()
    w = cfg["whatif"]
    delta = int(lead_time_delta_days or 0)
    if delta != (lead_time_delta_days or 0) or not w["lead_time_delta_min"] <= delta <= w["lead_time_delta_max"]:
        raise ValueError(f"lead_time_delta_days={lead_time_delta_days} must be a whole number in "
                         f"[{w['lead_time_delta_min']}, {w['lead_time_delta_max']}] (whatif in config)")
    plan = parse_plan_rows(plan_rows)
    stock, benchmarks, as_of = read(run_id, sink, cfg)
    if not {"truck", "air"} <= benchmarks.keys():
        raise ValueError("transport_benchmarks needs truck and air rows")
    if as_of is None:
        raise ValueError(f"no forecast rows for run {run_id}")
    rows, meta = build_options(run_id, plan, shift_lead_times(stock, delta), benchmarks, as_of, cfg["transport"])
    return {"run_id": run_id, "rows": rows, "as_of": as_of.isoformat(), "lead_time_delta_days": delta,
            "express": sum(1 for r in rows if r["recommended"] == "express"), **meta}

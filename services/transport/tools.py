"""Transport tools: read order_now rows from `plan` (+ stock, benchmarks), apply shipping.py (pure Python), write
`transport_options`."""
from datetime import date

from shared.asof import resolve_as_of
from shared.bq import BigQuerySink
from shared.config import settings
from shared.logging import get_logger

import shipping

log = get_logger("transport")


def _t(name: str) -> str:
    s = settings()
    return f"`{s['project']}.{s['dataset']}.{name}`"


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
    """Standard vs express for every drug with order_now, recommendation, replace `transport_options` rows for the run."""
    return _compute_transport(run_id, BigQuerySink())


def _compute_transport(run_id: str, sink) -> dict:   # separate so the ADK tool signature stays plain (run_id only)
    cfg = settings()
    plan = sink.query(f"SELECT state, drug, order_now, order_qty, stockout_date FROM {_t('plan')} WHERE run_id=@run_id",
                      run_id=("STRING", run_id))
    if not plan:
        return {"run_id": run_id, "status": "failed", "message": "no plan rows for this run_id; run the stock planner first"}
    stock = sink.query(f"SELECT state, drug, lead_time_days, unit_price FROM {_t('stock')} WHERE run_id=@run_id",
                       run_id=("STRING", run_id))
    bench_rows = sink.query(f"SELECT mode, cost_per_ton_mile_usd, median_distance_mi, value_per_kg_usd, source "
                            f"FROM {_t('transport_benchmarks')}")
    benchmarks = {r["mode"]: r for r in bench_rows}
    if not {"truck", "air"} <= benchmarks.keys():
        return {"run_id": run_id, "status": "failed", "message": "transport_benchmarks needs truck and air rows"}
    first_q = sink.query(f"SELECT MIN(quarter_start) AS q FROM {_t('forecast')} WHERE run_id=@run_id", run_id=("STRING", run_id))[0]["q"]
    as_of = resolve_as_of(cfg["planner"].get("as_of"), first_q)
    rows, meta = build_options(run_id, plan, stock, benchmarks, as_of, cfg["transport"])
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

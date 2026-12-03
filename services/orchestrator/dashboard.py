"""Dashboard data (no LLM): KPI tiles, per-state tiles, stock-out timeline, transport comparison, risks, version trend,
data quality, and the demand/forecast series of one drug. compute_kpis is pure and shared with whatif.py.

Rows are those of queries.plan_rows(): plan + stock + transport + first forecast quarter, one per (state, drug).
Results per (workspace, version) are cached in memory: a completed version never changes."""
from __future__ import annotations

import threading
from datetime import date, datetime

from shared.asof import resolve_as_of
from shared.config import settings, table

import queries


def _cfg() -> dict:
    return settings()["orchestrator"]["dashboard"]


def _date(v) -> date | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    return v if isinstance(v, date) else date.fromisoformat(str(v)[:10])


def days_until(row: dict, as_of: date | None) -> int | None:
    """Days from as_of to the stock-out: the transport value when present, else computed from the stock-out date."""
    d = row.get("days_until_stockout")
    if d is not None:
        return int(d)
    so = _date(row.get("stockout_date"))
    return (so - as_of).days if so is not None and as_of is not None else None


def median(values: list) -> float | None:
    v = sorted(x for x in values if x is not None)
    if not v:
        return None
    return (v[(len(v) - 1) // 2] + v[len(v) // 2]) / 2


def compute_kpis(plan_rows: list[dict], cfg: dict) -> dict:
    """Headline numbers. cfg: stockout_window_days, and optionally as_of (date) used when a row has no days_until_stockout.
    Pure (no I/O)."""
    window = int(cfg["stockout_window_days"])
    as_of = _date(cfg.get("as_of"))
    soon = 0
    for r in plan_rows:
        d = days_until(r, as_of)
        if d is not None and d <= window:
            soon += 1
    express = [r for r in plan_rows if r.get("recommended") == "express"]
    value = sum(float(r["order_qty"]) * float(r["unit_price"]) for r in plan_rows
                if r.get("order_qty") and r.get("unit_price") is not None)
    return {
        "series": len(plan_rows),
        "order_now": sum(1 for r in plan_rows if r.get("order_now")),
        "stockouts_30d": soon,
        "express": len(express),
        "standard": sum(1 for r in plan_rows if r.get("recommended") == "standard"),
        "extra_express_cost_usd": round(sum(float(r.get("extra_cost_usd") or 0) for r in express), 2),
        "order_value_usd": round(value, 2),
        "median_wape": median([r.get("backtest_wape") for r in plan_rows]),
    }


def _iso(v):
    return v.isoformat() if hasattr(v, "isoformat") else v


def states(plan_rows: list[dict], cfg: dict) -> list[dict]:
    out = []
    for st in sorted({r["state"] for r in plan_rows}):
        k = compute_kpis([r for r in plan_rows if r["state"] == st], cfg)
        out.append({"state": st, **{x: k[x] for x in ("series", "order_now", "express", "stockouts_30d")}})
    return out


def stockouts(plan_rows: list[dict], as_of: date | None) -> list[dict]:
    rows = [r for r in plan_rows if r.get("stockout_date") is not None]
    rows.sort(key=lambda r: (_date(r["stockout_date"]), r["state"], r["drug"]))
    return [{"state": r["state"], "drug": r["drug"], "stockout_date": _iso(r["stockout_date"]),
             "days_until_stockout": days_until(r, as_of), "order_now": bool(r.get("order_now")),
             "recommended": r.get("recommended"), "order_qty": r.get("order_qty")} for r in rows]


def transport_rows(plan_rows: list[dict], as_of: date | None) -> list[dict]:
    rows = [r for r in plan_rows if r.get("recommended") is not None]
    rows.sort(key=lambda r: (days_until(r, as_of) if days_until(r, as_of) is not None else 10 ** 9, r["state"], r["drug"]))
    return [{"state": r["state"], "drug": r["drug"], "std_days": r.get("std_days"), "exp_days": r.get("exp_days"),
             "days_until_stockout": days_until(r, as_of), "std_cost_usd": r.get("std_cost_usd"),
             "exp_cost_usd": r.get("exp_cost_usd"), "recommended": r.get("recommended"),
             "extra_cost_usd": r.get("extra_cost_usd"), "express_still_late": r.get("express_still_late")} for r in rows]


def risks(plan_rows: list[dict], as_of: date | None, top_n: int) -> list[dict]:
    """Top N series by fewest days until stock-out (series without a stock-out date are not at risk)."""
    rows = [r for r in plan_rows if days_until(r, as_of) is not None]
    rows.sort(key=lambda r: (days_until(r, as_of), r["state"], r["drug"]))
    return [{"state": r["state"], "drug": r["drug"], "on_hand": r.get("on_hand"), "reorder_point": r.get("reorder_point"),
             "order_now": bool(r.get("order_now")), "order_qty": r.get("order_qty"),
             "stockout_date": _iso(r.get("stockout_date")), "days_until_stockout": days_until(r, as_of),
             "recommended": r.get("recommended"), "express_still_late": r.get("express_still_late")}
            for r in rows[:top_n]]


def quality(files: list[dict], top_n: int = 3) -> list[dict]:
    out = []
    for f in files:
        q = f.get("quality") or {}
        reasons = sorted((q.get("quarantine_reasons") or {}).items(), key=lambda kv: -kv[1])[:top_n]
        out.append({"file_id": f.get("file_id"), "name": f.get("name"), "kind": f.get("kind"),
                    "rows_loaded": f.get("rows_loaded"), "rows_quarantined": f.get("rows_quarantined"),
                    "mapping_source": (q.get("mapping") or {}).get("source"),
                    "top_reasons": [{"reason": k, "rows": v} for k, v in reasons]})
    return out


def notes() -> dict:
    return {"stock": _cfg()["notes"]["stock"], "transport": settings()["transport"]["benchmark_label"]}


# ----------------------------------------------------------------------------- cache + assembly

_cache: dict[tuple, dict] = {}
_kpi_cache: dict[str, dict] = {}       # run_id -> {series, order_now, express} for the trend
_lock = threading.Lock()


def clear_cache() -> None:
    with _lock:
        _cache.clear()
        _kpi_cache.clear()


def _as_of(rows: list[dict]) -> date | None:
    q = [_date(r["forecast_quarter"]) for r in rows if r.get("forecast_quarter") is not None]
    return resolve_as_of(settings()["planner"].get("as_of"), min(q)) if q else None


def load_rows(run_id: str, sink) -> list[dict]:
    return queries.plan_rows(run_id, sink)


def _trend(ws_store, workspace_id: str, sink, cfg: dict, current: dict, current_rows: list[dict]) -> list[dict]:
    """Series / order_now / express per completed version. Uncached versions are read in ONE query (was one per version,
    ~2 s each on BigQuery, which made the first dashboard load slow)."""
    done = sorted([v for v in ws_store.versions(workspace_id) if v["status"] == "completed"][: int(cfg["trend_versions"])],
                  key=lambda v: v["version"])

    def kpis(rows):
        kp = compute_kpis(rows, {**cfg, "as_of": _as_of(rows)})
        return {x: kp[x] for x in ("series", "order_now", "express")}

    with _lock:
        known = {v["run_id"]: _kpi_cache[v["run_id"]] for v in done if v["run_id"] in _kpi_cache}
    if current["run_id"] not in known and any(v["run_id"] == current["run_id"] for v in done):
        known[current["run_id"]] = kpis(current_rows)
    missing = [v["run_id"] for v in done if v["run_id"] not in known]
    for run_id, rows in queries.plan_rows_many(missing, sink).items() if missing else ():
        known[run_id] = kpis(rows)
    with _lock:
        _kpi_cache.update(known)
    return [{"version": v["version"], "finished_at": v.get("finished_at"), **known[v["run_id"]]} for v in done]


def resolve_version(ws_store, workspace_id: str, version: int | None) -> dict:
    """The requested completed version (default: latest completed). KeyError: unknown version; LookupError: none completed."""
    if version is None:
        v = ws_store.latest_completed(workspace_id)
        if v is None:
            raise LookupError("no completed version")
        return v
    v = ws_store.get_version(workspace_id, int(version))
    if v is None:
        raise KeyError(f"version {version} not found")
    if v["status"] != "completed":
        raise LookupError(f"version {version} is {v['status']}")
    return v


def _sink(sink):
    if sink is None:
        from shared.bq import BigQuerySink
        sink = BigQuerySink()
    return sink


def build_dashboard(ws_store, workspace_id: str, version: int | None = None, sink=None) -> dict:
    v = resolve_version(ws_store, workspace_id, version)
    key = (workspace_id, v["version"])
    with _lock:
        hit = _cache.get(key)
    if hit is not None:
        return hit
    cfg = _cfg()
    sink = _sink(sink)
    rows = load_rows(v["run_id"], sink)
    as_of = _as_of(rows)
    kcfg = {**cfg, "as_of": as_of}
    files = [f for f in (ws_store.get_file(workspace_id, i) for i in v.get("file_ids") or []) if f]
    out = {"workspace_id": workspace_id, "version": v["version"], "run_id": v["run_id"], "as_of": _iso(as_of),
           "notes": notes(), "kpis": compute_kpis(rows, kcfg), "states": states(rows, kcfg),
           "stockouts": stockouts(rows, as_of), "transport": transport_rows(rows, as_of),
           "risks": risks(rows, as_of, int(cfg["top_risks"])),
           "trend": _trend(ws_store, workspace_id, sink, cfg, v, rows), "quality": quality(files)}
    with _lock:
        if len(_cache) >= int(cfg["cache_max"]):
            _cache.pop(next(iter(_cache)))
        _cache[key] = out
    return out


def build_series(ws_store, workspace_id: str, state: str, drug: str, version: int | None = None, sink=None) -> dict:
    """History (last dashboard.history_quarters of demand), forecast P10/P50/P90 and backtest WAPE for one series."""
    v = resolve_version(ws_store, workspace_id, version)
    sink = _sink(sink)
    n = int(_cfg()["history_quarters"])
    p = dict(r=("STRING", v["run_id"]), st=("STRING", state.upper()), d=("STRING", drug))
    hist = sink.query(f"SELECT quarter_start, units FROM `{table('demand')}` WHERE run_id=@r AND state=@st AND drug=@d "
                      "ORDER BY quarter_start DESC LIMIT " + str(n), **p)
    fc = sink.query(f"SELECT quarter_start, p10, p50, p90, backtest_wape FROM `{table('forecast')}` "
                    "WHERE run_id=@r AND state=@st AND drug=@d ORDER BY quarter_start", **p)
    if not hist and not fc:
        raise KeyError(f"no series {state}/{drug} in version {v['version']}")
    return {"state": state.upper(), "drug": drug, "version": v["version"],
            "history": [{"quarter_start": _iso(r["quarter_start"]), "units": r["units"]} for r in reversed(hist)],
            "forecast": [{"quarter_start": _iso(r["quarter_start"]), "p10": r["p10"], "p50": r["p50"], "p90": r["p90"]} for r in fc],
            "backtest_wape": fc[0]["backtest_wape"] if fc else None}

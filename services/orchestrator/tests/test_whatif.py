"""whatif.run_whatif with a fake MCP call_tool and fake baseline rows (no BigQuery, no network)."""
import json
from datetime import date

import pytest

import whatif
from dashboard import compute_kpis
from shared.config import settings

AS_OF = "2026-01-01"
PLAN_KEYS = whatif.PLAN_COLS
TRANS_KEYS = whatif.TRANSPORT_COLS


def _row(state, drug, order_now, qty, so, rec=None, extra=0.0, lead=10, price=2.0, wape=0.1):
    t = ({"tons": 0.1, "std_days": lead + 3, "std_cost_usd": 10.0, "exp_days": lead + 2, "exp_cost_usd": 10.0 + extra,
          "recommended": rec, "extra_cost_usd": extra, "days_until_stockout": (so - date(2026, 1, 1)).days,
          "express_still_late": False} if rec else {k: None for k in TRANS_KEYS})
    return {"state": state, "drug": drug, "on_hand": 100.0, "avg_monthly_use": 300.0, "p10": 800.0, "p50": 900.0,
            "p90": 1000.0, "backtest_wape": wape, "safety_stock": 50.0, "reorder_point": 150.0, "order_now": order_now,
            "order_qty": qty, "stockout_date": so, "current_min": 1.0, "current_max": 2.0, "lead_time_days": lead,
            "unit_price": price, "forecast_quarter": date(2026, 1, 1), **t}


BASE = [_row("NY", "A", True, 500.0, date(2026, 1, 20), "standard"),
        _row("NY", "B", True, 200.0, date(2026, 1, 8), "express", extra=40.0),
        _row("CA", "A", False, 0.0, date(2026, 6, 1))]


class Store:
    def __init__(self, versions):
        self.v = {v["version"]: v for v in versions}

    def has(self, ws):
        return ws == "ws1"

    def get_version(self, ws, n):
        return self.v.get(n)

    def latest_completed(self, ws):
        return next((v for _, v in sorted(self.v.items(), reverse=True) if v["status"] == "completed"), None)


STORE = Store([{"version": 1, "run_id": "ws1-v1", "status": "completed"},
               {"version": 2, "run_id": "ws1-v2", "status": "completed"},
               {"version": 3, "run_id": "ws1-v3", "status": "running"}])


def _json(x):
    return json.loads(json.dumps(x, default=lambda d: d.isoformat()))


def fake_tools(plan_edit=None, trans_edit=None, calls=None):
    """call_tool returning the baseline rows as JSON (what the tools give with default parameters), optionally edited."""
    def call(agent, tool, args):
        if calls is not None:
            calls.append((agent, tool, args))
        if tool == "simulate_plan":
            rows = _json([{"run_id": args["run_id"], "state": r["state"], "drug": r["drug"],
                           **{k: r[k] for k in PLAN_KEYS}} for r in BASE])
            for r in rows:
                (plan_edit or (lambda r: None))(r)
            return {"run_id": args["run_id"], "params": args, "as_of": AS_OF, "rows": rows}
        assert tool == "simulate_transport" and agent == "transport"
        rows = _json([{"run_id": args["run_id"], "state": r["state"], "drug": r["drug"], **{k: r[k] for k in TRANS_KEYS}}
                      for r in BASE if r["recommended"]])
        for r in rows:
            (trans_edit or (lambda r: None))(r)
        return {"run_id": args["run_id"], "rows": rows}
    return call


def _run(params=None, version=None, **kw):
    return whatif.run_whatif(STORE, "ws1", version, params or {}, kw.pop("call_tool", fake_tools()),
                             load_rows=lambda run_id: [dict(r) for r in BASE], **kw)


def test_defaults_give_zero_delta_and_no_changes():
    calls = []
    out = _run(call_tool=fake_tools(calls=calls))
    assert out["run_id"] == "ws1-v2" and out["version"] == 2           # latest completed, not the running v3
    assert out["changed"] == [] and all(v in (0, 0.0, None) for v in out["delta"]["kpis"].values())
    assert out["baseline"]["kpis"] == out["scenario"]["kpis"]
    kcfg = {**settings()["orchestrator"]["dashboard"], "as_of": date(2026, 1, 1)}
    assert out["baseline"]["kpis"] == compute_kpis(BASE, kcfg)       # same function as the dashboard
    p = settings()["planner"]
    assert out["params"] == {"service_level": p["service_level"], "review_days": p["review_days"],
                             "lead_time_delta_days": 0, "demand_scale": 1.0}
    assert [c[:2] for c in calls] == [("stock-planner", "simulate_plan"), ("transport", "simulate_transport")]
    assert len(calls[1][2]["plan_rows"]) == 3 and calls[1][2]["lead_time_delta_days"] == 0


def test_scenario_changes_are_reported_and_kpis_delta():
    def plan_edit(r):
        if r["state"] == "CA":                       # CA/A now needs an order
            r.update(order_now=True, order_qty=1000.0)
        if (r["state"], r["drug"]) == ("NY", "A"):
            r["order_qty"] += 0.2                    # rounding noise: not a change

    def trans_edit(r):
        if r["drug"] == "A":
            r.update(recommended="express", extra_cost_usd=25.0)
    out = _run({"service_level": 0.99}, call_tool=fake_tools(plan_edit, trans_edit))
    ch = {(c["state"], c["drug"]): c for c in out["changed"]}
    assert set(ch) == {("CA", "A"), ("NY", "A")}
    assert ch[("CA", "A")]["before"]["order_now"] is False and ch[("CA", "A")]["after"]["order_qty"] == 1000.0
    assert ch[("NY", "A")]["before"]["recommended"] == "standard" and ch[("NY", "A")]["after"]["recommended"] == "express"
    d = out["delta"]["kpis"]
    assert d["order_now"] == 1 and d["express"] == 1 and d["standard"] == -1
    assert d["extra_express_cost_usd"] == pytest.approx(25.0)
    assert d["order_value_usd"] == pytest.approx((1000.0 + 0.2) * 2.0)
    assert out["params"]["service_level"] == 0.99


def test_scenario_rows_apply_lead_delta_and_demand_scale_to_inputs():
    plan = _json([{"state": r["state"], "drug": r["drug"], **{k: r[k] for k in PLAN_KEYS}} for r in BASE])
    rows = whatif.scenario_rows(BASE, plan, [], {"lead_time_delta_days": 5, "demand_scale": 1.5})
    by = {(r["state"], r["drug"]): r for r in rows}
    assert by[("NY", "A")]["lead_time_days"] == 15 and by[("NY", "A")]["p50"] == 1350.0
    assert by[("NY", "A")]["stockout_date"] == date(2026, 1, 20)          # ISO string parsed back to a date
    assert by[("NY", "A")]["recommended"] is None and by[("NY", "A")]["unit_price"] == 2.0
    assert BASE[0]["lead_time_days"] == 10                                # baseline untouched


def test_explicit_version_and_async_call_tool():
    sync = fake_tools()

    async def acall(agent, tool, args):
        return sync(agent, tool, args)
    out = _run(version=1, call_tool=acall)
    assert out["run_id"] == "ws1-v1" and out["changed"] == []


@pytest.mark.parametrize("version,exc", [(3, LookupError), (9, LookupError)])
def test_bad_version(version, exc):
    with pytest.raises(exc):
        _run(version=version)


def test_unknown_workspace():
    with pytest.raises(LookupError):
        whatif.run_whatif(STORE, "nope", None, {}, fake_tools(), load_rows=lambda r: [])


@pytest.mark.parametrize("params", [{"service_level": 1.2}, {"review_days": 2.5}, {"demand_scale": "x"},
                                    {"bogus": 1}, {"lead_time_delta_days": -999}])
def test_bad_params(params):
    with pytest.raises(ValueError):
        _run(params)


def test_none_params_mean_default():
    out = _run({"service_level": None, "demand_scale": None})
    assert out["params"]["demand_scale"] == 1.0

"""simulate_plan: what-if over the stored run's inputs, no writes."""
import json
from datetime import date

import pytest

import tools
from shared.config import settings

FC = [{"state": "NY", "drug": "A", "quarter_start": date(2026, 1, 1), "p10": 800.0, "p50": 1000.0, "p90": 1200.0},
      {"state": "NY", "drug": "B", "quarter_start": date(2026, 1, 1), "p10": 50.0, "p50": 90.0, "p90": 160.0},
      {"state": "CA", "drug": "A", "quarter_start": date(2026, 1, 1), "p10": 9000.0, "p50": 10000.0, "p90": 12000.0}]
ST = [{"state": "NY", "drug": "A", "on_hand": 150.0, "lead_time_days": 9},
      {"state": "NY", "drug": "B", "on_hand": 5000.0, "lead_time_days": 20},
      {"state": "CA", "drug": "A", "on_hand": 1500.0, "lead_time_days": 14}]


class FakeSink:
    def __init__(self):
        self.writes = 0

    def query(self, sql, **params):
        return [dict(r) for r in (FC if "quarter_start" in sql else ST)]

    def replace_run(self, *a, **k):
        self.writes += 1


def _sim(**kw):
    sink = FakeSink()
    out = tools._simulate_plan("r1", sink, **kw)
    assert sink.writes == 0
    return out, {(r["state"], r["drug"]): r for r in out["rows"]}


def test_defaults_equal_build_plan_rows_and_json_safe():
    out, _ = _sim()
    expected, meta = tools.build_plan_rows("r1", FC, ST, settings())
    assert out["rows"] == expected and out["as_of"] == meta["as_of"]
    p = settings()["planner"]
    assert out["params"] == {"service_level": p["service_level"], "review_days": p["review_days"],
                             "lead_time_delta_days": 0, "demand_scale": 1.0}
    assert json.loads(json.dumps(out)) == out          # travels over MCP as JSON unchanged


def test_higher_service_level_raises_safety_stock_and_rop():
    _, base = _sim()
    _, hi = _sim(service_level=0.99)
    for k in base:
        assert hi[k]["safety_stock"] > base[k]["safety_stock"]
        assert hi[k]["reorder_point"] > base[k]["reorder_point"]
        assert hi[k]["stockout_date"] == base[k]["stockout_date"]      # P90 run-out does not depend on z


def test_longer_review_raises_order_qty_only():
    _, base = _sim()
    _, rv = _sim(review_days=60)
    a = ("NY", "A")
    assert rv[a]["order_qty"] > base[a]["order_qty"] and rv[a]["reorder_point"] == base[a]["reorder_point"]


def test_lead_time_delta_and_floor_at_zero():
    _, base = _sim()
    _, longer = _sim(lead_time_delta_days=10)
    assert all(longer[k]["reorder_point"] > base[k]["reorder_point"] for k in base)
    _, short = _sim(lead_time_delta_days=-14)       # lead 9 and 14 -> 0 (floored): no safety stock; lead 20 -> 6
    assert short[("NY", "A")]["safety_stock"] == 0 and short[("CA", "A")]["reorder_point"] == 0
    assert 0 < short[("NY", "B")]["safety_stock"] < base[("NY", "B")]["safety_stock"]


def test_demand_scale_moves_everything_up_and_stockout_earlier():
    _, base = _sim()
    _, up = _sim(demand_scale=1.2)
    for k in base:
        assert up[k]["avg_monthly_use"] == pytest.approx(base[k]["avg_monthly_use"] * 1.2)
        assert up[k]["reorder_point"] > base[k]["reorder_point"]
        assert up[k]["stockout_date"] <= base[k]["stockout_date"]


def test_inputs_not_mutated():
    before = [dict(r) for r in FC], [dict(r) for r in ST]
    tools.apply_overrides(FC, ST, settings(), tools.whatif_params(settings(), 0.99, 60, 5, 1.5))
    assert (FC, ST) == before


@pytest.mark.parametrize("kw", [{"service_level": 0.5}, {"service_level": 1.0}, {"review_days": 0},
                                {"review_days": 7.5}, {"lead_time_delta_days": 999}, {"demand_scale": 0.0}])
def test_out_of_range_rejected(kw):
    with pytest.raises(ValueError):
        tools.whatif_params(settings(), **kw)


def test_missing_inputs_raise():
    class Empty(FakeSink):
        def query(self, sql, **params):
            return []
    with pytest.raises(ValueError):
        tools._simulate_plan("r1", Empty())


def test_cached_inputs_read_bigquery_once_per_run_and_results_unchanged():
    class Counting(FakeSink):
        n = 0

        def query(self, sql, **params):
            Counting.n += 1
            return super().query(sql, **params)

    tools._SIM_INPUTS.clear()
    first = tools._simulate_plan("rc", Counting(), read=tools._cached_inputs)
    n = Counting.n
    again = tools._simulate_plan("rc", Counting(), service_level=0.99, demand_scale=1.2, read=tools._cached_inputs)
    assert Counting.n == n == 2                                # second what-if: no queries
    assert tools._simulate_plan("rc", Counting(), read=tools._cached_inputs)["rows"] == first["rows"]   # inputs not mutated
    assert again["rows"] != first["rows"]
    tools._SIM_INPUTS.clear()

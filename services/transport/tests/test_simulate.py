"""simulate_transport: plan rows arrive as JSON (ISO dates), nothing is written."""
import json
from datetime import date

import pytest

import tools
from shared.config import settings

BENCH = [{"mode": "truck", "cost_per_ton_mile_usd": 0.2707, "median_distance_mi": 73, "value_per_kg_usd": 65.0, "source": "s"},
         {"mode": "air", "cost_per_ton_mile_usd": 1.5429, "median_distance_mi": 679, "value_per_kg_usd": 65.0, "source": "s"}]
STOCK = [{"state": "NY", "drug": "A", "lead_time_days": 10, "unit_price": 0.5},
         {"state": "NY", "drug": "B", "lead_time_days": 3, "unit_price": 2.0}]
PLAN = [{"state": "NY", "drug": "A", "order_now": True, "order_qty": 1_000_000.0, "stockout_date": date(2026, 1, 12)},
        {"state": "NY", "drug": "B", "order_now": True, "order_qty": 5000.0, "stockout_date": date(2026, 2, 1)},
        {"state": "NY", "drug": "C", "order_now": False, "order_qty": 0.0, "stockout_date": None}]


class FakeSink:
    def __init__(self):
        self.writes = 0

    def query(self, sql, **params):
        if "transport_benchmarks" in sql:
            return [dict(r) for r in BENCH]
        if "MIN(quarter_start)" in sql:
            return [{"q": date(2026, 1, 1)}]
        return [dict(r) for r in STOCK]

    def replace_run(self, *a, **k):
        self.writes += 1


def _json(rows):
    return json.loads(json.dumps(rows, default=lambda d: d.isoformat()))


def test_json_plan_rows_equal_build_options_on_typed_rows():
    sink = FakeSink()
    out = tools._simulate_transport("r1", _json(PLAN), sink)
    cfg = settings()
    expected, _ = tools.build_options("r1", PLAN, STOCK, {b["mode"]: b for b in BENCH}, date(2026, 1, 1), cfg["transport"])
    assert out["rows"] == expected and sink.writes == 0 and out["as_of"] == "2026-01-01"
    assert json.loads(json.dumps(out)) == out


def test_lead_time_delta_shifts_days_and_can_flip_to_express():
    base = {r["drug"]: r for r in tools._simulate_transport("r1", _json(PLAN), FakeSink())["rows"]}
    late = {r["drug"]: r for r in tools._simulate_transport("r1", _json(PLAN), FakeSink(), lead_time_delta_days=28)["rows"]}
    assert late["B"]["std_days"] == base["B"]["std_days"] + 28 and late["B"]["exp_days"] == base["B"]["exp_days"] + 28
    assert base["B"]["recommended"] == "standard" and late["B"]["recommended"] == "express"


def test_lead_time_floor_zero():
    rows = tools.shift_lead_times(STOCK, -14)
    assert [r["lead_time_days"] for r in rows] == [0, 0] and STOCK[0]["lead_time_days"] == 10


def test_parse_plan_rows():
    rows = tools.parse_plan_rows([{"state": "NY", "drug": "A", "order_now": 1, "order_qty": "5", "stockout_date": "2026-03-01"},
                                  {"state": "NY", "drug": "B", "order_now": False, "order_qty": None}])
    assert rows[0]["stockout_date"] == date(2026, 3, 1) and rows[0]["order_qty"] == 5.0 and rows[0]["order_now"] is True
    assert rows[1]["stockout_date"] is None and rows[1]["order_qty"] == 0.0
    with pytest.raises(ValueError):
        tools.parse_plan_rows([{"state": "NY", "drug": "A"}])


def test_bad_delta_rejected():
    with pytest.raises(ValueError):
        tools._simulate_transport("r1", [], FakeSink(), lead_time_delta_days=999)


def test_cached_inputs_read_bigquery_once_per_run_and_results_unchanged():
    class Counting(FakeSink):
        n = 0

        def query(self, sql, **params):
            Counting.n += 1
            return super().query(sql, **params)

    tools._SIM_INPUTS.clear()
    first = tools._simulate_transport("rc", _json(PLAN), Counting(), read=tools._cached_inputs)
    n = Counting.n
    late = tools._simulate_transport("rc", _json(PLAN), Counting(), lead_time_delta_days=28, read=tools._cached_inputs)
    assert Counting.n == n == 3
    assert tools._simulate_transport("rc", _json(PLAN), Counting(), read=tools._cached_inputs)["rows"] == first["rows"]
    assert late["rows"] != first["rows"]
    tools._SIM_INPUTS.clear()


def test_compute_transport_writes_options_regression():
    """Regression: _compute_transport called an undefined `read` (NameError) after the what-if refactor."""
    class WriteSink(FakeSink):
        def query(self, sql, **params):
            if "FROM" in sql and "plan" in sql:
                return [dict(r) for r in PLAN]
            return super().query(sql, **params)

        def replace_run(self, table, run_id, rows):
            self.writes += 1
            self.rows = rows

    sink = WriteSink()
    out = tools._compute_transport("r1", sink)
    assert out["status"] == "ok" and sink.writes == 1 and out["options"] == len(sink.rows) == 2

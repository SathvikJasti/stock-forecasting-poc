"""I/O wrapper _compute_transport against an in-memory sink (guards names/paths the pure tests skip)."""
from datetime import date

import tools
from shared.bq import LocalSink

PLAN = [{"state": "NY", "drug": "A", "order_now": True, "order_qty": 1_000_000.0, "stockout_date": date(2026, 1, 12)},
        {"state": "NY", "drug": "B", "order_now": False, "order_qty": 0.0, "stockout_date": None}]
STOCK = [{"state": "NY", "drug": "A", "lead_time_days": 10, "unit_price": 0.5},
         {"state": "NY", "drug": "B", "lead_time_days": 10, "unit_price": 0.5}]
BENCH = [{"mode": "truck", "cost_per_ton_mile_usd": 0.27, "median_distance_mi": 73, "value_per_kg_usd": 65.0, "source": "s"},
         {"mode": "air", "cost_per_ton_mile_usd": 1.54, "median_distance_mi": 679, "value_per_kg_usd": 65.0, "source": "s"}]


class Sink(LocalSink):
    def __init__(self, plan=PLAN, bench=BENCH):
        super().__init__()
        self.plan, self.bench = plan, bench

    def query(self, sql, **params):
        if "MIN(quarter_start)" in sql:
            return [{"q": date(2026, 1, 1)}]
        if "transport_benchmarks" in sql:
            return self.bench
        if "order_now" in sql:
            return [dict(r) for r in self.plan]
        return [dict(r) for r in STOCK]


def test_compute_transport_writes_options():
    sink = Sink()
    out = tools._compute_transport("r1", sink)
    assert out["status"] == "ok" and out["options"] == 1 and out["as_of"] == "2026-01-01"
    assert [r["drug"] for r in sink.tables["transport_options"]] == ["A"]
    assert sink.tables["transport_options"][0]["run_id"] == "r1"


def test_compute_transport_failures():
    assert tools._compute_transport("r1", Sink(plan=[]))["status"] == "failed"
    assert tools._compute_transport("r1", Sink(bench=BENCH[:1]))["status"] == "failed"

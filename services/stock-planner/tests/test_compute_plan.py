"""I/O wrapper _compute_plan against an in-memory sink (guards names/paths the pure tests skip)."""
from datetime import date

import tools
from shared.bq import LocalSink

FC = [{"state": "NY", "drug": "A", "quarter_start": date(2026, 1, 1), "p10": 800.0, "p50": 1000.0, "p90": 1200.0},
      {"state": "NY", "drug": "B", "quarter_start": date(2026, 1, 1), "p10": 50.0, "p50": 90.0, "p90": 160.0}]
ST = [{"state": "NY", "drug": "A", "on_hand": 150.0, "lead_time_days": 9},
      {"state": "NY", "drug": "B", "on_hand": 5000.0, "lead_time_days": 20}]


class Sink(LocalSink):
    def __init__(self, fc, st):
        super().__init__()
        self.fc, self.st = fc, st

    def query(self, sql, **params):
        return [dict(r) for r in (self.fc if "forecast" in sql else self.st)]


def test_compute_plan_writes_rows():
    sink = Sink(FC, ST)
    out = tools._compute_plan("r1", sink)
    assert out["status"] == "ok" and out["plan_rows"] == 2 and out["order_now"] == 1
    assert {r["drug"] for r in sink.tables["plan"]} == {"A", "B"}
    assert all(r["run_id"] == "r1" for r in sink.tables["plan"])
    assert tools._compute_plan("r1", sink)["plan_rows"] == 2 and len(sink.tables["plan"]) == 2     # idempotent


def test_compute_plan_fails_cleanly_without_inputs():
    out = tools._compute_plan("r1", Sink([], ST))
    assert out["status"] == "failed" and "forecast=0" in out["message"]

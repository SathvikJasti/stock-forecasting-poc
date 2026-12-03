"""run_forecast_pipeline end to end with the BigQuery plumbing replaced by fakes (guards names/paths the pure tests skip)."""
import tools


class Job:
    def __init__(self, rows=()):
        self.rows, self.job_id = list(rows), "job"
        self.destination = type("D", (), {"project": "p", "dataset_id": "d", "table_id": "t"})()

    def result(self):
        return self.rows

    def cancel(self):
        pass


SUMMARY = {"forecast_rows": 8, "series": 2, "order_violations": 0, "quantile_adjusted_rows": 0, "series_with_wape": 2,
           "median_wape_approx": 0.1, "median_wape": 0.1}


def _patch(monkeypatch, keys, calls):
    def submit(sql, run_id, params=None):
        calls.append(("submit", sql[:40]))
        return Job(keys if "cached" in sql else [])

    monkeypatch.setattr(tools, "_submit", submit)
    monkeypatch.setattr(tools, "_run", lambda sql, run_id, params=None: calls.append(("run", sql[:40])) or Job())
    monkeypatch.setattr(tools, "_rows", lambda sql, run_id, params=None: [dict(SUMMARY)] if "forecast_rows" in sql else [])


def test_all_cached_skips_ai_forecast(monkeypatch):
    calls = []
    _patch(monkeypatch, [{"state": "NY", "drug": "A", "cached": True}, {"state": "NY", "drug": "B", "cached": True}], calls)
    monkeypatch.setattr(tools, "_forecast_jobs", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no AI.FORECAST expected")))
    out = tools.run_forecast_pipeline("r1")
    assert out["status"] == "ok" and out["cache_hits"] == 2 and out["cache_misses"] == 0 and out["series"] == 2


def test_misses_run_forecast_jobs_and_write(monkeypatch):
    calls = []
    _patch(monkeypatch, [{"state": "NY", "drug": "A", "cached": True}, {"state": "NY", "drug": "B", "cached": False}], calls)
    seen = {}
    monkeypatch.setattr(tools, "_forecast_jobs", lambda run_id, misses: seen.setdefault("m", misses) and (Job(), Job()))
    out = tools.run_forecast_pipeline("r1")
    assert out["cache_misses"] == 1 and out["cache_hits"] == 1 and len(seen["m"]) == 1
    assert any(c[0] == "run" for c in calls)


def test_no_demand_fails(monkeypatch):
    calls = []
    _patch(monkeypatch, [], calls)
    assert tools.run_forecast_pipeline("r1")["status"] == "failed"

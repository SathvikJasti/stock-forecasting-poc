import asyncio
import io
from datetime import date

import pytest
from openpyxl import load_workbook

import a2a_client
import pipeline
import summary
from runs import MemoryRunStore

META = {"run_id": "r1", "as_of": "2026-01-01", "service_level": 0.95, "z": 1.645, "review_days": 30,
        "benchmark_label": "benchmark: US national freight averages (BTS, CFS 2022)", "forecast_model": "TimesFM 3.0",
        "express_days": 2, "lane_distance_mi": 679.0, "lane_policy": "shared_air_median",
        "ground_note": "ground up to 150 mi = 1 d, beyond = 6 d"}


def _row(drug, state, order=False, rec=None, extra=None, so=None, **kw):
    base = {"drug": drug, "state": state, "on_hand": 1000.0, "avg_monthly_use": 300.0, "p10": 800.0, "p50": 900.0, "p90": 1000.0,
            "backtest_wape": 0.1, "safety_stock": 50.0, "reorder_point": 400.0, "order_now": order, "order_qty": 500.0 if order else 0.0,
            "stockout_date": so, "current_min": 100.0, "current_max": 2000.0, "std_days": None, "std_cost_usd": None,
            "exp_days": None, "exp_cost_usd": None, "recommended": rec, "extra_cost_usd": extra}
    base.update(kw)
    return base


PLAN = [_row("B", "NY"), _row("A", "NY", True, "express", 100.5, date(2026, 1, 20), std_days=15, std_cost_usd=10.0, exp_days=14, exp_cost_usd=110.5),
        _row("C", "NJ", True, "standard", 40.25, date(2026, 1, 10), std_days=15, std_cost_usd=10.0, exp_days=14, exp_cost_usd=50.25),
        _row("D", "CA", True, "express", 200.0, date(2026, 1, 12), std_days=15, std_cost_usd=10.0, exp_days=14, exp_cost_usd=210.0)]
FC = [{"drug": "A", "state": "NY", "quarter_start": date(2026, q, 1), "p10": 1.0, "p50": 2.0, "p90": 3.0} for q in (1, 4, 7, 10)]


def _wb():
    return load_workbook(io.BytesIO(summary.build_summary_xlsx(PLAN, FC, META)))


def test_three_tabs_in_order():
    assert _wb().sheetnames == ["Stock plan", "Forecast detail", "Sources and assumptions"]


def test_stock_plan_rows_sorted_reorders_first_by_soonest_stockout():
    ws = _wb()["Stock plan"]
    assert [ws.cell(r, 1).value for r in range(2, 6)] == ["C", "D", "A", "B"]
    assert [ws.cell(r, 11).value for r in range(2, 6)] == ["YES", "YES", "YES", "no"]


def test_last_line_is_transport_summary_per_spec():
    ws = _wb()["Stock plan"]
    last = ws.cell(ws.max_row, 1).value
    assert last == "Transport: 2 by express, 1 by standard; extra cost of express $301 (benchmark: US national freight averages)."
    assert ws.cell(ws.max_row - 1, 1).value is None            # blank row, then the line


def test_simulated_columns_labelled_and_shaded():
    ws = _wb()["Stock plan"]
    sim = [c for c in ws[1] if "SIMULATED" in str(c.value)]
    assert [c.value for c in sim] == ["Stock on hand (SIMULATED)", "Current min (SIMULATED)", "Current max (SIMULATED)"]
    for c in sim:
        assert c.fill.fgColor.rgb.endswith("FFF2CC") and ws.cell(2, c.column).fill.fgColor.rgb.endswith("FFF2CC")
    assert not ws.cell(2, 4).fill.fgColor.rgb.endswith("FFF2CC")


def test_header_frozen_formats_and_transport_labelled_as_benchmark():
    ws = _wb()["Stock plan"]
    assert ws.freeze_panes == "C2"
    heads = [c.value for c in ws[1]]
    assert "Standard cost (USD, benchmark)" in heads and "Backtest WAPE" in heads
    assert ws.cell(2, heads.index("Backtest WAPE") + 1).number_format == "0.0%"
    assert ws.cell(2, heads.index("Stockout date") + 1).number_format == "yyyy-mm-dd"
    assert "$" in ws.cell(2, heads.index("Express cost (USD, benchmark)") + 1).number_format


def test_forecast_detail_has_quarter_rows():
    ws = _wb()["Forecast detail"]
    assert [c.value for c in ws[1]] == ["Product", "State", "Quarter start", "P10", "P50", "P90"]
    assert ws.max_row == 5


def test_sources_sheet_content_and_no_calibration_dataset():
    ws = _wb()["Sources and assumptions"]
    text = " ".join(str(c.value) for row in ws.iter_rows() for c in row if c.value)
    for must in ["CMS", "Commodity Flow Survey", "Table 3-21", "SIMULATED", "95%", "not quotes", "carrier service standards"]:
        assert must.lower() in text.lower(), must
    for banned in ["calibration", "hospital"]:
        assert banned not in text.lower()


# ------------------------------------------------------------------ pipeline

def _pipeline(replies, summary_ok=True):
    store, calls = MemoryRunStore(), []
    clock = iter(range(0, 1000, 2)).__next__

    async def call(agent, msg):
        calls.append((agent, msg))
        r = replies[agent]
        if isinstance(r, Exception):
            raise r
        return r

    def build(run_id):
        if not summary_ok:
            raise RuntimeError("boom")
        return f"gs://b/output/{run_id}/summary.xlsx"

    store.create("r1", ["gs://b/raw/r1/a.xlsx"])
    return pipeline.Pipeline(store, call, build, clock=lambda: float(clock())), store, calls


OK = {"data-steward": {"status": "ok", "files": [{"file": "a.xlsx", "status": "loaded", "type": "demand", "rows_loaded": 5}]},
      "forecaster": {"status": "ok", "forecast_rows": 360, "series": 90, "median_wape": 0.09},
      "stock-planner": {"status": "ok", "plan_rows": 90, "order_now": 6},
      "transport": {"status": "ok", "options": 6, "express": 4}}


def test_pipeline_runs_steps_in_order_with_timings():
    p, store, calls = _pipeline(OK)
    r = asyncio.run(p.run("r1", ["gs://b/raw/r1/a.xlsx"]))
    assert [c[0] for c in calls] == ["data-steward", "forecaster", "stock-planner", "transport"]
    assert calls[0][1] == "run_id=r1. Process these files: gs://b/raw/r1/a.xlsx" and calls[1][1] == "run_id=r1"
    assert r["status"] == "completed" and r["output_uri"] == "gs://b/output/r1/summary.xlsx"
    assert [s["status"] for s in r["steps"]] == ["done"] * 5 and all(s["seconds"] == 2.0 for s in r["steps"])
    assert r["steps"][1]["result"]["median_wape"] == 0.09


def test_pipeline_stops_at_first_failed_agent():
    p, store, calls = _pipeline({**OK, "forecaster": {"status": "failed", "message": "no demand rows"}})
    r = asyncio.run(p.run("r1", []))
    assert r["status"] == "failed" and [c[0] for c in calls] == ["data-steward", "forecaster"]
    assert r["steps"][1]["status"] == "failed" and "no demand rows" in r["steps"][1]["message"]
    assert [s["status"] for s in r["steps"][2:]] == ["pending"] * 3


def test_pipeline_fails_when_a_file_needs_review():
    bad = {"status": "attention_needed", "files": [{"file": "a.xlsx", "status": "needs_review", "message": "low confidence"}]}
    p, store, calls = _pipeline({**OK, "data-steward": bad})
    r = asyncio.run(p.run("r1", []))
    assert r["status"] == "failed" and "low confidence" in r["steps"][0]["message"] and len(calls) == 1


def test_pipeline_records_exception_from_agent_call():
    p, store, _ = _pipeline({**OK, "transport": ConnectionError("down")})
    r = asyncio.run(p.run("r1", []))
    assert r["status"] == "failed" and "ConnectionError" in r["steps"][3]["message"]


def test_pipeline_summary_failure_is_a_failed_run():
    p, store, _ = _pipeline(OK, summary_ok=False)
    r = asyncio.run(p.run("r1", []))
    assert r["status"] == "failed" and r["steps"][4]["status"] == "failed" and r["output_uri"] is None


# ------------------------------------------------------------------ a2a helpers

def test_extract_json_variants():
    assert a2a_client.extract_json('{"a": 1}') == {"a": 1}
    assert a2a_client.extract_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert a2a_client.extract_json('Here you go: {"a": {"b": 2}} done') == {"a": {"b": 2}}
    with pytest.raises(ValueError):
        a2a_client.extract_json("no json here")


def test_agent_url_modes(monkeypatch):
    monkeypatch.delenv("AGENTS_MODE", raising=False)
    assert a2a_client.agent_url("forecaster") == "http://localhost:8102"
    monkeypatch.setenv("AGENTS_MODE", "cloud_run")
    assert a2a_client.agent_url("stock-planner") == "https://stockpoc-stock-planner-246427074276.us-central1.run.app"
    monkeypatch.setenv("AGENT_URL_TRANSPORT", "https://x.example/")
    assert a2a_client.agent_url("transport") == "https://x.example"


# ------------------------------------------------------------------ REST API

def test_api_endpoints(monkeypatch):
    from fastapi.testclient import TestClient
    import api
    import service
    store = MemoryRunStore()
    monkeypatch.setattr(service, "_store", store)
    started = {}

    def fake_start(files=None, run_id=None, **kw):
        if files == ["bad"]:
            raise ValueError("files must be .xlsx")
        store.create("r9", files or [])
        started["files"] = files
        return {"run_id": "r9", "status": "running", "files": files}
    monkeypatch.setattr(service, "start_run", fake_start)
    c = TestClient(api.app)
    assert c.get("/healthz").json() == {"status": "ok"}
    r = c.post("/runs", json={"files": ["gs://b/raw/r9/a.xlsx"]})
    assert r.status_code == 202 and r.json()["run_id"] == "r9"
    assert c.post("/runs", json={"files": ["bad"]}).status_code == 400
    assert c.get("/runs/r9").json()["status"] == "running"
    assert c.get("/runs/nope").status_code == 404
    assert c.get("/runs/r9/summary").status_code == 409               # not finished yet
    store.update("r9", status="completed", output_uri="gs://b/output/r9/summary.xlsx")
    monkeypatch.setattr(api.export, "signed_url", lambda uri: None)
    s = c.get("/runs/r9/summary").json()
    assert s["gs_uri"] == "gs://b/output/r9/summary.xlsx" and s["url"] is None and s["download"].endswith("/download")
    monkeypatch.setattr(api.gcs, "read_bytes", lambda uri: b"xlsx-bytes")
    d = c.get("/runs/r9/summary/download")
    assert d.content == b"xlsx-bytes" and "attachment" in d.headers["content-disposition"]


def test_check_uris_only_allows_project_bucket_raw_prefix():
    import service
    from shared.config import settings
    b = settings()["bucket"]
    for ext in settings()["accepted_formats"]:
        service.check_uris([f"gs://{b}/raw/r1/a{ext}", f"gs://{b}/raw/r1/A{ext.upper()}"])
    assert {".xlsx", ".csv", ".tsv", ".pdf", ".json", ".parquet"} <= set(settings()["accepted_formats"])
    for bad in [f"gs://other/raw/r1/a.xlsx", f"gs://{b}/output/r1/a.xlsx", f"gs://{b}/raw/r1/a.exe", f"gs://{b}/raw/r1/a.png"]:
        with pytest.raises(ValueError):
            service.check_uris([bad])


def test_late_by_days():
    import queries
    assert queries.late_by_days(22, 15) == 7 and queries.late_by_days(21, 15) == 6
    assert queries.late_by_days(13, 15) == 0 and queries.late_by_days(15, 15) == 0
    assert queries.late_by_days(22, None) == 0 and queries.late_by_days(None, 5) == 0

"""Phase 3.3 tests: dashboard helpers, client methods (fake transport) and an AppTest render of the Dashboard tab."""
import json
import pathlib

import httpx
import pytest

import api_client
import dashboard_util as du


def _client(handler):
    return api_client.OrchestratorClient("http://orch", transport=httpx.MockTransport(handler))


STOCKOUTS = [
    {"state": "NY", "drug": "ATORVASTAT", "stockout_date": "2026-01-20", "days_until_stockout": 19, "order_now": True, "recommended": "express", "order_qty": 1200},
    {"state": "CA", "drug": "CLOTRIMAZO", "stockout_date": "2026-01-05", "days_until_stockout": 4, "order_now": True, "recommended": "standard", "order_qty": 300},
    {"state": "NJ", "drug": "LORATADINE", "stockout_date": "2026-03-01", "days_until_stockout": 59, "order_now": False, "recommended": None, "order_qty": 0},
    {"state": "NJ", "drug": "LISINOPRIL", "stockout_date": None, "days_until_stockout": None, "order_now": False, "recommended": None, "order_qty": 0},
    {"state": "NY", "drug": "OMEPRAZOLE", "stockout_date": "2026-01-25", "days_until_stockout": 24, "order_now": False, "recommended": None, "order_qty": 0},
]
TRANSPORT = [
    {"state": "NY", "drug": "ATORVASTAT", "std_days": 9, "exp_days": 6, "days_until_stockout": 19, "std_cost_usd": 1200.0, "exp_cost_usd": 9000.0,
     "recommended": "express", "extra_cost_usd": 7800.0, "express_still_late": False},
    {"state": "CA", "drug": "CLOTRIMAZO", "std_days": 5, "exp_days": 4, "days_until_stockout": 4, "std_cost_usd": 800.0, "exp_cost_usd": 5000.0,
     "recommended": "express", "extra_cost_usd": 4200.0, "express_still_late": True},
]
DASH = {
    "workspace_id": "ws-1", "version": 2, "run_id": "run-1", "as_of": "2026-01-01",
    "notes": {"stock": "Stock levels are SIMULATED.", "transport": "Transport: benchmark, US national freight averages (BTS, CFS 2022), not quotes."},
    "kpis": {"series": 90, "order_now": 6, "stockouts_30d": 3, "express": 4, "standard": 2, "extra_express_cost_usd": 1234567.0, "order_value_usd": 98765.0, "median_wape": 0.092},
    "states": [{"state": s, "series": 30, "order_now": 2, "express": 1, "stockouts_30d": 1} for s in ("NY", "NJ", "CA")],
    "stockouts": STOCKOUTS, "transport": TRANSPORT, "risks": STOCKOUTS[:3],
    "trend": [{"version": 1, "finished_at": "2026-12-03T09:00:00Z", "series": 90, "order_now": 5, "express": 3},
              {"version": 2, "finished_at": "2026-12-03T10:00:00Z", "series": 90, "order_now": 6, "express": 4}],
    "quality": [{"file_id": "f1", "name": "demand_NY.xlsx", "kind": "demand", "rows_loaded": 1320, "rows_quarantined": 0, "mapping_source": "known layout", "top_reasons": []},
                {"file_id": "f2", "name": "stock.xlsx", "kind": "stock", "rows_loaded": 90, "rows_quarantined": 2, "mapping_source": "gemini", "top_reasons": [{"reason": "bad date", "count": 2}]}],
}
SERIES = {"state": "NY", "drug": "ATORVASTAT", "backtest_wape": 0.081,
          "history": [{"quarter_start": f"2025-{m:02d}-01", "units": 1000 + m} for m in (1, 4, 7, 10)],
          "forecast": [{"quarter_start": f"2026-{m:02d}-01", "p10": 900.0, "p50": 1000.0 + m, "p90": 1100.0} for m in (1, 4, 7, 10)]}
WHATIF = {"baseline": {"kpis": DASH["kpis"]}, "scenario": {"kpis": {**DASH["kpis"], "order_now": 8, "order_value_usd": 150000.0}},
          "delta": {"kpis": {"series": 0, "order_now": 2, "stockouts_30d": 0, "express": 0, "extra_express_cost_usd": 0, "order_value_usd": 51235.0, "median_wape": 0}},
          "changed": [{"state": "NJ", "drug": "LORATADINE", "kind": "date", "before": {"stockout_date": "2026-03-01"}, "after": {"stockout_date": "2026-02-20"}},
                      {"kind": "decision", "state": "NY", "drug": "OMEPRAZOLE", "before": {"order_now": False, "order_qty": 0, "stockout_date": "2026-01-25", "recommended": None},
                       "after": {"order_now": True, "order_qty": 500, "stockout_date": "2026-01-20", "recommended": "express"}}],
          "params": {"service_level": 0.99}}


# ----------------------------------------------------------------------------- pure helpers

def test_formatting():
    assert du.fmt_money(1234567) == "$1.2M" and du.fmt_money(12345) == "$12.3K" and du.fmt_money(950) == "$950" and du.fmt_money(None) == "–"
    assert du.fmt_pct(0.092) == "9.2%" and du.fmt_pct(None) == "–" and du.fmt_int(1234) == "1,234"
    assert du.delta_text("order_now", 2) == "+2" and du.delta_text("order_now", -3) == "-3" and du.delta_text("order_now", 0) is None
    assert du.delta_text("order_value_usd", 51235) == "+$51.2K" and du.delta_text("median_wape", 0.005) == "+0.5 pts"


def test_kpi_tiles_labels_and_values():
    tiles = du.kpi_tiles(DASH["kpis"], 30)
    assert [t["label"] for t in tiles] == ["Drugs to order now", "Possible stock-outs ≤30 days", "Express shipments", "Extra cost of express",
                                           "Order value", "Median backtest WAPE", "Series"]
    assert not any(t["label"].endswith(":") for t in tiles)
    vals = {t["key"]: t["value"] for t in tiles}
    assert vals["extra_express_cost_usd"] == "$1.2M" and vals["median_wape"] == "9.2%" and vals["order_now"] == "6"
    assert du.kpi_tiles({})[0]["value"] == "–"


def test_state_tiles():
    assert du.state_tiles(DASH["states"])[0] == {"state": "NY", "series": "30", "order_now": "2", "express": "1", "stockouts_30d": "1"}


def test_timeline_rows_window_sort_cap():
    rows = du.timeline_rows(STOCKOUTS, window_days=30, max_rows=40)
    assert [r["label"] for r in rows] == ["CA · CLOTRIMAZO", "NY · ATORVASTAT", "NY · OMEPRAZOLE"]     # earliest first; far-off and date-less dropped
    assert [r["mode"] for r in rows] == ["Standard", "Express", "No order"]
    assert len(du.timeline_rows(STOCKOUTS, 30, 2)) == 2
    assert any(r["label"] == "NJ · LORATADINE" for r in du.timeline_rows(STOCKOUTS, 90))


def test_series_options_and_default():
    opts = du.series_options(DASH)
    assert list(opts) == ["CA", "NJ", "NY"] and opts["NY"] == ["ATORVASTAT", "OMEPRAZOLE"]
    assert du.default_series(DASH, opts) == ("NY", "ATORVASTAT")
    assert du.default_series({}, {}) is None


def test_fan_data():
    fan = du.fan_data(SERIES)
    assert fan["forecast_start"] == "2026-01-01" and len(fan["history"]) == 4 and fan["forecast"][0]["p50"] == 1001
    assert du.fan_data({"history": [], "forecast": []})["forecast_start"] is None


def test_transport_helpers():
    rows = du.transport_rows(TRANSPORT + [{"state": "NJ", "drug": "X", "recommended": None}])
    assert [r["state"] for r in rows] == ["CA", "NY"]                       # most urgent first, non-orders dropped
    dots = du.transport_dots(rows)
    assert len(dots) == 6 and {d["measure"] for d in dots} == {"Standard arrival", "Express arrival", "Days until stock-out"}
    t = du.transport_table(rows)[0]
    assert t["Extra cost of express"] == "$4,200" and t["Still late"] == "Yes" and t["Recommended"] == "Express"


def test_quality_and_trend_rows():
    q = du.quality_rows(DASH["quality"])
    assert q[0]["Quarantined"] == "✓ none" and q[0]["Top reasons"] == "" and q[1]["Quarantined"] == "2" and q[1]["Top reasons"] == "bad date (2)"
    assert [t["version"] for t in du.trend_rows(DASH["trend"])] == ["v1", "v2"]


def test_whatif_helpers():
    assert du.whatif_request(0.99, 14, 3, 10) == {"service_level": 0.99, "review_days": 14, "lead_time_delta_days": 3, "demand_scale": 1.1}
    tiles = {t["key"]: t for t in du.whatif_tiles(WHATIF)}
    assert tiles["order_now"]["scenario"] == "8" and tiles["order_now"]["delta"] == "+2" and tiles["order_now"]["baseline"] == "6"
    assert tiles["series"]["delta"] is None and tiles["order_value_usd"]["delta"] == "+$51.2K"
    assert du.date_only_count(WHATIF["changed"]) == 1 and len(du.changed_rows(WHATIF["changed"])) == 1
    ch = du.changed_rows(WHATIF["changed"])[0]
    assert ch["Drug"] == "NY · OMEPRAZOLE" and "no order" in ch["Before"] and "qty 500" in ch["After"] and "express" in ch["After"]


def test_context_capping():
    rows = [{"i": i} for i in range(100)]
    ctx = du.chart_context("stockout_timeline", "Stock-out timeline", rows, {"stock": "SIMULATED"}, 40)
    assert len(ctx["rows"]) == 40 and ctx["rows_total"] == 100 and ctx["chart"] == "stockout_timeline" and ctx["notes"] == {"stock": "SIMULATED"}
    assert du.chart_question("Stock-out timeline") == "Explain this chart for a stakeholder: Stock-out timeline"


# ----------------------------------------------------------------------------- api client

def test_client_dashboard_series_whatif_chat():
    seen = []

    def handler(req: httpx.Request):
        seen.append((req.method, req.url.path, dict(req.url.params), json.loads(req.content) if req.content else None))
        if req.url.path.endswith("/dashboard"):
            return httpx.Response(200, json=DASH)
        if req.url.path.endswith("/dashboard/series"):
            return httpx.Response(200, json=SERIES)
        if req.url.path.endswith("/whatif"):
            return httpx.Response(200, json=WHATIF)
        return httpx.Response(200, json={"reply": "ok"})

    c = _client(handler)
    assert c.dashboard("ws-1", 2)["version"] == 2 and seen[-1][:3] == ("GET", "/workspaces/ws-1/dashboard", {"version": "2"})
    c.dashboard("ws-1")
    assert seen[-1][2] == {}
    assert c.series("ws-1", "NY", "ATORVASTAT", 2)["backtest_wape"] == 0.081 and seen[-1][2] == {"state": "NY", "drug": "ATORVASTAT", "version": "2"}
    c.whatif("ws-1", 2, {"service_level": 0.99, "review_days": None})
    assert seen[-1][0] == "POST" and seen[-1][3] == {"service_level": 0.99, "version": 2}
    c.workspace_ask("ws-1", "q", {"chart": "x", "rows": []})
    assert seen[-1][3] == {"workspace_id": "ws-1", "message": "q", "context": {"chart": "x", "rows": []}}
    c.workspace_ask("ws-1", "q")
    assert "context" not in seen[-1][3] and "version" not in seen[-1][3]
    c.workspace_ask("ws-1", "q", None, 2)
    assert seen[-1][3] == {"workspace_id": "ws-1", "message": "q", "version": 2}
    c.chat("run-1", "q", context={"chart": "x"})
    assert seen[-1][3]["context"] == {"chart": "x"}


@pytest.mark.parametrize("status", [404, 409])
def test_client_error_status(status):
    c = _client(lambda r: httpx.Response(status, json={"detail": "nope"}))
    with pytest.raises(api_client.ApiError) as e:
        c.dashboard("ws-1")
    assert e.value.status == status and isinstance(e.value, RuntimeError)
    import dashboard_view
    assert dashboard_view.friendly_error(e.value)


# ----------------------------------------------------------------------------- AppTest

class FakeClient:
    def __init__(self, error=None):
        self.error, self.asked, self.whatifs = error, [], []

    def list_workspaces(self):
        return [{"workspace_id": "ws-1", "title": "NY stock plan", "updated_at": "2026-12-03T10:00:00Z", "current_version": 2, "file_count": 1}]

    def get_workspace(self, ws_id):
        return {"workspace_id": ws_id, "title": "NY stock plan", "files": [], "current_version": 2,
                "versions": [{"version": 2, "status": "completed", "created_at": "2026-12-03T10:00:00Z"},
                             {"version": 1, "status": "completed", "created_at": "2026-12-03T09:00:00Z"}], "active_run": None, "pending": False}

    def get_version(self, ws_id, v):
        return {"version": v, "diff": None}

    def version_summary_bytes(self, ws_id, v):
        return b"X"

    def workspace_chat(self, ws_id):
        return []

    def workspace_ask(self, ws_id, message, context=None, version=None):
        self.asked.append((message, context))
        self.asked_version = version
        return {"reply": "Two drugs need express.", "version": 2}

    def dashboard(self, ws_id, version=None):
        if self.error:
            raise self.error
        return DASH

    def series(self, ws_id, state, drug, version=None):
        return SERIES

    def whatif(self, ws_id, version, params):
        self.whatifs.append(params)
        return WHATIF


def _app(fake):
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(str(pathlib.Path(__file__).resolve().parents[1] / "app.py"), default_timeout=60)
    at.session_state["client"] = fake
    at.session_state["view"], at.session_state["current"] = "workspace", "ws-1"
    return at.run()


def test_dashboard_tab_renders(monkeypatch):
    monkeypatch.setenv("SERVICE_NAME", "ui")
    fake = FakeClient()
    at = _app(fake)
    assert not at.exception, at.exception
    vals = {m.label: m.value for m in at.metric}
    assert vals["Extra cost of express"] == "$1.2M" and vals["Median backtest WAPE"] == "9.2%" and vals["Drugs to order now"] == "6"
    assert any("SIMULATED" in m.value for m in at.markdown)
    btn = next(b for b in at.button if b.key == "ask_ws-1_timeline")
    at = btn.click().run()
    assert not at.exception, at.exception
    msg, ctx = fake.asked[-1]
    assert msg == "Explain this chart for a stakeholder: Stock-out timeline" and ctx["chart"] == "stockout_timeline" and len(ctx["rows"]) == 3
    assert any("Two drugs need express." in i.value for i in at.info)


def test_whatif_runs_and_resets(monkeypatch):
    monkeypatch.setenv("SERVICE_NAME", "ui")
    fake = FakeClient()
    at = _app(fake)
    at = next(b for b in at.button if b.key == "wi_run_ws-1").click().run()
    assert not at.exception, at.exception
    assert fake.whatifs == [{"service_level": 0.95, "review_days": 30, "lead_time_delta_days": 0, "demand_scale": 1.0}]
    assert any(m.label == "Drugs to order now" and m.delta == "+2" for m in at.metric)
    at = next(b for b in at.button if b.key == "wi_reset_ws-1").click().run()
    assert not at.exception, at.exception


def test_dashboard_no_completed_version(monkeypatch):
    monkeypatch.setenv("SERVICE_NAME", "ui")
    at = _app(FakeClient(api_client.ApiError(409, "no completed version")))
    assert not at.exception, at.exception
    assert any("No completed version yet" in i.value for i in at.info)


def test_chart_date_is_local_midnight_so_charts_do_not_shift_a_day():
    assert du.chart_date("2026-01-02") == "2026-01-02T00:00:00"
    assert du.chart_date("2026-01-02T05:00:00") == "2026-01-02T05:00:00" and du.chart_date(None) is None


def test_trend_finished_at_is_readable():
    assert du.trend_rows(DASH["trend"])[0]["finished_at"] == "2026-12-03 09:00 UTC"
    assert du.fmt_timestamp("2026-12-03T16:41:51.664345+00:00") == "2026-12-03 16:41 UTC" and du.fmt_timestamp(None) == ""


def test_chart_context_rounds_numbers_for_display():
    rows = [{"drug": "A", "p10": 25253509.928807773, "p50": 37330156.0, "share": 0.17900294140333659, "n": 3, "ok": True}]
    ctx = du.chart_context("forecast_fan", "Forecast", rows, {"backtest_wape": "17.9%", "x": 1234.56}, 40)
    assert ctx["rows"] == [{"drug": "A", "p10": 25253510, "p50": 37330156, "share": 0.179, "n": 3, "ok": True}]
    assert ctx["notes"] == {"backtest_wape": "17.9%", "x": 1235} and rows[0]["p10"] == 25253509.928807773   # input untouched


def test_caveat_banner_keeps_simulated_and_not_quotes():
    b = du.caveat_banner({"stock": "Stock levels are SIMULATED", "transport": "benchmark: US national freight averages (BTS, CFS 2022)"})
    assert b == "Stock levels are SIMULATED · transport costs: benchmark: US national freight averages (BTS, CFS 2022), not quotes"
    assert "SIMULATED" in du.caveat_banner({"stock": "Stock levels are SIMULATED"})

"""Dashboard: compute_kpis (hand-checked), builders, REST endpoints with a fake store/sink, chat context."""
from datetime import date

import pytest

import dashboard
from workspaces import MemoryWorkspaceStore

AS_OF = date(2026, 1, 1)
CFG = {"stockout_window_days": 30, "top_risks": 2, "as_of": AS_OF}


def row(drug, state, order=False, rec=None, extra=None, so=None, qty=0.0, price=None, wape=None, **kw):
    r = {"drug": drug, "state": state, "on_hand": 100.0, "reorder_point": 50.0, "order_now": order, "order_qty": qty,
         "stockout_date": so, "recommended": rec, "extra_cost_usd": extra, "unit_price": price, "backtest_wape": wape,
         "std_days": 5, "exp_days": 2, "std_cost_usd": 10.0, "exp_cost_usd": 20.0, "express_still_late": False,
         "days_until_stockout": None, "forecast_quarter": AS_OF}
    r.update(kw)
    return r


ROWS = [row("A", "NY", True, "express", 100.0, date(2026, 1, 20), 10.0, 2.0, 0.1),
        row("B", "NY", False, None, None, None, 0.0, 2.0, 0.3),
        row("C", "NJ", True, "standard", 40.0, date(2026, 3, 10), 5.0, 3.0, 0.2),
        row("D", "CA", True, "express", 10.0, date(2026, 1, 12), 4.0, None, None)]


def test_compute_kpis_hand_checked():
    k = dashboard.compute_kpis(ROWS, CFG)
    # stock-outs within 30 d of 2026-01-01: A (19 d) and D (11 d); C is 68 d away
    assert k == {"series": 4, "order_now": 3, "stockouts_30d": 2, "express": 2, "standard": 1,
                 "extra_express_cost_usd": 110.0,           # 100 + 10 (standard C's extra cost is not counted)
                 "order_value_usd": 35.0,                   # 10*2 + 5*3; D has no price
                 "median_wape": pytest.approx(0.2)}         # median of .1 .3 .2


def test_kpis_prefer_row_days_and_handle_empty():
    r = row("X", "NY", True, "express", 1.0, date(2026, 6, 1), days_until_stockout=5)
    assert dashboard.compute_kpis([r], CFG)["stockouts_30d"] == 1
    k = dashboard.compute_kpis([], CFG)
    assert k["series"] == 0 and k["median_wape"] is None and k["order_value_usd"] == 0


def test_builders():
    st = dashboard.states(ROWS, CFG)
    assert st == [{"state": "CA", "series": 1, "order_now": 1, "express": 1, "stockouts_30d": 1},
                  {"state": "NJ", "series": 1, "order_now": 1, "express": 0, "stockouts_30d": 0},
                  {"state": "NY", "series": 2, "order_now": 1, "express": 1, "stockouts_30d": 1}]
    so = dashboard.stockouts(ROWS, AS_OF)
    assert [(s["drug"], s["days_until_stockout"]) for s in so] == [("D", 11), ("A", 19), ("C", 68)]
    assert [t["drug"] for t in dashboard.transport_rows(ROWS, AS_OF)] == ["D", "A", "C"]
    assert [r["drug"] for r in dashboard.risks(ROWS, AS_OF, 2)] == ["D", "A"]
    q = dashboard.quality([{"file_id": "f", "name": "n.xlsx", "kind": "demand", "rows_loaded": 9, "rows_quarantined": 4,
                            "quality": {"mapping": {"source": "layout"},
                                        "quarantine_reasons": {"a": 1, "b": 5, "c": 2, "d": 3}}}])
    assert q[0]["mapping_source"] == "layout" and q[0]["top_reasons"] == [
        {"reason": "b", "rows": 5}, {"reason": "d", "rows": 3}, {"reason": "c", "rows": 2}]
    n = dashboard.notes()
    assert "SIMULATED" in n["stock"] and "BTS" in n["transport"]


class FakeSink:
    def __init__(self):
        self.calls = []

    def query(self, sql, **params):
        self.calls.append(sql)
        if "d" in params and params["d"][1] == "NOPE":
            return []
        if ".demand`" in sql:
            return [{"quarter_start": date(2025, q, 1), "units": 10.0 * q} for q in (10, 7, 4, 1)]   # newest first
        if "SELECT quarter_start, p10" in sql:
            if params["d"][1] == "NOPE":
                return []
            return [{"quarter_start": date(2026, 1, 1), "p10": 1.0, "p50": 2.0, "p90": 3.0, "backtest_wape": 0.12}]
        if "rs" in params:                       # plan_rows_many: one query for several runs
            return [{**r, "run_id": rid} for rid in params["rs"][1] for r in ROWS]
        return [dict(r) for r in ROWS]


@pytest.fixture
def store():
    ws = MemoryWorkspaceStore()
    w = ws.create_workspace("t")["workspace_id"]
    ws.put_file(w, file_id="f1", name="d.xlsx", gcs_uri="gs://b/raw/x", status="ready", kind="demand",
                rows_loaded=3, rows_quarantined=1,
                quality={"mapping": {"source": "gemini"}, "quarantine_reasons": {"r": 1}})
    for _ in range(2):
        v = ws.add_version(w, ["f1"], "files")
        ws.update_version(w, v["version"], status="completed", finished_at="2026-01-01T00:00:00+00:00")
    ws.add_version(w, ["f1"], "files")          # v3 still running
    dashboard.clear_cache()
    return ws, w


def test_build_dashboard_shape_and_cache(store):
    ws, w = store
    sink = FakeSink()
    d = dashboard.build_dashboard(ws, w, None, sink)
    assert d["version"] == 2 and d["run_id"] == f"{w}-v2" and d["as_of"] == "2026-01-01"
    assert d["kpis"]["order_now"] == 3 and d["states"][0]["state"] == "CA"
    assert [t["version"] for t in d["trend"]] == [1, 2] and d["trend"][1]["express"] == 2
    assert d["quality"][0]["name"] == "d.xlsx"
    n = len(sink.calls)
    assert dashboard.build_dashboard(ws, w, 2, sink) is d and len(sink.calls) == n      # cached
    with pytest.raises(LookupError):
        dashboard.build_dashboard(ws, w, 3, sink)
    with pytest.raises(KeyError):
        dashboard.build_dashboard(ws, w, 9, sink)


def test_build_series(store):
    ws, w = store
    s = dashboard.build_series(ws, w, "ny", "A", None, FakeSink())
    assert [h["quarter_start"] for h in s["history"]] == ["2025-01-01", "2025-04-01", "2025-07-01", "2025-10-01"]
    assert s["forecast"] == [{"quarter_start": "2026-01-01", "p10": 1.0, "p50": 2.0, "p90": 3.0}]
    assert s["backtest_wape"] == 0.12 and s["state"] == "NY"


@pytest.fixture
def client(monkeypatch, store):
    from fastapi.testclient import TestClient
    import api
    import service
    ws, w = store
    sink = FakeSink()
    monkeypatch.setattr(service, "_ws_store", ws)
    monkeypatch.setattr(dashboard, "_sink", lambda s: sink)
    return TestClient(api.app), w, ws


def test_rest_dashboard_and_series(client):
    c, w, ws = client
    d = c.get(f"/workspaces/{w}/dashboard").json()
    assert d["version"] == 2 and set(d) >= {"workspace_id", "version", "run_id", "as_of", "notes", "kpis", "states",
                                             "stockouts", "transport", "risks", "trend", "quality"}
    assert c.get(f"/workspaces/{w}/dashboard?version=1").json()["version"] == 1
    assert c.get("/workspaces/ws-none/dashboard").status_code == 404
    assert c.get(f"/workspaces/{w}/dashboard?version=9").status_code == 404
    assert c.get(f"/workspaces/{w}/dashboard?version=3").status_code == 409
    s = c.get(f"/workspaces/{w}/dashboard/series", params={"state": "NY", "drug": "A"}).json()
    assert set(s) >= {"state", "drug", "history", "forecast", "backtest_wape"}
    assert c.get(f"/workspaces/{w}/dashboard/series", params={"state": "NY", "drug": "NOPE"}).status_code == 404
    other = ws.create_workspace("empty")["workspace_id"]
    assert c.get(f"/workspaces/{other}/dashboard").status_code == 409


def test_rest_whatif_route(client, monkeypatch):
    import sys
    import types
    c, w, ws = client
    seen = {}

    def run_whatif(store, wid, version, params):
        seen.update(wid=wid, version=version, params=params)
        return {"baseline": {}, "scenario": {}, "delta": {}, "changed": [], "params": params}
    monkeypatch.setitem(sys.modules, "whatif", types.SimpleNamespace(run_whatif=run_whatif))
    r = c.post(f"/workspaces/{w}/whatif", json={"service_level": 0.99, "demand_scale": 1.1})
    assert r.status_code == 200 and seen == {"wid": w, "version": 2, "params": {"service_level": 0.99, "demand_scale": 1.1}}
    assert c.post(f"/workspaces/{w}/whatif", json={"version": 1}).status_code == 200 and seen["version"] == 1
    assert c.post(f"/workspaces/{w}/whatif", json={"version": 3}).status_code == 409
    assert c.post(f"/workspaces/{w}/whatif", json={"version": 8}).status_code == 404
    assert c.post("/workspaces/ws-none/whatif", json={}).status_code == 404


def test_chat_context_capped_and_persisted(client, monkeypatch):
    import api
    c, w, ws = client
    seen = []

    async def fake_ask(sid, text):
        seen.append(text)
        return "ok"
    monkeypatch.setattr(api, "ask_agent", fake_ask)
    ctx = {"chart": "stockouts", "title": "Stock-out timeline", "rows": [{"i": i} for i in range(100)], "notes": {"a": 1}}
    assert c.post("/chat", json={"workspace_id": w, "message": "explain", "context": ctx}).status_code == 200
    assert "[Chart data" in seen[0] and '"i": 59' in seen[0] and '"i": 60' not in seen[0] and "showing 60 of 100" in seen[0]
    msgs = c.get(f"/workspaces/{w}/chat").json()["messages"]
    assert msgs[0]["content"] == "explain (about chart: Stock-out timeline)"
    assert msgs[1]["content"] == "ok"
    c.post("/chat", json={"workspace_id": w, "message": "plain"})
    assert "[Chart data" not in seen[1]


def test_trend_reads_older_versions_in_one_query(store):
    ws, w = store
    for _ in range(3):
        v = ws.add_version(w, ["f1"], "files")
        ws.update_version(w, v["version"], status="completed", finished_at="2026-01-02T00:00:00+00:00")
    sink = FakeSink()
    d = dashboard.build_dashboard(ws, w, None, sink)
    assert [t["version"] for t in d["trend"]] == [1, 2, 4, 5, 6]
    assert all(t["order_now"] == d["kpis"]["order_now"] for t in d["trend"])
    multi = [c for c in sink.calls if "UNNEST(@rs)" in c]
    assert len(multi) == 1 and len(sink.calls) == 2          # current version + one query for all older versions
    dashboard.build_dashboard(ws, w, 5, sink)
    assert len(sink.calls) == 3                               # v5 rows only; trend KPIs come from the cache

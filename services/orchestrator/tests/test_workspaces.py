"""Workspaces: store, WorkspaceManager (debounce / supersede / empty) over a fake MCP, REST, version workbook tabs."""
import asyncio
import io
import json
import threading
import time

import pytest
from openpyxl import load_workbook

import diff as diffmod
import summary
from manager import WorkspaceManager
from pipeline import VersionPipeline
from runs import MemoryRunStore, RunEvents
from workspaces import BigQueryWorkspaceStore, MemoryWorkspaceStore, write_sql

from test_orchestrator import FC, META, PLAN

BUCKET = "bkt"
FID = {"demand_NY.xlsx": "a" * 16, "demand_CA.xlsx": "b" * 16, "stock_levels.xlsx": "c" * 16, "bad.xlsx": "d" * 16,
       "stock_levels_update.xlsx": "e" * 16}
KIND = {"demand_NY.xlsx": "demand", "demand_CA.xlsx": "demand", "stock_levels.xlsx": "stock", "bad.xlsx": None,
        "stock_levels_update.xlsx": "stock"}


def uri(ws, name):
    return f"gs://{BUCKET}/raw/{ws}/{FID[name]}__{name}"


class FakeMCP:
    """call_tool(agent, tool, args, on_progress). gate: tool name -> threading.Event to wait for before replying."""

    def __init__(self):
        self.calls, self.gate, self.entered, self.fail = [], {}, {}, {}

    async def __call__(self, agent, tool, args, on_progress=None):
        self.calls.append((agent, tool, dict(args)))
        self.entered.setdefault(tool, threading.Event()).set()
        g = self.gate.get(tool)
        while g is not None and not g.is_set():
            await asyncio.sleep(0.01)
        if tool in self.fail:
            raise self.fail[tool]
        if on_progress:
            on_progress(1, 1, f"{tool} done")
        if tool == "ingest_file":
            name = args["gcs_uri"].rsplit("__", 1)[1]
            if name == "bad.xlsx":
                return {"status": "needs_review", "file_id": args["file_id"], "message": "low confidence on units",
                        "mapping": {"source": "gemini", "fields": {}}, "llm_calls": 1, "llm_tokens": 300}
            st = ["CA"] if "CA" in name else ["NY"] if "NY" in name else ["NY", "CA"]
            return {"status": "ok", "file_id": args["file_id"], "name": name, "kind": KIND[name], "states": st,
                    "rows_loaded": 10, "rows_quarantined": 1, "quarantine_reasons": {"units missing": 1},
                    "mapping": {"source": "layout", "fields": {"units": {"header": "Units", "confidence": 0.99}}},
                    "llm_calls": 0, "llm_tokens": 0}
        if tool == "assemble_run":
            return {"status": "ok", "demand_rows": 20, "stock_rows": 5, "series": 5, "overlaps": []}
        if tool == "run_forecast_pipeline":
            return {"status": "ok", "forecast_rows": 20, "series": 5, "cache_hits": 3, "cache_misses": 2}
        if tool == "compute_plan":
            return {"status": "ok", "plan_rows": 5, "order_now": 1}
        return {"status": "ok", "options": 1, "express": 1}

    def tools(self):
        return [c[1] for c in self.calls]


def make(debounce=0.15):
    ws, runs, mcp = MemoryWorkspaceStore(), MemoryRunStore(), FakeMCP()
    infos = []

    def build(run_id, info):
        infos.append(info)
        d = diffmod.first_version(info["version"]) if not info["prev_run_id"] else \
            diffmod.compute_diff([{"state": "CA", "drug": "X", "order_now": False}], [], {}, info["prev_version"], info["version"])
        return f"gs://{BUCKET}/output/{run_id}/summary.xlsx", d

    vp = VersionPipeline(runs, ws, mcp, build, events=RunEvents())
    m = WorkspaceManager(ws, vp, debounce_s=debounce, bucket=BUCKET, read_bytes=lambda u: b"bytes")
    return m, ws, runs, mcp, infos


def new_ws(ws):
    return ws.create_workspace("Demo")["workspace_id"]


# ------------------------------------------------------------------ manager

def test_files_pending_at_once_then_one_debounced_version():
    m, ws, runs, mcp, infos = make()
    w = new_ws(ws)
    out = m.add_files(w, [uri(w, "demand_NY.xlsx")])
    assert out == [{"file_id": FID["demand_NY.xlsx"], "name": "demand_NY.xlsx", "status": "pending"}]
    assert m.view(w)["pending"] is True and m.view(w)["files"][0]["status"] == "pending"
    time.sleep(0.05)
    m.add_files(w, [uri(w, "stock_levels.xlsx")])               # inside the debounce window
    assert m.wait_idle(w, 10)
    vs = ws.versions(w)
    assert len(vs) == 1 and vs[0]["status"] == "completed" and vs[0]["run_id"] == f"{w}-v1"
    assert vs[0]["file_ids"] == [FID["demand_NY.xlsx"], FID["stock_levels.xlsx"]]
    assert vs[0]["trigger"] == "added demand_NY.xlsx; added stock_levels.xlsx"
    assert vs[0]["diff"]["first_version"] is True and vs[0]["output_uri"].endswith(f"{w}-v1/summary.xlsx")
    assert mcp.tools() == ["ingest_file", "ingest_file", "assemble_run", "run_forecast_pipeline", "compute_plan",
                           "compute_transport"]
    assert mcp.calls[2][2] == {"run_id": f"{w}-v1", "workspace_id": w, "file_ids": vs[0]["file_ids"]}
    f = ws.get_file(w, FID["demand_NY.xlsx"])
    assert f["status"] == "ready" and f["kind"] == "demand" and f["states"] == ["NY"] and f["rows_loaded"] == 10
    assert f["quality"]["quarantine_reasons"] == {"units missing": 1} and f["quality"]["mapping"]["source"] == "layout"
    v = m.view(w)
    assert v["current_version"] == 1 and v["pending"] is False and v["active_run"] is None
    assert ws.get_workspace(w)["current_version"] == 1
    r = runs.get(f"{w}-v1")
    assert r["status"] == "completed" and [s["step"] for s in r["steps"]] == ["ingest", "assemble", "forecast", "plan",
                                                                             "transport", "summary"]
    assert r["steps"][2]["result"]["cache_hits"] == 3 and r["steps"][2]["result"]["cache_misses"] == 2
    assert r["steps"][0]["result"]["ingested"] == 2
    assert infos[0]["files"][0]["name"] == "demand_NY.xlsx" and infos[0]["title"] == "Demo"


def test_second_version_ingests_only_new_files_and_diffs_previous():
    m, ws, runs, mcp, infos = make(0.05)
    w = new_ws(ws)
    m.add_files(w, [uri(w, "demand_NY.xlsx"), uri(w, "demand_CA.xlsx"), uri(w, "stock_levels.xlsx")])
    assert m.wait_idle(w, 10)
    mcp.calls.clear()
    res = m.remove_file(w, FID["demand_CA.xlsx"])
    assert res["status"] == "removed"
    pending, run = m.activity(w)
    assert pending is True                                        # UI keeps polling after DELETE
    assert m.wait_idle(w, 10)
    v2 = ws.get_version(w, 2)
    assert v2["status"] == "completed" and v2["trigger"] == "removed demand_CA.xlsx"
    assert v2["file_ids"] == [FID["demand_NY.xlsx"], FID["stock_levels.xlsx"]]
    assert "ingest_file" not in mcp.tools()                       # nothing new to read
    assert infos[-1]["prev_version"] == 1 and infos[-1]["prev_run_id"] == f"{w}-v1"
    assert v2["diff"]["counts"]["series_removed"] == 1
    view = m.view(w)
    assert [x["version"] for x in view["versions"]] == [2, 1]
    assert view["versions"][0]["headline"].startswith("v2 vs v1") and "items" not in view["versions"][0]
    assert view["versions"][0]["counts"]["series_removed"] == 1 and "diff" not in view["versions"][0]
    assert [f["name"] for f in view["files"]] == ["demand_NY.xlsx", "stock_levels.xlsx"]   # removed files hidden


def test_newer_change_supersedes_running_version():
    m, ws, runs, mcp, infos = make(0.05)
    w = new_ws(ws)
    mcp.gate["run_forecast_pipeline"] = threading.Event()
    m.add_files(w, [uri(w, "demand_NY.xlsx"), uri(w, "demand_CA.xlsx"), uri(w, "stock_levels.xlsx")])
    assert mcp.entered.setdefault("run_forecast_pipeline", threading.Event()).wait(10)
    pending, run = m.activity(w)
    assert pending is False and run == {"run_id": f"{w}-v1", "status": "running", "version": 1}
    m.remove_file(w, FID["demand_CA.xlsx"])
    pending, run = m.activity(w)
    assert pending is True and run["run_id"] == f"{w}-v1"
    mcp.gate["run_forecast_pipeline"].set()
    assert m.wait_idle(w, 10)
    v1, v2 = ws.get_version(w, 1), ws.get_version(w, 2)
    assert v1["status"] == "superseded" and v2["status"] == "completed"
    assert v2["trigger"] == "added demand_NY.xlsx, demand_CA.xlsx, stock_levels.xlsx; removed demand_CA.xlsx"
    assert runs.get(f"{w}-v1")["status"] == "superseded"
    assert [s["status"] for s in runs.get(f"{w}-v1")["steps"]][3:] == ["skipped"] * 3
    assert m.view(w)["current_version"] == 2
    assert infos[-1]["prev_run_id"] is None                       # v1 never completed: v2 is a first version


def test_no_demand_files_left_gives_empty_version_without_pipeline():
    m, ws, runs, mcp, infos = make(0.05)
    w = new_ws(ws)
    m.add_files(w, [uri(w, "demand_NY.xlsx"), uri(w, "stock_levels.xlsx")])
    assert m.wait_idle(w, 10)
    mcp.calls.clear()
    m.remove_file(w, FID["demand_NY.xlsx"])
    assert m.wait_idle(w, 10)
    assert ws.get_version(w, 2)["status"] == "empty" and mcp.calls == []
    m.remove_file(w, FID["stock_levels.xlsx"])                    # nothing left at all
    assert m.wait_idle(w, 10)
    v3 = ws.get_version(w, 3)
    assert v3["status"] == "empty" and v3["file_ids"] == [] and runs.get(v3["run_id"]) is None
    assert m.view(w)["current_version"] == 1


def test_stock_only_after_ingest_is_empty():
    m, ws, runs, mcp, infos = make(0.05)
    w = new_ws(ws)
    m.add_files(w, [uri(w, "stock_levels.xlsx")])
    assert m.wait_idle(w, 10)
    v = ws.get_version(w, 1)
    assert v["status"] == "empty" and mcp.tools() == ["ingest_file"]
    assert runs.get(v["run_id"])["status"] == "empty"
    assert "no demand files" in runs.get(v["run_id"])["steps"][0]["message"]


def test_needs_review_file_is_excluded_and_llm_usage_counted():
    m, ws, runs, mcp, infos = make(0.05)
    w = new_ws(ws)
    m.add_files(w, [uri(w, "demand_NY.xlsx"), uri(w, "bad.xlsx"), uri(w, "stock_levels.xlsx")])
    assert m.wait_idle(w, 10)
    v = ws.get_version(w, 1)
    assert v["status"] == "completed" and FID["bad.xlsx"] not in v["file_ids"]
    assert ws.get_file(w, FID["bad.xlsx"])["status"] == "needs_review"
    assert ws.get_file(w, FID["bad.xlsx"])["quality"]["message"] == "low confidence on units"
    assert v["llm_calls"] == 1 and v["llm_tokens"] == 300
    step = runs.get(v["run_id"])["steps"][0]
    assert step["status"] == "done" and "bad.xlsx: needs review" in step["message"]


def test_ingest_call_error_fails_version_and_keeps_file_pending():
    m, ws, runs, mcp, infos = make(0.05)
    w = new_ws(ws)
    mcp.fail["ingest_file"] = ConnectionError("steward down")
    m.add_files(w, [uri(w, "demand_NY.xlsx")])
    assert m.wait_idle(w, 10)
    assert ws.get_version(w, 1)["status"] == "failed" and ws.get_file(w, FID["demand_NY.xlsx"])["status"] == "pending"
    assert "steward down" in runs.get(f"{w}-v1")["steps"][0]["message"]
    del mcp.fail["ingest_file"]
    m.add_files(w, [uri(w, "stock_levels.xlsx")])                 # next change retries the pending file
    assert m.wait_idle(w, 10)
    assert ws.get_version(w, 2)["status"] == "completed" and ws.get_file(w, FID["demand_NY.xlsx"])["status"] == "ready"


def test_readding_ready_file_is_noop_and_removed_file_can_come_back_last():
    m, ws, runs, mcp, infos = make(0.05)
    w = new_ws(ws)
    m.add_files(w, [uri(w, "demand_NY.xlsx"), uri(w, "stock_levels.xlsx")])
    assert m.wait_idle(w, 10)
    out = m.add_files(w, [uri(w, "demand_NY.xlsx")])
    assert out[0]["status"] == "ready" and m.activity(w) == (False, None) and len(ws.versions(w)) == 1
    m.remove_file(w, FID["demand_NY.xlsx"])
    m.add_files(w, [uri(w, "demand_NY.xlsx")])
    assert m.wait_idle(w, 10)
    v = ws.versions(w)[0]
    assert v["version"] == 2 and v["file_ids"] == [FID["stock_levels.xlsx"], FID["demand_NY.xlsx"]]


def test_uri_checks_and_file_id_fallback():
    m, ws, *_ = make()
    w = new_ws(ws)
    for bad in [f"gs://other/raw/{w}/{'a' * 16}__x.xlsx", f"gs://{BUCKET}/raw/ws-other/{'a' * 16}__x.xlsx",
                f"gs://{BUCKET}/raw/{w}/sub/x.xlsx"]:
        with pytest.raises(ValueError):
            m.parse_uri(w, bad)
    import hashlib
    assert m.parse_uri(w, f"gs://{BUCKET}/raw/{w}/plain.xlsx") == (hashlib.sha256(b"bytes").hexdigest()[:16], "plain.xlsx")
    with pytest.raises(KeyError):
        m.remove_file(w, "nope")


# ------------------------------------------------------------------ store write-behind

class FakeSink:
    def __init__(self):
        self.writes = []
        from google.cloud import bigquery
        self.bq = bigquery
        self.client = self

    def query(self, sql, job_config=None, **kw):     # sink.query (reads) and client.query (writes)
        if job_config is not None and kw == {}:
            rows = json.loads(job_config.query_parameters[0].value)
            self.writes.append((sql.split()[0], sql, rows))
            return self
        return []

    def result(self):
        return self

    def ensure_table(self, name):
        pass

    def _write(self, start):
        return start()


def test_bigquery_store_coalesces_writes_and_flushes():
    sink = FakeSink()
    st = BigQueryWorkspaceStore(sink, write_interval_s=60)      # the writer may write once, then waits 60 s per table
    w = st.create_workspace("T")["workspace_id"]
    for i in range(5):
        st.update_workspace(w, title=f"T{i}")
    st.put_file(w, file_id="f1", name="a.xlsx", gcs_uri="gs://x", status="pending", added_at="2026-01-01T00:00:00.000000+00:00")
    st.update_file(w, "f1", status="ready", quality={"mapping": {"source": "layout"}}, states=["NY"])
    v = st.add_version(w, ["f1"], "added a.xlsx")
    st.update_version(w, v["version"], status="completed", diff={"headline": "x"})
    st.add_chat(w, "user", "hi", 1)
    st.add_chat(w, "assistant", "hello", 1)
    st.flush()
    assert st.pending_writes() == 0
    by_table = {}
    for kind, sql, rows in sink.writes:
        name = next(t for t in ("workspace_files", "workspaces", "versions", "chat_messages") if f".{t}`" in sql)
        by_table.setdefault(name, []).append((kind, rows))
    assert all(len(v) <= 2 for v in by_table.values())           # <= 1 background write + 1 flush per table
    last_ws = by_table["workspaces"][-1][1]
    assert len(last_ws) == 1 and last_ws[0]["title"] == "T4"      # latest state only
    f = by_table["workspace_files"][-1][1][0]
    assert f["status"] == "ready" and f["states"] == ["NY"] and f["quality"] == {"mapping": {"source": "layout"}}
    assert by_table["versions"][-1][1][0]["status"] == "completed"
    chats = [r for _, rows in by_table["chat_messages"] for r in rows]
    assert [c["content"] for c in chats] == ["hi", "hello"] and by_table["chat_messages"][0][0] == "INSERT"


def test_write_sql_shapes():
    s = write_sql("workspace_files")
    assert s.startswith("MERGE `") and "ON T.`workspace_id` = S.`workspace_id` AND T.`file_id` = S.`file_id`" in s
    assert "JSON_QUERY_ARRAY(x, '$.states')" in s and "TIMESTAMP(LAX_STRING(x['added_at']))" in s
    assert "`file_id` = S.`file_id`" not in s.split("UPDATE SET")[1].split("WHEN NOT")[0]
    assert write_sql("chat_messages").startswith("INSERT INTO `")


# ------------------------------------------------------------------ REST

@pytest.fixture
def client(monkeypatch):
    from fastapi.testclient import TestClient
    import api
    import service
    m, ws, runs, mcp, infos = make(0.05)
    events = m.pipeline.events
    monkeypatch.setattr(service, "_ws_store", ws)
    monkeypatch.setattr(service, "_manager", m)
    monkeypatch.setattr(service, "_store", runs)
    monkeypatch.setattr(service, "_events", events)
    return TestClient(api.app), m, ws


def test_rest_workspace_flow(client, monkeypatch):
    import api
    c, m, ws = client
    w = c.post("/workspaces", json={"title": "My plan"}).json()
    wid = w["workspace_id"]
    assert wid.startswith("ws-") and w["title"] == "My plan" and w["files"] == [] and w["versions"] == []
    assert w["current_version"] is None and w["active_run"] is None and w["pending"] is False
    assert c.post("/workspaces").status_code == 200                    # title optional, no body
    lst = c.get("/workspaces").json()
    assert {x["workspace_id"] for x in lst} >= {wid} and set(lst[0]) >= {"workspace_id", "title", "updated_at",
                                                                       "current_version", "file_count"}
    assert c.patch(f"/workspaces/{wid}", json={"title": "Renamed"}).json()["title"] == "Renamed"
    r = c.post(f"/workspaces/{wid}/files", json={"gcs_uris": [uri(wid, "demand_NY.xlsx"), uri(wid, "demand_CA.xlsx"),
                                                              uri(wid, "stock_levels.xlsx")]})
    assert r.status_code == 202 and [f["status"] for f in r.json()["files"]] == ["pending"] * 3
    g = c.get(f"/workspaces/{wid}").json()
    assert g["pending"] is True and {f["status"] for f in g["files"]} == {"pending"}
    assert c.post(f"/workspaces/{wid}/files", json={"gcs_uris": ["gs://elsewhere/x.xlsx"]}).status_code == 400
    assert m.wait_idle(wid, 10)
    g = c.get(f"/workspaces/{wid}").json()
    assert g["current_version"] == 1 and g["pending"] is False and g["versions"][0]["status"] == "completed"
    f0 = g["files"][0]
    assert {"file_id", "name", "status", "kind", "states", "rows_loaded", "rows_quarantined", "quality"} <= set(f0)
    assert set(f0["quality"]) >= {"mapping", "quarantine_reasons", "message"}
    v0 = g["versions"][0]
    assert {"version", "status", "created_at", "trigger", "llm_calls", "headline", "counts", "run_id"} <= set(v0)
    ev = c.get(f"/runs/{v0['run_id']}/events").json()
    assert ev["status"] == "completed" and {e["step"] for e in ev["events"]} >= {"ingest", "assemble", "summary"}
    # DELETE -> 202, pending until v2 is done
    d = c.delete(f"/workspaces/{wid}/files/{FID['demand_CA.xlsx']}")
    assert d.status_code == 202 and d.json()["status"] == "removed"
    g = c.get(f"/workspaces/{wid}").json()
    assert g["pending"] is True or (g["active_run"] or {}).get("status") == "running"
    assert c.delete(f"/workspaces/{wid}/files/{FID['demand_CA.xlsx']}").status_code == 404
    assert m.wait_idle(wid, 10)
    v2 = c.get(f"/workspaces/{wid}/versions/2").json()
    assert v2["diff"]["counts"]["series_removed"] == 1 and v2["diff"]["items"][0]["type"] == "series_removed"
    assert {"severity", "text", "state", "drug", "before", "after"} <= set(v2["diff"]["items"][0])
    assert [f["name"] for f in v2["files"]] == ["demand_NY.xlsx", "stock_levels.xlsx"]
    assert c.get(f"/workspaces/{wid}/versions/9").status_code == 404
    monkeypatch.setattr(api.gcs, "read_bytes", lambda u: b"xlsx")
    dl = c.get(f"/workspaces/{wid}/versions/2/summary/download")
    assert dl.content == b"xlsx" and f"{wid}_v2.xlsx" in dl.headers["content-disposition"]
    assert c.get("/workspaces/ws-nope").status_code == 404
    assert c.get("/workspaces/ws-nope/chat").status_code == 404


def test_rest_chat_persists_with_version(client, monkeypatch):
    import api
    c, m, ws = client
    wid = c.post("/workspaces", json={}).json()["workspace_id"]
    seen = []

    async def fake_ask(sid, text):
        seen.append((sid, text))
        return "answer"
    monkeypatch.setattr(api, "ask_agent", fake_ask)
    r = c.post("/chat", json={"workspace_id": wid, "message": "hi"}).json()
    assert r["version"] is None and "no completed version" in r["reply"] and seen == []
    m.add_files(wid, [uri(wid, "demand_NY.xlsx"), uri(wid, "stock_levels.xlsx")])
    assert m.wait_idle(wid, 10)
    r = c.post("/chat", json={"workspace_id": wid, "message": "what changed?"}).json()
    assert r == {"reply": "answer", "version": 1, "run_id": f"{wid}-v1"}
    assert seen[0][0] == f"ws:{wid}" and f"Current run_id: {wid}-v1" in seen[0][1] and "current version: v1" in seen[0][1]
    h = c.get(f"/workspaces/{wid}/chat").json()
    assert [(x["role"], x["version"]) for x in h["messages"]] == [("user", None), ("assistant", None), ("user", 1),
                                                                   ("assistant", 1)]
    assert h["messages"][-1]["content"] == "answer"
    # back-compat
    r = c.post("/chat", json={"run_id": "run-x", "message": "q"}).json()
    assert r["reply"] == "answer" and r["session_id"].startswith("run-x-")
    assert c.post("/chat", json={"message": "q"}).status_code == 400
    assert c.post("/chat", json={"workspace_id": "ws-none", "message": "q"}).status_code == 404
    # explicit version: answers about that version's run_id and persists with it; unknown version -> 404
    r = c.post("/chat", json={"workspace_id": wid, "message": "about v1", "version": 1}).json()
    assert r["version"] == 1 and r["run_id"] == f"{wid}-v1" and f"Current run_id: {wid}-v1" in seen[-1][1]
    assert c.get(f"/workspaces/{wid}/chat").json()["messages"][-1]["version"] == 1
    assert c.post("/chat", json={"workspace_id": wid, "message": "q", "version": 9}).status_code == 404


def test_version_changes_tool():
    import queries
    m, ws, *_ = make(0.05)
    w = new_ws(ws)
    assert queries.version_changes(ws, w)["status"] == "no_completed_version"
    m.add_files(w, [uri(w, "demand_NY.xlsx"), uri(w, "stock_levels.xlsx")])
    assert m.wait_idle(w, 10)
    m.add_files(w, [uri(w, "demand_CA.xlsx")])
    assert m.wait_idle(w, 10)
    r = queries.version_changes(ws, w)
    assert r["version"] == 2 and r["compared_with_version"] == 1 and r["headline"].startswith("v2 vs v1")
    assert r["changes"][0]["type"] == "series_removed" and r["versions"][0]["trigger"] == "added demand_CA.xlsx"
    assert queries.version_changes(ws, "ws-none")["status"] == "unknown_workspace"


# ------------------------------------------------------------------ workbook tabs

def test_version_workbook_tabs():
    d = diffmod.compute_diff([{"state": "CA", "drug": "X", "order_now": True, "order_qty": 5, "recommended": "express"},
                              {"state": "NY", "drug": "A", "order_now": False}],
                             [{"state": "NY", "drug": "A", "order_now": True, "order_qty": 500}], {}, 1, 2)
    files = [{"file_id": "a" * 16, "name": "demand_NY.xlsx", "kind": "demand", "states": ["NY"], "rows_loaded": 44,
              "rows_quarantined": 2, "quality": {"quarantine_reasons": {"units missing": 2}, "message": None,
                                                 "mapping": {"source": "gemini", "fields": {"units": {"header": "Units Reimbursed", "confidence": 0.97}}}}},
             {"file_id": "c" * 16, "name": "stock_levels.xlsx", "kind": "stock", "states": ["NY"], "rows_loaded": 30,
              "rows_quarantined": 0, "quality": {}}]
    vi = {"workspace_id": "ws-1", "title": "Demo", "version": 2, "files": files, "diff": d,
          "overlaps": [{"file_id": "c" * 16, "overridden_by": "a" * 16, "keys": 3}]}
    wb = load_workbook(io.BytesIO(summary.build_summary_xlsx(PLAN, FC, META, version_info=vi)))
    assert wb.sheetnames == ["Stock plan", "What changed", "Files in this version", "Data quality", "Forecast detail",
                             "Sources and assumptions"]
    sp = wb["Stock plan"]
    assert sp.cell(1, 1).value == "Product" and sp.cell(sp.max_row, 1).value.startswith("Transport:")   # unchanged
    wc = wb["What changed"]
    assert "Demo" in wc.cell(1, 1).value and "v2" in wc.cell(1, 1).value and "v2 vs v1" in wc.cell(2, 1).value
    assert [wc.cell(5, j).value for j in (1, 2, 3, 4)] == ["high", "New reorder", "NY", "A"]
    assert wc.cell(5, 1).fill.fgColor.rgb.endswith("F8CBAD") and wc.cell(6, 1).fill.fgColor.rgb.endswith("FFE699")
    ff = wb["Files in this version"]
    assert [ff.cell(5, j).value for j in range(1, 7)] == ["demand_NY.xlsx", "demand", "NY", 44, 2, "gemini"]
    assert "SIMULATED" in ff.cell(2, 1).value
    dq = wb["Data quality"]
    assert dq.cell(5, 3).value == "units missing: 2" and "units <- Units Reimbursed (0.97)" in dq.cell(5, 4).value
    text = " ".join(str(c.value) for row in dq.iter_rows() for c in row if c.value)
    assert "stock_levels.xlsx overridden by demand_NY.xlsx: 3 key(s)" in text
    sa = " ".join(str(c.value) for row in wb["Sources and assumptions"].iter_rows() for c in row if c.value)
    assert "Workspace: Demo (ws-1), version v2" in sa and "benchmark" in sa.lower()
    assert "version v2" in wb["Forecast detail"].oddHeader.center.text
    first = load_workbook(io.BytesIO(summary.build_summary_xlsx(PLAN, FC, META, version_info={
        **vi, "diff": diffmod.first_version(1), "overlaps": []})))
    assert "First version" in first["What changed"].cell(2, 1).value


def test_active_run_events_exist_before_pipeline_starts():
    """e2e regression: the UI polls GET /runs/{active_run}/events as soon as active_run appears; the run's event
    buffer must exist by then (it used to 404 'run not found' until run_version started)."""
    m, ws, runs, mcp, infos = make(0.05)
    seen = []
    orig = m.pipeline.run_version

    async def spy(ws_id, version, cancelled=lambda: False):
        seen.append(m.pipeline.events.read(f"{ws_id}-v{version}"))
        return await orig(ws_id, version, cancelled)

    m.pipeline.run_version = spy
    w = new_ws(ws)
    m.add_files(w, [uri(w, "demand_NY.xlsx")])
    assert m.wait_idle(w, 10)
    assert seen and seen[0] is not None and seen[0]["status"] == "running"
    assert [s["step"] for s in seen[0]["steps"]] == ["ingest", "assemble", "forecast", "plan", "transport", "summary"]


def test_files_of_one_request_get_increasing_added_at():
    """e2e regression: after an orchestrator restart files are reloaded ORDER BY added_at; files added in one request
    shared a timestamp, so their order (which decides overlaps) could change."""
    m, ws, runs, mcp, infos = make(5)
    w = new_ws(ws)
    names = ["demand_NY.xlsx", "demand_CA.xlsx", "stock_levels.xlsx"]
    m.add_files(w, [uri(w, n) for n in names])
    stamps = [ws.get_file(w, FID[n])["added_at"] for n in names]
    assert stamps == sorted(stamps) and len(set(stamps)) == 3


def test_readding_removed_ready_file_is_restored_without_ingest():
    m, ws, runs, mcp, infos = make(0.05)
    w = new_ws(ws)
    m.add_files(w, [uri(w, "demand_NY.xlsx"), uri(w, "stock_levels.xlsx")])
    assert m.wait_idle(w, 10)
    before = ws.get_file(w, FID["demand_NY.xlsx"])
    n_ingest = mcp.tools().count("ingest_file")
    m.remove_file(w, FID["demand_NY.xlsx"])
    out = m.add_files(w, [uri(w, "demand_NY.xlsx")])
    assert out[0]["status"] == "ready"
    assert m.wait_idle(w, 10)
    assert mcp.tools().count("ingest_file") == n_ingest                  # no re-ingest
    back = ws.get_file(w, FID["demand_NY.xlsx"])
    assert back["status"] == "ready" and back["rows_loaded"] == before["rows_loaded"]
    assert back["quality"] == before["quality"] and back["kind"] == before["kind"]
    assert ws.versions(w)[0]["file_ids"] == [FID["stock_levels.xlsx"], FID["demand_NY.xlsx"]]


def test_strip_context_echo():
    from api import strip_context_echo
    assert strip_context_echo("[Current run_id: ws-1-v8] Here is the answer") == "Here is the answer"
    assert strip_context_echo("[Workspace: ws-1; current version: v8; Current run_id: ws-1-v8]\nAnswer") == "Answer"
    assert strip_context_echo("[NY] ALBUTEROL needs express") == "[NY] ALBUTEROL needs express"
    assert strip_context_echo("") == ""


def test_unsupported_extension_rejected_before_anything_is_read():
    m, ws, runs, mcp, infos = make()
    w = new_ws(ws)
    for bad in ("notes.exe", "scan.png", "data"):
        with pytest.raises(ValueError, match="unsupported file type"):
            m.add_files(w, [f"gs://{BUCKET}/raw/{w}/{'f' * 16}__{bad}"])
    assert not m.view(w)["files"]

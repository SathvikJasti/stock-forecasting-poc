"""Phase 2.4 tests: workspace helpers, workspace REST client, and an AppTest render of app.py against a fake client."""
import hashlib
import pathlib

import httpx
import pytest

import api_client
import util


def _client(handler):
    return api_client.OrchestratorClient("http://orch", transport=httpx.MockTransport(handler))


def test_file_id_and_raw_object_name():
    fid = util.file_id(b"abc")
    assert fid == hashlib.sha256(b"abc").hexdigest()[:16] and len(fid) == 16
    assert util.raw_object_name("ws-1", b"abc", "../my demand#1.xlsx") == f"raw/ws-1/{fid}__my demand_1.xlsx"
    with pytest.raises(ValueError):
        util.raw_object_name("ws-1", b"abc", "a.csv")
    assert util.raw_object_name("ws-1", b"abc", "a.csv", (".xlsx", ".csv")).endswith("__a.csv")


def test_upload_workspace_files(monkeypatch):
    written = {}
    monkeypatch.setattr(api_client.gcs, "write_bytes", lambda uri, data, ct="": written.__setitem__(uri, data))
    uris = api_client.upload_workspace_files("ws-9", [("d.xlsx", b"x")])
    bucket, fid = api_client.settings()["bucket"], util.file_id(b"x")
    assert uris == [f"gs://{bucket}/raw/ws-9/{fid}__d.xlsx"] and written[uris[0]] == b"x"


def test_workspace_helpers():
    ws = [{"workspace_id": "a", "title": "Stock plan NJ"}, {"workspace_id": "b", "title": ""}]
    assert util.filter_workspaces(ws, "nj") == [ws[0]] and util.workspace_title(ws[1]) == "b"
    assert util.workspace_title_from("", ["a.xlsx", "b.xlsx", "c.xlsx"]) == "a.xlsx, b.xlsx +1"
    assert util.workspace_title_from("hello", ["a.xlsx"]) == "hello" and util.workspace_title_from("", []) == "Stock plan"
    assert util.fmt_ts("2026-12-03T10:15:00Z") == "03 Dec 2026 10:15 UTC" and util.fmt_ts(None) == "-" and util.fmt_ts("junk") == "-"


def test_status_badge_and_file_row():
    assert util.status_badge("ready") == ":green-badge[Ready]" and util.status_badge("needs_review") == ":orange-badge[Needs review]"
    assert util.status_badge("weird") == ":grey-badge[Weird]"
    f = {"file_id": "f1", "name": "demand_NY.xlsx", "format": "xlsx", "kind": "demand", "states": ["NY"], "rows_loaded": 1320, "rows_quarantined": 0,
         "status": "ready", "quality": {"mapping": {"source": "gemini", "fields": {"units": {"header": "Units", "confidence": 0.93}}},
                                        "quarantine_reasons": {"bad date": 2, "negative units": 5}}}
    assert util.file_row(f) == {"Name": "demand_NY.xlsx", "Format": "XLSX", "Kind": "demand", "States": "NY", "Rows loaded": 1320, "Quarantined": 0,
                                "Mapping": "gemini", "Status": ":green-badge[Ready]"}
    assert util.quarantine_lines(f) == ["negative units: 5", "bad date: 2"]
    assert util.mapping_rows(f) == [{"Field": "units", "Header in file": "Units", "Confidence": "93%"}]
    pend = util.file_row({"file_id": "f2", "status": "pending"})
    assert pend["Name"] == "f2" and pend["Rows loaded"] == "-" and pend["States"] == "-"
    assert util.active_files({"files": [{"status": "ready"}, {"status": "removed"}]}) == [{"status": "ready"}]


def test_versions_and_diff_helpers():
    v = {"version": 3, "status": "completed", "created_at": "2026-12-03T10:15:00+00:00", "trigger": "files changed", "llm_calls": 12}
    assert util.version_label(v) == "v3"
    assert util.version_caption(v) == "v3 · completed · 03 Dec 2026 10:15 UTC · trigger: files changed · 12 LLM calls"
    vs = [{"version": 1, "status": "superseded"}, {"version": 2, "status": "completed"}, {"version": 3, "status": "completed"}]
    assert [x["version"] for x in util.completed_versions(vs)] == [3, 2]
    diff = {"headline": "3 new stock-outs",
            "items": [{"severity": "low", "message": "qty +5%"}, {"severity": "high", "message": "out", "state": "NY", "drug": "ALBUTEROL"},
                      {"severity": "high", "text": "out2"}, {"severity": "odd"}]}
    assert util.diff_severity_counts(diff) == [("high", 2), ("low", 1), ("odd", 1)]
    assert util.severity_badge("high", 2) == ":red-badge[High: 2]"
    assert util.diff_headline(diff) == "3 new stock-outs"
    assert util.diff_headline({"items": [{}, {}]}) == "2 changes versus the previous version."
    assert util.diff_headline(None) == "No changes versus the previous version."
    assert util.diff_item_line(diff["items"][1]) == ":red-badge[High] **NY ALBUTEROL** out"
    assert util.diff_item_line({"severity": "high", "state": "CA", "drug": "AMOXICILLI",            # e2e: no doubled name
                                "text": "CA AMOXICILLI: now needs reordering"}) == ":red-badge[High] **CA AMOXICILLI** now needs reordering"


def test_is_busy_and_chat_label():
    assert not util.is_busy({"files": [{"status": "ready"}], "active_run": None, "pending": False})
    assert util.is_busy({"files": [{"status": "pending"}]}) and util.is_busy({"pending": True})
    assert util.is_busy({"active_run": {"run_id": "r", "status": "running"}})
    assert not util.is_busy({"active_run": {"run_id": "r", "status": "completed"}})
    assert util.chat_label({"role": "assistant", "version": 2}) == "about version v2"
    assert util.chat_label({"role": "user", "version": 2}) is None and util.chat_label({"role": "assistant", "version": None}) is None


def test_client_workspace_endpoints():
    seen = []

    def handler(req: httpx.Request):
        seen.append((req.method, req.url.path, req.content.decode()))
        if req.url.path.endswith("/download"):
            return httpx.Response(200, content=b"X")
        if req.url.path.endswith("/chat") and req.method == "GET":
            return httpx.Response(200, json={"messages": [{"role": "user", "content": "q"}]})
        return httpx.Response(200, json=[] if req.url.path == "/workspaces" and req.method == "GET" else {"ok": True})
    c = _client(handler)
    assert c.list_workspaces() == [] and c.create_workspace("T")["ok"] and c.get_workspace("w")["ok"]
    c.add_files("w", ["gs://b/raw/w/x"])
    c.remove_file("w", "f1")
    c.get_version("w", 2)
    assert c.version_summary_bytes("w", 2) == b"X" and c.workspace_chat("w")[0]["content"] == "q"
    c.workspace_ask("w", "hi")
    assert [(m, p) for m, p, _ in seen] == [
        ("GET", "/workspaces"), ("POST", "/workspaces"), ("GET", "/workspaces/w"), ("POST", "/workspaces/w/files"),
        ("DELETE", "/workspaces/w/files/f1"), ("GET", "/workspaces/w/versions/2"), ("GET", "/workspaces/w/versions/2/summary/download"),
        ("GET", "/workspaces/w/chat"), ("POST", "/chat")]
    assert seen[3][2] == '{"gcs_uris":["gs://b/raw/w/x"]}' and seen[-1][2] == '{"workspace_id":"w","message":"hi"}'


class FakeClient:
    """Stands in for OrchestratorClient in an AppTest run of app.py."""
    def __init__(self, busy=False):
        self.busy = busy
        self.asked = []

    def list_workspaces(self):
        return [{"workspace_id": "ws-1", "title": "NY stock plan", "updated_at": "2026-12-03T10:00:00Z", "current_version": 2, "file_count": 1}]

    def get_workspace(self, ws_id):
        files = [{"file_id": "f1", "name": "demand_NY.xlsx", "kind": "demand", "states": ["NY"], "rows_loaded": 10, "rows_quarantined": 1,
                  "status": "pending" if self.busy else "ready", "quality": {"quarantine_reasons": {"bad date": 1}}}]
        return {"workspace_id": ws_id, "title": "NY stock plan", "files": files, "current_version": 2,
                "versions": [{"version": 2, "status": "completed", "created_at": "2026-12-03T10:00:00Z", "trigger": "files changed", "llm_calls": 4},
                             {"version": 1, "status": "completed", "created_at": "2026-12-03T09:00:00Z"}],
                "active_run": None, "pending": False}

    def get_version(self, ws_id, v):
        return {"version": v, "diff": {"headline": "1 new stock-out",
                                       "items": [{"severity": "high", "message": "now below reorder point", "state": "NY", "drug": "X"}]}}

    def version_summary_bytes(self, ws_id, v):
        return b"XLSX"

    def workspace_chat(self, ws_id):
        return [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a", "version": 2}]

    def workspace_ask(self, ws_id, message):
        self.asked.append(message)
        return {"reply": "ok", "version": 2}


def _app(fake):
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(str(pathlib.Path(__file__).resolve().parents[1] / "app.py"), default_timeout=30)
    at.session_state["client"] = fake
    at.session_state["view"], at.session_state["current"] = "workspace", "ws-1"
    return at.run()


def test_app_renders_workspace_tabs(monkeypatch):
    monkeypatch.setenv("SERVICE_NAME", "ui")
    at = _app(FakeClient())
    assert not at.exception, at.exception
    assert [t.label for t in at.tabs] == ["Files & summary", "Chat", "Dashboard"]
    text = " ".join(m.value for m in at.markdown)
    assert "demand_NY.xlsx" in text and "1 new stock-out" in text and ":red-badge[High: 1]" in text
    assert "about version v2" in " ".join(c.value for c in at.caption)


def test_app_chat_question_is_sent(monkeypatch):
    monkeypatch.setenv("SERVICE_NAME", "ui")
    fake = FakeClient()
    at = _app(fake)
    at.chat_input[0].set_value("which drugs need express?").run()
    assert not at.exception, at.exception
    assert fake.asked == ["which drugs need express?"]

from datetime import datetime

import httpx
import pytest

import api_client
import util


@pytest.mark.parametrize("h,part", [(5, "morning"), (11, "morning"), (12, "afternoon"), (16, "afternoon"), (17, "evening"), (3, "evening")])
def test_greeting(h, part):
    assert util.greeting(h, "John") == f"Good {part}, John!"


def test_run_id_format():
    rid = util.new_run_id(datetime(2026, 11, 24, 13, 5, 9))
    assert rid.startswith("run-20261124-130509-") and len(rid) == len("run-20261124-130509-abcd")


@pytest.mark.parametrize("name,ok", [("demand_NY.xlsx", True), ("C:\\Users\\me\\a b.XLSX", True), ("../../etc/passwd.xlsx", True),
                                     ("data.csv", False), ("a.xlsx.exe", False)])
def test_safe_filename(name, ok):
    if ok:
        out = util.safe_filename(name)
        assert out.lower().endswith(".xlsx") and "/" not in out and "\\" not in out and ".." not in out.replace("...", "")
    else:
        with pytest.raises(ValueError):
            util.safe_filename(name)


def test_filter_chats_and_titles():
    chats = [{"title": "Stock plan NJ"}, {"title": "Another"}]
    assert util.filter_chats(chats, "nj") == [chats[0]] and util.filter_chats(chats, "") == chats
    assert util.title_from("  build   the plan ", []) == "build the plan"
    assert util.title_from("x" * 80, []).endswith("...") and len(util.title_from("x" * 80, [])) == 40
    assert util.title_from("", ["a.xlsx"], datetime(2026, 1, 1, 9, 30)) == "Stock plan 09:30"


def test_step_line_and_blurbs():
    assert util.step_line({"status": "done", "label": "Load", "seconds": 25.9}) == "✓ Load (26s)"
    assert util.step_line({"status": "pending", "label": "Plan", "seconds": None}) == "○ Plan"
    assert util.result_blurb({"step": "plan", "result": {"order_now": 6, "plan_rows": 90}}) == "6 of 90 drug-state pairs need ordering"
    assert "median backtest error 9.2%" in util.result_blurb({"step": "forecast", "result": {"forecast_rows": 360, "median_wape": 0.0922}})
    assert util.result_blurb({"step": "load", "result": {"files": [{"rows_loaded": 10}, {"rows_loaded": 5}]}}) == "15 rows loaded from 2 files"


def _client(handler):
    return api_client.OrchestratorClient("http://orch", transport=httpx.MockTransport(handler))


def test_client_calls_orchestrator_endpoints():
    seen = []

    def handler(req: httpx.Request):
        seen.append((req.method, req.url.path, req.content.decode()))
        if req.url.path == "/runs":
            return httpx.Response(202, json={"run_id": "r1"})
        if req.url.path.endswith("/download"):
            return httpx.Response(200, content=b"XLSX")
        if req.url.path == "/chat":
            return httpx.Response(200, json={"reply": "hi", "session_id": "s"})
        return httpx.Response(200, json={"status": "running", "steps": []})

    c = _client(handler)
    assert c.create_run("r1")["run_id"] == "r1" and c.get_run("r1")["status"] == "running"
    assert c.summary_bytes("r1") == b"XLSX" and c.chat("r1", "q")["reply"] == "hi"
    assert seen[0] == ("POST", "/runs", '{"run_id":"r1"}') and '"message":"q"' in seen[3][2]


def test_client_surfaces_api_errors():
    c = _client(lambda req: httpx.Response(409, json={"detail": "run is running; summary not ready"}))
    with pytest.raises(RuntimeError, match="409: run is running"):
        c.summary_bytes("r1")


def test_upload_raw_writes_under_raw_run_prefix(monkeypatch):
    written = {}
    monkeypatch.setattr(api_client.gcs, "write_bytes", lambda uri, data, ct="": written.__setitem__(uri, data))
    uris = api_client.upload_raw("r1", [("demand_NY.xlsx", b"a"), ("../x/stock.xlsx", b"b")])
    b = api_client.settings()["bucket"]
    assert uris == [f"gs://{b}/raw/r1/demand_NY.xlsx", f"gs://{b}/raw/r1/stock.xlsx"] and written[uris[1]] == b"b"
    with pytest.raises(ValueError):
        api_client.upload_raw("r1", [("evil.csv", b"")])


def test_https_orchestrator_gets_id_token(monkeypatch):
    import shared.auth as auth
    monkeypatch.setattr(auth, "id_token_for", lambda aud: "TOKEN-" + aud)
    assert api_client._headers("https://orch.run.app") == {"Authorization": "Bearer TOKEN-https://orch.run.app"}
    assert api_client._headers("http://localhost:8100") == {}


def _steps(*statuses):
    return [{"step": f"s{i}", "status": s} for i, s in enumerate(statuses)]


def test_run_outcome():
    assert util.run_outcome({"status": "completed", "steps": []}) == "completed"
    assert util.run_outcome({"status": "failed", "steps": []}) == "failed"
    assert util.run_outcome({"status": "running", "steps": _steps("done", "running", "pending")}) is None
    assert util.run_outcome({"status": "running", "steps": []}) is None
    # overall status lagging behind the steps (seen live: stale cached 'running' after every step was done)
    assert util.run_outcome({"status": "running", "steps": _steps("done", "done", "done")}) == "completed"
    assert util.run_outcome({"status": "running", "steps": _steps("done", "failed", "pending")}) == "failed"

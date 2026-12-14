"""Session routes for the existing web UI (sessions_api.py): sessions = workspaces, query (JSON / multipart, wait,
stream), artifacts, ownership, limits."""
import json

import pytest

from shared.config import settings

from test_workspaces import make

U, OTHER = "user-1", "user-2"


@pytest.fixture
def client(monkeypatch):
    from fastapi.testclient import TestClient
    import api
    import service
    import sessions_api
    from manager import WorkspaceManager
    m0, ws, runs, mcp, _ = make(0.1)
    m = WorkspaceManager(ws, m0.pipeline, debounce_s=0.1, bucket=settings()["bucket"], read_bytes=lambda u: b"x")
    monkeypatch.setattr(service, "_ws_store", ws)
    monkeypatch.setattr(service, "_manager", m)
    monkeypatch.setattr(service, "_store", runs)
    monkeypatch.setattr(service, "_events", m0.pipeline.events)
    monkeypatch.setattr(api.gcs, "write_bytes", lambda uri, data, ct="": None)
    monkeypatch.setattr(sessions_api.gcs, "read_bytes", lambda uri: b"PK-xlsx")
    monkeypatch.setattr(api, "_guards", {})
    asked = []

    async def fake_ask(sid, text):
        asked.append((sid, text))
        return "answer from tools"
    monkeypatch.setattr(api, "ask_agent", fake_ask)
    monkeypatch.setitem(settings()["orchestrator"]["sessions_api"], "poll_s", 0.05)
    return TestClient(api.app, raise_server_exceptions=False), ws, asked


def _new(c, user=U, title="Q1"):
    r = c.post("/create_session", json={"user_id": user, "title": title})
    assert r.status_code == 200, r.text
    return r.json()["session_id"]


def test_session_crud_and_ownership(client):
    c, ws, _ = client
    r = c.post("/create_session", json={"user_id": U, "title": "Q1"})
    s = r.json()
    assert s["user_id"] == U and s["title"] == "Q1" and s["session_id"].startswith("ws-") and s["busy"] is False
    sid = s["session_id"]
    assert ws.get_workspace(sid)["owner"] == U
    lst = c.get(f"/list_sessions/{U}").json()
    assert lst["user_id"] == U and [x["session_id"] for x in lst["sessions"]] == [sid]
    assert c.get(f"/list_sessions/{OTHER}").json()["sessions"] == []
    g = c.get(f"/get_session/{U}/{sid}").json()
    assert g["files"] == [] and g["versions"] == [] and g["messages"] == []
    assert c.get(f"/get_session/{OTHER}/{sid}").status_code == 404
    assert c.delete(f"/delete_session/{OTHER}/{sid}").status_code == 404
    assert c.delete(f"/delete_session/{U}/{sid}").json() == {"user_id": U, "session_id": sid, "deleted": True}
    assert c.get(f"/get_session/{U}/{sid}").status_code == 404


def test_create_session_validation(client):
    c, *_ = client
    assert c.post("/create_session", json={"user_id": "bad id"}).status_code == 400
    assert c.post("/create_session", json={}).status_code == 422
    assert c.post("/create_session", json={"user_id": U, "session_id": "mine"}).status_code == 400
    assert c.post("/create_session", json={"user_id": U}, headers={"X-User-Id": OTHER}).status_code == 400
    assert c.post("/create_session", json={"user_id": U, "title": "x" * 500}).status_code == 422


def test_query_files_wait_then_answer_and_artifacts(client):
    c, ws, asked = client
    sid = _new(c)
    r = c.post("/query", data={"user_id": U, "session_id": sid, "message": "What needs express?"},
               files=[("files", ("demand_NY.xlsx", b"demand bytes")), ("files", ("stock_levels.xlsx", b"stock"))])
    assert r.status_code == 200, r.text
    b = r.json()
    assert [f["name"] for f in b["files"]] == ["demand_NY.xlsx", "stock_levels.xlsx"]
    assert [v["status"] for v in b["versions"]] == ["completed"] and b["versions"][0]["artifact"] == "summary_v1.xlsx"
    assert b["answer"] == "answer from tools" and b["version"] == 1 and b["processing"] is False
    assert "Version v1 is ready" in b["reply"] and b["reply"].endswith("answer from tools")
    assert asked and f"ws:{sid}" == asked[0][0]
    msgs = c.get(f"/get_session/{U}/{sid}").json()["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    arts = c.get(f"/list_artifacts/{U}/{sid}").json()["artifacts"]
    assert [a["filename"] for a in arts] == ["summary_v1.xlsx"]
    d = c.get(arts[0]["url"])
    assert d.status_code == 200 and d.content == b"PK-xlsx" and "summary_v1.xlsx" in d.headers["content-disposition"]
    assert c.get(f"/get_artifact/{U}/{sid}/summary_v9.xlsx").status_code == 404
    assert c.get(f"/get_artifact/{U}/{sid}/../x.xlsx").status_code == 404
    assert c.get(f"/get_artifact/{OTHER}/{sid}/summary_v1.xlsx").status_code == 404


def test_query_json_message_only_and_no_wait(client):
    c, ws, _ = client
    sid = _new(c)
    r = c.post("/query", json={"user_id": U, "session_id": sid, "message": "hi"})
    assert r.status_code == 200 and r.json()["version"] is None and "no completed version" in r.json()["reply"]
    r = c.post("/query", data={"user_id": U, "session_id": sid, "wait": "false"},
               files=[("files", ("demand_NY.xlsx", b"d"))])
    b = r.json()
    assert b["processing"] is True and b["versions"] == [] and b["answer"] is None


def test_query_errors(client):
    c, *_ = client
    sid = _new(c)
    assert c.post("/query", json={"user_id": U, "session_id": sid}).status_code == 422          # nothing to do
    assert c.post("/query", json={"user_id": OTHER, "session_id": sid, "message": "x"}).status_code == 404
    assert c.post("/query", content=b"not json", headers={"content-type": "application/json"}).status_code == 422
    r = c.post("/query", data={"user_id": U, "session_id": sid}, files=[("files", ("x.exe", b"MZ"))])
    assert r.status_code == 415
    assert c.post("/query", json={"user_id": U, "session_id": sid, "message": "x", "version": 7}).status_code == 404


def _events(text: str) -> list[dict]:
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]


def test_query_stream(client):
    c, *_ = client
    sid = _new(c)
    with c.stream("POST", "/query/stream", data={"user_id": U, "session_id": sid, "message": "summary?"},
                  files=[("files", ("demand_NY.xlsx", b"d"))]) as r:
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        ev = _events(r.read().decode())
    types = [e["type"] for e in ev]
    assert types[0] == "session" and types[1] == "files" and types[-1] == "done"
    assert "progress" in types and types.index("version") < types.index("message")
    v = next(e for e in ev if e["type"] == "version")
    assert v["status"] == "completed" and v["artifact"] == "summary_v1.xlsx"
    assert next(e for e in ev if e["type"] == "message")["content"] == "answer from tools"
    # errors before the stream starts are plain JSON
    assert c.post("/query/stream", json={"user_id": OTHER, "session_id": sid, "message": "x"}).status_code == 404


def test_session_rate_limit_per_user(client, monkeypatch):
    c, *_ = client
    monkeypatch.setitem(settings()["orchestrator"]["limits"]["rate_per_minute"], "read", 3)
    for _ in range(3):
        assert c.get(f"/list_sessions/{U}").status_code == 200
    r = c.get(f"/list_sessions/{U}")
    assert r.status_code == 429 and "Retry-After" in r.headers
    assert c.get(f"/list_sessions/{OTHER}").status_code == 200          # other users unaffected


def test_session_routes_documented_at_root(client):
    c, *_ = client
    paths = c.get("/openapi.json").json()["paths"]
    for p in ("/create_session", "/list_sessions/{user_id}", "/get_session/{user_id}/{session_id}",
              "/delete_session/{user_id}/{session_id}", "/query", "/query/stream",
              "/list_artifacts/{user_id}/{session_id}", "/get_artifact/{user_id}/{session_id}/{filename}"):
        assert p in paths, p
    body = paths["/query"]["post"]["requestBody"]["content"]
    assert set(body) == {"application/json", "multipart/form-data"}

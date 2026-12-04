"""Guardrails (guards.py) and the integration surface of api.py: /v1 prefix, X-User-Id ownership, upload, limits,
rate limits, concurrency caps, request ids, generic 500s, /meta."""
import base64
import json
import threading
import time

import pytest

import guards
from guards import GuardError, RateLimiter, Slots, bucket_for, caller
from shared.config import settings

from test_workspaces import make


# ------------------------------------------------------------------ pure guards

def test_bucket_for():
    assert bucket_for("POST", "/chat") == bucket_for("POST", "/v1/chat") == "chat"
    assert bucket_for("POST", "/v1/workspaces/w/whatif") == "whatif"
    assert bucket_for("POST", "/v1/workspaces") == bucket_for("DELETE", "/workspaces/w") == "write"
    assert bucket_for("PATCH", "/v1/workspaces/w") == "write"
    assert bucket_for("GET", "/v1/workspaces") == "read"
    assert bucket_for("GET", "/health") is None and bucket_for("GET", "/openapi.json") is None


def test_rate_limiter_sliding_window_and_retry_after():
    now = [100.0]
    rl = RateLimiter({"chat": 2, "read": 0}, clock=lambda: now[0])
    rl.check("a", "chat")
    rl.check("a", "chat")
    with pytest.raises(GuardError) as e:
        rl.check("a", "chat")
    assert e.value.status == 429 and e.value.headers["Retry-After"] == "60"
    rl.check("b", "chat")                      # other callers have their own window
    for _ in range(1000):
        rl.check("a", "read")                  # 0 = unlimited
    now[0] += 60.5
    rl.check("a", "chat")                      # window slid


def _jwt(claims: dict) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")   # noqa: E731
    return f"Bearer {enc({'alg': 'RS256'})}.{enc(claims)}.sig"


def test_caller_identity_order():
    assert caller({"X-User-Id": "u1", "authorization": _jwt({"email": "sa@x"})}, "1.2.3.4") == "user:u1"
    assert caller({"authorization": _jwt({"email": "sa@x"})}, "1.2.3.4") == "sa:sa@x"
    assert caller({"authorization": "Bearer junk"}, "1.2.3.4") == "ip:1.2.3.4"
    assert caller({"x-forwarded-for": "9.9.9.9, 10.0.0.1"}, "1.2.3.4") == "ip:9.9.9.9"
    with pytest.raises(GuardError) as e:
        caller({"X-User-Id": "bad id with spaces"}, None)
    assert e.value.status == 400


def test_slots_refuse_when_busy():
    s = Slots(1, "chats")
    with s.take():
        with pytest.raises(GuardError) as e:
            with s.take():
                pass
        assert e.value.status == 503 and "Retry-After" in e.value.headers
    with s.take():                             # released
        pass


def test_run_id_validation():
    guards.check_run_id("ws-20261203-163824-dcb3-v8")
    for bad in ("../x", "a b", "x" * 101, ""):
        with pytest.raises(GuardError):
            guards.check_run_id(bad)


# ------------------------------------------------------------------ manager caps

def test_max_files_per_workspace(monkeypatch):
    m, ws, *_ = make(5)
    m.max_files = 2
    w = ws.create_workspace("t")["workspace_id"]
    u = lambda c: f"gs://bkt/raw/{w}/{c * 16}__f{c}.xlsx"   # noqa: E731
    m.add_files(w, [u("a"), u("b")])
    m.add_files(w, [u("a")])                   # already there: no new file
    with pytest.raises(ValueError, match="at most 2 files"):
        m.add_files(w, [u("c")])


def test_versions_across_workspaces_respect_global_cap():
    m, ws, runs, mcp, _ = make(0.02)
    m._slots = threading.BoundedSemaphore(1)
    running, peak = [0], [0]
    lock = threading.Lock()
    real = m._run_version

    def counted(*a, **kw):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.1)
        try:
            return real(*a, **kw)
        finally:
            with lock:
                running[0] -= 1
    m._run_version = counted
    ids = [ws.create_workspace(f"t{i}")["workspace_id"] for i in range(3)]
    for w in ids:
        m.add_files(w, [f"gs://bkt/raw/{w}/{'a' * 16}__demand_NY.xlsx", f"gs://bkt/raw/{w}/{'c' * 16}__stock_levels.xlsx"])
    for w in ids:
        assert m.wait_idle(w, 20)
    assert peak[0] == 1
    assert all(ws.latest_completed(w) for w in ids)


# ------------------------------------------------------------------ REST

@pytest.fixture
def api_client(monkeypatch):
    from fastapi.testclient import TestClient
    import api
    import service
    from manager import WorkspaceManager
    m0, ws, runs, mcp, _ = make(5)
    m = WorkspaceManager(ws, m0.pipeline, debounce_s=5, bucket=settings()["bucket"], read_bytes=lambda u: b"x")
    written = {}
    monkeypatch.setattr(service, "_ws_store", ws)
    monkeypatch.setattr(service, "_manager", m)
    monkeypatch.setattr(service, "_store", runs)
    monkeypatch.setattr(service, "_events", m0.pipeline.events)
    monkeypatch.setattr(api.gcs, "write_bytes", lambda uri, data, ct="": written.__setitem__(uri, data))
    monkeypatch.setattr(api, "_guards", {})            # fresh limiter / slots per test
    return TestClient(api.app, raise_server_exceptions=False), ws, written


def test_v1_prefix_and_root_alias_and_request_id(api_client):
    c, ws, _ = api_client
    r = c.post("/v1/workspaces", json={"title": "A"}, headers={"X-Request-ID": "abc-123"})
    assert r.status_code == 200 and r.headers["X-Request-ID"] == "abc-123"
    w = r.json()["workspace_id"]
    assert c.get(f"/workspaces/{w}").json()["workspace_id"] == w           # unversioned alias
    assert len(c.get("/v1/workspaces").headers["X-Request-ID"]) == 16      # generated
    paths = c.get("/openapi.json").json()["paths"]
    assert "/v1/workspaces/{workspace_id}/files/upload" in paths
    assert not any(p.startswith("/workspaces") for p in paths)             # only /v1 is documented


def test_owner_scoping(api_client):
    c, ws, _ = api_client
    a = c.post("/v1/workspaces", json={"title": "A"}, headers={"X-User-Id": "alice"}).json()["workspace_id"]
    b = c.post("/v1/workspaces", json={"title": "B"}, headers={"X-User-Id": "bob"}).json()["workspace_id"]
    shared = c.post("/v1/workspaces", json={"title": "no owner"}).json()["workspace_id"]
    assert [x["workspace_id"] for x in c.get("/v1/workspaces", headers={"X-User-Id": "alice"}).json()] == [a]
    assert {x["workspace_id"] for x in c.get("/v1/workspaces").json()} == {a, b, shared}   # trusted caller: all
    assert c.get(f"/v1/workspaces/{b}", headers={"X-User-Id": "alice"}).status_code == 404
    assert c.delete(f"/v1/workspaces/{b}", headers={"X-User-Id": "alice"}).status_code == 404
    assert c.get(f"/v1/workspaces/{b}/dashboard", headers={"X-User-Id": "alice"}).status_code == 404
    assert c.post("/v1/chat", json={"workspace_id": b, "message": "hi"},
                  headers={"X-User-Id": "alice"}).status_code == 404
    assert c.get(f"/v1/workspaces/{shared}", headers={"X-User-Id": "alice"}).status_code == 200
    assert c.get("/v1/workspaces", headers={"X-User-Id": "no spaces allowed"}).status_code == 400


def test_input_limits(api_client, monkeypatch):
    c, ws, _ = api_client
    lim = settings()["orchestrator"]["limits"]
    assert c.post("/v1/workspaces", json={"title": "x" * (lim["max_title_chars"] + 1)}).status_code == 422
    w = c.post("/v1/workspaces", json={}).json()["workspace_id"]
    r = c.post("/v1/chat", json={"workspace_id": w, "message": "x" * (lim["max_message_chars"] + 1)})
    assert r.status_code == 422
    r = c.post("/v1/chat", json={"workspace_id": w, "message": "hi",
                                 "context": {"rows": ["y" * lim["max_context_bytes"]]}})
    assert r.status_code == 413
    assert c.post("/v1/chat", json={"workspace_id": w, "message": ""}).status_code == 422
    uris = [f"gs://{settings()['bucket']}/raw/{w}/{i:016x}__f{i}.xlsx" for i in range(lim["max_files_per_request"] + 1)]
    assert c.post(f"/v1/workspaces/{w}/files", json={"gcs_uris": uris}).status_code == 422
    assert c.post("/v1/runs", json={"run_id": "../etc"}).status_code == 400
    big = {"content-length": str(lim["max_request_bytes"] + 1)}
    assert c.post("/v1/workspaces", content=b"{}", headers=big).status_code == 413


def test_workspace_cap(api_client, monkeypatch):
    c, ws, _ = api_client
    monkeypatch.setitem(settings()["orchestrator"]["limits"], "max_workspaces", 2)
    h = {"X-User-Id": "carol"}
    assert c.post("/v1/workspaces", json={}, headers=h).status_code == 200
    w = c.post("/v1/workspaces", json={}, headers=h).json()["workspace_id"]
    assert c.post("/v1/workspaces", json={}, headers=h).status_code == 409
    assert c.post("/v1/workspaces", json={}, headers={"X-User-Id": "dave"}).status_code == 200   # per owner
    c.delete(f"/v1/workspaces/{w}", headers=h)
    assert c.post("/v1/workspaces", json={}, headers=h).status_code == 200


def test_rate_limit_returns_429_with_retry_after(api_client, monkeypatch):
    c, ws, _ = api_client
    import api
    api._guards["rate"] = RateLimiter({"write": 2, "read": 0, "chat": 0, "whatif": 0})
    h = {"X-User-Id": "erin"}
    assert c.post("/v1/workspaces", json={}, headers=h).status_code == 200
    assert c.post("/v1/workspaces", json={}, headers=h).status_code == 200
    r = c.post("/v1/workspaces", json={}, headers=h)
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0 and "rate limit" in r.json()["detail"]
    assert c.post("/v1/workspaces", json={}, headers={"X-User-Id": "frank"}).status_code == 200
    assert c.get("/health").status_code == 200


def test_upload_endpoint(api_client):
    c, ws, written = api_client
    w = c.post("/v1/workspaces", json={}).json()["workspace_id"]
    files = [("files", ("demand NY.xlsx", b"PK-demand", "application/octet-stream")),
             ("files", ("stock.csv", b"state,drug\n", "text/csv"))]
    r = c.post(f"/v1/workspaces/{w}/files/upload", files=files)
    assert r.status_code == 202, r.text
    out = r.json()["files"]
    assert [f["name"] for f in out] == ["demand NY.xlsx", "stock.csv"] and {f["status"] for f in out} == {"pending"}
    bucket = settings()["bucket"]
    from shared.uploads import file_id
    assert f"gs://{bucket}/raw/{w}/{file_id(b'PK-demand')}__demand NY.xlsx" in written
    assert out[0]["file_id"] == file_id(b"PK-demand")
    again = c.post(f"/v1/workspaces/{w}/files/upload", files=files[:1]).json()["files"]
    assert again[0]["status"] == "pending" and len(ws.files(w)) == 2                     # same bytes: no-op
    assert c.post(f"/v1/workspaces/{w}/files/upload",
                  files=[("files", ("x.exe", b"MZ", "application/octet-stream"))]).status_code == 415
    assert c.post(f"/v1/workspaces/{w}/files/upload",
                  files=[("files", ("e.csv", b"", "text/csv"))]).status_code == 400
    import guards as g
    cap = g.limits()["max_upload_bytes"]
    g.limits()["max_upload_bytes"] = 4
    try:
        assert c.post(f"/v1/workspaces/{w}/files/upload",
                      files=[("files", ("big.csv", b"12345", "text/csv"))]).status_code == 413
    finally:
        g.limits()["max_upload_bytes"] = cap
    mine = c.post("/v1/workspaces", json={}, headers={"X-User-Id": "olive"}).json()["workspace_id"]
    assert c.post(f"/v1/workspaces/{mine}/files/upload", files=files[:1],
                  headers={"X-User-Id": "mallory"}).status_code == 404                 # someone else's workspace


def test_chat_concurrency_cap(api_client, monkeypatch):
    c, ws, _ = api_client
    import api
    w = ws.create_workspace("t")["workspace_id"]
    v = ws.add_version(w, [], "t")
    ws.update_version(w, v["version"], status="completed")
    api._guards["chat"] = Slots(0, "chat requests")
    api._guards["chat"]._sem = threading.BoundedSemaphore(1)
    api._guards["chat"]._sem.acquire()          # one chat already in flight
    r = c.post("/v1/chat", json={"workspace_id": w, "message": "hi"})
    assert r.status_code == 503 and r.headers["Retry-After"]
    assert ws.chat(w) == []                     # a refused question is not saved


def test_unhandled_error_is_generic_with_error_id(api_client, monkeypatch):
    c, ws, _ = api_client
    import service
    monkeypatch.setattr(service, "ws_store", lambda: (_ for _ in ()).throw(RuntimeError("secret table qi.x.y")))
    r = c.get("/v1/workspaces")
    assert r.status_code == 500
    body = r.json()
    assert "secret" not in body["detail"] and body["error_id"] == r.headers["X-Request-ID"]


def test_meta(api_client):
    c, ws, _ = api_client
    m = c.get("/v1/meta").json()
    assert ".xlsx" in m["accepted_formats"] and m["limits"]["max_upload_bytes"] > 0
    assert m["whatif"]["service_level"]["default"] == 0.95 and m["labels"]["stock"].endswith("SIMULATED")
    assert "BTS" in m["labels"]["transport"]


def test_openapi_up_to_date():
    """docs/openapi.json is the UI team's contract: re-run `python infra/export_openapi.py` after API changes."""
    import importlib.util
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[3]
    spec = importlib.util.spec_from_file_location("export_openapi", root / "infra" / "export_openapi.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert (root / "docs" / "openapi.json").read_text(encoding="utf-8") == mod.render(), \
        "docs/openapi.json is stale: run python infra/export_openapi.py"


def test_run_endpoints_respect_owner_and_internal_fields_hidden(api_client):
    c, ws, _ = api_client
    b = c.post("/v1/workspaces", json={}, headers={"X-User-Id": "bob"}).json()
    assert not {"owner", "deleted_at"} & set(b)
    run = f"{b['workspace_id']}-v1"
    assert c.get(f"/v1/runs/{run}/events", headers={"X-User-Id": "alice"}).status_code == 404
    assert c.get(f"/v1/runs/{run}/summary", headers={"X-User-Id": "alice"}).status_code == 404
    c.post(f"/v1/workspaces/{b['workspace_id']}/files/upload", headers={"X-User-Id": "bob"},
           files=[("files", ("d.csv", b"a,b\n", "text/csv"))])
    f = c.get(f"/v1/workspaces/{b['workspace_id']}", headers={"X-User-Id": "bob"}).json()["files"][0]
    assert "gcs_uri" not in f and f["name"] == "d.csv"

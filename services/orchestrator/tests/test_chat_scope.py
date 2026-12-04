"""Chat tools only read the chat's own workspace / run (chat_scope.py), and every chat tool checks the scope."""
import ast
import pathlib

from chat_scope import build_denied, run_denied, scoped, workspace_denied

W = "ws-20261203-163824-dcb3"


def test_no_scope_allows_everything():
    assert run_denied("anything") is None and workspace_denied("x") is None and build_denied("r") is None


def test_workspace_scope():
    with scoped(workspace_id=W):
        assert run_denied(f"{W}-v8") is None
        assert run_denied("ws-20261203-205142-2432-v1")["status"] == "not_allowed"
        assert run_denied(f"{W}-v8x")["status"] == "not_allowed"
        assert run_denied("run-20261125-01")["status"] == "not_allowed"
        assert workspace_denied(W) is None and workspace_denied("ws-other")["status"] == "not_allowed"
        assert build_denied(f"{W}-v9")["status"] == "not_started"
    assert run_denied("run-20261125-01") is None          # scope ends with the turn


def test_run_scope():
    with scoped(run_id="run-20261125-01"):
        assert run_denied("run-20261125-01") is None and build_denied("run-20261125-01") is None
        assert run_denied("run-x")["status"] == "not_allowed" and build_denied("run-x")["status"] == "not_started"
        assert workspace_denied(W)["status"] == "not_allowed"


def test_every_chat_tool_checks_scope():
    """Guard: a new tool in agent.py that takes run_id / workspace_id must call a *_denied check first."""
    tree = ast.parse((pathlib.Path(__file__).resolve().parents[1] / "agent.py").read_text(encoding="utf-8"))
    for fn in (n for n in tree.body if isinstance(n, ast.FunctionDef)):
        args = {a.arg for a in fn.args.args}
        if args & {"run_id", "workspace_id"}:
            calls = {c.func.id for c in ast.walk(fn) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
            assert calls & {"run_denied", "workspace_denied", "build_denied"}, f"{fn.name} does not check chat scope"


def test_rest_chat_runs_agent_inside_workspace_scope(monkeypatch):
    from fastapi.testclient import TestClient
    import api
    import chat_scope
    import service
    from workspaces import MemoryWorkspaceStore
    ws = MemoryWorkspaceStore()
    w = ws.create_workspace("t")["workspace_id"]
    ws.update_version(w, ws.add_version(w, [], "t")["version"], status="completed")
    seen = []

    async def fake_agent(sid, text):
        seen.append(chat_scope._SCOPE.get())
        return "ok"
    monkeypatch.setattr(service, "_ws_store", ws)
    monkeypatch.setattr(api, "ask_agent", fake_agent)
    monkeypatch.setattr(api, "_guards", {})
    assert TestClient(api.app).post("/v1/chat", json={"workspace_id": w, "message": "hi"}).json()["reply"] == "ok"
    assert seen == [{"workspace_id": w, "run_id": None}] and chat_scope._SCOPE.get() is None

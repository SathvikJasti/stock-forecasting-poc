"""Soft delete of a workspace ("Delete chat"): REST, store, manager cancel."""
import threading

from test_workspaces import client, make, new_ws, uri  # noqa: F401  (client is a fixture)


def test_rest_delete_hides_workspace_and_blocks_everything(client):
    c, m, ws = client
    wid = c.post("/workspaces", json={"title": "Doomed"}).json()["workspace_id"]
    keep = c.post("/workspaces", json={"title": "Keeper"}).json()["workspace_id"]
    assert c.delete(f"/workspaces/{wid}").status_code == 204
    assert [x["workspace_id"] for x in c.get("/workspaces").json()] == [keep]
    assert c.get(f"/workspaces/{wid}").status_code == 404
    assert c.post(f"/workspaces/{wid}/files", json={"gcs_uris": [uri(wid, "demand_NY.xlsx")]}).status_code == 404
    assert c.get(f"/workspaces/{wid}/chat").status_code == 404
    assert c.get(f"/workspaces/{wid}/dashboard").status_code == 404
    assert c.post("/chat", json={"workspace_id": wid, "message": "hi"}).status_code == 404
    assert c.delete(f"/workspaces/{wid}").status_code == 404           # already gone
    assert c.delete("/workspaces/ws-nope").status_code == 404
    assert c.get(f"/workspaces/{keep}").status_code == 200
    assert ws._ws[wid]["deleted_at"] and ws._ws[keep]["deleted_at"] is None   # soft: the row is kept


def test_delete_cancels_running_version_and_keeps_rows():
    m, ws, runs, mcp, infos = make(0.05)
    w = new_ws(ws)
    mcp.gate["run_forecast_pipeline"] = threading.Event()
    m.add_files(w, [uri(w, "demand_NY.xlsx"), uri(w, "stock_levels.xlsx")])
    assert mcp.entered.setdefault("run_forecast_pipeline", threading.Event()).wait(10)
    assert m.delete_workspace(w) is True
    mcp.gate["run_forecast_pipeline"].set()
    assert m.wait_idle(w, 10)
    assert ws._versions[w][1]["status"] == "superseded" and list(ws._versions[w]) == [1]   # no follow-up version
    assert len(ws._files[w]) == 2                                                          # data kept
    assert ws.list_workspaces() == [] and ws.get_workspace(w) is None


def test_delete_pending_before_first_version_runs_nothing():
    m, ws, runs, mcp, infos = make(0.3)
    w = new_ws(ws)
    m.add_files(w, [uri(w, "demand_NY.xlsx")])
    assert m.delete_workspace(w) is True
    assert m.wait_idle(w, 10)
    assert ws._versions[w] == {} and not mcp.calls

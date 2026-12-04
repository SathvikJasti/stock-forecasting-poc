"""What one chat turn may read. Chat tools take run_id / workspace_id from the LLM, so a prompt could name another
workspace's run (another user's data with X-User-Id) or ask to start a pipeline. api.chat sets the scope for the turn;
every chat tool checks it. ADK calls the tools inside the same task, so the contextvar reaches them.

    with scoped(workspace_id="ws-..."):   # workspace chat: runs <workspace_id>-v<n> only, no build_plan
    with scoped(run_id="run-..."):        # v1 run chat: that run only
"""
from __future__ import annotations

import contextvars
from contextlib import contextmanager

_SCOPE: contextvars.ContextVar[dict | None] = contextvars.ContextVar("chat_scope", default=None)
NOT_ALLOWED = "This chat can only use data from its own workspace; ask in that workspace's chat instead."


@contextmanager
def scoped(workspace_id: str | None = None, run_id: str | None = None):
    token = _SCOPE.set({"workspace_id": workspace_id, "run_id": run_id})
    try:
        yield
    finally:
        _SCOPE.reset(token)


def run_denied(run_id: str) -> dict | None:
    """None if this turn may read `run_id`, else a tool result explaining the refusal. No scope = internal call: allowed."""
    s = _SCOPE.get()
    if s is None:
        return None
    ws, own = s.get("workspace_id"), s.get("run_id")
    if (ws and str(run_id).startswith(f"{ws}-v") and str(run_id)[len(ws) + 2:].isdigit()) or (own and run_id == own):
        return None
    return {"run_id": run_id, "status": "not_allowed", "message": NOT_ALLOWED}


def workspace_denied(workspace_id: str) -> dict | None:
    s = _SCOPE.get()
    if s is None or s.get("workspace_id") == workspace_id:
        return None
    return {"workspace_id": workspace_id, "status": "not_allowed", "message": NOT_ALLOWED}


def build_denied(run_id: str) -> dict | None:
    """Starting a pipeline from chat: only in a v1 run chat for that same run (workspaces recompute on file changes)."""
    s = _SCOPE.get()
    if s is None or (s.get("run_id") and s["run_id"] == run_id and not s.get("workspace_id")):
        return None
    return {"run_id": run_id, "status": "not_started",
            "message": "Plans are rebuilt automatically when files are added or removed in the workspace."}

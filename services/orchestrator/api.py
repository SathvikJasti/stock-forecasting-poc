"""Plain REST API (the Streamlit UI and, later, the existing UI call this). Auth is Cloud Run IAM (no code here).

POST /runs                       {"files": ["gs://.../raw/<run_id>/a.xlsx", ...]}  or  {"run_id": "<run_id>"}  -> 202 {run_id}
GET  /runs/{run_id}              status + per-step status, timings and llm_calls/llm_tokens (+ run totals)
GET  /runs/{run_id}/events?after=<seq>   progress events with seq > after (default -1 = all), plus status, steps
                                 and run llm totals; served from the in-process buffer (no BigQuery per poll)
GET  /runs/{run_id}/summary      {"gs_uri", "url" (signed, may be null), "download" (authenticated path)}
GET  /runs/{run_id}/summary/download   the .xlsx bytes
POST /chat                       {"workspace_id", "message"} -> {"reply", "version", "run_id"} (latest completed version)
                                 back-compat: {"run_id", "message", "session_id"?}  -> {"reply", "session_id"}
GET  /healthz
GET  /workspaces/{id}/dashboard?version=          KPIs, states, stock-outs, transport, risks, trend, quality (dashboard.py)
GET  /workspaces/{id}/dashboard/series?state=&drug=&version=   demand history + forecast + backtest WAPE
POST /workspaces/{id}/whatif {version?, service_level?, review_days?, lead_time_delta_days?, demand_scale?}
POST /chat also takes context {chart, title, rows, notes} (a chart's data; rows capped by orchestrator.chat.context_max_rows)

Workspaces (v2; manager.py runs the debounced versions):
POST   /workspaces {title?}                       -> the workspace (as GET /workspaces/{id})
GET    /workspaces                                -> [{workspace_id, title, created_at, updated_at, current_version, file_count}]
GET    /workspaces/{id}                           -> {workspace_id, title, created_at, updated_at, files[], versions[] newest
                                                     first (diff headline/counts, no items), current_version,
                                                     active_run {run_id, status, version}|null, pending}
PATCH  /workspaces/{id} {title}
DELETE /workspaces/{id}                           -> 204 (soft delete: deleted_at set, listing/GET/etc. then return 404)
POST   /workspaces/{id}/files {gcs_uris}          -> 202 {files: [{file_id, name, status}]}
DELETE /workspaces/{id}/files/{file_id}           -> 202 {file_id, name, status: "removed"}
GET    /workspaces/{id}/versions/{v}              -> version + full diff + files used
GET    /workspaces/{id}/versions/{v}/summary/download
GET    /workspaces/{id}/chat                      -> {workspace_id, messages: [{ts, role, content, version}]}
"""
import json
import re
import uuid
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from shared import gcs
from shared.config import settings
from shared.logging import get_logger

import export
import service
from runs import llm_totals

log = get_logger("orchestrator")
app = FastAPI(title="stockpoc orchestrator")
_chat = {}      # one ADK runner per process; sessions live in memory (POC: lost on instance restart)


class RunRequest(BaseModel):
    files: Optional[list[str]] = None
    run_id: Optional[str] = None


class ChatRequest(BaseModel):
    message: str
    workspace_id: Optional[str] = None
    run_id: Optional[str] = None
    session_id: Optional[str] = None
    version: Optional[int] = None        # answer about this completed version (default: the latest completed)
    context: Optional[dict] = None       # {chart, title, rows, notes}: a chart's data, passed to the LLM as data


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    """Return the error text (IAM-protected service) so the UI and operators can see why, and log it."""
    log.error("unhandled error", fields={"path": request.url.path, "error": f"{type(exc).__name__}: {exc}"})
    return JSONResponse({"detail": f"{type(exc).__name__}: {str(exc)[:500]}"}, status_code=500)


@app.get("/healthz")
@app.get("/health")        # Cloud Run's frontend reserves /healthz externally; /health works through the public URL
def healthz():
    return {"status": "ok"}


@app.post("/runs", status_code=202)
def create_run(req: RunRequest):
    try:
        return service.start_run(req.files, req.run_id)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/runs/{run_id}")
def get_run(run_id: str):
    r = service.store().get(run_id)
    if not r:
        raise HTTPException(404, "unknown run_id")
    return {**r, **llm_totals(r.get("steps") or [])}


@app.get("/runs/{run_id}/events")
def get_run_events(run_id: str, after: int = -1):
    """{"run_id", "status", "events": [{seq, ts, step, sub_step, status, message, pct, seconds, llm_calls, llm_tokens}],
    "steps", "llm_calls", "llm_tokens"}. In-memory when the run executes in this process; else BigQuery."""
    ev = service.events().read(run_id, after)
    if ev is not None:
        return ev
    r = service.store().get(run_id)
    if not r:
        raise HTTPException(404, f"run {run_id} not found")
    p = service.events().persister
    events = p.read(run_id, after) if p is not None else []
    steps = r.get("steps") or []
    return {"run_id": run_id, "status": r["status"], "events": events, "steps": steps, **llm_totals(steps)}


def _completed(run_id: str) -> dict:
    r = service.store().get(run_id)
    if not r:
        raise HTTPException(404, "unknown run_id")
    if r["status"] != "completed" or not r["output_uri"]:
        raise HTTPException(409, f"run is {r['status']}; summary not ready")
    return r


@app.get("/runs/{run_id}/summary")
def get_summary(run_id: str):
    r = _completed(run_id)
    return {"run_id": run_id, "gs_uri": r["output_uri"], "url": export.signed_url(r["output_uri"]),
            "download": f"/runs/{run_id}/summary/download"}


@app.get("/runs/{run_id}/summary/download")
def download_summary(run_id: str):
    r = _completed(run_id)
    return Response(gcs.read_bytes(r["output_uri"]), headers={"Content-Disposition": f'attachment; filename="summary_{run_id}.xlsx"'},
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


async def _chat_runner():
    if not _chat:
        from google.adk.runners import Runner
        from google.adk.sessions import InMemorySessionService
        from agent import root_agent
        svc = InMemorySessionService()
        _chat.update(svc=svc, runner=Runner(agent=root_agent, app_name="stockpoc", session_service=svc))
    return _chat["svc"], _chat["runner"]




async def ask_agent(session_id: str, text: str) -> str:
    """One chat turn with the root agent (ADK session per session_id, in memory)."""
    from google.genai import types
    svc, runner = await _chat_runner()
    if not await svc.get_session(app_name="stockpoc", user_id="user", session_id=session_id):
        await svc.create_session(app_name="stockpoc", user_id="user", session_id=session_id)
    reply = ""
    async for ev in runner.run_async(user_id="user", session_id=session_id,
                                     new_message=types.Content(role="user", parts=[types.Part(text=text)])):
        if ev.is_final_response() and ev.content and ev.content.parts:
            reply = "".join(p.text or "" for p in ev.content.parts if p.text and not getattr(p, "thought", False))
    return strip_context_echo(reply)


_ECHO = re.compile(r"^\s*\[[^\]\r\n]*(?:run_id|Workspace:|current version)[^\]\r\n]*\]\s*")


def strip_context_echo(reply: str) -> str:
    """Drop a leading '[Workspace: ...; Current run_id: ...]' block the model sometimes copies from the prompt."""
    return _ECHO.sub("", reply or "", count=1)


CONTEXT_HEADER = "[Chart data - explain using only these values and tool results]"


def context_block(ctx: dict | None) -> tuple[str, str]:
    """(text block for the LLM, marker saved with the user message) for a chart context; rows are capped at
    orchestrator.chat.context_max_rows. ("", "") when there is no context."""
    if not ctx:
        return "", ""
    cap = int(settings()["orchestrator"]["chat"]["context_max_rows"])
    rows = list(ctx.get("rows") or [])
    data = {"chart": ctx.get("chart"), "title": ctx.get("title"), "rows": rows[:cap], "notes": ctx.get("notes")}
    if len(rows) > cap:
        data["rows_truncated"] = f"showing {cap} of {len(rows)} rows"
    title = ctx.get("title") or ctx.get("chart")
    return (f"{CONTEXT_HEADER}\n{json.dumps(data, default=str)}\n[End of chart data]\n",
            (f" (about chart: {title})" if title else ""))


NO_VERSION_REPLY = ("There is no completed version in this workspace yet. Add demand and stock files; I can answer "
                    "questions once the first version is ready.")


@app.post("/chat")
async def chat(req: ChatRequest):
    """{workspace_id, message} -> {reply, version, run_id}: answers about `version` (completed) or else the latest completed version; both
    messages are saved to chat_messages. Back-compat: {run_id, message, session_id?} -> {reply, session_id}."""
    if req.workspace_id:
        ws = service.ws_store()
        if not ws.has(req.workspace_id):
            raise HTTPException(404, f"workspace {req.workspace_id} not found")
        if req.version is not None:
            cur = ws.get_version(req.workspace_id, req.version)
            if cur is None or cur["status"] != "completed":
                raise HTTPException(404, f"version {req.version} of {req.workspace_id} not found or not completed")
        else:
            cur = ws.latest_completed(req.workspace_id)
        version = cur["version"] if cur else None
        block, marker = context_block(req.context)
        ws.add_chat(req.workspace_id, "user", req.message + marker, version)
        if cur is None:
            reply = NO_VERSION_REPLY
        else:
            text = (f"[Workspace: {req.workspace_id}; current version: v{version}; Current run_id: {cur['run_id']}] "
                    f"{req.message}\n{block}")
            reply = await ask_agent(f"ws:{req.workspace_id}", text)
        ws.add_chat(req.workspace_id, "assistant", reply, version)
        log.info("chat", run_id=cur["run_id"] if cur else None, fields={"workspace_id": req.workspace_id})
        return {"reply": reply, "version": version, "run_id": cur["run_id"] if cur else None}
    if not req.run_id:
        raise HTTPException(400, "give workspace_id (or run_id)")
    sid = req.session_id or f"{req.run_id}-{uuid.uuid4().hex[:6]}"
    reply = await ask_agent(sid, f"[Current run_id: {req.run_id}] {req.message}")
    log.info("chat", run_id=req.run_id, fields={"session": sid})
    return {"reply": reply, "session_id": sid}


# ------------------------------------------------------------------ workspaces (v2)

class WorkspaceCreate(BaseModel):
    title: Optional[str] = None


class WorkspacePatch(BaseModel):
    title: str


class FilesRequest(BaseModel):
    gcs_uris: list[str]


def _need_ws(workspace_id: str) -> None:
    if not service.ws_store().has(workspace_id):
        raise HTTPException(404, f"workspace {workspace_id} not found")


@app.post("/workspaces")
def create_workspace(req: Optional[WorkspaceCreate] = None):
    w = service.ws_store().create_workspace((req.title if req else None) or None)
    return service.manager().view(w["workspace_id"])


@app.get("/workspaces")
def list_workspaces():
    return service.ws_store().list_workspaces()


@app.get("/workspaces/{workspace_id}")
def get_workspace(workspace_id: str):
    v = service.manager().view(workspace_id)
    if v is None:
        raise HTTPException(404, f"workspace {workspace_id} not found")
    return v


@app.delete("/workspaces/{workspace_id}", status_code=204)
def delete_workspace(workspace_id: str):
    """Soft delete (deleted_at); a running or pending version is cancelled; data rows are kept."""
    if not service.manager().delete_workspace(workspace_id):
        raise HTTPException(404, f"workspace {workspace_id} not found")


@app.patch("/workspaces/{workspace_id}")
def patch_workspace(workspace_id: str, req: WorkspacePatch):
    _need_ws(workspace_id)
    service.ws_store().update_workspace(workspace_id, title=req.title)
    return service.manager().view(workspace_id)


@app.post("/workspaces/{workspace_id}/files", status_code=202)
def add_files(workspace_id: str, req: FilesRequest):
    _need_ws(workspace_id)
    try:
        return {"files": service.manager().add_files(workspace_id, req.gcs_uris)}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.delete("/workspaces/{workspace_id}/files/{file_id}", status_code=202)
def remove_file(workspace_id: str, file_id: str):
    _need_ws(workspace_id)
    try:
        return service.manager().remove_file(workspace_id, file_id)
    except KeyError:
        raise HTTPException(404, f"file {file_id} not in workspace {workspace_id}")


def _version(workspace_id: str, version: int) -> dict:
    _need_ws(workspace_id)
    v = service.ws_store().get_version(workspace_id, version)
    if v is None:
        raise HTTPException(404, f"version {version} not found in workspace {workspace_id}")
    return v


@app.get("/workspaces/{workspace_id}/versions/{version}")
def get_version(workspace_id: str, version: int):
    """The version with its full diff and the files it used."""
    v = _version(workspace_id, version)
    st = service.ws_store()
    files = [f for f in (st.get_file(workspace_id, i) for i in v["file_ids"]) if f]
    return {**service.manager().version_entry(v), "diff": v.get("diff"),
            "files": [{k: x for k, x in f.items() if k != "workspace_id"} for f in files]}


@app.get("/workspaces/{workspace_id}/versions/{version}/summary/download")
def download_version_summary(workspace_id: str, version: int):
    v = _version(workspace_id, version)
    if v["status"] != "completed" or not v.get("output_uri"):
        raise HTTPException(409, f"version {version} is {v['status']}; summary not ready")
    name = f"summary_{workspace_id}_v{version}.xlsx"
    return Response(gcs.read_bytes(v["output_uri"]), headers={"Content-Disposition": f'attachment; filename="{name}"'},
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.get("/workspaces/{workspace_id}/chat")
def get_chat(workspace_id: str):
    """{"workspace_id", "messages": [{ts, role, content, version}]} oldest first."""
    _need_ws(workspace_id)
    msgs = [{k: m[k] for k in ("ts", "role", "content", "version")} for m in service.ws_store().chat(workspace_id)]
    return {"workspace_id": workspace_id, "messages": msgs}


# ------------------------------------------------------------------ dashboard (v2 phase 3)

import dashboard


def _dash_call(workspace_id: str, fn, *args, **kw):
    _need_ws(workspace_id)
    try:
        return fn(*args, **kw)
    except KeyError as e:
        raise HTTPException(404, str(e.args[0]))
    except LookupError as e:
        raise HTTPException(409, str(e))


@app.get("/workspaces/{workspace_id}/dashboard")
def get_dashboard(workspace_id: str, version: Optional[int] = None):
    return _dash_call(workspace_id, dashboard.build_dashboard, service.ws_store(), workspace_id, version)


@app.get("/workspaces/{workspace_id}/dashboard/series")
def get_dashboard_series(workspace_id: str, state: str, drug: str, version: Optional[int] = None):
    return _dash_call(workspace_id, dashboard.build_series, service.ws_store(), workspace_id, state, drug, version)


class WhatIfRequest(BaseModel):
    version: Optional[int] = None
    service_level: Optional[float] = None
    review_days: Optional[int] = None
    lead_time_delta_days: Optional[int] = None
    demand_scale: Optional[float] = None


@app.post("/workspaces/{workspace_id}/whatif")
async def post_whatif(workspace_id: str, req: WhatIfRequest):
    """Recompute the plan and transport with changed parameters (no writes); see whatif.run_whatif."""
    import whatif                      # lazy: module is owned by another task
    _need_ws(workspace_id)
    params = req.model_dump(exclude={"version"}, exclude_none=True)
    try:
        v = dashboard.resolve_version(service.ws_store(), workspace_id, req.version)
        return await run_in_threadpool(whatif.run_whatif, service.ws_store(), workspace_id, v["version"], params)
    except KeyError as e:
        raise HTTPException(404, str(e.args[0]))
    except LookupError as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))

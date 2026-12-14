"""Plain REST API for the Streamlit UI and the existing UI. Auth is Cloud Run IAM (no code here); guardrails in guards.py.
Full reference for UI integration: docs/api.md (OpenAPI: GET /openapi.json, interactive: GET /docs).

Every route below is served at /v1/<path> (the documented, stable prefix) and at /<path> (unversioned, kept for the
Streamlit UI). Optional header X-User-Id scopes workspaces to an end user (see guards.py).

GET    /meta                                      accepted formats, limits, what-if bounds, labels the UI must show
POST   /workspaces {title?}                       -> the workspace (as GET /workspaces/{id})
GET    /workspaces                                -> [{workspace_id, title, created_at, updated_at, current_version, file_count}]
GET    /workspaces/{id}                           -> {workspace_id, title, created_at, updated_at, files[], versions[] newest
                                                     first (diff headline/counts, no items), current_version,
                                                     active_run {run_id, status, version}|null, pending}
PATCH  /workspaces/{id} {title}
DELETE /workspaces/{id}                           -> 204 (soft delete: deleted_at set, listing/GET/etc. then return 404)
POST   /workspaces/{id}/files/upload  multipart `files` -> 202 {files: [{file_id, name, status}]}
POST   /workspaces/{id}/files {gcs_uris}          -> 202 {files: [{file_id, name, status}]}  (objects already in the bucket)
DELETE /workspaces/{id}/files/{file_id}           -> 202 {file_id, name, status: "removed"}
GET    /workspaces/{id}/versions/{v}              -> version + full diff + files used
GET    /workspaces/{id}/versions/{v}/summary/download
GET    /workspaces/{id}/chat                      -> {workspace_id, messages: [{ts, role, content, version}]}
GET    /workspaces/{id}/dashboard?version=        KPIs, states, stock-outs, transport, risks, trend, quality (dashboard.py)
GET    /workspaces/{id}/dashboard/series?state=&drug=&version=   demand history + forecast + backtest WAPE
POST   /workspaces/{id}/whatif {version?, service_level?, review_days?, lead_time_delta_days?, demand_scale?}
POST   /chat {workspace_id, message, version?, context?} -> {reply, version, run_id}
GET    /runs/{run_id}/events?after=<seq>          progress events of a version's run (run_id from active_run)
v1 runs (no workspace): POST /runs, GET /runs/{id}, GET /runs/{id}/summary, GET /runs/{id}/summary/download
GET    /health, /healthz                          (root only, never rate limited)
Session routes of the existing web UI (root only, sessions_api.py): /create_session, /list_sessions, /get_session,
/delete_session, /query, /query/stream, /list_artifacts, /get_artifact.
"""
import json
import mimetypes
import re
import uuid
from typing import Optional

from fastapi import APIRouter, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from shared import gcs
from shared.config import settings
from shared.logging import get_logger
from shared.uploads import raw_object_name, safe_filename

import chat_scope
import export
import guards
import service
from guards import GuardError
from runs import llm_totals

log = get_logger("orchestrator")
API_VERSION = "1.0.0"
TAGS = [
    {"name": "meta", "description": "Accepted formats, limits and labels the UI must show."},
    {"name": "workspaces", "description": "A workspace (one chat) holds files; every file change makes a new version."},
    {"name": "files", "description": "Add (upload) and remove files; each change triggers a debounced recompute."},
    {"name": "versions", "description": "Versions, what changed, summary workbook download, progress events."},
    {"name": "dashboard", "description": "Dashboard data, per-series forecast, what-if scenarios (no writes)."},
    {"name": "chat", "description": "Questions about a version, answered from tool results (Gemini)."},
    {"name": "sessions", "description": "Session contract of the existing web UI: session = workspace, query = chat "
                                         "and/or files, artifacts = summary workbooks. Root paths (no /v1)."},
    {"name": "runs", "description": "Version-1 style single runs without a workspace (kept for compatibility)."},
]
app = FastAPI(title="Stock planning API (stockpoc orchestrator)", version=API_VERSION, openapi_tags=TAGS,
              description="Upload demand and stock files into a workspace; get a versioned forecast, stock plan, "
                          "transport recommendation, dashboard, what-if and chat. See docs/api.md.")
api = APIRouter()
_chat = {}      # one ADK runner per process; sessions live in memory (POC: lost on instance restart)
_guards: dict = {}
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_REQ_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _limiter() -> guards.RateLimiter:
    if "rate" not in _guards:
        _guards["rate"] = guards.RateLimiter(guards.limits()["rate_per_minute"])
    return _guards["rate"]


def _slots(name: str, key: str, what: str) -> guards.Slots:
    if name not in _guards:
        _guards[name] = guards.Slots(int(guards.limits()[key]), what)
    return _guards[name]


# ------------------------------------------------------------------ middleware and errors

@app.middleware("http")
async def guard_requests(request: Request, call_next):
    """Request id (X-Request-ID in and out), request size cap, per-caller rate limit."""
    rid = request.headers.get("x-request-id")
    rid = rid if rid and _REQ_ID.match(rid) else uuid.uuid4().hex[:16]
    request.state.request_id = rid
    try:
        cl = request.headers.get("content-length")
        cap = int(guards.limits()["max_request_bytes"])
        if cl and cl.isdigit() and int(cl) > cap:
            raise GuardError(413, f"request body is {int(cl):,} bytes; the limit is {cap:,}")
        bucket = guards.bucket_for(request.method, request.url.path)
        if bucket:
            _limiter().check(guards.caller(request.headers, request.client.host if request.client else None), bucket)
    except GuardError as e:
        log.warning("request refused", fields={"path": request.url.path, "status": e.status, "detail": e.detail,
                                               "request_id": rid})
        return JSONResponse({"detail": e.detail}, status_code=e.status, headers={**e.headers, "X-Request-ID": rid})
    resp = await call_next(request)
    resp.headers["X-Request-ID"] = rid
    return resp


@app.exception_handler(GuardError)
async def guard_error(request: Request, exc: GuardError):
    rid = getattr(request.state, "request_id", None)
    return JSONResponse({"detail": exc.detail}, status_code=exc.status,
                        headers={**exc.headers, **({"X-Request-ID": rid} if rid else {})})


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    """Log the error with an id; return the text only if orchestrator.expose_error_details (default: generic)."""
    rid = getattr(request.state, "request_id", None) or uuid.uuid4().hex[:16]
    log.error("unhandled error", fields={"path": request.url.path, "error_id": rid,
                                         "error": f"{type(exc).__name__}: {exc}"})
    if settings()["orchestrator"].get("expose_error_details"):
        detail = f"{type(exc).__name__}: {str(exc)[:500]}"
    else:
        detail = "internal error; quote error_id when reporting it"
    return JSONResponse({"detail": detail, "error_id": rid}, status_code=500, headers={"X-Request-ID": rid})


@app.get("/healthz", include_in_schema=False)
@app.get("/health", tags=["meta"])       # Cloud Run's frontend reserves /healthz externally; /health works through the public URL
def healthz():
    return {"status": "ok"}


@api.get("/meta", tags=["meta"])
def meta():
    """Static facts the UI needs: accepted upload types, limits, what-if bounds and defaults, labels that must be shown
    next to stock and transport numbers."""
    s, lim = settings(), guards.limits()
    w, p = s["whatif"], s["planner"]
    return {
        "api_version": API_VERSION,
        "accepted_formats": list(service.accepted_formats()),
        "limits": {k: lim[k] for k in ("max_upload_bytes", "max_request_bytes", "max_files_per_request",
                                       "max_files_per_workspace", "max_workspaces", "max_title_chars",
                                       "max_message_chars", "max_context_bytes")}
                  | {"rate_per_minute": lim["rate_per_minute"],
                     "chat_context_max_rows": s["orchestrator"]["chat"]["context_max_rows"]},
        "whatif": {"service_level": {"min": w["service_level_min"], "max": w["service_level_max"],
                                     "default": p["service_level"]},
                   "review_days": {"min": w["review_days_min"], "max": w["review_days_max"], "default": p["review_days"]},
                   "lead_time_delta_days": {"min": w["lead_time_delta_min"], "max": w["lead_time_delta_max"],
                                            "default": 0},
                   "demand_scale": {"min": w["demand_scale_min"], "max": w["demand_scale_max"], "default": 1.0}},
        "labels": {"stock": s["orchestrator"]["dashboard"]["notes"]["stock"],
                   "transport": s["transport"]["benchmark_label"]},
        "workspace_debounce_s": s["orchestrator"]["workspace"]["debounce_s"],
    }


# ------------------------------------------------------------------ v1 runs (no workspace)

_VERSION_RUN = re.compile(r"^(ws-[A-Za-z0-9-]+)-v\d+$")


def _need_run(request: Request, run_id: str) -> None:
    """Valid run_id, and a workspace version's run (<workspace_id>-v<n>) only for callers who may use that workspace."""
    guards.check_run_id(run_id)
    m = _VERSION_RUN.match(run_id)
    if m and _owner(request) is not None and not service.ws_store().can_access(m.group(1), _owner(request)):
        raise HTTPException(404, f"run {run_id} not found")

class RunRequest(BaseModel):
    files: Optional[list[str]] = None
    run_id: Optional[str] = None


@api.post("/runs", status_code=202, tags=["runs"])
def create_run(req: RunRequest):
    guards.check_run_id(req.run_id)
    guards.check_count(len(req.files or []), "max_files_per_request", "files")
    try:
        return service.start_run(req.files, req.run_id)
    except ValueError as e:
        raise HTTPException(400, str(e))


@api.get("/runs/{run_id}", tags=["runs"])
def get_run(run_id: str, request: Request):
    _need_run(request, run_id)
    r = service.store().get(run_id)
    if not r:
        raise HTTPException(404, "unknown run_id")
    return {**r, **llm_totals(r.get("steps") or [])}


@api.get("/runs/{run_id}/events", tags=["versions"])
def get_run_events(run_id: str, request: Request, after: int = -1):
    """{"run_id", "status", "events": [{seq, ts, step, sub_step, status, message, pct, seconds, llm_calls, llm_tokens}],
    "steps", "llm_calls", "llm_tokens"}. Poll with after=<last seq seen>. In-memory while the run executes; else BigQuery."""
    _need_run(request, run_id)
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


def _completed(run_id: str, request: Request) -> dict:
    _need_run(request, run_id)
    r = service.store().get(run_id)
    if not r:
        raise HTTPException(404, "unknown run_id")
    if r["status"] != "completed" or not r["output_uri"]:
        raise HTTPException(409, f"run is {r['status']}; summary not ready")
    return r


@api.get("/runs/{run_id}/summary", tags=["runs"])
def get_summary(run_id: str, request: Request):
    r = _completed(run_id, request)
    return {"run_id": run_id, "gs_uri": r["output_uri"], "url": export.signed_url(r["output_uri"]),
            "download": f"/v1/runs/{run_id}/summary/download"}


@api.get("/runs/{run_id}/summary/download", tags=["runs"])
def download_summary(run_id: str, request: Request):
    r = _completed(run_id, request)
    return Response(gcs.read_bytes(r["output_uri"]), media_type=XLSX,
                    headers={"Content-Disposition": f'attachment; filename="summary_{run_id}.xlsx"'})


# ------------------------------------------------------------------ chat

class ChatRequest(BaseModel):
    message: str = Field(min_length=1)
    workspace_id: Optional[str] = None
    run_id: Optional[str] = None
    session_id: Optional[str] = Field(default=None, max_length=128)
    version: Optional[int] = None        # answer about this completed version (default: the latest completed)
    context: Optional[dict] = None       # {chart, title, rows, notes}: a chart's data, passed to the LLM as data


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


async def workspace_chat(workspace_id: str, message: str, version: int | None = None,
                         context: dict | None = None) -> dict:
    """One chat turn in a workspace (caller already checked access and input limits): answers about `version`
    (completed) or else the latest completed version; both messages are saved. -> {reply, version, run_id}."""
    ws = service.ws_store()
    if version is not None:
        cur = ws.get_version(workspace_id, version)
        if cur is None or cur["status"] != "completed":
            raise HTTPException(404, f"version {version} of {workspace_id} not found or not completed")
    else:
        cur = ws.latest_completed(workspace_id)
    version = cur["version"] if cur else None
    block, marker = context_block(context)
    if cur is None:
        ws.add_chat(workspace_id, "user", message + marker, version)
        reply = NO_VERSION_REPLY
    else:
        text = (f"[Workspace: {workspace_id}; current version: v{version}; Current run_id: {cur['run_id']}] "
                f"{message}\n{block}")
        with _slots("chat", "max_concurrent_chats", "chat requests").take():
            ws.add_chat(workspace_id, "user", message + marker, version)
            with chat_scope.scoped(workspace_id=workspace_id):
                reply = await ask_agent(f"ws:{workspace_id}", text)
    ws.add_chat(workspace_id, "assistant", reply, version)
    log.info("chat", run_id=cur["run_id"] if cur else None, fields={"workspace_id": workspace_id})
    return {"reply": reply, "version": version, "run_id": cur["run_id"] if cur else None}


@api.post("/chat", tags=["chat"])
async def chat(req: ChatRequest, request: Request):
    """{workspace_id, message, version?, context?} -> {reply, version, run_id}: answers about `version` (completed) or
    else the latest completed version; both messages are saved (GET /workspaces/{id}/chat).
    Back-compat: {run_id, message, session_id?} -> {reply, session_id}."""
    guards.check_text(req.message, "max_message_chars", "message")
    guards.check_context(req.context)
    if req.workspace_id:
        _need_ws(request, req.workspace_id)
        return await workspace_chat(req.workspace_id, req.message, req.version, req.context)
    if not req.run_id:
        raise HTTPException(400, "give workspace_id (or run_id)")
    guards.check_run_id(req.run_id)
    sid = req.session_id or f"{req.run_id}-{uuid.uuid4().hex[:6]}"
    with _slots("chat", "max_concurrent_chats", "chat requests").take():
        with chat_scope.scoped(run_id=req.run_id):
            reply = await ask_agent(sid, f"[Current run_id: {req.run_id}] {req.message}")
    log.info("chat", run_id=req.run_id, fields={"session": sid})
    return {"reply": reply, "session_id": sid}


# ------------------------------------------------------------------ workspaces (v2)

class WorkspaceCreate(BaseModel):
    title: Optional[str] = None


class WorkspacePatch(BaseModel):
    title: str = Field(min_length=1)


class FilesRequest(BaseModel):
    gcs_uris: list[str]


def _owner(request: Request) -> str | None:
    return guards.user_id(request.headers)


_HIDDEN = {"workspace": ("owner", "deleted_at"), "file": ("gcs_uri",), "version": ("output_uri",)}


def _public(view: dict | None) -> dict | None:
    """A workspace view without storage paths and internal columns (bucket URIs, owner, deleted_at)."""
    if view is None:
        return None
    out = {k: v for k, v in view.items() if k not in _HIDDEN["workspace"]}
    if "files" in out:
        out["files"] = [{k: v for k, v in f.items() if k not in _HIDDEN["file"]} for f in out["files"]]
    if "versions" in out:
        out["versions"] = [{k: v for k, v in x.items() if k not in _HIDDEN["version"]} for x in out["versions"]]
    return out


def _need_ws(request: Request, workspace_id: str) -> None:
    """404 unless the workspace exists and the caller's X-User-Id (if any) may use it."""
    if not service.ws_store().can_access(workspace_id, _owner(request)):
        raise HTTPException(404, f"workspace {workspace_id} not found")


@api.post("/workspaces", tags=["workspaces"])
def create_workspace(request: Request, req: Optional[WorkspaceCreate] = None):
    """Create an empty workspace (owned by X-User-Id when given)."""
    title = (req.title if req else None) or None
    guards.check_text(title, "max_title_chars", "title")
    owner = _owner(request)
    st = service.ws_store()
    cap = int(guards.limits()["max_workspaces"])
    if len(st.list_workspaces(owner)) >= cap:
        raise HTTPException(409, f"workspace limit reached ({cap}); delete old workspaces first")
    w = st.create_workspace(title, owner=owner)
    return _public(service.manager().view(w["workspace_id"]))


@api.get("/workspaces", tags=["workspaces"])
def list_workspaces(request: Request):
    """Most recently updated first. With X-User-Id: only that user's workspaces."""
    return service.ws_store().list_workspaces(_owner(request))


@api.get("/workspaces/{workspace_id}", tags=["workspaces"])
def get_workspace(workspace_id: str, request: Request):
    """Files, versions (newest first), current_version, active_run and pending. Poll this while files are processing."""
    _need_ws(request, workspace_id)
    v = service.manager().view(workspace_id)
    if v is None:
        raise HTTPException(404, f"workspace {workspace_id} not found")
    return _public(v)


@api.delete("/workspaces/{workspace_id}", status_code=204, tags=["workspaces"])
def delete_workspace(workspace_id: str, request: Request):
    """Soft delete (deleted_at); a running or pending version is cancelled; data rows are kept."""
    _need_ws(request, workspace_id)
    if not service.manager().delete_workspace(workspace_id):
        raise HTTPException(404, f"workspace {workspace_id} not found")


@api.patch("/workspaces/{workspace_id}", tags=["workspaces"])
def patch_workspace(workspace_id: str, req: WorkspacePatch, request: Request):
    """Rename."""
    _need_ws(request, workspace_id)
    guards.check_text(req.title, "max_title_chars", "title")
    service.ws_store().update_workspace(workspace_id, title=req.title)
    return _public(service.manager().view(workspace_id))


def _store_uploads(workspace_id: str, items: list[tuple[str, bytes]]) -> list[str]:
    """Write uploads to gs://<bucket>/raw/<ws>/<file_id>__<name> (same naming as the Streamlit UI)."""
    bucket, allowed = settings()["bucket"], service.accepted_formats()
    uris = []
    for name, data in items:
        uri = f"gs://{bucket}/{raw_object_name(workspace_id, data, name, allowed)}"
        gcs.write_bytes(uri, data, mimetypes.guess_type(name)[0] or "application/octet-stream")
        uris.append(uri)
    return uris


async def read_uploads(files: list[UploadFile]) -> list[tuple[str, bytes]]:
    """Validate uploaded files (count, size, type) and read them -> [(safe name, bytes)]. Nothing is stored when any
    file is rejected."""
    guards.check_count(len(files), "max_files_per_request", "files in one request")
    cap, allowed = int(guards.limits()["max_upload_bytes"]), service.accepted_formats()
    items = []
    for f in files:
        data = await f.read(cap + 1)
        if len(data) > cap:
            raise HTTPException(413, f"{f.filename}: over the {cap:,}-byte limit per file")
        if not data:
            raise HTTPException(400, f"{f.filename}: empty file")
        try:
            name = safe_filename(f.filename or "", allowed)
        except ValueError:
            raise HTTPException(415, f"{f.filename}: unsupported file type (accepted: {', '.join(allowed)})")
        items.append((name, data))
    return items


async def accept_uploads(workspace_id: str, items: list[tuple[str, bytes]]) -> list[dict]:
    """Store validated uploads in the bucket and add them to the workspace -> [{file_id, name, status}]."""
    uris = await run_in_threadpool(_store_uploads, workspace_id, items)
    try:
        return await run_in_threadpool(service.manager().add_files, workspace_id, uris)
    except ValueError as e:
        raise HTTPException(400, str(e))


@api.post("/workspaces/{workspace_id}/files/upload", status_code=202, tags=["files"])
async def upload_files(workspace_id: str, request: Request, files: list[UploadFile] = File(...)):
    """Upload files (multipart/form-data, field `files`, repeat it per file). They are stored in the project bucket and
    added to the workspace (status `pending`); a new version starts after the debounce. Re-uploading identical bytes is
    a no-op (same file_id)."""
    _need_ws(request, workspace_id)
    items = await read_uploads(files)
    return {"files": await accept_uploads(workspace_id, items)}


@api.post("/workspaces/{workspace_id}/files", status_code=202, tags=["files"])
def add_files(workspace_id: str, req: FilesRequest, request: Request):
    """Add objects already uploaded to gs://<bucket>/raw/<workspace_id>/ (for callers with bucket access)."""
    _need_ws(request, workspace_id)
    guards.check_count(len(req.gcs_uris), "max_files_per_request", "files in one request")
    try:
        return {"files": service.manager().add_files(workspace_id, req.gcs_uris)}
    except ValueError as e:
        raise HTTPException(400, str(e))


@api.delete("/workspaces/{workspace_id}/files/{file_id}", status_code=202, tags=["files"])
def remove_file(workspace_id: str, file_id: str, request: Request):
    """Remove a file; a new version starts after the debounce."""
    _need_ws(request, workspace_id)
    try:
        return service.manager().remove_file(workspace_id, file_id)
    except KeyError:
        raise HTTPException(404, f"file {file_id} not in workspace {workspace_id}")


def _version(request: Request, workspace_id: str, version: int) -> dict:
    _need_ws(request, workspace_id)
    v = service.ws_store().get_version(workspace_id, version)
    if v is None:
        raise HTTPException(404, f"version {version} not found in workspace {workspace_id}")
    return v


@api.get("/workspaces/{workspace_id}/versions/{version}", tags=["versions"])
def get_version(workspace_id: str, version: int, request: Request):
    """The version with its full diff (what changed vs the previous completed version) and the files it used."""
    v = _version(request, workspace_id, version)
    st = service.ws_store()
    files = [f for f in (st.get_file(workspace_id, i) for i in v["file_ids"]) if f]
    entry = {k: x for k, x in service.manager().version_entry(v).items() if k not in _HIDDEN["version"]}
    return {**entry, "diff": v.get("diff"),
            "files": [{k: x for k, x in f.items() if k not in ("workspace_id", *_HIDDEN["file"])} for f in files]}


@api.get("/workspaces/{workspace_id}/versions/{version}/summary/download", tags=["versions"])
def download_version_summary(workspace_id: str, version: int, request: Request):
    """The version's summary workbook (.xlsx bytes)."""
    v = _version(request, workspace_id, version)
    if v["status"] != "completed" or not v.get("output_uri"):
        raise HTTPException(409, f"version {version} is {v['status']}; summary not ready")
    name = f"summary_{workspace_id}_v{version}.xlsx"
    return Response(gcs.read_bytes(v["output_uri"]), media_type=XLSX,
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@api.get("/workspaces/{workspace_id}/chat", tags=["chat"])
def get_chat(workspace_id: str, request: Request):
    """{"workspace_id", "messages": [{ts, role, content, version}]} oldest first."""
    _need_ws(request, workspace_id)
    msgs = [{k: m[k] for k in ("ts", "role", "content", "version")} for m in service.ws_store().chat(workspace_id)]
    return {"workspace_id": workspace_id, "messages": msgs}


# ------------------------------------------------------------------ dashboard (v2 phase 3)

import dashboard  # noqa: E402


def _dash_call(request: Request, workspace_id: str, fn, *args, **kw):
    _need_ws(request, workspace_id)
    try:
        return fn(*args, **kw)
    except KeyError as e:
        raise HTTPException(404, str(e.args[0]))
    except LookupError as e:
        raise HTTPException(409, str(e))


@api.get("/workspaces/{workspace_id}/dashboard", tags=["dashboard"])
def get_dashboard(workspace_id: str, request: Request, version: Optional[int] = None):
    """KPIs, per-state tiles, stock-outs, transport, risks, version trend, data quality, notes (default: latest completed)."""
    return _dash_call(request, workspace_id, dashboard.build_dashboard, service.ws_store(), workspace_id, version)


@api.get("/workspaces/{workspace_id}/dashboard/series", tags=["dashboard"])
def get_dashboard_series(workspace_id: str, state: str, drug: str, request: Request, version: Optional[int] = None):
    """One series: demand history, P10/P50/P90 forecast, backtest WAPE."""
    return _dash_call(request, workspace_id, dashboard.build_series, service.ws_store(), workspace_id, state, drug,
                      version)


class WhatIfRequest(BaseModel):
    version: Optional[int] = None
    service_level: Optional[float] = None
    review_days: Optional[int] = None
    lead_time_delta_days: Optional[int] = None
    demand_scale: Optional[float] = None


@api.post("/workspaces/{workspace_id}/whatif", tags=["dashboard"])
async def post_whatif(workspace_id: str, req: WhatIfRequest, request: Request):
    """Recompute the plan and transport with changed parameters (no writes); bounds in GET /meta `whatif`."""
    import whatif
    _need_ws(request, workspace_id)
    params = req.model_dump(exclude={"version"}, exclude_none=True)
    try:
        v = dashboard.resolve_version(service.ws_store(), workspace_id, req.version)
        with _slots("whatif", "max_concurrent_whatif", "what-if requests").take():
            return await run_in_threadpool(whatif.run_whatif, service.ws_store(), workspace_id, v["version"], params)
    except KeyError as e:
        raise HTTPException(404, str(e.args[0]))
    except LookupError as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


import sessions_api  # noqa: E402

app.include_router(sessions_api.router)               # session contract of the existing web UI (root paths, as given)
app.include_router(api, prefix="/v1")                 # documented, stable
app.include_router(api, include_in_schema=False)      # unversioned aliases (Streamlit UI, older callers)

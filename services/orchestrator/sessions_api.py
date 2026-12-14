"""Session-style routes for the existing web UI (the contract the UI team gave us), mapped onto workspaces.

session = workspace (one chat). session_id = workspace_id. user_id = the workspace owner (same as X-User-Id).
artifact = a completed version's summary workbook, named summary_v<n>.xlsx.

POST   /create_session {user_id, title?}                       -> session
GET    /list_sessions/{user_id}                                -> {user_id, sessions[]}
GET    /get_session/{user_id}/{session_id}                     -> session + files, versions, messages
DELETE /delete_session/{user_id}/{session_id}                  -> {user_id, session_id, deleted: true}
POST   /query        JSON or multipart (message and/or files)  -> {reply, files, versions, ...} after the work is done
POST   /query/stream same input                                -> text/event-stream: files, progress, version, message, done
GET    /list_artifacts/{user_id}/{session_id}                  -> {artifacts[]}
GET    /get_artifact/{user_id}/{session_id}/{filename}         -> .xlsx bytes

Served at the root path exactly as listed (no /v1). Full guide: docs/api.md section "Session API".
Rate limits are applied here (not in the middleware) because the user id is in the path or body.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, AsyncIterator, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ValidationError
from starlette.datastructures import UploadFile

from shared import gcs
from shared.config import settings

import guards
import service
from guards import GuardError

router = APIRouter(tags=["sessions"])
_ARTIFACT = re.compile(r"^summary_v(\d{1,6})\.xlsx$")
FINAL = ("completed", "failed", "superseded", "empty")


def _api():
    import api           # late import: api.py includes this router at its end
    return api


def _cfg() -> dict:
    return settings()["orchestrator"]["sessions_api"]


# ------------------------------------------------------------------ identity, access, limits

def _user(request: Request, user_id: str | None) -> str:
    """Validate user_id (same rule as X-User-Id); a differing X-User-Id header is refused."""
    if not user_id:
        raise HTTPException(422, "user_id is required")
    try:
        u = guards.user_id({guards.USER_HEADER: user_id})
        header = guards.user_id(request.headers)
    except GuardError as e:
        raise HTTPException(400, e.detail.replace(guards.USER_HEADER, "user_id"))
    if header is not None and header != u:
        raise HTTPException(400, f"{guards.USER_HEADER} header and user_id differ")
    return u


def _limit(request: Request, user: str, bucket: str) -> None:
    _api()._limiter().check(f"user:{user}", bucket)


def _session(request: Request, user: str, session_id: str, bucket: str = "read") -> None:
    _limit(request, user, bucket)
    if not service.ws_store().can_access(session_id, user):
        raise HTTPException(404, f"session {session_id} not found")


def _artifact_name(version: int) -> str:
    return f"summary_v{version}.xlsx"


def _version_brief(v: dict) -> dict:
    """A version for session replies: number, status, headline, artifact file name (completed only)."""
    e = service.manager().version_entry(v)
    done = e["status"] == "completed" and v.get("output_uri")
    return {"version": e["version"], "run_id": e["run_id"], "status": e["status"], "trigger": e.get("trigger"),
            "headline": e.get("headline"), "counts": e.get("counts"), "created_at": e.get("created_at"),
            "finished_at": e.get("finished_at"), "artifact": _artifact_name(e["version"]) if done else None}


def _session_view(user: str, session_id: str, full: bool) -> dict:
    view = service.manager().view(session_id)
    if view is None:
        raise HTTPException(404, f"session {session_id} not found")
    out = {"user_id": user, "session_id": session_id, "title": view.get("title"),
           "created_at": view.get("created_at"), "updated_at": view.get("updated_at"),
           "current_version": view.get("current_version"), "file_count": len(view.get("files") or []),
           "busy": bool(view.get("pending") or view.get("active_run")), "pending": view.get("pending"),
           "active_run": view.get("active_run")}
    if full:
        pub = _api()._public(view)
        ws = service.ws_store()
        out["files"] = pub["files"]
        out["versions"] = [_version_brief(v) for v in ws.versions(session_id)]
        out["messages"] = [{k: m[k] for k in ("ts", "role", "content", "version")} for m in ws.chat(session_id)]
    return out


# ------------------------------------------------------------------ sessions

class CreateSession(BaseModel):
    user_id: str
    title: Optional[str] = None
    session_id: Optional[str] = None


@router.post("/create_session")
def create_session(req: CreateSession, request: Request):
    """Create a session (an empty workspace owned by user_id). Session ids are generated by the service."""
    user = _user(request, req.user_id)
    _limit(request, user, "write")
    if req.session_id:
        raise HTTPException(400, "session_id is generated by the service; omit it")
    guards.check_text(req.title, "max_title_chars", "title")
    st, cap = service.ws_store(), int(guards.limits()["max_workspaces"])
    if len(st.list_workspaces(user)) >= cap:
        raise HTTPException(409, f"session limit reached ({cap}); delete old sessions first")
    w = st.create_workspace(req.title or None, owner=user)
    return _session_view(user, w["workspace_id"], full=False)


@router.get("/list_sessions/{user_id}")
def list_sessions(user_id: str, request: Request):
    """The user's sessions, most recently updated first."""
    user = _user(request, user_id)
    _limit(request, user, "read")
    rows = service.ws_store().list_workspaces(user)
    sessions = []
    for r in rows:
        pending, active = service.manager().activity(r["workspace_id"])
        sessions.append({"session_id": r["workspace_id"], "title": r["title"], "created_at": r["created_at"],
                         "updated_at": r["updated_at"], "current_version": r["current_version"],
                         "file_count": r["file_count"], "busy": bool(pending or active)})
    return {"user_id": user, "sessions": sessions}


@router.get("/get_session/{user_id}/{session_id}")
def get_session(user_id: str, session_id: str, request: Request):
    """Session with its files, versions (newest first) and chat messages (oldest first)."""
    user = _user(request, user_id)
    _session(request, user, session_id)
    return _session_view(user, session_id, full=True)


@router.delete("/delete_session/{user_id}/{session_id}")
def delete_session(user_id: str, session_id: str, request: Request):
    """Soft delete; a running or pending version is cancelled."""
    user = _user(request, user_id)
    _session(request, user, session_id, "write")
    if not service.manager().delete_workspace(session_id):
        raise HTTPException(404, f"session {session_id} not found")
    return {"user_id": user, "session_id": session_id, "deleted": True}


# ------------------------------------------------------------------ query

class QueryRequest(BaseModel):
    user_id: str
    session_id: str
    message: Optional[str] = None
    version: Optional[int] = None
    context: Optional[dict] = None
    wait: bool = True


_QUERY_BODY = {"requestBody": {"required": True, "content": {
    "application/json": {"schema": {"type": "object", "required": ["user_id", "session_id"], "properties": {
        "user_id": {"type": "string"}, "session_id": {"type": "string"},
        "message": {"type": "string", "description": "Question; optional when files are sent"},
        "version": {"type": "integer", "description": "Answer about this completed version (default latest)"},
        "context": {"type": "object", "description": "Chart data {chart, title, rows, notes}"},
        "wait": {"type": "boolean", "default": True}}}},
    "multipart/form-data": {"schema": {"type": "object", "required": ["user_id", "session_id"], "properties": {
        "user_id": {"type": "string"}, "session_id": {"type": "string"}, "message": {"type": "string"},
        "version": {"type": "integer"}, "context": {"type": "string", "description": "JSON object as text"},
        "wait": {"type": "boolean", "default": True},
        "files": {"type": "array", "items": {"type": "string", "format": "binary"}}}}}}}}


async def _parse_query(request: Request) -> tuple[QueryRequest, list[UploadFile]]:
    """JSON body, or multipart/form-data with the same fields plus repeated `files`."""
    ctype = (request.headers.get("content-type") or "").lower()
    files: list[UploadFile] = []
    try:
        if ctype.startswith("multipart/form-data"):
            form = await request.form()
            data: dict[str, Any] = {k: v for k, v in form.items() if k != "files" and isinstance(v, str)}
            files = [f for f in form.getlist("files") if isinstance(f, UploadFile)]
            if data.get("context"):
                try:
                    data["context"] = json.loads(data["context"])
                except ValueError:
                    raise HTTPException(422, "context must be a JSON object")
            for k in ("message", "version", "context"):
                if data.get(k) == "":
                    data.pop(k)
        else:
            try:
                data = await request.json()
            except ValueError:
                raise HTTPException(422, "body must be JSON or multipart/form-data")
            if not isinstance(data, dict):
                raise HTTPException(422, "body must be a JSON object")
        q = QueryRequest(**data)
    except ValidationError as e:
        raise HTTPException(422, json.loads(e.json(include_url=False)))
    if q.message is not None and not q.message.strip():
        q.message = None
    if q.message is None and not files:
        raise HTTPException(422, "send a message, files, or both")
    return q, files


async def _start(request: Request) -> tuple[QueryRequest, str, list[dict], int]:
    """Validate, check access and limits, store files. -> (query, user, accepted files, last version before)."""
    q, files = await _parse_query(request)
    user = _user(request, q.user_id)
    guards.check_text(q.message, "max_message_chars", "message")
    guards.check_context(q.context)
    _session(request, user, q.session_id, "chat" if q.message else "write")
    if q.message and files:
        _limit(request, user, "write")
    before = max((v["version"] for v in service.ws_store().versions(q.session_id)), default=0)
    accepted = []
    if files:
        items = await _api().read_uploads(files)
        accepted = await _api().accept_uploads(q.session_id, items)
    return q, user, accepted, before


def _new_versions(session_id: str, before: int) -> list[dict]:
    return sorted((v for v in service.ws_store().versions(session_id) if v["version"] > before),
                  key=lambda v: v["version"])


async def _follow(session_id: str, before: int) -> AsyncIterator[tuple[str, dict]]:
    """Yield ('tick', {}) on every poll, ('progress', event) while the session's versions compute, then
    ('version', brief) for each new version, or ('timeout', {...}) if it did not finish within sessions_api.wait_timeout_s."""
    cfg = _cfg()
    poll, end = float(cfg["poll_s"]), time.monotonic() + float(cfg["wait_timeout_s"])
    seen: dict[str, int] = {}
    await asyncio.sleep(poll)
    while True:
        pending, active = service.manager().activity(session_id)
        run_ids = {v["run_id"] for v in _new_versions(session_id, before)} | ({active["run_id"]} if active else set())
        for rid in sorted(run_ids):
            ev = service.events().read(rid, seen.get(rid, -1))
            for e in (ev or {}).get("events") or []:
                seen[rid] = e["seq"]
                ver = int(rid.rsplit("-v", 1)[1]) if "-v" in rid else None
                yield "progress", {"run_id": rid, "version": ver, **{k: e.get(k) for k in (
                    "seq", "ts", "step", "sub_step", "status", "message", "pct", "seconds")}}
        yield "tick", {}
        if not pending and active is None:
            break
        if time.monotonic() > end:
            yield "timeout", {"detail": "still processing; poll GET /get_session for the result",
                              "pending": pending, "active_run": active}
            return
        await asyncio.sleep(poll)
    for v in _new_versions(session_id, before):
        yield "version", _version_brief(v)


def _files_note(files: list[dict], versions: list[dict], waited: bool) -> str:
    if not files:
        return ""
    names = ", ".join(f["name"] for f in files)
    if not waited:
        return f"Received {names}. A new version starts in a few seconds; follow it with GET /get_session."
    done = [v for v in versions if v["status"] == "completed"]
    if done:
        v = done[-1]
        return f"Received {names}. Version v{v['version']} is ready: {v.get('headline') or ''}".strip()
    if versions:
        return f"Received {names}. Version v{versions[-1]['version']} ended with status {versions[-1]['status']}."
    return f"Received {names}. No new version was needed (these files were already in the session)."


@router.post("/query", openapi_extra=_QUERY_BODY)
async def query(request: Request):
    """Send a message and/or files. With files and wait=true (default) the call returns once the new version is
    computed (typically 40-90 s), then answers the message about it."""
    q, user, accepted, before = await _start(request)
    versions, timed_out = [], False
    if accepted and q.wait:
        async for kind, data in _follow(q.session_id, before):
            if kind == "version":
                versions.append(data)
            elif kind == "timeout":
                timed_out = True
    answer = None
    if q.message:
        answer = await _api().workspace_chat(q.session_id, q.message, q.version, q.context)
    note = _files_note(accepted, versions, q.wait and not timed_out)
    reply = "\n\n".join(x for x in (note, answer["reply"] if answer else "") if x)
    cur = service.ws_store().latest_completed(q.session_id)
    return {"user_id": user, "session_id": q.session_id, "reply": reply,
            "answer": answer["reply"] if answer else None,
            "version": answer["version"] if answer else (cur["version"] if cur else None),
            "run_id": answer["run_id"] if answer else (cur["run_id"] if cur else None),
            "files": accepted, "versions": versions, "processing": timed_out or (bool(accepted) and not q.wait)}


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps({'type': event, **data}, default=str)}\n\n"


@router.post("/query/stream", openapi_extra=_QUERY_BODY,
             responses={200: {"content": {"text/event-stream": {}}, "description": "Server-sent events"}})
async def query_stream(request: Request):
    """Same input as /query; answers as server-sent events: session, files, progress..., version, message, done
    (error instead of message on failure). Comment lines (': keep-alive') are sent every sessions_api.heartbeat_s."""
    q, user, accepted, before = await _start(request)
    hb = float(_cfg()["heartbeat_s"])

    async def gen() -> AsyncIterator[str]:
        yield _sse("session", {"user_id": user, "session_id": q.session_id})
        last = time.monotonic()
        if accepted:
            yield _sse("files", {"files": accepted})
            async for kind, data in _follow(q.session_id, before):
                if kind != "tick":
                    yield _sse(kind, data)
                    last = time.monotonic()
                elif time.monotonic() - last > hb:
                    yield ": keep-alive\n\n"
                    last = time.monotonic()
        if q.message:
            task = asyncio.ensure_future(_api().workspace_chat(q.session_id, q.message, q.version, q.context))
            while not task.done():
                await asyncio.wait({task}, timeout=hb)
                if not task.done():
                    yield ": keep-alive\n\n"
            try:
                a = task.result()
                yield _sse("message", {"role": "assistant", "content": a["reply"], "version": a["version"],
                                       "run_id": a["run_id"]})
            except (HTTPException, GuardError) as e:
                yield _sse("error", {"status": e.status_code if isinstance(e, HTTPException) else e.status,
                                     "detail": e.detail})
            except Exception as e:  # noqa: BLE001 - stream already started: report as an event, never leak text
                _api().log.error("stream chat failed", fields={"session": q.session_id, "error": repr(e)[:300]})
                yield _sse("error", {"status": 500, "detail": "internal error"})
        yield _sse("done", {})

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ------------------------------------------------------------------ artifacts

@router.get("/list_artifacts/{user_id}/{session_id}")
def list_artifacts(user_id: str, session_id: str, request: Request):
    """Summary workbooks of the session's completed versions, newest first."""
    user = _user(request, user_id)
    _session(request, user, session_id)
    arts = [{"filename": _artifact_name(v["version"]), "version": v["version"], "run_id": v["run_id"],
             "mime_type": _api().XLSX, "created_at": v.get("finished_at") or v.get("created_at"),
             "headline": service.manager().version_entry(v).get("headline"),
             "url": f"/get_artifact/{user}/{session_id}/{_artifact_name(v['version'])}"}
            for v in service.ws_store().versions(session_id)
            if v["status"] == "completed" and v.get("output_uri")]
    arts.sort(key=lambda a: a["version"], reverse=True)
    return {"user_id": user, "session_id": session_id, "artifacts": arts}


@router.get("/get_artifact/{user_id}/{session_id}/{filename}",
            responses={200: {"content": {"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": {}},
                             "description": "The workbook bytes"}})
def get_artifact(user_id: str, session_id: str, filename: str, request: Request):
    """One artifact's bytes (filename from /list_artifacts, e.g. summary_v2.xlsx)."""
    user = _user(request, user_id)
    _session(request, user, session_id)
    m = _ARTIFACT.match(filename)
    v = service.ws_store().get_version(session_id, int(m.group(1))) if m else None
    if v is None or v["status"] != "completed" or not v.get("output_uri"):
        raise HTTPException(404, f"artifact {filename} not found")
    return Response(gcs.read_bytes(v["output_uri"]), media_type=_api().XLSX,
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})

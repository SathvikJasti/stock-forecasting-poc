"""Plain REST API (the Streamlit UI and, later, the existing UI call this). Auth is Cloud Run IAM (no code here).

POST /runs                       {"files": ["gs://.../raw/<run_id>/a.xlsx", ...]}  or  {"run_id": "<run_id>"}  -> 202 {run_id}
GET  /runs/{run_id}              status + per-step status and timings
GET  /runs/{run_id}/summary      {"gs_uri", "url" (signed, may be null), "download" (authenticated path)}
GET  /runs/{run_id}/summary/download   the .xlsx bytes
POST /chat                       {"run_id", "message", "session_id"?}  -> {"reply", "session_id"}
GET  /healthz
"""
import uuid
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from shared import gcs
from shared.logging import get_logger

import export
import service

log = get_logger("orchestrator")
app = FastAPI(title="stockpoc orchestrator")
_chat = {}      # one ADK runner per process; sessions live in memory (POC: lost on instance restart)


class RunRequest(BaseModel):
    files: Optional[list[str]] = None
    run_id: Optional[str] = None


class ChatRequest(BaseModel):
    run_id: str
    message: str
    session_id: Optional[str] = None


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
    return r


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


@app.post("/chat")
async def chat(req: ChatRequest):
    from google.genai import types
    svc, runner = await _chat_runner()
    sid = req.session_id or f"{req.run_id}-{uuid.uuid4().hex[:6]}"
    if not await svc.get_session(app_name="stockpoc", user_id="user", session_id=sid):
        await svc.create_session(app_name="stockpoc", user_id="user", session_id=sid)
    text = f"[Current run_id: {req.run_id}] {req.message}"
    reply = ""
    async for ev in runner.run_async(user_id="user", session_id=sid,
                                     new_message=types.Content(role="user", parts=[types.Part(text=text)])):
        if ev.is_final_response() and ev.content and ev.content.parts:
            reply = "".join(p.text or "" for p in ev.content.parts if p.text and not getattr(p, "thought", False))
    log.info("chat", run_id=req.run_id, fields={"session": sid})
    return {"reply": reply, "session_id": sid}

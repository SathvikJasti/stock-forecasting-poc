"""Shared state of the orchestrator process: the run store, starting runs in the background, listing uploads, and the
workspace store + WorkspaceManager (v2)."""
import asyncio
import os
import threading

from shared.config import settings
from shared.logging import get_logger

import a2a_client
import export
import mcp_client
from pipeline import Pipeline
from runs import BigQueryEventPersister, BigQueryRunStore, RunEvents, new_run_id

log = get_logger("orchestrator")
_store = None
_events = None


def store():
    global _store
    if _store is None:
        _store = BigQueryRunStore()
    return _store


def events() -> RunEvents:
    """Process-wide run event buffer (persisted to BigQuery run_events if orchestrator.events.persist)."""
    global _events
    if _events is None:
        cfg = settings()["orchestrator"].get("events") or {}
        _events = RunEvents(BigQueryEventPersister() if cfg.get("persist", True) else None,
                            max_runs=int(cfg.get("max_runs_in_memory", 50)))
    return _events


def pipeline_transport() -> str:
    """mcp | a2a (env PIPELINE_TRANSPORT, else orchestrator.pipeline_transport)."""
    t = os.environ.get("PIPELINE_TRANSPORT") or settings()["orchestrator"].get("pipeline_transport", "mcp")
    if t not in ("mcp", "a2a"):
        raise ValueError(f"pipeline_transport must be mcp or a2a, not {t!r}")
    return t


def make_pipeline(st) -> Pipeline:
    if pipeline_transport() == "mcp":
        return Pipeline(st, a2a_client.call_agent, export.build_and_upload, call_tool=mcp_client.call_tool, events=events())
    return Pipeline(st, a2a_client.call_agent, export.build_and_upload, events=events())


def accepted_formats() -> tuple[str, ...]:
    """Upload extensions from config/base.yaml `accepted_formats` (lower case)."""
    return tuple(e.lower() for e in settings()["accepted_formats"])


def list_raw_files(run_id: str) -> list[str]:
    """Accepted-format files uploaded under raw/<run_id>/ in the project bucket."""
    from google.cloud import storage
    from shared import auth
    s = settings()
    client = storage.Client(project=s["project"], credentials=auth.credentials())
    return sorted(f"gs://{s['bucket']}/{b.name}" for b in client.list_blobs(s["bucket"], prefix=f"raw/{run_id}/")
                  if b.name.lower().endswith(accepted_formats()))


def check_uris(files: list[str]) -> None:
    prefix = f"gs://{settings()['bucket']}/raw/"
    bad = [f for f in files if not f.startswith(prefix) or not f.lower().endswith(accepted_formats())]
    if bad:
        raise ValueError(f"files must be {"/".join(accepted_formats())} objects under {prefix}: {bad}")


def start_run(files: list[str] | None = None, run_id: str | None = None, *, pipeline: Pipeline | None = None,
              background: bool = True) -> dict:
    """Create the run record and run the pipeline in a background thread. Files default to raw/<run_id>/*."""
    if not files:
        if not run_id:
            raise ValueError("give files, or a run_id whose files are already under raw/<run_id>/")
        files = list_raw_files(run_id)
        if not files:
            raise ValueError(f"no files under raw/{run_id}/")
    check_uris(files)
    run_id = run_id or new_run_id()
    st = store() if pipeline is None else pipeline.store
    st.create(run_id, files)
    pl = pipeline or make_pipeline(st)
    pl.events.start(run_id, [])          # the run is visible in /events (status running) before the thread starts
    runner = lambda: asyncio.run(pl.run(run_id, files))   # noqa: E731
    if background:
        threading.Thread(target=runner, daemon=True, name=f"run-{run_id}").start()
    else:
        runner()
    log.info("run started", run_id=run_id, fields={"files": files})
    return {"run_id": run_id, "status": "running", "files": files}


# ------------------------------------------------------------------ workspaces (v2)

_ws_store = None
_manager = None
_mgr_lock = threading.Lock()


def ws_store():
    global _ws_store
    if _ws_store is None:
        from workspaces import BigQueryWorkspaceStore
        _ws_store = BigQueryWorkspaceStore()
    return _ws_store


def manager():
    """Process-wide WorkspaceManager (debounced versions over MCP). Resumes workspaces left with pending files."""
    global _manager
    with _mgr_lock:
        if _manager is None:
            from manager import WorkspaceManager
            from pipeline import VersionPipeline
            st = ws_store()
            vp = VersionPipeline(store(), st, mcp_client.call_tool, export.build_version_summary, events=events())
            _manager = WorkspaceManager(st, vp)
            n = _manager.resume()
            if n:
                log.info("resumed workspaces with pending files", fields={"workspaces": n})
    return _manager

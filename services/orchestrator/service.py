"""Shared state of the orchestrator process: the run store, starting runs in the background, listing uploads."""
import asyncio
import threading

from shared.config import settings
from shared.logging import get_logger

import a2a_client
import export
from pipeline import Pipeline
from runs import BigQueryRunStore, new_run_id

log = get_logger("orchestrator")
_store = None


def store():
    global _store
    if _store is None:
        _store = BigQueryRunStore()
    return _store


def list_raw_files(run_id: str) -> list[str]:
    """.xlsx files uploaded under raw/<run_id>/ in the project bucket."""
    from google.cloud import storage
    from shared import auth
    s = settings()
    client = storage.Client(project=s["project"], credentials=auth.credentials())
    return sorted(f"gs://{s['bucket']}/{b.name}" for b in client.list_blobs(s["bucket"], prefix=f"raw/{run_id}/")
                  if b.name.lower().endswith(".xlsx"))


def check_uris(files: list[str]) -> None:
    prefix = f"gs://{settings()['bucket']}/raw/"
    bad = [f for f in files if not f.startswith(prefix) or not f.lower().endswith(".xlsx")]
    if bad:
        raise ValueError(f"files must be .xlsx objects under {prefix}: {bad}")


def start_run(files: list[str] | None = None, run_id: str | None = None, *, pipeline: Pipeline | None = None,
              background: bool = True) -> dict:
    """Create the run record and run the pipeline in a background thread. Files default to raw/<run_id>/*.xlsx."""
    if not files:
        if not run_id:
            raise ValueError("give files, or a run_id whose files are already under raw/<run_id>/")
        files = list_raw_files(run_id)
        if not files:
            raise ValueError(f"no .xlsx files under raw/{run_id}/")
    check_uris(files)
    run_id = run_id or new_run_id()
    st = store() if pipeline is None else pipeline.store
    st.create(run_id, files)
    pl = pipeline or Pipeline(st, a2a_client.call_agent, export.build_and_upload)
    runner = lambda: asyncio.run(pl.run(run_id, files))   # noqa: E731
    if background:
        threading.Thread(target=runner, daemon=True, name=f"run-{run_id}").start()
    else:
        runner()
    log.info("run started", run_id=run_id, fields={"files": files})
    return {"run_id": run_id, "status": "running", "files": files}

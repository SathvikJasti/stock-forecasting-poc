"""WorkspaceManager: file changes -> debounced recompute -> version n+1.

- add_files / remove_file update the workspace store at once (files show `pending` / disappear immediately) and call
  _changed(), which bumps the workspace's change generation and starts a worker thread if none is running.
- The worker waits until `debounce_s` have passed since the LAST change (so several quick changes make one version),
  creates version n+1 (run_id <workspace_id>-v<n>, file_ids = non-removed ready/pending files in added order) and runs
  VersionPipeline.run_version. Its cancel token is `generation changed since the version started`: the pipeline checks
  it between steps and ends as `superseded`; the worker then loops, debounces and starts the next version.
- One worker per workspace, so versions of one workspace never overlap; different workspaces run in parallel, at most
  `orchestrator.limits.max_concurrent_versions` at a time (the others wait their turn and show as pending).
- At version end the workspace row is updated (current_version when completed) and the store is flushed (durable).
"""
from __future__ import annotations

import asyncio
import hashlib
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field

from shared import gcs
from shared.config import settings
from shared.logging import get_logger

import diff as diffmod
from workspaces import now_iso

log = get_logger("orchestrator")
STORED_NAME = re.compile(r"^([0-9a-f]{16})__(.+)$")     # raw/<workspace_id>/<file_id>__<safe_name>


WAS_READY = "_ready_before_removal"      # marker kept in a removed file's quality JSON (no schema change)


@dataclass
class _State:
    gen: int = 0                       # bumped by every file change
    last_change: float = 0.0
    triggers: list = field(default_factory=list)       # change texts not yet in a finished (non-superseded) version
    worker: threading.Thread | None = None
    deleted: bool = False              # workspace deleted: the worker stops after the running version
    running: dict | None = None        # {"version", "run_id", "gen"} of the version being computed


class WorkspaceManager:
    def __init__(self, ws_store, pipeline, debounce_s: float | None = None, bucket: str | None = None,
                 clock=time.monotonic, read_bytes=gcs.read_bytes, max_concurrent: int | None = None):
        cfg = settings()["orchestrator"].get("workspace") or {}
        lim = settings()["orchestrator"].get("limits") or {}
        n = max_concurrent if max_concurrent is not None else int(lim.get("max_concurrent_versions") or 0)
        self._slots = threading.BoundedSemaphore(n) if n > 0 else None      # None: no global cap
        self.max_files = int(lim.get("max_files_per_workspace") or 0)
        self.ws, self.pipeline, self.clock, self.read_bytes = ws_store, pipeline, clock, read_bytes
        self.debounce_s = float(debounce_s if debounce_s is not None else cfg.get("debounce_s", 3))
        self.bucket = bucket or settings()["bucket"]
        self._lock = threading.Lock()
        self._states: dict[str, _State] = {}

    # ------------------------------------------------------------------ file changes
    def parse_uri(self, workspace_id: str, uri: str) -> tuple[str, str]:
        """(file_id, name) of an upload. file_id comes from the object name <file_id>__<name>; otherwise it is computed
        as sha256(file bytes)[:16]."""
        prefix = f"gs://{self.bucket}/raw/{workspace_id}/"
        if not uri.startswith(prefix) or "/" in uri[len(prefix):] or uri == prefix:
            raise ValueError(f"files must be objects directly under {prefix}: {uri}")
        base = uri[len(prefix):]
        allowed = tuple(e.lower() for e in settings()["accepted_formats"])   # same list the UI uploader uses
        if not base.lower().endswith(allowed):
            raise ValueError(f"unsupported file type: {base.split('__', 1)[-1]} (accepted: {', '.join(allowed)})")
        m = STORED_NAME.match(base)
        if m:
            return m.group(1), m.group(2)
        return hashlib.sha256(self.read_bytes(uri)).hexdigest()[:16], base

    def add_files(self, workspace_id: str, uris: list[str]) -> list[dict]:
        """Register files as pending (a file already pending or ready is left as it is) and schedule a recompute."""
        if not uris:
            raise ValueError("gcs_uris is empty")
        parsed = [(u, *self.parse_uri(workspace_id, u)) for u in uris]
        if self.max_files:
            active = {f["file_id"] for f in self.ws.files(workspace_id)}
            total = len(active | {fid for _, fid, _ in parsed})
            if total > self.max_files:
                raise ValueError(f"a workspace holds at most {self.max_files} files; this would make {total}. "
                                 "Remove files first.")
        out, added = [], []
        # Distinct, increasing added_at per file: the added order decides overlaps ("later file wins") and must survive
        # a reload from BigQuery (ORDER BY added_at); files of one request used to share one timestamp.
        t0 = datetime.now(timezone.utc)
        for i, (uri, fid, name) in enumerate(parsed):
            cur = self.ws.get_file(workspace_id, fid)
            if cur and cur["status"] in ("pending", "ready"):
                out.append({"file_id": fid, "name": cur["name"], "status": cur["status"]})
                continue
            fmt = name.rsplit(".", 1)[-1].lower() if "." in name else None
            added_at = (t0 + timedelta(microseconds=i)).isoformat(timespec="microseconds")
            q = dict((cur or {}).get("quality") or {})
            if cur and cur["status"] == "removed" and q.pop(WAS_READY, None):
                # removed while ready: its staged rows are still in demand_staged / stock_staged (remove never deletes
                # them), so restore it as ready with its earlier quality and skip the ingest
                self.ws.put_file(workspace_id, file_id=fid, name=name, format=fmt, gcs_uri=uri, status="ready",
                                 kind=cur.get("kind"), states=list(cur.get("states") or []),
                                 rows_loaded=cur.get("rows_loaded"), rows_quarantined=cur.get("rows_quarantined"),
                                 quality=q or None, added_at=added_at)
                out.append({"file_id": fid, "name": name, "status": "ready"})
                added.append(name)
                continue
            self.ws.put_file(workspace_id, file_id=fid, name=name, format=fmt, gcs_uri=uri, status="pending",
                             added_at=added_at)
            out.append({"file_id": fid, "name": name, "status": "pending"})
            added.append(name)
        if added:
            self.ws.update_workspace(workspace_id)
            self._changed(workspace_id, "added " + ", ".join(added))
        return out

    def remove_file(self, workspace_id: str, file_id: str) -> dict:
        cur = self.ws.get_file(workspace_id, file_id)
        if cur is None or cur["status"] == "removed":
            raise KeyError(file_id)
        extra = {}
        if cur["status"] == "ready":
            extra["quality"] = {**(cur.get("quality") or {}), WAS_READY: True}
        self.ws.update_file(workspace_id, file_id, status="removed", removed_at=now_iso(), **extra)
        self.ws.update_workspace(workspace_id)
        self._changed(workspace_id, f"removed {cur['name']}")
        return {"file_id": file_id, "name": cur["name"], "status": "removed"}

    def delete_workspace(self, workspace_id: str) -> bool:
        """Soft delete. Cancels the running version (the generation bump supersedes it) and drops pending work."""
        if not self.ws.delete_workspace(workspace_id):
            return False
        with self._lock:
            st = self._states.get(workspace_id)
            if st is not None:
                st.deleted = True
                st.gen += 1
                st.triggers.clear()
        return True

    def _changed(self, workspace_id: str, trigger: str) -> None:
        with self._lock:
            st = self._states.setdefault(workspace_id, _State())
            st.gen += 1
            st.last_change = self.clock()
            st.triggers.append(trigger)
            if st.worker is None:
                st.worker = threading.Thread(target=self._work, args=(workspace_id,), daemon=True,
                                             name=f"ws-{workspace_id}")
                st.worker.start()

    def resume(self) -> int:
        """After a restart: schedule a recompute for workspaces that still have pending files."""
        n = 0
        for w in self.ws.list_workspaces():
            if any(f["status"] == "pending" for f in self.ws.files(w["workspace_id"])):
                self._changed(w["workspace_id"], "resumed pending files after a restart")
                n += 1
        return n

    # ------------------------------------------------------------------ worker
    def _work(self, workspace_id: str) -> None:
        st = self._states[workspace_id]
        try:
            while True:
                while True:                                   # debounce: quiet for debounce_s since the last change
                    with self._lock:
                        wait = st.last_change + self.debounce_s - self.clock()
                    if wait <= 0:
                        break
                    time.sleep(wait)
                if self._slots is not None:
                    self._slots.acquire()                     # global cap on versions computing at once
                try:
                    with self._lock:
                        if st.deleted:
                            st.worker = None
                            return
                        if st.last_change + self.debounce_s > self.clock():
                            continue                          # changed while waiting for a slot: debounce again
                        gen, n_trig = st.gen, len(st.triggers)
                        trigger = "; ".join(st.triggers)
                    status = self._run_version(workspace_id, st, gen, trigger)
                finally:
                    if self._slots is not None:
                        self._slots.release()
                with self._lock:
                    if status != "superseded":               # a superseded version's triggers carry over
                        del st.triggers[:n_trig]
                    st.running = None
                    if st.deleted:
                        st.worker = None
                        return
                    if st.gen == gen:
                        st.worker = None
                        return
        except Exception as e:  # noqa: BLE001 - never kill silently; the next change starts a new worker
            log.error("workspace worker failed", fields={"workspace_id": workspace_id,
                                                         "error": f"{type(e).__name__}: {e}"})
            with self._lock:
                st.running, st.worker = None, None

    def _run_version(self, workspace_id: str, st: _State, gen: int, trigger: str) -> str:
        files = [f for f in self.ws.files(workspace_id) if f["status"] in ("ready", "pending")]
        v = self.ws.add_version(workspace_id, [f["file_id"] for f in files], trigger)
        n, t0 = v["version"], time.monotonic()
        # Register the run's event buffer BEFORE it is visible as active_run: a UI poll of GET /runs/{id}/events in the
        # gap before run_version starts would otherwise get 404 "run not found" (seen in the e2e walkthrough).
        ev = getattr(self.pipeline, "events", None)
        if ev is not None and files:
            from pipeline import VERSION_STEPS, new_steps
            ev.start(v["run_id"], new_steps(VERSION_STEPS))
        with self._lock:
            st.running = {"version": n, "run_id": v["run_id"], "gen": gen}
        log.info("version started", run_id=v["run_id"], fields={"trigger": trigger, "files": len(files)})
        if not files:
            self.ws.update_version(workspace_id, n, status="empty", finished_at=now_iso())
            status = "empty"
        else:
            try:
                status = asyncio.run(self.pipeline.run_version(workspace_id, n, lambda: st.gen != gen))
            except Exception as e:  # noqa: BLE001 - the version fails, the worker goes on
                log.error("version crashed", run_id=v["run_id"], fields={"error": f"{type(e).__name__}: {e}"})
                self.ws.update_version(workspace_id, n, status="failed", finished_at=now_iso())
                status = "failed"
        if status == "completed":
            self.ws.update_workspace(workspace_id, current_version=n)
        else:
            self.ws.update_workspace(workspace_id)
        self.ws.flush()
        log.info("version finished", run_id=v["run_id"], fields={"status": status,
                                                                 "seconds": round(time.monotonic() - t0, 1)})
        return status

    # ------------------------------------------------------------------ reads
    def activity(self, workspace_id: str) -> tuple[bool, dict | None]:
        """(pending, active_run). pending: a change is waiting for its version (debounce, or a newer change while a
        version runs). active_run: {run_id, status, version} of the version being computed."""
        with self._lock:
            st = self._states.get(workspace_id)
            if st is None or st.worker is None:
                return False, None
            run = st.running
            pending = run is None or run["gen"] != st.gen
            return pending, ({"run_id": run["run_id"], "status": "running", "version": run["version"]} if run else None)

    def wait_idle(self, workspace_id: str, timeout: float = 30.0) -> bool:
        """Block until no version is pending or running (tests, scripts)."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            pending, run = self.activity(workspace_id)
            if not pending and run is None:
                return True
            time.sleep(0.02)
        return False

    def version_entry(self, v: dict) -> dict:
        """A version for lists: everything but the full diff; diff headline + counts at top level and in diff_summary."""
        out = {k: val for k, val in v.items() if k not in ("diff", "workspace_id")}
        s = diffmod.summary_of(v.get("diff"))
        out["diff_summary"] = s
        out["headline"] = s["headline"] if s else None
        out["counts"] = s["counts"] if s else None
        out["severity_counts"] = s["severity_counts"] if s else None
        out["download"] = (f"/v1/workspaces/{v['workspace_id']}/versions/{v['version']}/summary/download"
                           if v["status"] == "completed" and v.get("output_uri") else None)
        return out

    def view(self, workspace_id: str) -> dict | None:
        """GET /workspaces/{id}."""
        w = self.ws.get_workspace(workspace_id)
        if w is None:
            return None
        pending, active = self.activity(workspace_id)
        cur = self.ws.latest_completed(workspace_id)
        files = [{k: v for k, v in f.items() if k != "workspace_id"} for f in self.ws.files(workspace_id)]
        return {**w, "files": files, "versions": [self.version_entry(v) for v in self.ws.versions(workspace_id)],
                "current_version": cur["version"] if cur else None, "active_run": active, "pending": pending}

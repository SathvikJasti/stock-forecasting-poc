"""The pipeline: steward -> forecaster -> stock planner -> transport -> summary workbook.

Each agent step calls a separate service. Transport (`orchestrator.pipeline_transport`):
  mcp (default): the step's tool is called directly over MCP (mcp_client.call_tool): no LLM, 0 tokens, live progress
                 notifications from the tool become run events.
  a2a          : a message to the agent's LLM over A2A (a2a_client.call_agent), which calls the same tool.
The steps are sequenced here, in code, so every step has its own status and timing in runs (GET /runs/{id}) and its
progress in run events (GET /runs/{id}/events). Data moves through BigQuery keyed by run_id; the agents only return
short JSON summaries (the same dicts over MCP and A2A, so step_ok/brief serve both).

VersionPipeline runs one workspace version (VERSION_STEPS, MCP only): ingest the pending files in parallel, assemble the
run from staged rows, forecast, plan, transport, summary workbook + diff. A cancel token (cancelled()) is checked between
steps: a newer change ends the version as `superseded`.
"""
import asyncio
import time
from typing import Awaitable, Callable, Optional

from runs import RunEvents, llm_totals

STEPS = [
    ("load", "data-steward", "Load and validate files"),
    ("forecast", "forecaster", "Forecast demand and backtest"),
    ("plan", "stock-planner", "Compute stock plan"),
    ("transport", "transport", "Compare standard vs express"),
    ("summary", None, "Build summary workbook"),
]


# step -> (MCP tool name, args builder). Tool names are the agents' tool functions (services/<agent>/main.py).
STEP_TOOLS = {
    "load": ("process_files", lambda run_id, files: {"run_id": run_id, "sources": list(files)}),
    "forecast": ("run_forecast_pipeline", lambda run_id, files: {"run_id": run_id}),
    "plan": ("compute_plan", lambda run_id, files: {"run_id": run_id}),
    "transport": ("compute_transport", lambda run_id, files: {"run_id": run_id}),
}


def step_message(step: str, run_id: str, files: list[str]) -> str:
    if step == "load":
        return f"run_id={run_id}. Process these files: " + ", ".join(files)
    return f"run_id={run_id}"


def step_ok(step: str, result: dict) -> tuple[bool, str]:
    """Did the agent's JSON summary report success? Returns (ok, message)."""
    if step == "load":
        bad = [f for f in result.get("files", []) if f.get("status") != "loaded"]
        return (not bad and result.get("status") == "ok",
                "; ".join(f"{f['file']}: {f.get('message') or f.get('status')}" for f in bad))
    return result.get("status") == "ok", result.get("message", "")


def brief(step: str, r: dict) -> dict:
    """Small per-step summary kept in the run record (no data)."""
    if step == "load":
        return {"files": [{k: f.get(k) for k in ("file", "type", "rows_loaded", "rows_quarantined", "mapping_source")}
                          for f in r.get("files", [])]}
    if step == "ingest":
        return {"files": [{k: f.get(k) for k in ("file_id", "name", "status", "kind", "rows_loaded", "rows_quarantined")}
                          | {"mapping_source": (f.get("mapping") or {}).get("source")} for f in r.get("files", [])],
                "ingested": len(r.get("files", [])), "already_ready": r.get("already_ready", 0)}
    if step == "assemble":
        return {"demand_rows": r.get("demand_rows"), "stock_rows": r.get("stock_rows"), "series": r.get("series"),
                "overlaps": len(r.get("overlaps") or [])}
    keys = {"forecast": ("forecast_rows", "series", "median_wape", "order_violations", "quantile_adjusted_rows",
                         "cache_hits", "cache_misses"),
            "plan": ("plan_rows", "order_now", "as_of"),
            "transport": ("options", "express", "standard", "express_still_late", "extra_cost_of_express_usd")}[step]
    return {k: r.get(k) for k in keys}


def new_steps(defs) -> list[dict]:
    return [{"step": s, "label": label, "agent": agent, "status": "pending", "seconds": None,
             "llm_calls": 0, "llm_tokens": 0} for s, agent, label in defs]


class Pipeline:
    """call_agent(agent, message) -> dict   : A2A path (used when call_tool is None)
    call_tool(agent, tool, args, on_progress) -> dict : MCP path; on_progress(progress, total, message)"""

    def __init__(self, store, call_agent: Optional[Callable[[str, str], Awaitable[dict]]],
                 build_summary: Callable[[str], str], clock: Callable[[], float] = time.monotonic,
                 call_tool: Optional[Callable[..., Awaitable[dict]]] = None, events: Optional[RunEvents] = None):
        self.store, self.call_agent, self.build_summary, self.clock = store, call_agent, build_summary, clock
        self.call_tool = call_tool
        self.events = events if events is not None else RunEvents()

    def _save(self, run_id: str, steps: list[dict], **kw) -> None:
        self.store.update(run_id, steps=steps, **kw)
        self.events.snapshot(run_id, status=kw.get("status"), steps=steps)

    def _finish(self, run_id: str) -> dict:
        """Run ended: persist the final state synchronously, flush events, return the record."""
        flush = getattr(self.store, "flush", None)
        if flush:
            flush(run_id)
        self.events.flush(run_id)
        return self.store.get(run_id)

    async def _call(self, run_id: str, step: str, agent: str, files: list[str]) -> dict:
        if self.call_tool is None:
            return await self.call_agent(agent, step_message(step, run_id, files))
        tool, args = STEP_TOOLS[step]
        return await self.call_tool(agent, tool, args(run_id, files), self._progress(run_id, step))

    def _progress(self, run_id: str, step: str, prefix: str = ""):
        """on_progress(progress, total, message) -> a run event of `step` (prefix: e.g. the file name)."""
        def on_progress(p: float, total: Optional[float], message: Optional[str]) -> None:
            pct = 100.0 * p / total if total else None
            text = (f"{prefix}: {message}" if prefix and message else prefix or message) or ""
            self.events.add(run_id, step, "progress", message=text, sub_step=text or None, pct=pct)
        return on_progress

    async def _exec(self, run_id: str, steps: list[dict], i: int, fn: Callable[[], Awaitable[tuple]]) -> bool:
        """Run step i: fn() -> (ok, message, brief|None, llm_calls, llm_tokens). Records status, timing, LLM usage and
        events; an exception from fn is a failed step. Returns ok (on failure the caller sets the run status)."""
        s = steps[i]
        s["status"] = "running"
        self._save(run_id, steps)
        self.events.add(run_id, s["step"], "running", message=s["label"], pct=0.0)
        t0 = self.clock()
        try:
            ok, msg, result, calls, tokens = await fn()
            if result is not None:
                s["result"] = result
            s["llm_calls"], s["llm_tokens"] = int(calls or 0), int(tokens or 0)
        except Exception as e:  # noqa: BLE001 - recorded on the run, never raised to the caller
            ok, msg = False, f"{type(e).__name__}: {e}"
        s["seconds"] = round(self.clock() - t0, 1)
        s["status"] = "done" if ok else "failed"
        self.events.add(run_id, s["step"], s["status"], message=msg or ("Done" if ok else "Failed"),
                        pct=100.0 if ok else None, seconds=s["seconds"], llm_calls=s["llm_calls"],
                        llm_tokens=s["llm_tokens"])
        if msg:
            s["message"] = msg
        if ok:
            self._save(run_id, steps)
            self.events.flush(run_id)
        return ok

    def _agent_step(self, run_id: str, step: str, agent: str, files: list[str]):
        async def fn():
            result = await self._call(run_id, step, agent, files)
            ok, msg = step_ok(step, result)
            return ok, msg, brief(step, result), result.get("llm_calls"), result.get("llm_tokens")
        return fn

    async def run(self, run_id: str, files: list[str]) -> dict:
        steps = new_steps(STEPS)
        self.events.start(run_id, steps)
        self._save(run_id, steps)
        for i, (s, agent, label) in enumerate(STEPS):
            if agent:
                fn = self._agent_step(run_id, s, agent, files)
            else:
                async def fn():
                    uri = await asyncio.to_thread(self.build_summary, run_id)
                    self.store.update(run_id, output_uri=uri)
                    return True, "", None, 0, 0
            if not await self._exec(run_id, steps, i, fn):
                self._save(run_id, steps, status="failed")
                return self._finish(run_id)
        self._save(run_id, steps, status="completed")
        return self._finish(run_id)


# ---------------------------------------------------------------------------------------------- workspace versions

VERSION_STEPS = [
    ("ingest", "data-steward", "Read and check new files"),
    ("assemble", "data-steward", "Assemble this version's data"),
    ("forecast", "forecaster", "Forecast demand and backtest"),
    ("plan", "stock-planner", "Compute stock plan"),
    ("transport", "transport", "Compare standard vs express"),
    ("summary", None, "Build summary workbook and what changed"),
]
INGEST_STATUS = {"ok": "ready", "needs_review": "needs_review", "failed": "failed"}   # ingest_file status -> file status
DEMAND_KINDS = ("demand", "mixed")
QUALITY_KEYS = ("sheets", "quarters", "quarantine_reasons", "mapping", "message", "llm_calls", "llm_tokens")


def _sum(rows: list[dict], key: str) -> int:
    return sum(int(r.get(key) or 0) for r in rows)


class VersionPipeline(Pipeline):
    """ws_store: workspace store (workspaces.py). build_summary(run_id, info) -> (output_uri, diff dict).
    call_tool(agent, tool, args, on_progress) -> dict (mcp_client.call_tool)."""

    def __init__(self, store, ws_store, call_tool: Callable[..., Awaitable[dict]],
                 build_summary: Callable[[str, dict], tuple], events: Optional[RunEvents] = None,
                 clock: Callable[[], float] = time.monotonic):
        super().__init__(store, None, build_summary, clock, call_tool, events)
        self.ws = ws_store

    def _apply_ingest(self, ws_id: str, f: dict, r: dict) -> dict:
        """ingest_file result -> the file's status / kind / states / counts / quality. A file removed meanwhile stays
        removed."""
        status = INGEST_STATUS.get(r.get("status"), "failed")
        cur = self.ws.get_file(ws_id, f["file_id"])
        if cur is None:
            return {**r, "file_id": f["file_id"], "name": f["name"], "status": "removed"}
        if cur["status"] == "removed":
            status = "removed"
        self.ws.update_file(ws_id, f["file_id"], status=status, kind=r.get("kind"), states=list(r.get("states") or []),
                            rows_loaded=r.get("rows_loaded"), rows_quarantined=r.get("rows_quarantined"),
                            quality={k: r.get(k) for k in QUALITY_KEYS})
        return {**r, "file_id": f["file_id"], "name": f["name"], "status": status}

    async def run_version(self, ws_id: str, version: int, cancelled: Callable[[], bool] = lambda: False) -> str:
        """Run version `version` (already created by the manager, status running). Returns its final status:
        completed | failed | superseded | empty. The version row is updated here (status, file_ids, finished_at, LLM
        totals, output_uri, diff)."""
        from workspaces import now_iso

        v = self.ws.get_version(ws_id, version)
        run_id = v["run_id"]
        by_id = {f["file_id"]: f for f in self.ws.files(ws_id, include_removed=True)}
        vfiles = [by_id[i] for i in v["file_ids"] if i in by_id]
        self.store.create(run_id, [f["gcs_uri"] for f in vfiles])
        steps = new_steps(VERSION_STEPS)
        self.events.start(run_id, steps)
        self._save(run_id, steps)
        ctx: dict = {"file_ids": [f["file_id"] for f in vfiles], "overlaps": []}

        def end(status: str) -> str:
            for s in steps:
                if s["status"] == "pending":
                    s["status"] = "skipped"
            self._save(run_id, steps, status=status)
            self._finish(run_id)
            extra = {k: ctx[k] for k in ("output_uri", "diff") if k in ctx}
            self.ws.update_version(ws_id, version, status=status, finished_at=now_iso(), file_ids=ctx["file_ids"],
                                   **llm_totals(steps), **extra)
            return status

        async def ingest():
            pending = [f for f in vfiles if f["status"] == "pending"]

            async def one(f):
                r = await self.call_tool("data-steward", "ingest_file",
                                         {"workspace_id": ws_id, "file_id": f["file_id"], "gcs_uri": f["gcs_uri"]},
                                         self._progress(run_id, "ingest", f["name"]))
                return self._apply_ingest(ws_id, f, r)

            res = await asyncio.gather(*(one(f) for f in pending), return_exceptions=True)
            # a call that raised (service down, timeout) fails the version; the file stays pending for the next one
            errors = [f"{f['name']}: {type(e).__name__}: {e}" for f, e in zip(pending, res) if isinstance(e, BaseException)]
            done = [r for r in res if not isinstance(r, BaseException)]
            excluded = [f"{r['name']}: {r['status'].replace('_', ' ')}" + (f" ({r['message']})" if r.get("message") else "")
                        for r in done if r["status"] in ("needs_review", "failed")]
            b = brief("ingest", {"files": done, "already_ready": len(vfiles) - len(pending)})
            calls, tokens = _sum(done, "llm_calls"), _sum(done, "llm_tokens")
            if errors:
                return False, "; ".join(errors), b, calls, tokens
            msg = ("Excluded " + "; ".join(excluded)) if excluded else f"{len(done)} new file(s) read"
            return True, msg, b, calls, tokens

        async def assemble():
            r = await self.call_tool("data-steward", "assemble_run",
                                     {"run_id": run_id, "workspace_id": ws_id, "file_ids": ctx["file_ids"]},
                                     self._progress(run_id, "assemble"))
            ctx["overlaps"] = list(r.get("overlaps") or [])
            ctx["assembled_empty"] = r.get("status") == "empty"      # no demand rows in the staged files
            return (r.get("status") in ("ok", "empty"), r.get("message", ""), brief("assemble", r), r.get("llm_calls"),
                    r.get("llm_tokens"))

        async def summary():
            prev = self.ws.latest_completed(ws_id, before=version)
            w = self.ws.get_workspace(ws_id) or {}
            info = {"workspace_id": ws_id, "title": w.get("title"), "version": version,
                    "prev_version": prev["version"] if prev else None, "prev_run_id": prev["run_id"] if prev else None,
                    "files": [self.ws.get_file(ws_id, i) for i in ctx["file_ids"]], "overlaps": ctx["overlaps"],
                    "trigger": v.get("trigger")}
            uri, d = await asyncio.to_thread(self.build_summary, run_id, info)
            self.store.update(run_id, output_uri=uri)
            ctx["output_uri"], ctx["diff"] = uri, d
            return True, d.get("headline", ""), {"headline": d.get("headline"), "counts": d.get("counts")}, 0, 0

        for i, (s, agent, _label) in enumerate(VERSION_STEPS):
            if cancelled():
                return end("superseded")
            fn = {"ingest": ingest, "assemble": assemble, "summary": summary}.get(s) or self._agent_step(run_id, s, agent, [])
            if not await self._exec(run_id, steps, i, fn):
                return end("failed")
            if s == "ingest":
                ready = [x for x in ctx["file_ids"] if (self.ws.get_file(ws_id, x) or {}).get("status") == "ready"]
                ctx["file_ids"] = ready
                self.ws.update_version(ws_id, version, file_ids=ready)
                if not any((self.ws.get_file(ws_id, x) or {}).get("kind") in DEMAND_KINDS for x in ready):
                    msg = steps[0].get("message", "")
                    steps[0]["message"] = (msg + "; " if msg else "") + "no demand files: nothing to plan"
                    return end("empty")
            if s == "assemble" and ctx.get("assembled_empty"):
                return end("empty")
        return end("completed")

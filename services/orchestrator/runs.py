"""Run state in BigQuery runs (run_id, created_at, status, files, output_uri, detail=JSON of per-step status)."""
import copy
import json
import threading
import time
import uuid
from datetime import datetime, timezone

from shared.bq import BigQuerySink
from shared.config import table


def new_run_id() -> str:
    return datetime.now(timezone.utc).strftime("run-%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]


class MemoryRunStore:
    """For tests and local experiments."""
    def __init__(self):
        self.runs, self._lock = {}, threading.Lock()

    def create(self, run_id, files):
        self.runs[run_id] = {"run_id": run_id, "status": "running", "files": list(files), "output_uri": None, "steps": []}

    def update(self, run_id, status=None, steps=None, output_uri=None):
        with self._lock:
            r = self.runs[run_id]
            r["status"] = status or r["status"]
            r["steps"] = steps if steps is not None else r["steps"]
            r["output_uri"] = output_uri or r["output_uri"]

    def get(self, run_id):
        return self.runs.get(run_id)

    def flush(self, run_id):
        pass


class BigQueryRunStore:
    """Run records in BigQuery with write-behind updates: update() only records the newest state in memory and wakes ONE
    writer thread, which writes the latest state per run_id (older states are superseded, never written). Writes are
    serialised (BigQuery DML on one table). flush(run_id) writes synchronously what is pending (call at run end).
    get() serves runs started in this process from memory (always current), others from BigQuery."""

    def __init__(self, sink: BigQuerySink | None = None):
        self.sink = sink or BigQuerySink()
        self.table = f"`{table('runs')}`"
        # tables created before `detail` existed
        self.sink.client.query(f"ALTER TABLE {self.table} ADD COLUMN IF NOT EXISTS detail STRING").result()
        self._state: dict[str, dict] = {}      # run_id -> latest full record (this process)
        self._pending: dict[str, dict] = {}    # run_id -> fields not yet written (latest values only)
        self._cv = threading.Condition()
        self._write_lock = threading.Lock()    # one DML at a time
        self._max_state = 50
        threading.Thread(target=self._loop, daemon=True, name="run-store-writer").start()

    def create(self, run_id, files):
        with self._write_lock:
            self.sink.query(f"DELETE FROM {self.table} WHERE run_id=@r", r=("STRING", run_id))   # re-running a run_id replaces it
            now = datetime.now(timezone.utc)
            self.sink.client.query(
                f"INSERT INTO {self.table} (run_id, created_at, status, files, detail) VALUES (@r, @t, 'running', @f, '[]')",
                job_config=self.sink.bq.QueryJobConfig(query_parameters=[
                    self.sink.bq.ScalarQueryParameter("r", "STRING", run_id),
                    self.sink.bq.ScalarQueryParameter("t", "TIMESTAMP", now),
                    self.sink.bq.ArrayQueryParameter("f", "STRING", list(files))])).result()
        with self._cv:
            self._pending.pop(run_id, None)
            self._state.pop(run_id, None)
            self._state[run_id] = {"run_id": run_id, "status": "running", "files": list(files), "output_uri": None,
                                   "created_at": now.isoformat(), "steps": []}
            done = [r for r, v in self._state.items() if v["status"] != "running" and r != run_id]
            while len(self._state) > self._max_state and done:
                self._state.pop(done.pop(0), None)

    def update(self, run_id, status=None, steps=None, output_uri=None):
        """Non-blocking: remember the newest values and let the writer persist them."""
        with self._cv:
            st = self._state.get(run_id)
            pend = self._pending.setdefault(run_id, {})
            if status:
                pend["status"] = status
                if st is not None:
                    st["status"] = status
            if steps is not None:
                snap = copy.deepcopy(steps)
                pend["steps"] = snap
                if st is not None:
                    st["steps"] = copy.deepcopy(snap)
            if output_uri:
                pend["output_uri"] = output_uri
                if st is not None:
                    st["output_uri"] = output_uri
            if not pend:
                self._pending.pop(run_id, None)
            self._cv.notify()

    def _write_one(self, run_id, fields):
        sets, ps = [], {"r": ("STRING", run_id)}
        if fields.get("status"):
            sets.append("status=@s"); ps["s"] = ("STRING", fields["status"])
        if "steps" in fields:
            sets.append("detail=@d"); ps["d"] = ("STRING", json.dumps(fields["steps"]))
        if fields.get("output_uri"):
            sets.append("output_uri=@o"); ps["o"] = ("STRING", fields["output_uri"])
        if sets:
            self.sink.query(f"UPDATE {self.table} SET {', '.join(sets)} WHERE run_id=@r", **ps)

    def _drain(self, only: str | None = None) -> None:
        """Write pending state (one run, or the oldest pending one when only is None). Failed writes are re-queued
        unless something newer arrived meanwhile."""
        failed = False
        with self._write_lock:
            with self._cv:
                rid = only if only is not None else next(iter(self._pending), None)
                fields = self._pending.pop(rid, None) if rid is not None else None
            if not fields:
                return
            try:
                self._write_one(rid, fields)
            except Exception as e:  # noqa: BLE001
                from shared.logging import get_logger
                get_logger("orchestrator").warning("run store write failed", run_id=rid,
                                                   fields={"error": f"{type(e).__name__}: {str(e)[:300]}"})
                with self._cv:
                    newer = self._pending.setdefault(rid, {})
                    for k, v in fields.items():
                        newer.setdefault(k, v)
                failed = True
        if failed and only is None:
            time.sleep(2)      # do not spin on a persistent error (outside the write lock)

    def _loop(self):
        while True:
            with self._cv:
                while not self._pending:
                    self._cv.wait()
            self._drain()

    def flush(self, run_id):
        """Synchronously persist everything pending for run_id (call when the run ends)."""
        self._drain(run_id)

    def get(self, run_id):
        with self._cv:
            st = self._state.get(run_id)
            if st is not None:
                return copy.deepcopy(st)
        rows = self.sink.query(f"SELECT run_id, status, files, output_uri, detail, created_at FROM {self.table} WHERE run_id=@r",
                               r=("STRING", run_id))
        if not rows:
            return None
        r = rows[0]
        return {"run_id": r["run_id"], "status": r["status"], "files": list(r["files"] or []), "output_uri": r["output_uri"],
                "created_at": r["created_at"].isoformat() if r["created_at"] else None, "steps": json.loads(r["detail"] or "[]")}


# ------------------------------------------------------------------ run events (GET /runs/{id}/events)

EVENT_FIELDS = ("seq", "ts", "step", "sub_step", "status", "message", "pct", "seconds", "llm_calls", "llm_tokens")


def llm_totals(steps: list[dict]) -> dict:
    """Run-level LLM usage = sum of the steps' llm_calls / llm_tokens."""
    return {"llm_calls": sum(int(s.get("llm_calls") or 0) for s in steps),
            "llm_tokens": sum(int(s.get("llm_tokens") or 0) for s in steps)}


class BigQueryEventPersister:
    """Appends events to BigQuery run_events with LOAD jobs, one per flush, from ONE background thread so the pipeline
    never waits on BigQuery. Load jobs (not streaming inserts): rows are deletable at once, so re-running a run_id can
    DELETE its old events (streaming-buffer rows block DML for ~30 min); a flush per step end is ~6 table updates per
    run, far below the per-table load limits, and BigQuerySink._write retries rate limits."""

    def __init__(self, sink: BigQuerySink | None = None):
        import queue
        self._sink, self._q = sink, queue.Queue()
        self._ready = False
        threading.Thread(target=self._loop, daemon=True, name="run-events-writer").start()

    @property
    def sink(self) -> BigQuerySink:
        if self._sink is None:
            self._sink = BigQuerySink()
        return self._sink

    def _setup(self):
        if not self._ready:
            self.sink.ensure_table("run_events")
            self._ready = True

    def reset(self, run_id: str) -> None:
        self._q.put(("reset", run_id, None))

    def write(self, rows: list[dict]) -> None:
        if rows:
            self._q.put(("write", None, rows))

    def _loop(self):
        from shared.logging import get_logger
        log = get_logger("orchestrator")
        while True:
            op, run_id, rows = self._q.get()
            try:
                self._setup()
                if op == "reset":
                    self.sink.query(f"DELETE FROM `{table('run_events')}` WHERE run_id=@r", r=("STRING", run_id))
                else:
                    self.sink.insert("run_events", rows)
            except Exception as e:  # noqa: BLE001 - events are best effort; the run record is the source of truth
                log.warning("run_events write failed", run_id=run_id or (rows or [{}])[0].get("run_id"),
                            fields={"op": op, "error": f"{type(e).__name__}: {str(e)[:300]}"})

    def read(self, run_id: str, after: int) -> list[dict]:
        self._setup()
        rows = self.sink.query(f"SELECT {', '.join(EVENT_FIELDS)} FROM `{table('run_events')}` "
                               "WHERE run_id=@r AND seq>@a ORDER BY seq", r=("STRING", run_id), a=("INT64", after))
        for r in rows:
            r["ts"] = r["ts"].isoformat() if hasattr(r["ts"], "isoformat") else r["ts"]
        return rows


class RunEvents:
    """In-process event buffer per run (the run executes in this process), so UI polls never touch BigQuery.
    Also keeps the latest status + steps snapshot. Events go to `persister` at flush() (step end / run end).
    For a run that is not in memory (other instance, restart) read() returns None and the API falls back to
    BigQuery (persister.read + the run store)."""

    def __init__(self, persister=None, max_runs: int = 50, clock=None):
        self.persister, self.max_runs = persister, max_runs
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._runs: dict[str, dict] = {}      # insertion ordered: oldest first
        self._lock = threading.Lock()

    def start(self, run_id: str, steps: list[dict]) -> None:
        """(Re)start a run's buffer. Persisted events of an earlier attempt of this run_id are deleted once; calling
        start again before any event was added (start_run pre-registers, Pipeline.run fills steps) only updates steps."""
        with self._lock:
            old = self._runs.get(run_id)
            if old is not None and not old["events"] and old["status"] == "running":
                old["steps"] = copy.deepcopy(steps)
                return
            self._runs.pop(run_id, None)
            self._runs[run_id] = {"status": "running", "steps": copy.deepcopy(steps), "events": [], "flushed": 0}
            finished = [r for r, v in self._runs.items() if v["status"] != "running" and r != run_id]
            while len(self._runs) > self.max_runs and finished:
                self._runs.pop(finished.pop(0), None)
        if self.persister:
            self.persister.reset(run_id)

    def snapshot(self, run_id: str, status: str | None = None, steps: list[dict] | None = None) -> None:
        with self._lock:
            r = self._runs.get(run_id)
            if r is None:
                return
            if status:
                r["status"] = status
            if steps is not None:
                r["steps"] = copy.deepcopy(steps)

    def add(self, run_id: str, step: str, status: str, message: str = "", sub_step: str | None = None,
            pct: float | None = None, seconds: float | None = None, llm_calls: int = 0, llm_tokens: int = 0) -> dict:
        with self._lock:
            r = self._runs[run_id]
            ev = {"seq": len(r["events"]), "ts": self.clock().isoformat(), "step": step, "sub_step": sub_step,
                  "status": status, "message": message, "pct": None if pct is None else round(float(pct), 1),
                  "seconds": seconds, "llm_calls": int(llm_calls), "llm_tokens": int(llm_tokens)}
            r["events"].append(ev)
            return ev

    def flush(self, run_id: str) -> None:
        """Hand events not yet persisted to the persister (non-blocking)."""
        with self._lock:
            r = self._runs.get(run_id)
            if r is None:
                return
            rows = [{"run_id": run_id, **e} for e in r["events"][r["flushed"]:]]
            r["flushed"] = len(r["events"])
        if self.persister and rows:
            self.persister.write(rows)

    def read(self, run_id: str, after: int = -1) -> dict | None:
        """{"run_id", "status", "events" (seq > after), "steps", "llm_calls", "llm_tokens"} or None if not in memory."""
        with self._lock:
            r = self._runs.get(run_id)
            if r is None:
                return None
            steps = copy.deepcopy(r["steps"])
            events = [dict(e) for e in r["events"] if e["seq"] > after]
            status = r["status"]
        return {"run_id": run_id, "status": status, "events": events, "steps": steps, **llm_totals(steps)}

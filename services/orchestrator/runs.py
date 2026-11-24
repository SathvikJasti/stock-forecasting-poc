"""Run state in BigQuery `runs` (run_id, created_at, status, files, output_uri, detail=JSON of per-step status)."""
import json
import threading
import uuid
from datetime import datetime, timezone

from shared.bq import BigQuerySink
from shared.config import settings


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


class BigQueryRunStore:
    def __init__(self, sink: BigQuerySink | None = None):
        self.sink = sink or BigQuerySink()
        s = settings()
        self.table = f"`{s['project']}.{s['dataset']}.runs`"
        # tables created before `detail` existed
        self.sink.client.query(f"ALTER TABLE {self.table} ADD COLUMN IF NOT EXISTS detail STRING").result()

    def create(self, run_id, files):
        self.sink.query(f"DELETE FROM {self.table} WHERE run_id=@r", r=("STRING", run_id))   # re-running a run_id replaces it
        self.sink.client.query(
            f"INSERT INTO {self.table} (run_id, created_at, status, files, detail) VALUES (@r, @t, 'running', @f, '[]')",
            job_config=self.sink.bq.QueryJobConfig(query_parameters=[
                self.sink.bq.ScalarQueryParameter("r", "STRING", run_id),
                self.sink.bq.ScalarQueryParameter("t", "TIMESTAMP", datetime.now(timezone.utc)),
                self.sink.bq.ArrayQueryParameter("f", "STRING", list(files))])).result()

    def update(self, run_id, status=None, steps=None, output_uri=None):
        sets, ps = [], {"r": ("STRING", run_id)}
        if status:
            sets.append("status=@s"); ps["s"] = ("STRING", status)
        if steps is not None:
            sets.append("detail=@d"); ps["d"] = ("STRING", json.dumps(steps))
        if output_uri:
            sets.append("output_uri=@o"); ps["o"] = ("STRING", output_uri)
        if sets:
            self.sink.query(f"UPDATE {self.table} SET {', '.join(sets)} WHERE run_id=@r", **ps)

    def get(self, run_id):
        rows = self.sink.query(f"SELECT run_id, status, files, output_uri, detail, created_at FROM {self.table} WHERE run_id=@r",
                               r=("STRING", run_id))
        if not rows:
            return None
        r = rows[0]
        return {"run_id": r["run_id"], "status": r["status"], "files": list(r["files"] or []), "output_uri": r["output_uri"],
                "created_at": r["created_at"].isoformat() if r["created_at"] else None, "steps": json.loads(r["detail"] or "[]")}

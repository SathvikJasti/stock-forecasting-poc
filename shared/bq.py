"""BigQuery helpers and sinks.

BigQuerySink uses LOAD jobs (not streaming inserts) so rows can be deleted again immediately.
LocalSink has the same interface; it is used for tests and local runs and can persist to JSONL.
"""
import json
import os
import pathlib
import time
from datetime import datetime, timezone

from . import auth
from .config import settings
from .logging import get_logger
from .schemas import BQ_SCHEMAS

log = get_logger("bq")


def _is_rate_limit(e: Exception) -> bool:
    """BigQuery 'Exceeded rate limits' (429 / rateLimitExceeded), not a quota that will not recover."""
    text = str(e)
    return getattr(e, "code", None) == 429 or "rateLimitExceeded" in text or "Exceeded rate limits" in text


class LocalSink:
    def __init__(self, directory: str | None = None):
        self.tables: dict[str, list[dict]] = {t: [] for t in ("demand", "stock", "plan", "transport_options")}
        self.layouts: dict[str, dict] = {}
        self.dir = pathlib.Path(directory) if directory else None
        if self.dir:
            self.dir.mkdir(parents=True, exist_ok=True)
            for t in self.tables:
                p = self.dir / f"{t}.jsonl"
                if p.exists():
                    self.tables[t] = [json.loads(x) for x in p.read_text().splitlines() if x]
            lp = self.dir / "layouts.json"
            if lp.exists():
                self.layouts = json.loads(lp.read_text())

    def _flush(self):
        if self.dir:
            for t, rows in self.tables.items():
                (self.dir / f"{t}.jsonl").write_text("\n".join(json.dumps(r, default=str) for r in rows))
            (self.dir / "layouts.json").write_text(json.dumps(self.layouts))

    def delete(self, table: str, run_id: str, source_files: list[str]) -> int:
        before = len(self.tables[table])
        files = set(source_files)
        self.tables[table] = [
            r for r in self.tables[table] if not (r["run_id"] == run_id and r["source_file"] in files)
        ]
        self._flush()
        return before - len(self.tables[table])

    def replace_run(self, table: str, run_id: str, rows: list[dict]) -> int:
        """Delete all rows of this run_id, then insert `rows` (idempotent re-run of a step)."""
        self.tables[table] = [r for r in self.tables[table] if r["run_id"] != run_id]
        return self.insert(table, rows)

    def insert(self, table: str, rows: list[dict]) -> int:
        self.tables[table].extend(rows)
        self._flush()
        return len(rows)

    def get_layout(self, fingerprint: str) -> dict | None:
        return self.layouts.get(fingerprint)

    def save_layouts(self, layouts: dict[str, dict]) -> None:
        self.layouts.update(layouts)
        self._flush()

    def save_layout(self, fingerprint: str, mapping: dict) -> None:
        self.save_layouts({fingerprint: mapping})

    def count(self, table: str, run_id: str | None = None) -> int:
        return sum(1 for r in self.tables[table] if run_id is None or r["run_id"] == run_id)


class BigQuerySink:
    def __init__(self):
        from google.cloud import bigquery

        self.bq = bigquery
        s = settings()
        self.project, self.dataset = s["project"], s["dataset"]
        self.client = bigquery.Client(project=self.project, credentials=auth.credentials(), location=s["bq_location"])

    def _t(self, table: str) -> str:
        return f"{self.project}.{self.dataset}.{table}"

    def _params(self, **kw):
        ps = [self.bq.ScalarQueryParameter(k, t, v) for k, (t, v) in kw.items()]
        # No result cache: these tables change during a run (runs.status, plan, ...). A status poll that raced the final
        # UPDATE was served from cache as "running" for minutes, so the UI never saw the run complete.
        return self.bq.QueryJobConfig(query_parameters=ps, use_query_cache=False)

    def ensure_tables(self) -> None:
        for name, cols in BQ_SCHEMAS.items():
            schema = [self.bq.SchemaField(n, t, mode=m) for n, t, m in cols]
            self.client.create_table(self.bq.Table(self._t(name), schema=schema), exists_ok=True)

    def _write(self, start_job):
        """Run a table-modifying job, retrying BigQuery's per-table rate limit (~5 updates / 10 s / table).
        `start_job` must create a NEW job each call (a failed job cannot be re-awaited)."""
        delays = [2, 4, 8, 15]
        for attempt in range(len(delays) + 1):
            try:
                job = start_job()
                job.result()
                return job
            except Exception as e:  # noqa: BLE001 - only rate limits are retried
                if attempt == len(delays) or not _is_rate_limit(e):
                    raise
                log.warning("bigquery rate limit, retrying", fields={"wait_s": delays[attempt], "error": str(e)[:200]})
                time.sleep(delays[attempt])

    def delete(self, table: str, run_id: str, source_files: list[str]) -> int:
        """One DELETE for all `source_files` of this run (one table update, not one per file)."""
        job = self._write(lambda: self.client.query(
            f"DELETE FROM `{self._t(table)}` WHERE run_id=@r AND source_file IN UNNEST(@f)",
            job_config=self.bq.QueryJobConfig(query_parameters=[
                self.bq.ScalarQueryParameter("r", "STRING", run_id),
                self.bq.ArrayQueryParameter("f", "STRING", list(source_files)),
            ]),
        ))
        return job.num_dml_affected_rows or 0

    def replace_run(self, table: str, run_id: str, rows: list[dict]) -> int:
        """Delete all rows of this run_id, then insert `rows` (idempotent re-run of a step)."""
        self._write(lambda: self.client.query(
            f"DELETE FROM `{self._t(table)}` WHERE run_id=@r", job_config=self._params(r=("STRING", run_id))))
        return self.insert(table, rows)

    def query(self, sql: str, **params) -> list[dict]:
        """Run a parameterised query; params are name=(TYPE, value)."""
        return [dict(r) for r in self.client.query(sql, job_config=self._params(**params)).result()]

    def insert(self, table: str, rows: list[dict]) -> int:
        if not rows:
            return 0
        schema = [self.bq.SchemaField(n, t, mode=m) for n, t, m in BQ_SCHEMAS[table]]
        self._write(lambda: self.client.load_table_from_json(
            rows,
            self._t(table),
            job_config=self.bq.LoadJobConfig(schema=schema, write_disposition="WRITE_APPEND"),
        ))
        return len(rows)

    def get_layout(self, fingerprint: str) -> dict | None:
        rows = list(
            self.client.query(
                f"SELECT TO_JSON_STRING(mapping) AS m FROM `{self._t('layouts')}` "
                "WHERE fingerprint=@f ORDER BY created_at DESC LIMIT 1",
                job_config=self._params(f=("STRING", fingerprint)),
            ).result()
        )
        return json.loads(rows[0].m) if rows else None

    def save_layouts(self, layouts: dict[str, dict]) -> None:
        """Replace several layouts with one DELETE + one INSERT (two table updates in total)."""
        if not layouts:
            return
        fps = list(layouts)
        maps = [json.dumps(layouts[f]) for f in fps]
        arr = self.bq.ArrayQueryParameter
        self._write(lambda: self.client.query(
            f"DELETE FROM `{self._t('layouts')}` WHERE fingerprint IN UNNEST(@f)",
            job_config=self.bq.QueryJobConfig(query_parameters=[arr("f", "STRING", fps)]),
        ))
        self._write(lambda: self.client.query(
            f"INSERT INTO `{self._t('layouts')}` (fingerprint, mapping, created_at) "
            "SELECT f, PARSE_JSON(m), @t FROM UNNEST(@f) AS f WITH OFFSET i JOIN UNNEST(@m) AS m WITH OFFSET j ON i = j",
            job_config=self.bq.QueryJobConfig(query_parameters=[
                arr("f", "STRING", fps), arr("m", "STRING", maps),
                self.bq.ScalarQueryParameter("t", "TIMESTAMP", datetime.now(timezone.utc)),
            ]),
        ))

    def save_layout(self, fingerprint: str, mapping: dict) -> None:
        self.save_layouts({fingerprint: mapping})

    def count(self, table: str, run_id: str | None = None) -> int:
        q = f"SELECT COUNT(*) AS c FROM `{self._t(table)}`" + (" WHERE run_id=@r" if run_id else "")
        cfg = self._params(r=("STRING", run_id)) if run_id else None
        return list(self.client.query(q, job_config=cfg).result())[0].c


def default_sink():
    """BigQuery unless STOCKPOC_SINK=local (optionally persisted to $STOCKPOC_LOCAL_SINK_DIR)."""
    if os.environ.get("STOCKPOC_SINK") == "local":
        return LocalSink(os.environ.get("STOCKPOC_LOCAL_SINK_DIR"))
    return BigQuerySink()

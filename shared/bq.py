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
from .config import retry_cfg, settings, table as _table
from .logging import get_logger
from .schemas import BQ_SCHEMAS

log = get_logger("bq")


def _is_rate_limit(e: Exception) -> bool:
    """BigQuery 'Exceeded rate limits' (429 / rateLimitExceeded), not a quota that will not recover."""
    text = str(e)
    return getattr(e, "code", None) == 429 or "rateLimitExceeded" in text or "Exceeded rate limits" in text


class LocalSink:
    def __init__(self, directory: str | None = None):
        self.tables: dict[str, list[dict]] = {t: [] for t in BQ_SCHEMAS if t not in ("layouts", "runs")}  # logical names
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

    def replace_staged(self, workspace_id: str, file_id: str, rows_by_table: dict[str, list[dict]]) -> dict[str, int]:
        """Replace one file's staged rows: per table, drop rows of (workspace_id, file_id), then add `rows`."""
        out = {}
        for t, rows in rows_by_table.items():
            self.tables[t] = [r for r in self.tables[t]
                              if not (r["workspace_id"] == workspace_id and r["file_id"] == file_id)]
            out[t] = self.insert(t, rows)
        return out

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
        return _table(table)           # logical name -> project.dataset.<configured table>

    def _params(self, **kw):
        # a TYPE of 'ARRAY<T>' makes an array parameter (e.g. run_id IN UNNEST(@rs))
        ps = [self.bq.ArrayQueryParameter(k, t[6:-1], list(v)) if t.startswith("ARRAY<") else self.bq.ScalarQueryParameter(k, t, v)
              for k, (t, v) in kw.items()]
        # No result cache: these tables change during a run (runs.status, plan, ...). A status poll that raced the final
        # UPDATE was served from cache as "running" for minutes, so the UI never saw the run complete.
        return self.bq.QueryJobConfig(query_parameters=ps, use_query_cache=False)

    def ensure_table(self, name: str) -> None:
        """Create one logical table from BQ_SCHEMAS if it does not exist (no-op otherwise)."""
        schema = [self.bq.SchemaField(n, t, mode=m) for n, t, m in BQ_SCHEMAS[name]]
        tbl = self.client.create_table(self.bq.Table(self._t(name), schema=schema), exists_ok=True)
        have = {f.name for f in tbl.schema}
        missing = [f for f in schema if f.name not in have and f.mode != "REQUIRED"]
        if missing:                      # columns added after the table was created (e.g. workspaces.deleted_at)
            tbl.schema = list(tbl.schema) + missing
            self.client.update_table(tbl, ["schema"])

    def ensure_tables(self) -> None:
        """All tables in BQ_SCHEMAS (demand, stock, ..., runs, run_events)."""
        for name in BQ_SCHEMAS:
            self.ensure_table(name)

    def _write(self, start_job):
        """Run a table-modifying job, retrying BigQuery's per-table rate limit (~5 updates / 10 s / table).
        `start_job` must create a NEW job each call (a failed job cannot be re-awaited)."""
        delays = retry_cfg("bigquery")["delays_s"]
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
        """Delete all rows of this run_id, then insert `rows` (idempotent re-run of a step).
        Measured on `plan` (90 rows): DELETE job ~2.1 s even when nothing matches, a COUNT check ~0.65 s, load job ~2.7 s.
        So the DELETE only runs when the run already has rows (a first run skips ~1.4 s)."""
        t0 = time.monotonic()
        has_rows = self.count(table, run_id) > 0
        t1 = time.monotonic()
        if has_rows:
            self._write(lambda: self.client.query(
                f"DELETE FROM `{self._t(table)}` WHERE run_id=@r", job_config=self._params(r=("STRING", run_id))))
        t2 = time.monotonic()
        n = self.insert(table, rows)
        log.info("replace_run", run_id=run_id, fields={"table": table, "rows": n, "had_rows": has_rows,
                 "check_s": round(t1 - t0, 2), "delete_s": round(t2 - t1, 2), "load_s": round(time.monotonic() - t2, 2)})
        return n

    def query(self, sql: str, **params) -> list[dict]:
        """Run a parameterised query; params are name=(TYPE, value)."""
        return [dict(r) for r in self.client.query(sql, job_config=self._params(**params)).result()]

    def script(self, sql: str, **params) -> list[dict]:
        """Run a (multi-statement) script that modifies tables, with rate-limit retries; returns the rows of its last
        SELECT. params are name=(TYPE, value); a list value with TYPE 'ARRAY<T>' becomes an array parameter."""
        def p(k, t, v):
            if t.startswith("ARRAY<"):
                return self.bq.ArrayQueryParameter(k, t[6:-1], list(v))
            return self.bq.ScalarQueryParameter(k, t, v)
        cfg = self.bq.QueryJobConfig(query_parameters=[p(k, t, v) for k, (t, v) in params.items()],
                                     use_query_cache=False)
        job = self._write(lambda: self.client.query(sql, job_config=cfg))
        return [dict(r) for r in job.result()]

    def replace_staged(self, workspace_id: str, file_id: str, rows_by_table: dict[str, list[dict]]) -> dict[str, int]:
        """Replace one file's staged rows in each given table: one COUNT over all tables, a DELETE only where the file
        already has rows (a first ingest skips it), one load per table with rows."""
        names = list(rows_by_table)
        counts = self.query("SELECT " + ", ".join(
            f"(SELECT COUNT(*) FROM `{self._t(t)}` WHERE workspace_id=@w AND file_id=@f) AS c{i}"
            for i, t in enumerate(names)), w=("STRING", workspace_id), f=("STRING", file_id))[0]
        out = {}
        for i, t in enumerate(names):
            if counts[f"c{i}"]:
                self._write(lambda t=t: self.client.query(
                    f"DELETE FROM `{self._t(t)}` WHERE workspace_id=@w AND file_id=@f",
                    job_config=self._params(w=("STRING", workspace_id), f=("STRING", file_id))))
            out[t] = self.insert(t, rows_by_table[t])
        return out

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

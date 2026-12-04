"""Workspace store: workspaces, workspace_files, versions, chat_messages.

MemoryWorkspaceStore is the in-memory mirror every read is served from (tests use it alone).
BigQueryWorkspaceStore adds persistence:
  - reads: the whole mirror (workspaces, files, versions) is loaded from BigQuery on first use; a workspace that is not in
    memory is looked up in BigQuery on miss; chat messages are loaded per workspace on first access. The orchestrator is
    single-instance (max_instances 1), so after the load the mirror is authoritative.
  - writes are write-behind: a change updates the mirror and marks the row dirty; ONE writer thread writes each table's
    dirty rows with ONE MERGE (chat: one INSERT) per round, at most once per `store_write_interval_s` per table, which
    keeps us under BigQuery's ~5 DML updates / 10 s / table however many changes happen. Rows changed several times
    between rounds are written once (latest state). flush() writes everything pending synchronously (version end).
Timestamps are ISO strings (UTC, microseconds) in memory; JSON columns are Python dicts.
"""
from __future__ import annotations

import copy
import itertools
import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from shared.config import settings, table
from shared.logging import get_logger
from shared.schemas import BQ_SCHEMAS

log = get_logger("orchestrator")

FILE_STATUSES = ("pending", "ready", "needs_review", "failed", "removed")
VERSION_STATUSES = ("running", "completed", "failed", "superseded", "empty")
# logical table -> primary key columns (chat_messages is append-only)
KEYS = {"workspaces": ("workspace_id",), "workspace_files": ("workspace_id", "file_id"),
        "versions": ("workspace_id", "version"), "chat_messages": None}
TABLES = tuple(KEYS)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def new_workspace_id() -> str:
    return datetime.now(timezone.utc).strftime("ws-%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]


def version_run_id(workspace_id: str, version: int) -> str:
    return f"{workspace_id}-v{version}"


def _row(_table: str, **values) -> dict:
    """A full row of table `_table` (missing columns None / [] for repeated)."""
    out = {}
    for col, _typ, mode in BQ_SCHEMAS[_table]:
        out[col] = values.get(col, [] if mode == "REPEATED" else None)
    return out


class MemoryWorkspaceStore:
    def __init__(self):
        self._lock = threading.RLock()
        self._ws: dict[str, dict] = {}
        self._files: dict[str, dict[str, dict]] = {}       # ws -> file_id -> row (dict order = added order)
        self._versions: dict[str, dict[int, dict]] = {}    # ws -> version -> row
        self._chat: dict[str, list[dict]] = {}

    # ------------------------------------------------------------ persistence hooks (no-ops in memory)
    def _ensure_loaded(self) -> None:
        pass

    def _load_workspace(self, workspace_id: str) -> bool:
        return False

    def _load_chat(self, workspace_id: str) -> None:
        pass

    def _persist(self, name: str, row: dict) -> None:
        pass

    def flush(self) -> None:
        pass

    # ------------------------------------------------------------ workspaces
    def has(self, workspace_id: str) -> bool:
        self._ensure_loaded()
        with self._lock:
            if workspace_id in self._ws:
                return not self._ws[workspace_id].get("deleted_at")     # a soft-deleted workspace does not exist
        return self._load_workspace(workspace_id) and not self._ws[workspace_id].get("deleted_at")

    def create_workspace(self, title: str | None = None, workspace_id: str | None = None,
                         owner: str | None = None) -> dict:
        self._ensure_loaded()
        t = now_iso()
        row = _row("workspaces", workspace_id=workspace_id or new_workspace_id(), title=title, created_at=t,
                   updated_at=t, current_version=None, owner=owner)
        with self._lock:
            ws = row["workspace_id"]
            self._ws[ws] = row
            self._files.setdefault(ws, {})
            self._versions.setdefault(ws, {})
            self._chat.setdefault(ws, [])
        self._persist("workspaces", row)
        return copy.deepcopy(row)

    def can_access(self, workspace_id: str, owner: str | None) -> bool:
        """The workspace exists and `owner` may use it: no owner given (trusted internal caller), or the workspace has
        no owner (created without X-User-Id), or the same owner."""
        if not self.has(workspace_id):
            return False
        if owner is None:
            return True
        with self._lock:
            return self._ws[workspace_id].get("owner") in (None, owner)

    def get_workspace(self, workspace_id: str) -> dict | None:
        if not self.has(workspace_id):
            return None
        with self._lock:
            return copy.deepcopy(self._ws[workspace_id])

    def update_workspace(self, workspace_id: str, **fields) -> dict:
        with self._lock:
            row = self._ws[workspace_id]
            row.update(fields)
            row["updated_at"] = fields.get("updated_at") or now_iso()
            snap = copy.deepcopy(row)
        self._persist("workspaces", snap)
        return snap

    def delete_workspace(self, workspace_id: str) -> bool:
        """Soft delete: set deleted_at (rows stay). False if the workspace does not exist (or is already deleted)."""
        if not self.has(workspace_id):
            return False
        t = now_iso()
        self.update_workspace(workspace_id, deleted_at=t, updated_at=t)
        return True

    def list_workspaces(self, owner: str | None = None) -> list[dict]:
        """[{workspace_id, title, updated_at, current_version, file_count}] most recently updated first; with `owner`
        only that owner's workspaces."""
        self._ensure_loaded()
        with self._lock:
            out = [{"workspace_id": w["workspace_id"], "title": w["title"], "created_at": w["created_at"],
                    "updated_at": w["updated_at"], "current_version": w["current_version"],
                    "file_count": sum(1 for f in self._files.get(ws, {}).values() if f["status"] != "removed")}
                   for ws, w in self._ws.items()
                   if not w.get("deleted_at") and (owner is None or w.get("owner") == owner)]
        return sorted(out, key=lambda r: r["updated_at"] or "", reverse=True)

    # ------------------------------------------------------------ files
    def files(self, workspace_id: str, include_removed: bool = False) -> list[dict]:
        """Files in added order (oldest first)."""
        if not self.has(workspace_id):
            return []
        with self._lock:
            rows = [copy.deepcopy(f) for f in self._files[workspace_id].values()
                    if include_removed or f["status"] != "removed"]
        return sorted(rows, key=lambda f: f["added_at"])

    def get_file(self, workspace_id: str, file_id: str) -> dict | None:
        if not self.has(workspace_id):
            return None
        with self._lock:
            f = self._files[workspace_id].get(file_id)
            return copy.deepcopy(f) if f else None

    def put_file(self, workspace_id: str, **values) -> dict:
        """Insert or replace a file row (re-adding a file moves it to the end of the added order)."""
        row = _row("workspace_files", workspace_id=workspace_id, **values)
        with self._lock:
            files = self._files.setdefault(workspace_id, {})
            files.pop(row["file_id"], None)
            files[row["file_id"]] = row
            snap = copy.deepcopy(row)
        self._persist("workspace_files", snap)
        return snap

    def update_file(self, workspace_id: str, file_id: str, **fields) -> dict:
        with self._lock:
            row = self._files[workspace_id][file_id]
            row.update(fields)
            snap = copy.deepcopy(row)
        self._persist("workspace_files", snap)
        return snap

    # ------------------------------------------------------------ versions
    def versions(self, workspace_id: str) -> list[dict]:
        """Newest first."""
        if not self.has(workspace_id):
            return []
        with self._lock:
            return [copy.deepcopy(v) for _, v in sorted(self._versions[workspace_id].items(), reverse=True)]

    def get_version(self, workspace_id: str, version: int) -> dict | None:
        if not self.has(workspace_id):
            return None
        with self._lock:
            v = self._versions[workspace_id].get(int(version))
            return copy.deepcopy(v) if v else None

    def add_version(self, workspace_id: str, file_ids: list[str], trigger: str, status: str = "running") -> dict:
        """Next version number for the workspace, run_id <workspace_id>-v<n>."""
        with self._lock:
            vs = self._versions.setdefault(workspace_id, {})
            n = max(vs, default=0) + 1
            row = _row("versions", workspace_id=workspace_id, version=n, run_id=version_run_id(workspace_id, n),
                       file_ids=list(file_ids), trigger=trigger, status=status, created_at=now_iso(),
                       llm_calls=0, llm_tokens=0)
            vs[n] = row
            snap = copy.deepcopy(row)
        self._persist("versions", snap)
        return snap

    def update_version(self, workspace_id: str, version: int, **fields) -> dict:
        with self._lock:
            row = self._versions[workspace_id][int(version)]
            row.update(fields)
            snap = copy.deepcopy(row)
        self._persist("versions", snap)
        return snap

    def latest_completed(self, workspace_id: str, before: int | None = None) -> dict | None:
        """The newest completed version (optionally older than `before`)."""
        for v in self.versions(workspace_id):
            if v["status"] == "completed" and (before is None or v["version"] < before):
                return v
        return None

    # ------------------------------------------------------------ chat
    def chat(self, workspace_id: str) -> list[dict]:
        if not self.has(workspace_id):
            return []
        self._load_chat(workspace_id)
        with self._lock:
            return [dict(m) for m in self._chat.get(workspace_id, [])]

    def add_chat(self, workspace_id: str, role: str, content: str, version: int | None) -> dict:
        self._load_chat(workspace_id)
        with self._lock:
            msgs = self._chat.setdefault(workspace_id, [])
            ts = datetime.now(timezone.utc)
            if msgs:            # strictly increasing per workspace (the clock may repeat a value): ORDER BY ts is stable
                last = datetime.fromisoformat(msgs[-1]["ts"])
                if ts <= last:
                    ts = last + timedelta(microseconds=1)
            row = _row("chat_messages", workspace_id=workspace_id, ts=ts.isoformat(timespec="microseconds"), role=role,
                       content=content, version=version)
            msgs.append(row)
        self._persist("chat_messages", dict(row))
        return dict(row)


# ---------------------------------------------------------------------------------------------- BigQuery

_LAX = {"STRING": "LAX_STRING", "INT64": "LAX_INT64", "FLOAT64": "LAX_FLOAT64", "BOOL": "LAX_BOOL"}


def _extract(col: str, typ: str, mode: str) -> str:
    """SQL expression reading column `col` from the JSON element x (NULL-safe)."""
    f = f"x['{col}']"
    if mode == "REPEATED":
        return f"ARRAY(SELECT LAX_STRING(e) FROM UNNEST(IFNULL(JSON_QUERY_ARRAY(x, '$.{col}'), [])) e)"
    if typ == "JSON":
        return f"IF({f} IS NULL OR JSON_TYPE({f}) = 'null', NULL, {f})"
    if typ == "TIMESTAMP":
        return f"TIMESTAMP(LAX_STRING({f}))"
    if typ == "DATE":
        return f"DATE(LAX_STRING({f}))"
    return f"{_LAX[typ]}({f})"


def _source_sql(name: str) -> str:
    cols = ", ".join(f"{_extract(c, t, m)} AS `{c}`" for c, t, m in BQ_SCHEMAS[name])
    return f"SELECT {cols} FROM UNNEST(JSON_QUERY_ARRAY(PARSE_JSON(@rows, wide_number_mode => 'round'))) x"


def write_sql(name: str) -> str:
    """One statement writing a JSON array of rows (@rows): MERGE (upsert by key) or, for chat_messages, INSERT."""
    cols = [c for c, _, _ in BQ_SCHEMAS[name]]
    col_list = ", ".join(f"`{c}`" for c in cols)
    keys = KEYS[name]
    if keys is None:
        return f"INSERT INTO `{table(name)}` ({col_list}) {_source_sql(name)}"
    on = " AND ".join(f"T.`{k}` = S.`{k}`" for k in keys)
    sets = ", ".join(f"`{c}` = S.`{c}`" for c in cols if c not in keys)
    vals = ", ".join(f"S.`{c}`" for c in cols)
    return (f"MERGE `{table(name)}` T USING ({_source_sql(name)}) S ON {on} "
            f"WHEN MATCHED THEN UPDATE SET {sets} WHEN NOT MATCHED THEN INSERT ({col_list}) VALUES ({vals})")


def _select_sql(name: str, where: str) -> str:
    cols = []
    for c, t, _ in BQ_SCHEMAS[name]:
        cols.append(f"TO_JSON_STRING(`{c}`) AS `{c}`" if t == "JSON" else f"`{c}`")
    return f"SELECT {', '.join(cols)} FROM `{table(name)}` {where}"


def _from_bq(name: str, r: dict) -> dict:
    out = {}
    for c, t, m in BQ_SCHEMAS[name]:
        v = r.get(c)
        if t == "JSON":
            v = json.loads(v) if isinstance(v, str) and v else (v or None)
        elif t == "TIMESTAMP" and v is not None:
            v = v.astimezone(timezone.utc).isoformat(timespec="microseconds")
        elif m == "REPEATED":
            v = list(v or [])
        out[c] = v
    return out


class BigQueryWorkspaceStore(MemoryWorkspaceStore):
    def __init__(self, sink=None, write_interval_s: float | None = None):
        super().__init__()
        self._sink = sink
        cfg = settings()["orchestrator"].get("workspace") or {}
        self.interval = float(write_interval_s if write_interval_s is not None else cfg.get("store_write_interval_s", 2.5))
        self._loaded = False
        self._chat_loaded: set[str] = set()
        self._dirty: dict[str, dict] = {t: {} for t in TABLES}      # table -> key -> latest row
        self._last: dict[str, float] = {t: 0.0 for t in TABLES}     # table -> monotonic time of the last write
        self._cv = threading.Condition()
        self._write_lock = threading.Lock()
        self._seq = itertools.count()
        threading.Thread(target=self._loop, daemon=True, name="workspace-store-writer").start()

    @property
    def sink(self):
        if self._sink is None:
            from shared.bq import BigQuerySink
            self._sink = BigQuerySink()
        return self._sink

    # ------------------------------------------------------------ reads
    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        with self._lock:
            if self._loaded:
                return
            for t in TABLES:
                self.sink.ensure_table(t)
            ws = [_from_bq("workspaces", r) for r in self.sink.query(_select_sql("workspaces", ""))]
            files = [_from_bq("workspace_files", r) for r in
                     self.sink.query(_select_sql("workspace_files", "ORDER BY added_at"))]
            vers = [_from_bq("versions", r) for r in self.sink.query(_select_sql("versions", ""))]
            self._fill(ws, files, vers)
            self._loaded = True
            stale = [v for v in vers if v["status"] == "running"]
        for v in stale:        # started by an earlier process that is gone: it will never finish
            self.update_version(v["workspace_id"], v["version"], status="failed", finished_at=now_iso())
        log.info("workspace store loaded", fields={"workspaces": len(ws), "files": len(files), "versions": len(vers),
                                                   "stale_running": len(stale)})

    def _fill(self, ws: list[dict], files: list[dict], vers: list[dict]) -> None:
        for w in ws:
            self._ws[w["workspace_id"]] = w
            self._files.setdefault(w["workspace_id"], {})
            self._versions.setdefault(w["workspace_id"], {})
        for f in sorted(files, key=lambda f: f["added_at"]):
            self._files.setdefault(f["workspace_id"], {})[f["file_id"]] = f
        for v in vers:
            self._versions.setdefault(v["workspace_id"], {})[int(v["version"])] = v

    def _load_workspace(self, workspace_id: str) -> bool:
        p = {"w": ("STRING", workspace_id)}
        ws = [_from_bq("workspaces", r) for r in self.sink.query(_select_sql("workspaces", "WHERE workspace_id=@w"), **p)]
        if not ws:
            return False
        files = [_from_bq("workspace_files", r) for r in
                 self.sink.query(_select_sql("workspace_files", "WHERE workspace_id=@w"), **p)]
        vers = [_from_bq("versions", r) for r in self.sink.query(_select_sql("versions", "WHERE workspace_id=@w"), **p)]
        with self._lock:
            if workspace_id not in self._ws:
                self._fill(ws, files, vers)
        return True

    def _load_chat(self, workspace_id: str) -> None:
        if workspace_id in self._chat_loaded:
            return
        rows = [_from_bq("chat_messages", r) for r in self.sink.query(
            _select_sql("chat_messages", "WHERE workspace_id=@w ORDER BY ts"), w=("STRING", workspace_id))]
        with self._lock:
            if workspace_id in self._chat_loaded:
                return
            mine = self._chat.get(workspace_id, [])          # added in this process before the first load
            seen = {(m["ts"], m["role"]) for m in rows}
            self._chat[workspace_id] = rows + [m for m in mine if (m["ts"], m["role"]) not in seen]
            self._chat_loaded.add(workspace_id)

    # ------------------------------------------------------------ write-behind
    def _persist(self, name: str, row: dict) -> None:
        with self._cv:
            if KEYS[name] is None:
                self._dirty[name][next(self._seq)] = row          # append-only: every row is new
            else:
                self._dirty[name][tuple(row[k] for k in KEYS[name])] = row
            self._cv.notify()

    def _write_table(self, name: str, rows: list[dict]) -> None:
        sql = write_sql(name)
        payload = json.dumps(rows, default=str)
        bq = self.sink.bq
        cfg = bq.QueryJobConfig(query_parameters=[bq.ScalarQueryParameter("rows", "STRING", payload)])
        self.sink._write(lambda: self.sink.client.query(sql, job_config=cfg))

    def _round(self, force: bool) -> float:
        """Write every table whose interval has passed (all tables if force), the tables in parallel (one statement
        each). Returns seconds until the next table may be written (0 if nothing is waiting)."""
        wait = 0.0
        with self._write_lock:
            batches = {}
            with self._cv:
                for name in TABLES:
                    if not self._dirty[name]:
                        continue
                    left = self._last[name] + self.interval - time.monotonic()
                    if left > 0 and not force:
                        wait = left if wait == 0 else min(wait, left)
                        continue
                    batches[name], self._dirty[name] = self._dirty[name], {}
            if not batches:
                return wait

            def write(name: str) -> bool:
                batch = batches[name]
                try:
                    self._write_table(name, list(batch.values()))
                    return True
                except Exception as e:  # noqa: BLE001 - re-queued, retried next round
                    log.warning("workspace store write failed", fields={"table": name, "rows": len(batch),
                                                                         "error": f"{type(e).__name__}: {str(e)[:300]}"})
                    with self._cv:
                        for k, v in batch.items():
                            self._dirty[name].setdefault(k, v)       # keep a newer row if one arrived meanwhile
                    return False
                finally:
                    self._last[name] = time.monotonic()

            with ThreadPoolExecutor(max_workers=len(batches)) as pool:
                ok = list(pool.map(write, list(batches)))
            if not all(ok):
                wait = self.interval if wait == 0 else min(wait, self.interval)
        return wait

    def _loop(self) -> None:
        while True:
            with self._cv:
                while not any(self._dirty.values()):
                    self._cv.wait()
            wait = self._round(force=False)
            if wait:
                time.sleep(wait)

    def pending_writes(self) -> int:
        with self._cv:
            return sum(len(d) for d in self._dirty.values())

    def flush(self) -> None:
        """Write everything pending now (synchronously). Called at version end so the version is durable."""
        for _ in range(3):
            if not self.pending_writes():
                return
            self._round(force=True)
        if self.pending_writes():
            log.warning("workspace store flush left rows pending", fields={"rows": self.pending_writes()})

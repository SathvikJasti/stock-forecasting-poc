# Stock planning API: integration guide for the web UI team

This guide is for web developers connecting an existing web UI to the stock planning orchestrator. You do not need to know how it works inside. Machine-readable contract: [`docs/openapi.json`](openapi.json) (also served by a running service at `GET /docs` for the interactive page and `GET /openapi.json`).

## 1. Overview

A user works in a **workspace** (one chat). They add demand and stock files; the service reads them, forecasts demand, plans stock, compares standard (truck) vs express (air) transport per drug, and produces a **version** of the result: dashboard data, a downloadable summary workbook (.xlsx) and a "what changed" list. Every file added or removed creates a new version (v1, v2, ...). Users can also run what-if scenarios and ask questions in chat.

- Two ways in, served by the same service and sharing the same data:
  - **Session API** (section 9): the eight routes your UI already uses (`/create_session`, `/list_sessions`, `/get_session`, `/delete_session`, `/query`, `/query/stream`, `/list_artifacts`, `/get_artifact`), at the root path. Enough for a chat UI with file attachments and downloadable summaries.
  - **Workspace API** (sections 3-4): everything, under `/v1`, including the dashboard, what-if, removing files and progress events. A session is a workspace, so you can mix both.
- Base URL of the workspace API: `<ORCHESTRATOR_URL>/v1`, where `<ORCHESTRATOR_URL>` looks like `https://stockpoc-orchestrator-<project-number>.us-central1.run.app`. IT gives you the real value.
- For the workspace API use the `/v1` prefix only (the session API has no prefix). Unversioned aliases (no `/v1`) exist for our Streamlit UI and may go away.
- Versioning: `/v1` is the stable contract. Additive changes (new response fields, new endpoints) can appear without a version bump, so ignore unknown JSON fields. Breaking changes would ship as `/v2`. `GET /v1/meta` returns `api_version`.
- All bodies are JSON except file upload (multipart) and summary download (xlsx bytes).
- Processing is asynchronous: uploading returns `202` immediately; you poll for progress.
- Examples below use shortened values. Field names are taken from the code.

## 2. Authentication

The service is private (Cloud Run IAM). **Browsers cannot call it directly.** Your backend (backend-for-frontend) calls it with a Google ID token:

- The token audience is `<ORCHESTRATOR_URL>` (no `/v1`, no trailing slash).
- Sent as `Authorization: Bearer <id_token>`.
- Minted for a service account that IT has granted `roles/run.invoker` on the orchestrator. Tokens last about one hour; cache and refresh them.

Python:

```python
import google.auth.transport.requests, google.oauth2.id_token, requests

URL = "<ORCHESTRATOR_URL>"
req = google.auth.transport.requests.Request()
token = google.oauth2.id_token.fetch_id_token(req, URL)      # audience = URL
r = requests.get(f"{URL}/v1/workspaces", headers={"Authorization": f"Bearer {token}", "X-User-Id": "user-123"})
```

Node:

```js
import { GoogleAuth } from "google-auth-library";

const URL_ = "<ORCHESTRATOR_URL>";
const client = await new GoogleAuth().getIdTokenClient(URL_);   // audience = URL_
const res = await client.request({ url: `${URL_}/v1/workspaces`, headers: { "X-User-Id": "user-123" } });
```

Both use Application Default Credentials (the service account the backend runs as).

### Headers

| Header | Direction | Purpose |
|---|---|---|
| `Authorization: Bearer <id_token>` | request | Required (Cloud Run IAM). |
| `X-User-Id` | request | Optional but recommended. Your backend sets it to the signed-in user's id. 1-128 characters of letters, digits and `. _ @ : + -` (else `400`). Trusted as given, because only IAM-approved callers can reach the service. |
| `X-Request-ID` | request/response | Optional, 1-64 characters of `A-Za-z0-9._-`. Echoed back on every response; generated if absent or invalid. |

What `X-User-Id` does:

- A workspace created with it is owned by that user. List/get/modify/delete/chat/dashboard calls with another user's id return `404` (not 403).
- Without the header you see **all** workspaces, including those owned by users. Always send it for end-user traffic.
- A workspace created without the header has no owner and is visible to everyone.
- Rate limits and the `max_workspaces` cap are per `X-User-Id` (see section 6).
- Never forward a value from the browser; set it from your authenticated session.

## 3. Main flow

```
GET /meta (once at startup)
POST /workspaces -> upload files -> poll workspace + run events -> version completed
  -> dashboard / series / what-if / chat / summary download
  -> remove file (new version) ... -> DELETE workspace
```

### 3.1 Startup: `GET /v1/meta`

Cache the response. It tells the UI what to accept and show.

```json
{
  "api_version": "1.0.0",
  "accepted_formats": [".xlsx", ".csv", ".tsv", ".pdf", ".json", ".parquet"],
  "limits": {"max_upload_bytes": 31457280, "max_request_bytes": 33554432, "max_files_per_request": 10,
             "max_files_per_workspace": 30, "max_workspaces": 200, "max_title_chars": 120,
             "max_message_chars": 4000, "max_context_bytes": 65536,
             "rate_per_minute": {"chat": 10, "whatif": 30, "write": 60, "read": 1200},
             "chat_context_max_rows": 60},
  "whatif": {"service_level": {"min": 0.8, "max": 0.995, "default": 0.95},
             "review_days": {"min": 7, "max": 90, "default": 30},
             "lead_time_delta_days": {"min": -14, "max": 30, "default": 0},
             "demand_scale": {"min": 0.5, "max": 2.0, "default": 1.0}},
  "labels": {"stock": "Stock levels are SIMULATED",
             "transport": "benchmark: US national freight averages (BTS, CFS 2022)"},
  "workspace_debounce_s": 8
}
```

Use `whatif.*` for slider ranges, `accepted_formats` for the file picker, `labels` for the mandatory notes (section 7).

### 3.2 Create a workspace: `POST /v1/workspaces`

Body is optional: `{"title": "Q1 plan"}` (max 120 characters). One workspace per chat. Returns `200` with the workspace view (same shape as 3.4):

```json
{"workspace_id": "ws-20261203-163824-dcb3", "title": "Q1 plan", "created_at": "2026-12-03T16:38:24.100000+00:00",
 "updated_at": "2026-12-03T16:38:24.100000+00:00", "current_version": null,
 "files": [], "versions": [], "active_run": null, "pending": false}
```

`GET /v1/workspaces` lists the caller's workspaces, most recently updated first:

```json
[{"workspace_id": "ws-...", "title": "Q1 plan", "created_at": "...", "updated_at": "...",
  "current_version": 2, "file_count": 4}]
```

`PATCH /v1/workspaces/{id}` with `{"title": "New name"}` renames and returns the view.

### 3.3 Upload files: `POST /v1/workspaces/{id}/files/upload`

`multipart/form-data`, field name `files`, repeated once per file. Returns `202`:

```bash
curl -X POST "$URL/v1/workspaces/$WS/files/upload" -H "Authorization: Bearer $TOKEN" -H "X-User-Id: user-123" \
  -F files=@demand_NY.xlsx -F files=@stock_levels.xlsx
```

```json
{"files": [{"file_id": "9f2c4a7e1b3d5c80", "name": "demand_NY.xlsx", "status": "pending"},
           {"file_id": "0a1b2c3d4e5f6789", "name": "stock_levels.xlsx", "status": "pending"}]}
```

Rules:

- Accepted types: `.xlsx .csv .tsv .pdf .json .parquet` (from `/meta`). PDFs must contain text tables; scanned PDFs and images are not supported (the file ends as `failed` with a message in `quality.message`).
- Max 30 MiB per file, 10 files per request, 32 MiB per whole request, 30 active files per workspace.
- `file_id` is the first 16 hex characters of the SHA-256 of the file bytes. Uploading identical bytes again is a no-op (same id, status unchanged).
- Re-adding a file that was removed brings it back; a file that was already `ready` when removed is restored as `ready` without re-reading.
- File names are sanitised (letters, digits, `. _ space -` kept); the response `name` is the stored name.
- The whole call fails (nothing added) if any file is rejected: `413` too large, `415` unsupported type, `400` empty file.
- Alternative for callers with bucket access: `POST /v1/workspaces/{id}/files` with `{"gcs_uris": [...]}`. A web UI should use the upload endpoint.

### 3.4 Debounce, versions and polling: `GET /v1/workspaces/{id}`

Each upload or removal marks the workspace "changed". The service waits `workspace_debounce_s` (8 s) of quiet, then starts one version, so several quick changes produce **one** version. If another change arrives while a version is computing, the running version is cancelled at its next step boundary and ends with status `superseded`; a new version then covers all changes. A superseded version has no dashboard or summary: use the next completed one.

Poll this endpoint to drive the UI:

```json
{
  "workspace_id": "ws-20261203-163824-dcb3", "title": "Q1 plan", "created_at": "...", "updated_at": "...",
  "current_version": 1,
  "pending": false,
  "active_run": {"run_id": "ws-20261203-163824-dcb3-v2", "status": "running", "version": 2},
  "files": [
    {"file_id": "9f2c4a7e1b3d5c80", "name": "demand_NY.xlsx", "format": "xlsx", "status": "ready",
     "kind": "demand", "states": ["NY"], "rows_loaded": 1320, "rows_quarantined": 0,
     "quality": {"sheets": 1, "quarters": 44, "quarantine_reasons": {}, "mapping": {"source": "known"},
                 "message": null, "llm_calls": 0, "llm_tokens": 0},
     "added_at": "2026-12-03T16:38:30.000000+00:00", "removed_at": null}
  ],
  "versions": [
    {"version": 1, "run_id": "ws-...-v1", "file_ids": ["9f2c4a7e1b3d5c80"], "trigger": "added demand_NY.xlsx",
     "status": "completed", "created_at": "...", "finished_at": "...", "llm_calls": 0, "llm_tokens": 0,
     "headline": "First version: nothing to compare yet.",
     "counts": {"new_stockout": 0, "stockout_earlier": 0, "mode_switch": 0, "series_removed": 0,
                "order_qty_change": 0, "cleared": 0, "series_added": 0},
     "severity_counts": {"high": 0, "medium": 0, "low": 0},
     "diff_summary": {"first_version": true, "from_version": null, "to_version": 1, "total_items": 0, "headline": "..."},
     "download": "/v1/workspaces/ws-.../versions/1/summary/download"}
  ]
}
```

How to read it:

- `files` excludes removed files; oldest added first. When files overlap on the same data, a later file wins.
- `files[].status`: `pending` (not read yet) then `ready`, `needs_review` or `failed`. `kind` is `demand`, `stock` or `mixed`. `quality.message` explains `needs_review`/`failed`. A file that is not `ready` is left out of the version; the rest of the files still produce it.
- `versions` is newest first and contains running, failed, superseded and empty versions too. Use `status === "completed"` to decide what to show.
- `current_version` = latest **completed** version number (null until there is one).
- `pending: true` = a change is waiting for its version (debounce, or a newer change arrived while one runs). `active_run` = the version being computed now (`status` is always `"running"`), else null. The UI is "busy" while `pending || active_run`.
- `versions[].download` is a path including `/v1`; the URL is `<ORCHESTRATOR_URL>` + the path (the route in 3.8). It is null unless the version is completed.
- Storage paths and internal columns (bucket URIs, owner, deleted_at) are not returned.

Recommended polling: `GET /workspaces/{id}` every 2 s while busy (our UI uses 2 s), every 10-30 s or not at all when idle. Do not poll faster than about 1 s.

### 3.5 Live progress: `GET /v1/runs/{run_id}/events?after=<seq>`

Use `active_run.run_id` (or any version's `run_id`). Pass the last `seq` you have seen (`-1`, the default, returns everything); poll every 1 s while the run is active.

```json
{
  "run_id": "ws-...-v2", "status": "running",
  "events": [
    {"seq": 0, "ts": "2026-12-03T16:39:10.123456+00:00", "step": "ingest", "sub_step": null, "status": "running",
     "message": "Read and check new files", "pct": 0.0, "seconds": null, "llm_calls": 0, "llm_tokens": 0},
    {"seq": 1, "ts": "...", "step": "ingest", "sub_step": "stock_levels.xlsx: parsing", "status": "progress",
     "message": "stock_levels.xlsx: parsing", "pct": 40.0, "seconds": null, "llm_calls": 0, "llm_tokens": 0},
    {"seq": 2, "ts": "...", "step": "ingest", "sub_step": null, "status": "done", "message": "1 new file(s) read",
     "pct": 100.0, "seconds": 5.3, "llm_calls": 0, "llm_tokens": 0}
  ],
  "steps": [
    {"step": "ingest", "label": "Read and check new files", "agent": "data-steward", "status": "done", "seconds": 5.3,
     "llm_calls": 0, "llm_tokens": 0, "message": "1 new file(s) read", "result": {"ingested": 1}},
    {"step": "assemble", "label": "Assemble this version's data", "agent": "data-steward", "status": "running",
     "seconds": null, "llm_calls": 0, "llm_tokens": 0}
  ],
  "llm_calls": 0, "llm_tokens": 0
}
```

- Step order: `ingest`, `assemble`, `forecast`, `plan`, `transport`, `summary`. `steps` is the full list with each step's status: render a stepper from it, and use `events` for the log line and progress bar (`pct` is 0-100 within the step, may be null).
- Event `status`: `running` (step started), `progress`, `done`, `failed`. A `done` event for `summary` has the "what changed" headline as `message`.
- `status` (top level) is the run's status: `running`, then `completed`, `failed`, `superseded` or `empty`. Stop polling when it is no longer `running`, then reload `GET /workspaces/{id}`.
- Typical duration is 40-65 s for a version; the first event can take a few seconds after upload plus the 8 s debounce.
- An unknown `run_id` returns `404`. Right after a version is accepted the events buffer exists before `active_run` appears, so a 404 here means the id is wrong or the run is old and not stored.
- Events are held in memory while the run executes and are read from BigQuery afterwards; the `seq` numbering is stable across both.

### 3.6 Dashboard, series and what-if (completed versions only)

All three accept `version` (default: latest completed). Errors: `404` unknown version, `409` no completed version yet or the requested one is not completed.

**`GET /v1/workspaces/{id}/dashboard?version=`**

```json
{
  "workspace_id": "ws-...", "version": 2, "run_id": "ws-...-v2", "as_of": "2026-01-01",
  "notes": {"stock": "Stock levels are SIMULATED", "transport": "benchmark: US national freight averages (BTS, CFS 2022)"},
  "kpis": {"series": 90, "order_now": 9, "stockouts_30d": 21, "express": 7, "standard": 2,
           "extra_express_cost_usd": 167767.0, "order_value_usd": 12200000.0, "median_wape": 0.092},
  "states": [{"state": "CA", "series": 30, "order_now": 3, "express": 2, "stockouts_30d": 7}],
  "stockouts": [{"state": "NY", "drug": "CLOTRIMAZO", "stockout_date": "2026-01-09", "days_until_stockout": 8,
                 "order_now": true, "recommended": "express", "order_qty": 1234.5}],
  "transport": [{"state": "NY", "drug": "CLOTRIMAZO", "std_days": 17, "exp_days": 9, "days_until_stockout": 8,
                 "std_cost_usd": 4100.0, "exp_cost_usd": 21000.0, "recommended": "express",
                 "extra_cost_usd": 16900.0, "express_still_late": true}],
  "risks": [{"state": "NY", "drug": "CLOTRIMAZO", "on_hand": 500.0, "reorder_point": 1400.0, "order_now": true,
             "order_qty": 1234.5, "stockout_date": "2026-01-09", "days_until_stockout": 8,
             "recommended": "express", "express_still_late": true}],
  "trend": [{"version": 1, "finished_at": "...", "series": 90, "order_now": 6, "express": 4},
            {"version": 2, "finished_at": "...", "series": 90, "order_now": 9, "express": 7}],
  "quality": [{"file_id": "9f2c...", "name": "demand_NY.xlsx", "kind": "demand", "rows_loaded": 1320,
               "rows_quarantined": 0, "mapping_source": "known", "top_reasons": []}]
}
```

(Values are illustrative.) `stockouts` is sorted by date; `transport` and `risks` by days until stock-out; `risks` holds the top 10; `trend` has up to the last 10 completed versions, oldest first. `recommended` is `"standard"` or `"express"`; transport rows exist only for drugs that need ordering. Many numeric fields can be `null`.

**`GET /v1/workspaces/{id}/dashboard/series?state=NY&drug=CLOTRIMAZO&version=`** (both `state` and `drug` required; `drug` is the exact name from the dashboard rows)

```json
{"state": "NY", "drug": "CLOTRIMAZO", "version": 2,
 "history": [{"quarter_start": "2025-10-01", "units": 81234.0}],
 "forecast": [{"quarter_start": "2026-01-01", "p10": 70000.0, "p50": 80000.0, "p90": 91000.0}],
 "backtest_wape": 0.087}
```

Last 12 quarters of demand, 4 forecast quarters, P10/P50/P90 band. `404` if the series does not exist.

**`POST /v1/workspaces/{id}/whatif`** recomputes plan and transport with other parameters. Nothing is stored. All fields optional; omitted ones use the defaults from `/meta`.

```json
{"version": 2, "service_level": 0.99, "review_days": 30, "lead_time_delta_days": 5, "demand_scale": 1.2}
```

```json
{
  "workspace_id": "ws-...", "version": 2, "run_id": "ws-...-v2", "as_of": "2026-01-01",
  "params": {"service_level": 0.99, "review_days": 30, "lead_time_delta_days": 5, "demand_scale": 1.2},
  "baseline": {"kpis": {"series": 90, "order_now": 9, "express": 7, "...": "same keys as dashboard kpis"}},
  "scenario": {"kpis": {"series": 90, "order_now": 11, "express": 10}},
  "delta":    {"kpis": {"series": 0, "order_now": 2, "express": 3}},
  "changed": [{"state": "NY", "drug": "CLOTRIMAZO", "kind": "decision",
               "before": {"order_now": false, "order_qty": 0.0, "stockout_date": "2026-02-01", "recommended": "standard"},
               "after":  {"order_now": true, "order_qty": 900.0, "stockout_date": "2026-01-20", "recommended": "express"}}],
  "timings": {"baseline_s": 0.9, "simulate_plan_s": 1.1, "simulate_transport_s": 0.8, "total_s": 2.9}
}
```

- `changed[].kind`: `decision` (order now / transport mode changed), `quantity` (order quantity only), `date` (only the stock-out date moved). Sorted in that order; with large demand changes most rows are `date`, so show `decision` rows first.
- `params` echoes the values actually used. A value outside the `/meta` bounds returns `400` (e.g. `demand_scale=3`); `review_days` and `lead_time_delta_days` must be whole numbers.
- Takes about 3 s. At most 4 what-if calls run at once service-wide (`503` + `Retry-After: 5` otherwise); debounce slider input before calling.

### 3.7 Chat: `POST /v1/chat`

```json
{"workspace_id": "ws-...", "message": "Why does NY CLOTRIMAZO need express?", "version": 2,
 "context": {"chart": "stockout_timeline", "title": "Stock-out dates", "rows": [{"drug": "...", "stockout_date": "2026-01-09"}],
             "notes": "dates are the high-demand (P90) case"}}
```

```json
{"reply": "Express is recommended because ...", "version": 2, "run_id": "ws-...-v2"}
```

- Only `workspace_id` and `message` (1-4000 characters) are required. `version` answers about that completed version (`404` if unknown or not completed); default is the latest completed one.
- `context` is optional and is how the UI implements "ask about this chart": pass the data the user is looking at (`chart`, `title`, `rows`, `notes`). Rows beyond 60 are ignored (the model is told rows were truncated); the whole object must be at most 64 KiB as JSON (`413`). Round numbers before sending. The model explains only from these rows and the stored results; it does no new arithmetic.
- With no completed version yet, you get `200` with a fixed message in `reply` and `version: null`.
- Each call takes about 15-20 s (an LLM call). Use a spinner and a long client timeout (60 s or more). Chat is the most limited call: 10 per minute per user, 4 in flight service-wide.
- History: `GET /v1/workspaces/{id}/chat` returns `{"workspace_id": "...", "messages": [{"ts", "role": "user"|"assistant", "content", "version"}]}` oldest first. Chart-context questions are stored with a suffix like ` (about chart: Stock-out dates)`.
- Legacy: `{"run_id", "message"}` without `workspace_id` is supported for old runs; do not use it.

### 3.8 Version details and summary download

`GET /v1/workspaces/{id}/versions/{n}` returns the version entry (as in 3.4) plus the **full diff** and the files it used:

```json
{"version": 2, "status": "completed", "headline": "3 new drugs to reorder, 3 earlier stock-outs", "...": "...",
 "diff": {"first_version": false, "from_version": 1, "to_version": 2,
          "items": [{"type": "new_stockout", "severity": "high", "state": "NY", "drug": "CLOTRIMAZO",
                     "before": {"order_now": false, "order_qty": 0.0, "stockout_date": null, "recommended": null},
                     "after": {"order_now": true, "order_qty": 1234.5, "stockout_date": "2026-01-09", "recommended": "express"},
                     "text": "NY CLOTRIMAZO: now needs reordering (stock-out 2026-01-09), order 1,235 units"}],
          "counts": {"new_stockout": 3, "stockout_earlier": 3, "mode_switch": 0, "series_removed": 0,
                     "order_qty_change": 0, "cleared": 0, "series_added": 0},
          "severity_counts": {"high": 6, "medium": 0, "low": 0}, "total_items": 6, "truncated": false,
          "headline": "3 new drugs to reorder, 3 earlier stock-outs"},
 "files": [{"file_id": "...", "name": "...", "status": "ready", "...": "..."}]}
```

- Item `type`: `new_stockout`, `stockout_earlier`, `mode_switch`, `series_removed`, `order_qty_change`, `cleared`, `series_added`. `severity`: `high`, `medium`, `low`. Items are sorted high first and `text` is ready to display.
- When many series are added/removed in one state (5 or more), a single grouped item replaces them: `drug` is null and `count` and `drugs[]` are present.
- At most 200 items are returned (`truncated: true`); `counts` are always complete.
- `diff` is null while the version is running; it compares against the previous completed version.

`GET /v1/workspaces/{id}/versions/{n}/summary/download` returns the .xlsx bytes (`Content-Type: application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`, `Content-Disposition: attachment; filename="summary_<workspace_id>_v<n>.xlsx"`). `409` if the version is not completed. Have your backend stream it to the browser; the summary includes the stock plan and a transport recommendation per drug.

### 3.9 Remove a file, delete a workspace

- `DELETE /v1/workspaces/{id}/files/{file_id}` returns `202` with `{"file_id": "...", "name": "...", "status": "removed"}` and starts a new version after the debounce (the file stays in earlier versions). `404` if the file is not in the workspace or already removed. Removing the last file gives a version with status `empty`.
- `DELETE /v1/workspaces/{id}` returns `204`. It is a soft delete: the workspace disappears from every call (`404`), a running or pending version is cancelled, and stored data rows are kept.

## 4. Endpoint reference

All paths are under `<ORCHESTRATOR_URL>/v1`, except the session API rows (root paths, exactly as shown) and `/health`. Every route can also return `400` for a malformed `X-User-Id`, `429` when rate limited and `500` on unexpected errors, so those are not repeated below.

| Method | Path | Purpose | OK | Main errors |
|---|---|---|---|---|
| GET | `/meta` | Formats, limits, what-if bounds, labels | 200 | |
| POST | `/workspaces` | Create workspace `{title?}` | 200 | 409 workspace cap, 422 title length |
| GET | `/workspaces` | List caller's workspaces | 200 | |
| GET | `/workspaces/{id}` | Files, versions, `active_run`, `pending` | 200 | 404 |
| PATCH | `/workspaces/{id}` | Rename `{title}` | 200 | 404, 422 |
| DELETE | `/workspaces/{id}` | Soft delete | 204 | 404 |
| POST | `/workspaces/{id}/files/upload` | Multipart upload, field `files` | 202 | 400, 404, 413, 415, 422 |
| POST | `/workspaces/{id}/files` | Add files already in the bucket `{gcs_uris}` | 202 | 400, 404, 422 |
| DELETE | `/workspaces/{id}/files/{file_id}` | Remove a file | 202 | 404 |
| GET | `/workspaces/{id}/versions/{n}` | Version, full diff, files used | 200 | 404 |
| GET | `/workspaces/{id}/versions/{n}/summary/download` | Summary workbook (.xlsx) | 200 | 404, 409 |
| GET | `/runs/{run_id}/events?after=` | Progress events of a version's run | 200 | 400 bad id, 404 (also another user's workspace run) |
| GET | `/workspaces/{id}/dashboard?version=` | KPIs, tiles, stock-outs, transport, risks, trend, quality | 200 | 404, 409 |
| GET | `/workspaces/{id}/dashboard/series?state=&drug=&version=` | Demand history and forecast of one series | 200 | 404, 409, 422 missing query |
| POST | `/workspaces/{id}/whatif` | Scenario recompute, no writes | 200 | 400 bad value, 404, 409, 503 |
| POST | `/chat` | Ask a question `{workspace_id, message, version?, context?}` | 200 | 404, 413, 422, 503 |
| GET | `/workspaces/{id}/chat` | Chat history | 200 | 404 |
| POST | `/create_session` | Session API: create a session `{user_id, title?}` (9.1) | 200 | 400, 409, 422 |
| GET | `/list_sessions/{user_id}` | Session API: the user's sessions (9.2) | 200 | 400 |
| GET | `/get_session/{user_id}/{session_id}` | Session API: files, versions, messages (9.3) | 200 | 400, 404 |
| DELETE | `/delete_session/{user_id}/{session_id}` | Session API: delete (9.4) | 200 | 400, 404 |
| POST | `/query` | Session API: message and/or files; returns when done (9.5) | 200 | 400, 404, 413, 415, 422, 503 |
| POST | `/query/stream` | Session API: same, as server-sent events (9.6) | 200 | as `/query` |
| GET | `/list_artifacts/{user_id}/{session_id}` | Session API: summary workbooks (9.7) | 200 | 400, 404 |
| GET | `/get_artifact/{user_id}/{session_id}/{filename}` | Session API: one workbook (.xlsx) (9.8) | 200 | 400, 404 |
| GET | `/health` | Liveness (root path only, `<ORCHESTRATOR_URL>/health`, never rate limited) | 200 | |

Not for the web UI (kept for compatibility, no workspace): `POST /runs`, `GET /runs/{run_id}`, `GET /runs/{run_id}/summary`, `GET /runs/{run_id}/summary/download`.

## 5. Status values

| Where | Values | Meaning |
|---|---|---|
| File `status` | `pending` | Registered, not read yet (becomes ready after the next version's ingest step) |
| | `ready` | Read and validated; used in versions |
| | `needs_review` | Column layout could not be mapped with confidence; excluded, see `quality.message` |
| | `failed` | Could not be read (corrupt, scanned PDF, ...); excluded |
| | `removed` | Removed by the user (appears only in the DELETE response) |
| Version `status` | `running` | Being computed |
| | `completed` | Dashboard, summary, diff available |
| | `failed` | A step failed; see the run's `steps[].message` |
| | `superseded` | Cancelled because a newer change arrived; no results |
| | `empty` | No usable demand files: nothing to plan |
| Run `status` (events) | `running`, `completed`, `failed`, `superseded`, `empty` | Same as the version |
| Step `status` | `pending`, `running`, `done`, `failed`, `skipped` | `skipped` = not run because an earlier step failed or the version ended |
| Event `status` | `running`, `progress`, `done`, `failed` | Step started, intermediate update, step ended, step failed |
| File `kind` | `demand`, `stock`, `mixed` | What the file contains |

## 6. Errors and limits

### Error body

Every error is JSON `{"detail": "<message>"}`. For validation errors raised by the framework (wrong types, missing query parameters, bad JSON) `detail` is a list of objects (`loc`, `msg`, `type`) with status `422`. A `500` also carries `error_id`, equal to the `X-Request-ID` response header:

```json
{"detail": "internal error; quote error_id when reporting it", "error_id": "3f9a1c7b2d4e5f60"}
```

**Log `error_id` / `X-Request-ID` on your side and quote it when reporting problems.** `detail` for 4xx is safe to show to users.

### Status codes

| Code | Meaning here |
|---|---|
| 400 | Bad input: malformed `X-User-Id` or run id, empty file, what-if value out of range, empty `gcs_uris` |
| 401/403 | Missing or wrong ID token, or the service account lacks `run.invoker` (returned by Cloud Run before our code runs) |
| 404 | Unknown or deleted workspace, version, file, run or series; also **another user's workspace** |
| 409 | State conflict: workspace cap reached; no completed version yet; version not completed (summary, dashboard, what-if) |
| 413 | Request or file too large; chat `context` too large |
| 415 | File type not in `accepted_formats` |
| 422 | Text too long (title, message), too many files in a request, or failed schema validation |
| 429 | Rate limit exceeded; `Retry-After` header (seconds) |
| 503 | Too many chat or what-if calls in flight; `Retry-After: 5` |
| 500 | Unexpected error; has `error_id` |

### Limits (current configured values; `GET /meta` returns most of them)

| Limit | Value | On breach |
|---|---|---|
| File size | 30 MiB (31,457,280 bytes) | 413 |
| Whole request | 32 MiB (33,554,432 bytes) | 413 |
| Files per request | 10 | 422 |
| Active files per workspace | 30 | 400 |
| Workspaces per user (all, without `X-User-Id`) | 200 | 409 |
| Title | 120 characters | 422 |
| Chat message | 4000 characters | 422 |
| Chat `context` | 65,536 bytes as JSON; 60 rows used | 413 / rows ignored |
| Concurrent chat calls | 4 | 503 |
| Concurrent what-if calls | 4 | 503 |
| Versions computing at once, all workspaces | 3 | extra versions wait (`pending`) |

Rate limits, sliding 60-second window, per caller:

| Bucket | Requests per minute | Applies to |
|---|---|---|
| `chat` | 10 | `POST /chat` |
| `whatif` | 30 | `POST /workspaces/{id}/whatif` |
| `write` | 60 | every other POST, PATCH, DELETE (create, upload, remove, rename, delete) |
| `read` | 1200 | every GET |

For the session API (section 9) the caller is the `user_id` in the path or body. Elsewhere the caller is, in order: `X-User-Id`, else the calling service account's email from the ID token, else the client IP. So send `X-User-Id`, otherwise all your users share one bucket. `/health`, `/docs` and `/openapi.json` are never limited. The limits live in service memory on a single instance and reset on restart.

### Client guidance

- On `429` or `503`, wait for `Retry-After` seconds and retry (with a little jitter). Do not retry other 4xx errors.
- Polling: workspace every 2 s while busy, events every 1 s while a run is active. Never faster than 1 s. Stop polling when the user leaves the screen.
- Use a long timeout for `POST /chat` (60 s or more) and 10-30 s for the rest; uploads depend on file size.
- Treat the API as eventually consistent: after an upload or delete, the first poll can still show the old state for a moment, so rely on `pending`/`active_run`, not on timing.

## 7. Display rules

These come from the product's rules and must be visible in your UI:

- **Stock numbers are simulated.** Everywhere stock levels, on-hand quantity, reorder points, order quantities or stock-out dates appear, show `labels.stock` ("Stock levels are SIMULATED"; also in `dashboard.notes.stock`). Never present them as real inventory.
- **Transport figures are benchmarks, not quotes.** Wherever standard/express days or costs appear, show `labels.transport` ("benchmark: US national freight averages (BTS, CFS 2022)"; also in `dashboard.notes.transport`).
- Always take label text from the API rather than hard-coding it; it can change.
- Dates are ISO 8601 (`YYYY-MM-DD`; timestamps `...T...+00:00` in UTC). Quarters are given by their first day (`quarter_start`).
- `as_of` is the planning date: by default the first day of the first forecast quarter (the day after the last demand actuals), not today's date. `days_until_stockout` counts from `as_of`. Dashboard stock-out dates can therefore be in the past relative to the real calendar; say "as of <as_of>".
- Stock-out dates are the **high-demand (P90) case**: "possible stock-out by ...", not a prediction of the exact day. `stockouts_30d` counts series whose stock-out falls within 30 days of `as_of`.
- `express_still_late: true` means even express arrives after the projected stock-out.
- Forecast bands: P10 / P50 / P90; `backtest_wape` and `median_wape` are fractions (0.092 = 9.2%), lower is better. Format money in USD.
- Demand is US Medicaid data for NY, NJ and CA; drug names are truncated to 10 characters in the source data, show them as given.
- Quarantined rows (`rows_quarantined`) and `needs_review`/`failed` files should be surfaced as a data-quality notice.

## 8. Keeping in sync

`docs/openapi.json` is generated from the running app by `python infra/export_openapi.py`. A test (`test_openapi_up_to_date` in `services/orchestrator/tests/test_guards.py`) fails if the file is stale, so every API change lands with a refreshed spec. Generate typed clients from it if you wish. Prefer the spec for exact request/response schemas of simple endpoints; the response models of the dashboard, workspace and what-if routes are free-form objects there, so the examples in this guide are the reference for their fields.

## 9. Session API (the routes your UI already speaks)

These are the eight routes the UI team asked for. They sit on top of the workspace API, so a session **is** a workspace and everything in sections 3-8 (statuses, limits, display rules) applies to them too.

| Your term | Our term | Notes |
|---|---|---|
| `user_id` | workspace owner (same as `X-User-Id`) | 1-128 characters of letters, digits and `. _ @ : + -` (else `400`). Your backend sets it from the signed-in user, never from browser input. |
| `session_id` | `workspace_id` (e.g. `ws-20261210-101500-ab12`) | Generated by the service in `/create_session`. |
| query | a chat message and/or file upload | Files start a new version (forecast, stock plan, transport). |
| artifact | the summary workbook of a completed version | File name `summary_v<n>.xlsx`, one per completed version. |

Rules that apply to all eight routes:

- **Paths are exactly as listed, at the root of `<ORCHESTRATOR_URL>`, with no `/v1` prefix.**
- Authentication is the same as everywhere else (section 2): `Authorization: Bearer <Google ID token>` from your backend. `X-User-Id` is not needed because `user_id` is in the path or body. If you send it anyway it must equal `user_id` (else `400`).
- A session that belongs to another user returns `404`, as if it did not exist. Workspaces created through the `/v1` API without an owner can be read by every user but are not listed by `/list_sessions`.
- Rate limits are counted per `user_id` with the buckets of section 6: `/query` and `/query/stream` with a message count as `chat` (and also as `write` when files are attached), with only files as `write`; `/create_session` and `/delete_session` as `write`; all `GET` routes as `read`. Over the limit: `429` + `Retry-After`.
- Errors are JSON `{"detail": ...}` as in section 6.
- Timestamps are ISO 8601 UTC strings. New JSON fields may be added later; ignore unknown ones.

### 9.1 `POST /create_session`

Creates an empty session owned by `user_id`.

Request (`application/json`):

| Field | Type | Required | Meaning |
|---|---|---|---|
| `user_id` | string | yes | Owner |
| `title` | string | no | Display name, max 120 characters |
| `session_id` | string | no, **must be omitted** | Ids are generated by the service; sending one returns `400` |

```json
{"user_id": "user-123", "title": "Q1 plan"}
```

Response `200`:

```json
{"user_id": "user-123", "session_id": "ws-20261210-101500-ab12", "title": "Q1 plan",
 "created_at": "2026-12-10T10:15:00.120000+00:00", "updated_at": "2026-12-10T10:15:00.120000+00:00",
 "current_version": null, "file_count": 0, "busy": false, "pending": false, "active_run": null}
```

| Field | Meaning |
|---|---|
| `current_version` | Latest completed version number; `null` until the first one is ready |
| `file_count` | Files in the session (removed files not counted) |
| `busy` | `true` while files are waiting or a version is being computed (`pending` or `active_run`) |
| `pending` | A change is waiting for its version (8 s debounce, or a newer change arrived during a run) |
| `active_run` | `{"run_id", "status": "running", "version"}` of the version being computed, else `null` |

Errors: `400` bad `user_id`, `session_id` sent, or `X-User-Id` differs; `409` the user already has 200 sessions; `422` missing `user_id` or title too long; `429`.

### 9.2 `GET /list_sessions/{user_id}`

The user's sessions, most recently updated first. No body.

Response `200`:

```json
{"user_id": "user-123",
 "sessions": [{"session_id": "ws-20261210-101500-ab12", "title": "Q1 plan",
               "created_at": "2026-12-10T10:15:00.120000+00:00", "updated_at": "2026-12-10T10:17:41.003000+00:00",
               "current_version": 1, "file_count": 4, "busy": false}]}
```

A user with no sessions gets `200` with `"sessions": []`. Errors: `400` bad `user_id`; `429`.

### 9.3 `GET /get_session/{user_id}/{session_id}`

The session with its files, versions and chat history. No body. Use it to render a session when the user opens it, and poll it every 2 s while `busy` is `true` if you are not using `/query/stream`.

Response `200`:

```json
{
  "user_id": "user-123", "session_id": "ws-20261210-101500-ab12", "title": "Q1 plan",
  "created_at": "...", "updated_at": "...", "current_version": 1, "file_count": 2,
  "busy": false, "pending": false, "active_run": null,
  "files": [
    {"file_id": "9f2c4a7e1b3d5c80", "name": "demand_NY.xlsx", "format": "xlsx", "status": "ready", "kind": "demand",
     "states": ["NY"], "rows_loaded": 1320, "rows_quarantined": 0,
     "quality": {"sheets": 1, "quarters": 44, "quarantine_reasons": {}, "mapping": {"source": "known"},
                 "message": null, "llm_calls": 0, "llm_tokens": 0},
     "added_at": "...", "removed_at": null}
  ],
  "versions": [
    {"version": 1, "run_id": "ws-20261210-101500-ab12-v1", "status": "completed",
     "trigger": "added demand_NY.xlsx, stock_levels.xlsx", "headline": "First version: nothing to compare yet.",
     "counts": {"new_stockout": 0, "stockout_earlier": 0, "mode_switch": 0, "series_removed": 0,
                "order_qty_change": 0, "cleared": 0, "series_added": 0},
     "created_at": "...", "finished_at": "...", "artifact": "summary_v1.xlsx"}
  ],
  "messages": [
    {"ts": "...", "role": "user", "content": "What needs express?", "version": 1},
    {"ts": "...", "role": "assistant", "content": "Seven drugs ...", "version": 1}
  ]
}
```

- `files`: same fields and statuses as section 3.4 (`pending`, `ready`, `needs_review`, `failed`); `quality.message` explains a file that is not `ready`.
- `versions`: newest first, every status (`running`, `completed`, `failed`, `superseded`, `empty`; section 5). `artifact` is the file name for `/get_artifact`, `null` unless the version is `completed`. `headline` is the "what changed" sentence, ready to show; `counts` is `null` while a version runs.
- `messages`: oldest first; `role` is `user` or `assistant`; `version` is the version the answer was about (`null` before the first version). A question asked with chart data is stored with a suffix like ` (about chart: Stock-out dates)`.

Errors: `400` bad `user_id`; `404` unknown, deleted or another user's session; `429`.

### 9.4 `DELETE /delete_session/{user_id}/{session_id}`

Deletes the session. No body. A version that is waiting or running is cancelled. Afterwards the session returns `404` on every route.

Response `200`:

```json
{"user_id": "user-123", "session_id": "ws-20261210-101500-ab12", "deleted": true}
```

Errors: `400`; `404` unknown, already deleted or another user's session; `429`.

### 9.5 `POST /query`

Sends a chat message, files, or both, and returns when the work is done.

The body is **either** `application/json` (message only) **or** `multipart/form-data` (needed when you attach files):

| Field | JSON type | Multipart | Required | Meaning |
|---|---|---|---|---|
| `user_id` | string | text field | yes | Owner |
| `session_id` | string | text field | yes | From `/create_session` |
| `message` | string | text field | `message` or `files` (or both) | Question, max 4,000 characters |
| `files` | - | file field, repeated once per file | `message` or `files` (or both) | `.xlsx .csv .tsv .pdf .json .parquet`; max 30 MiB per file, 10 files per request, 32 MiB per request, 30 files per session |
| `version` | integer | text field | no | Answer about this completed version (default: the latest completed one) |
| `context` | object | text field holding a JSON object | no | "Ask about this chart" data `{chart, title, rows, notes}` (section 3.7); max 64 KiB, first 60 rows used |
| `wait` | boolean | `true` / `false` | no, default `true` | With files: wait for the new version before answering |

What happens:

1. Files (if any) are checked and stored. If any file is rejected nothing is stored and the call fails (`413` too large, `415` wrong type, `400` empty, `422` more than 10).
2. With files and `wait=true`, the call waits until the new version has finished (typically 40-90 s; at most 10 minutes, after which it returns with `processing: true`).
3. The message (if any) is answered about the newest completed version, so a question sent together with files is answered about the version those files produced. The answer is an LLM call of about 15-20 s, based only on stored results.

Set your HTTP client timeout to at least **12 minutes** for `/query` with files (2 minutes without), or use `/query/stream`.

Examples:

```bash
# message only
curl -X POST "$URL/query" -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"user_id": "user-123", "session_id": "ws-20261210-101500-ab12", "message": "Which drugs need express?"}'

# files and a message
curl -X POST "$URL/query" -H "Authorization: Bearer $TOKEN" \
  --form-string user_id=user-123 --form-string session_id=ws-20261210-101500-ab12 \
  --form-string "message=Summarise the plan" -F files=@demand_NY.xlsx -F files=@stock_levels.xlsx
```

Response `200`:

```json
{
  "user_id": "user-123", "session_id": "ws-20261210-101500-ab12",
  "reply": "Received demand_NY.xlsx, stock_levels.xlsx. Version v1 is ready: First version: nothing to compare yet.\n\nNine drugs need ordering now ...",
  "answer": "Nine drugs need ordering now ...",
  "version": 1, "run_id": "ws-20261210-101500-ab12-v1",
  "files": [{"file_id": "9f2c4a7e1b3d5c80", "name": "demand_NY.xlsx", "status": "pending"},
            {"file_id": "0a1b2c3d4e5f6789", "name": "stock_levels.xlsx", "status": "pending"}],
  "versions": [{"version": 1, "run_id": "ws-20261210-101500-ab12-v1", "status": "completed", "trigger": "...",
                "headline": "First version: nothing to compare yet.", "counts": {"new_stockout": 0, "...": 0},
                "created_at": "...", "finished_at": "...", "artifact": "summary_v1.xlsx"}],
  "processing": false
}
```

| Field | Meaning |
|---|---|
| `reply` | Text for the chat bubble: a line about the files (if any), a blank line, then the answer (if a message was sent) |
| `answer` | The model's answer alone; `null` when no message was sent |
| `version`, `run_id` | The version the answer is about (or, without a message, the latest completed version); `null` before the first version |
| `files` | Files accepted by this call, with their status right after upload (normally `pending`; final status in `/get_session`). Sending identical bytes again returns the same `file_id` and makes no new version |
| `versions` | Versions created by this call, oldest first (same shape as in `/get_session`). Normally one; more if one was superseded. Empty when `wait=false` or no new version was needed |
| `processing` | `true` when files are still being processed (`wait=false`, or the 10-minute wait ran out); poll `/get_session` |

Without a completed version yet, a message-only query returns `200` with a fixed `reply` saying so and `version: null`.

Errors (returned before any work starts): `400` bad `user_id`, mismatched `X-User-Id`, empty file, or the session already has 30 files; `404` unknown or another user's session, or `version` not found or not completed; `413`; `415`; `422` neither message nor files, malformed body, message too long; `429`; `503` too many chats in progress (retry after `Retry-After`).

### 9.6 `POST /query/stream`

Same input as `/query` (JSON or multipart, same fields; `wait` is ignored). The response is `text/event-stream` (server-sent events), so the UI can show live progress and then the answer.

Each event is an `event: <type>` line plus one `data:` line holding a JSON object that repeats the type in `"type"`, so clients that only read `data:` lines also work. Lines starting with `:` are keep-alive comments (sent every 15 s when nothing else is sent); ignore them.

Order: `session`; with files: `files`, many `progress`, one `version` per new version; with a message: `message` (or `error`); always `done` last.

```
event: session
data: {"type": "session", "user_id": "user-123", "session_id": "ws-20261210-101500-ab12"}

event: files
data: {"type": "files", "files": [{"file_id": "9f2c4a7e1b3d5c80", "name": "demand_NY.xlsx", "status": "pending"}]}

event: progress
data: {"type": "progress", "run_id": "ws-20261210-101500-ab12-v1", "version": 1, "seq": 0, "ts": "...", "step": "ingest", "sub_step": null, "status": "running", "message": "Read and check new files", "pct": 0.0, "seconds": null}

event: progress
data: {"type": "progress", "run_id": "ws-20261210-101500-ab12-v1", "version": 1, "seq": 1, "ts": "...", "step": "ingest", "sub_step": "demand_NY.xlsx: parsing", "status": "progress", "message": "demand_NY.xlsx: parsing", "pct": 40.0, "seconds": null}

: keep-alive

event: version
data: {"type": "version", "version": 1, "run_id": "ws-20261210-101500-ab12-v1", "status": "completed", "trigger": "...", "headline": "First version: nothing to compare yet.", "counts": {"new_stockout": 0}, "created_at": "...", "finished_at": "...", "artifact": "summary_v1.xlsx"}

event: message
data: {"type": "message", "role": "assistant", "content": "Nine drugs need ordering now ...", "version": 1, "run_id": "ws-20261210-101500-ab12-v1"}

event: done
data: {"type": "done"}
```

| Event | Fields | Meaning |
|---|---|---|
| `session` | `user_id`, `session_id` | Stream started |
| `files` | `files[]` | Files accepted (as in `/query`) |
| `progress` | `run_id`, `version`, `seq`, `ts`, `step`, `sub_step`, `status`, `message`, `pct`, `seconds` | One pipeline event, same meaning as section 3.5. Steps in order: `ingest`, `assemble`, `forecast`, `plan`, `transport`, `summary`. `status`: `running` (step started), `progress`, `done`, `failed`. `pct` is 0-100 within the step, or `null`. `seconds` is set on `done` |
| `version` | as `versions[]` in `/query` | A new version finished (`completed`, `failed`, `superseded` or `empty`); `artifact` is set when completed |
| `timeout` | `detail`, `pending`, `active_run` | The version did not finish within 10 minutes; poll `/get_session` |
| `message` | `role` (`assistant`), `content`, `version`, `run_id` | The answer, sent as **one** event with the full text (not token by token) |
| `error` | `status`, `detail` | The answer failed after the stream had started (e.g. `503` busy, `500` internal); codes as in section 6 |
| `done` | - | Last event; close the stream |

Problems found before the stream starts (validation, access, limits, file checks) come back as normal JSON error responses with the status codes of `/query`, not as events. Check the HTTP status before reading the stream.

The browser `EventSource` API only does `GET`, so read the stream with `fetch` (in your backend, or in the browser through your backend):

```js
const res = await fetch(`${BASE}/query/stream`, { method: "POST", headers: { Authorization: `Bearer ${token}` }, body: form });
if (!res.ok) throw new Error((await res.json()).detail);
const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
let buf = "";
for (;;) {
  const { value, done } = await reader.read();
  if (done) break;
  buf += value;
  let i;
  while ((i = buf.indexOf("\n\n")) >= 0) {
    const block = buf.slice(0, i);
    buf = buf.slice(i + 2);
    const data = block.split("\n").find((l) => l.startsWith("data: "));
    if (data) handle(JSON.parse(data.slice(6)));      // switch on .type
  }
}
```

`form` is a `FormData` with `user_id`, `session_id`, `message` and one `files` entry per file (or send JSON with `Content-Type: application/json` when there are no files). If your backend proxies the stream, turn off response buffering (the service sends `Cache-Control: no-cache` and `X-Accel-Buffering: no`) and allow more than 15 s between chunks.

### 9.7 `GET /list_artifacts/{user_id}/{session_id}`

The downloadable summaries of the session's completed versions, newest first. No body.

Response `200`:

```json
{"user_id": "user-123", "session_id": "ws-20261210-101500-ab12",
 "artifacts": [
   {"filename": "summary_v2.xlsx", "version": 2, "run_id": "ws-20261210-101500-ab12-v2",
    "mime_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "created_at": "2026-12-10T10:21:09.000000+00:00", "headline": "3 new drugs to reorder, 3 earlier stock-outs",
    "url": "/get_artifact/user-123/ws-20261210-101500-ab12/summary_v2.xlsx"},
   {"filename": "summary_v1.xlsx", "version": 1, "...": "..."}
 ]}
```

`url` is a path; the full URL is `<ORCHESTRATOR_URL>` + `url` and needs the same ID token. `created_at` is when the version finished. The list is empty until the first version completes. Uploaded input files are not artifacts (they are in `files` of `/get_session`).

Errors: `400`; `404` unknown or another user's session; `429`.

### 9.8 `GET /get_artifact/{user_id}/{session_id}/{filename}`

Returns the workbook bytes with `Content-Type: application/vnd.openxmlformats-officedocument.spreadsheetml.sheet` and `Content-Disposition: attachment; filename="summary_v<n>.xlsx"`. `filename` must be one listed by `/list_artifacts` (`summary_v<n>.xlsx`). No body.

The workbook holds the stock plan (ending with the standard vs express transport recommendation per drug that needs reordering), the forecast, what changed since the previous version, the files used and a data-quality tab. Stream it from your backend to the browser.

Errors: `400`; `404` unknown session, unknown file name, or a version that is not completed; `429`.

### 9.9 Typical flow

```
POST   /create_session {user_id}                     -> session_id
POST   /query/stream  (multipart: files + message)   -> progress ... version ... message ... done
POST   /query {message}                              -> follow-up questions
GET    /list_artifacts -> GET /get_artifact          -> download summary_v<n>.xlsx
GET    /list_sessions, GET /get_session              -> sidebar, re-opening a chat
DELETE /delete_session
```

What the session routes do not cover, and where it is in the `/v1` API (send `X-User-Id` equal to the `user_id`, and use the `session_id` as the workspace id):

| Need | Route |
|---|---|
| Remove one file (makes a new version) | `DELETE /v1/workspaces/{session_id}/files/{file_id}` (3.9) |
| Rename a session | `PATCH /v1/workspaces/{session_id}` (3.2) |
| Dashboard, one series' forecast chart, what-if | `/v1/workspaces/{session_id}/dashboard`, `/dashboard/series`, `/whatif` (3.6) |
| Full "what changed" list of a version | `GET /v1/workspaces/{session_id}/versions/{n}` (3.8) |
| Accepted formats, limits, labels that must be displayed | `GET /v1/meta` (3.1) |

## Open questions

- Response models for most routes are untyped in OpenAPI (plain dict returns), so field lists above come from the code and tests; confirm optional/nullable fields against real responses.
- Status codes are not fully uniform yet: `POST /workspaces` returns 200 (not 201); the file cap gives 400 while the workspace cap gives 409; a non-completed version gives 404 in chat but 409 in dashboard/what-if; FastAPI's own 422s have `detail` as a list, ours as a string. Handle by status class.
- Run progress is held in one instance's memory (`max_instances: 1`); behaviour under scale-out is not defined for the events endpoint.
- Chat sessions live in memory: after an orchestrator restart the stored history remains but the model's conversational memory restarts.
- Signed download URLs exist for the old run summary route but return null for now; use the authenticated download route through your backend.
- Session API: `/query/stream` sends the answer as one `message` event, not token by token. Session ids cannot be chosen by the client. `/query` with files keeps the HTTP request open until the version is done (up to 10 minutes); use `/query/stream`, or `wait=false` plus polling `/get_session`, if a gateway in between has a shorter timeout.
- Retention of old workspaces and stored rows is not defined (soft delete only).

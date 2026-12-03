"""Small pure helpers for the UI (display and plumbing only; no business logic)."""
import hashlib
import html
import re
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def greeting(hour: int, name: str) -> str:
    part = "morning" if 5 <= hour < 12 else "afternoon" if 12 <= hour < 17 else "evening"
    return f"Good {part}, {name}!"


def new_run_id(now: datetime | None = None) -> str:
    """Same format the orchestrator uses: run-YYYYMMDD-HHMMSS-xxxx."""
    now = now or datetime.now(timezone.utc)
    return now.strftime("run-%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]


def safe_filename(name: str, allowed: tuple[str, ...] = (".xlsx",)) -> str:
    """Basename only, restricted characters, extension must be one of `allowed` (config ui.allowed_extensions)."""
    base = re.split(r"[\\/]", name)[-1]
    base = re.sub(r"[^A-Za-z0-9._ -]", "_", base).strip()
    if not base.lower().endswith(tuple(a.lower() for a in allowed)):
        raise ValueError(f"only {', '.join(allowed)} files are accepted: {name}")
    return base


def file_id(data: bytes) -> str:
    """Content id shared with the orchestrator contract: sha256(bytes)[:16]."""
    return hashlib.sha256(data).hexdigest()[:16]


def raw_object_name(workspace_id: str, data: bytes, name: str, allowed: tuple[str, ...] = (".xlsx",)) -> str:
    """Object path under the bucket: raw/<workspace_id>/<file_id>__<safe_name>."""
    return f"raw/{workspace_id}/{file_id(data)}__{safe_filename(name, allowed)}"


def filter_chats(chats: list[dict], query: str) -> list[dict]:
    q = query.strip().lower()
    return [c for c in chats if not q or q in c["title"].lower()]


def title_from(text: str, files: list[str], now: datetime | None = None) -> str:
    if text.strip():
        t = " ".join(text.split())
        return t if len(t) <= 40 else t[:37] + "..."
    return "Stock plan " + (now or datetime.now()).strftime("%H:%M")


STEP_ICONS = {"done": "✓", "running": "◔", "pending": "○", "failed": "✕"}


def step_line(step: dict) -> str:
    icon = STEP_ICONS.get(step["status"], "○")
    secs = f" ({step['seconds']:.0f}s)" if step.get("seconds") is not None else ""
    return f"{icon} {step['label']}{secs}"


def sub_messages(events: list[dict], step: str, n: int = 3, label: str | None = None) -> list[str]:
    """Latest `n` distinct progress messages of one step, oldest first. A message equal to the step's `label` repeats
    the line above it and is dropped."""
    out: list[str] = []
    for e in events:
        m = (e.get("message") or "").strip()
        if e.get("step") == step and m and m != (label or "").strip() and (not out or out[-1] != m):
            out.append(m)
    return out[-n:] if n > 0 else []


def merge_events(have: list[dict], new: list[dict]) -> list[dict]:
    """Append events with a higher seq than any we hold (polls may overlap)."""
    last = have[-1]["seq"] if have else -1
    return have + [e for e in new if e["seq"] > last]


def llm_footer(calls: int, tokens: int) -> str:
    return f"LLM calls: {int(calls or 0):,} · tokens: {int(tokens or 0):,}"


def timeline_md(steps: list[dict], events: list[dict], llm_calls: int = 0, llm_tokens: int = 0, recent: int = 3) -> str:
    """Markdown for the live timeline: one line per step; the running step shows its latest sub-step messages
    (with a percentage when the event has one); footer with the run's LLM usage."""
    if not steps:
        return "Starting..."
    lines = []
    for s in steps:
        lines.append(step_line(s))
        if s.get("status") == "running":
            for m in sub_messages(events, s["step"], recent, s.get("label")):
                lines.append(f"&nbsp;&nbsp;&nbsp;&nbsp;<small>↳ {html.escape(m)}</small>")
    if llm_calls or llm_tokens:
        lines.append(f"<small>{llm_footer(llm_calls, llm_tokens)}</small>")
    return "\n\n".join(lines)


def run_outcome(run: dict) -> str | None:
    """'completed' / 'failed' once the run is over, else None. Trusts the per-step statuses too, so a lagging overall
    status (it once stayed 'running' after every step was done) cannot keep the UI waiting forever."""
    if run.get("status") in ("completed", "failed"):
        return run["status"]
    steps = run.get("steps") or []
    if any(s.get("status") == "failed" for s in steps):
        return "failed"
    if steps and all(s.get("status") == "done" for s in steps):
        return "completed"
    return None


def result_blurb(step: dict) -> str:
    """One line of what a finished step reported (values come straight from the orchestrator)."""
    r, s = step.get("result") or {}, step["step"]
    if s == "load":
        files = r.get("files", [])
        return f"{sum(f.get('rows_loaded') or 0 for f in files):,} rows loaded from {len(files)} files"
    if s == "forecast":
        w = r.get("median_wape")
        return f"{r.get('forecast_rows', 0):,} forecast rows, median backtest error {w:.1%}" if w is not None else ""
    if s == "plan":
        return f"{r.get('order_now', 0)} of {r.get('plan_rows', 0)} drug-state pairs need ordering"
    if s == "transport":
        return f"{r.get('express', 0)} express, {r.get('standard', 0)} standard"
    return ""


# ----------------------------------------------------------------------------- workspaces (display helpers only)

def parse_ts(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def fmt_ts(value, tz: str | None = None) -> str:
    """'03 Dec 2026 10:15 EST': naive values are UTC; shown in `tz` (config ui.display_timezone), else UTC."""
    d = parse_ts(value)
    if not d:
        return "-"
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    try:
        d = d.astimezone(ZoneInfo(tz or "UTC"))
    except ZoneInfoNotFoundError:
        d = d.astimezone(timezone.utc)
    return d.strftime("%d %b %Y %H:%M ") + (d.tzname() or "UTC")


def workspace_title(ws: dict) -> str:
    return (ws.get("title") or "").strip() or ws.get("workspace_id", "Untitled")


def filter_workspaces(workspaces: list[dict], query: str) -> list[dict]:
    q = query.strip().lower()
    return [w for w in workspaces if not q or q in workspace_title(w).lower()]


def workspace_title_from(text: str, names: list[str]) -> str:
    """Title for a new workspace: the text if any, else the first file names, else 'Stock plan'."""
    if text.strip():
        return title_from(text, [])
    if names:
        shown = ", ".join(names[:2]) + (f" +{len(names) - 2}" if len(names) > 2 else "")
        return shown if len(shown) <= 40 else shown[:37] + "..."
    return "Stock plan"


STATUS_BADGES = {"pending": ("Pending", "grey"), "ready": ("Ready", "green"), "needs_review": ("Needs review", "orange"),
                 "failed": ("Failed", "red"), "removed": ("Removed", "grey")}


def status_badge(status: str) -> str:
    """Streamlit badge markdown, e.g. ':green-badge[Ready]'."""
    label, color = STATUS_BADGES.get(status, (str(status or "unknown").title(), "grey"))
    return f":{color}-badge[{label}]"


def active_files(ws: dict) -> list[dict]:
    return [f for f in ws.get("files") or [] if f.get("status") != "removed"]


def file_row(f: dict) -> dict:
    """One row of the file table. Values straight from the orchestrator; nothing is computed here."""
    q = f.get("quality") or {}
    mapping = q.get("mapping") or f.get("mapping") or {}
    return {"Name": f.get("name") or f.get("file_id", ""), "Format": (f.get("format") or "-").upper(), "Kind": f.get("kind") or "-",
            "States": ", ".join(f.get("states") or []) or "-",
            "Rows loaded": f.get("rows_loaded") if f.get("rows_loaded") is not None else "-",
            "Quarantined": f.get("rows_quarantined") if f.get("rows_quarantined") is not None else "-",
            "Mapping": mapping.get("source") or "-", "Status": status_badge(f.get("status", ""))}


def quarantine_lines(f: dict) -> list[str]:
    reasons = (f.get("quality") or {}).get("quarantine_reasons") or {}
    return [f"{r}: {n:,}" for r, n in sorted(reasons.items(), key=lambda kv: -kv[1])]


def mapping_rows(f: dict) -> list[dict]:
    """Field mapping table: target field, source header, confidence."""
    fields = ((f.get("quality") or {}).get("mapping") or {}).get("fields") or {}
    out = []
    for target, m in fields.items():
        m = m if isinstance(m, dict) else {"header": m}
        conf = m.get("confidence")
        out.append({"Field": target, "Header in file": m.get("header") or "-",
                    "Confidence": f"{conf:.0%}" if isinstance(conf, (int, float)) else "-"})
    return out


def version_label(v: dict) -> str:
    n = v.get("version")
    return f"v{n}" if n is not None else "-"


def version_caption(v: dict, tz: str | None = None) -> str:
    """'v3 · completed · 03 Dec 2026 10:15 · trigger: files changed · 12 LLM calls'."""
    parts = [version_label(v), v.get("status") or "-", fmt_ts(v.get("created_at"), tz)]
    if v.get("trigger"):
        parts.append(f"trigger: {v['trigger']}")
    if v.get("llm_calls") is not None:
        parts.append(f"{int(v['llm_calls'])} LLM calls")
    return " · ".join(parts)


def completed_versions(versions: list[dict]) -> list[dict]:
    """Versions that have a summary, newest first."""
    return sorted((v for v in versions if v.get("status") == "completed"), key=lambda v: -v["version"])


SEVERITY_COLORS = {"high": "red", "medium": "orange", "low": "blue", "info": "grey"}


def severity_badge(severity: str, n: int | None = None) -> str:
    color = SEVERITY_COLORS.get(severity, "grey")
    return f":{color}-badge[{severity.title()}{'' if n is None else f': {n}'}]"


def diff_items(diff: dict | None) -> list[dict]:
    return list((diff or {}).get("items") or [])


def diff_severity_counts(diff: dict | None, order: tuple[str, ...] = ("high", "medium", "low")) -> list[tuple[str, int]]:
    """[(severity, count)] in display order, zero counts dropped; unknown severities go last."""
    counts: dict[str, int] = {}
    for it in diff_items(diff):
        sev = it.get("severity") or "low"
        counts[sev] = counts.get(sev, 0) + 1
    ordered = [s for s in order if s in counts] + sorted(s for s in counts if s not in order)
    return [(s, counts[s]) for s in ordered]


def diff_headline(diff: dict | None) -> str:
    d = diff or {}
    if d.get("headline"):
        return d["headline"]
    n = len(diff_items(d))
    return "No changes versus the previous version." if not n else f"{n} change{'s' if n != 1 else ''} versus the previous version."


def diff_item_line(it: dict) -> str:
    """Markdown line for one change; tolerant of the text field name (message | text | description | kind)."""
    text = it.get("message") or it.get("text") or it.get("description") or it.get("kind") or ""
    where = " ".join(x for x in (it.get("state"), it.get("drug")) if x)
    if where and text.startswith(where):          # diff.py texts already start with "<state> <drug>: ..."
        text = text[len(where):].lstrip(" :")
    return f"{severity_badge(it.get('severity') or 'low')} {('**' + where + '** ') if where else ''}{text}".strip()


def is_busy(ws: dict) -> bool:
    """True while the Files panel should keep refreshing: files being ingested, a pending (debounced) version, or a run."""
    run = ws.get("active_run") or {}
    return bool(ws.get("pending")) or run.get("status") in ("running", "pending") or any(f.get("status") == "pending" for f in ws.get("files") or [])


def chat_label(m: dict) -> str | None:
    """Caption under an assistant answer: which version it is about."""
    return f"about version v{m['version']}" if m.get("role") == "assistant" and m.get("version") is not None else None

"""Small pure helpers for the UI (display and plumbing only; no business logic)."""
import re
import uuid
from datetime import datetime, timezone


def greeting(hour: int, name: str) -> str:
    part = "morning" if 5 <= hour < 12 else "afternoon" if 12 <= hour < 17 else "evening"
    return f"Good {part}, {name}!"


def new_run_id(now: datetime | None = None) -> str:
    """Same format the orchestrator uses: run-YYYYMMDD-HHMMSS-xxxx."""
    now = now or datetime.now(timezone.utc)
    return now.strftime("run-%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]


def safe_filename(name: str) -> str:
    """Basename only, restricted characters, must be .xlsx."""
    base = re.split(r"[\\/]", name)[-1]
    base = re.sub(r"[^A-Za-z0-9._ -]", "_", base).strip()
    if not base.lower().endswith(".xlsx"):
        raise ValueError(f"only .xlsx files are accepted: {name}")
    return base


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

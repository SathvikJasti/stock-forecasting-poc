"""Guardrails for the REST API: who is calling, per-caller rate limits, concurrency caps and input limits.

All limits come from `orchestrator.limits` in config/services/orchestrator.yaml. State is in process memory, which is
correct because the orchestrator runs as ONE Cloud Run instance (max_instances 1).

Caller identity (rate limits and workspace ownership):
  1. `X-User-Id` header: the end user, set by a trusted backend (the existing UI's server). Only identities with
     roles/run.invoker can reach this service at all, so the header is trusted as given.
  2. else the `email` claim of the Google ID token in Authorization (Cloud Run has already verified the token).
  3. else the client IP (local runs).
"""
from __future__ import annotations

import base64
import json
import math
import re
import threading
import time
from collections import deque

from shared.config import settings

USER_HEADER = "X-User-Id"
_USER_RE = re.compile(r"^[A-Za-z0-9._@:+-]{1,128}$")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")


def limits() -> dict:
    return settings()["orchestrator"]["limits"]


class GuardError(Exception):
    """An HTTP error raised by a guard: status, detail and optional headers (e.g. Retry-After)."""

    def __init__(self, status: int, detail: str, headers: dict | None = None):
        super().__init__(detail)
        self.status, self.detail, self.headers = status, detail, headers or {}


# ----------------------------------------------------------------------------- identity

def user_id(headers) -> str | None:
    """The X-User-Id header (validated) or None. Raises GuardError(400) for a malformed value."""
    v = headers.get(USER_HEADER)
    if v is None or v == "":
        return None
    if not _USER_RE.match(v):
        raise GuardError(400, f"{USER_HEADER} must be 1-128 characters of letters, digits and . _ @ : + -")
    return v


def _token_email(auth: str | None) -> str | None:
    """`email` claim of a bearer JWT, decoded WITHOUT verification (Cloud Run verified it before the request got here)."""
    if not auth or not auth.lower().startswith("bearer "):
        return None
    parts = auth.split(" ", 1)[1].split(".")
    if len(parts) != 3:
        return None
    try:
        pad = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(pad))
        return str(claims.get("email") or claims.get("sub") or "") or None
    except Exception:  # noqa: BLE001 - not a JWT we can read: fall back to the IP
        return None


def caller(headers, client_host: str | None) -> str:
    """Rate-limit key for this request."""
    u = user_id(headers)
    if u:
        return f"user:{u}"
    e = _token_email(headers.get("authorization"))
    if e:
        return f"sa:{e}"
    fwd = (headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return f"ip:{fwd or client_host or 'unknown'}"


# ----------------------------------------------------------------------------- rate limits

_SESSION_PREFIXES = ("/list_sessions/", "/get_session/", "/delete_session/", "/list_artifacts/", "/get_artifact/")


def bucket_for(method: str, path: str) -> str | None:
    """chat | whatif | write | read, or None for health checks and docs (never limited)."""
    p = path[3:] if path.startswith("/v1/") else path
    if p in ("/health", "/healthz", "/docs", "/openapi.json", "/redoc") or p.startswith("/docs/"):
        return None
    if path == "/query/stream" or path in ("/create_session", "/query") or path.startswith(_SESSION_PREFIXES):
        return None                     # session routes (sessions_api.py) rate-limit by the user_id they carry
    if method == "POST" and p == "/chat":
        return "chat"
    if method == "POST" and p.endswith("/whatif"):
        return "whatif"
    if method in ("POST", "PATCH", "PUT", "DELETE"):
        return "write"
    return "read"


class RateLimiter:
    """Sliding 60-second window per (caller, bucket)."""

    def __init__(self, per_minute: dict[str, int], clock=time.monotonic, window_s: float = 60.0):
        self.per_minute, self.clock, self.window = dict(per_minute), clock, window_s
        self._hits: dict[tuple[str, str], deque] = {}
        self._lock = threading.Lock()

    def check(self, who: str, bucket: str) -> None:
        """Record one request or raise GuardError(429) with Retry-After (seconds until a slot frees up)."""
        cap = int(self.per_minute.get(bucket) or 0)
        if cap <= 0:
            return
        now = self.clock()
        with self._lock:
            q = self._hits.setdefault((who, bucket), deque())
            while q and q[0] <= now - self.window:
                q.popleft()
            if len(q) >= cap:
                wait = max(1, math.ceil(q[0] + self.window - now))
                raise GuardError(429, f"rate limit: {cap} {bucket} requests per minute; retry in {wait} s",
                                 {"Retry-After": str(wait)})
            q.append(now)
            if len(self._hits) > 10_000:        # drop idle callers so the map cannot grow without bound
                for k in [k for k, v in self._hits.items() if not v or v[-1] <= now - self.window]:
                    del self._hits[k]


class Slots:
    """Non-blocking concurrency cap: `with slots.take(): ...` or GuardError(503) when all slots are busy."""

    def __init__(self, n: int, what: str):
        self.n, self.what = int(n), what
        self._sem = threading.BoundedSemaphore(self.n) if self.n > 0 else None

    def take(self):
        sem, what = self._sem, self.what

        class _Ctx:
            def __enter__(self_inner):
                if sem is not None and not sem.acquire(blocking=False):
                    raise GuardError(503, f"too many {what} in progress; retry shortly", {"Retry-After": "5"})

            def __exit__(self_inner, *exc):
                if sem is not None:
                    sem.release()
        return _Ctx()


# ----------------------------------------------------------------------------- input limits

def check_text(value: str | None, cap_key: str, what: str) -> None:
    cap = int(limits()[cap_key])
    if value is not None and len(value) > cap:
        raise GuardError(422, f"{what} is {len(value)} characters; the limit is {cap}")


def check_context(ctx: dict | None) -> None:
    if not ctx:
        return
    cap = int(limits()["max_context_bytes"])
    size = len(json.dumps(ctx, default=str))
    if size > cap:
        raise GuardError(413, f"chat context is {size:,} bytes as JSON; the limit is {cap:,}")


def check_count(n: int, cap_key: str, what: str) -> None:
    cap = int(limits()[cap_key])
    if n > cap:
        raise GuardError(422, f"{n} {what}; the limit is {cap}")


def check_run_id(run_id: str | None) -> None:
    if run_id is not None and not _RUN_ID_RE.match(run_id):
        raise GuardError(400, "run_id must be 1-100 characters of letters, digits, '-' and '_'")

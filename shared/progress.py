"""Progress + LLM-usage reporting from inside tool code, without changing tool signatures.

Tool code (any depth, any thread started via anyio.to_thread / contextvars.copy_context) calls:
    progress.report("Forecasting 30 series", done=1, total=3)
    progress.add_llm(calls=1, tokens=1234)
Outside an MCP call (tests, A2A/LLM path) both are no-ops, except that LLM usage is still counted if a
Tracker is active.

The MCP wrapper (shared/mcp_tools.py) does:
    with progress.track(sink=callback) as t:   # callback(message, done, total) -> None, thread-safe
        result = fn(**args)
    result |= t.usage()                       # {"llm_calls": n, "llm_tokens": n}
"""
from __future__ import annotations

import contextlib
import contextvars
import threading
from dataclasses import dataclass, field
from typing import Callable, Iterator, Optional

Sink = Callable[[str, Optional[float], Optional[float]], None]


@dataclass
class Tracker:
    sink: Optional[Sink] = None
    llm_calls: int = 0
    llm_tokens: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def usage(self) -> dict:
        with self._lock:
            return {"llm_calls": self.llm_calls, "llm_tokens": self.llm_tokens}


_current: contextvars.ContextVar[Optional[Tracker]] = contextvars.ContextVar("stockpoc_progress", default=None)


@contextlib.contextmanager
def track(sink: Optional[Sink] = None) -> Iterator[Tracker]:
    t = Tracker(sink=sink)
    token = _current.set(t)
    try:
        yield t
    finally:
        _current.reset(token)


def current() -> Optional[Tracker]:
    return _current.get()


def report(message: str, done: Optional[float] = None, total: Optional[float] = None) -> None:
    """Send a progress line to the caller (no-op without an active tracker; never raises)."""
    t = _current.get()
    if t is None or t.sink is None:
        return
    try:
        t.sink(message, done, total)
    except Exception:  # progress must never break the tool
        pass


def add_llm(calls: int = 1, tokens: int = 0) -> None:
    """Count LLM usage for the active tool call (no-op without an active tracker)."""
    t = _current.get()
    if t is None:
        return
    with t._lock:
        t.llm_calls += int(calls)
        t.llm_tokens += int(tokens or 0)

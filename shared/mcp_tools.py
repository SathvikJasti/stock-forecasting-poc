"""Expose plain sync tool functions over MCP (streamable HTTP), with live progress and LLM-usage counting.

    mcp = build_mcp_server("forecaster", [run_forecast_pipeline, forecast_summary])

Each function `f(run_id: str, ...) -> dict` becomes an async MCP tool with the same name, docstring and typed parameters
(so the MCP input schema is the function's own). The wrapper runs `f` in a worker thread inside
`shared.progress.track(...)`; every `progress.report(msg, done, total)` the tool makes (from any thread) is sent to the
caller as an MCP progress notification, and `{"llm_calls", "llm_tokens"}` from `progress.add_llm` is merged into the
returned dict. No LLM is involved: an MCP call costs 0 tokens unless the tool itself calls a model.

Verified against mcp 2.3.0 (infra/checks/check_mcp.py): the return annotation must be `dict[str, Any]` for the result
to arrive as `structured_content`; the Context parameter is found by its type annotation.
"""
from __future__ import annotations

import functools
import inspect
import threading
import typing
from typing import Any, Callable

import anyio
import anyio.from_thread
import anyio.lowlevel
import anyio.to_thread
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import progress
from .logging import get_logger

log = get_logger("mcp")

CTX_PARAM = "ctx"


class _Bridge:
    """progress.Sink that forwards to ctx.report_progress on the server's event loop, from any thread.
    MCP progress needs a number: a message-only report repeats the last (done, total)."""

    def __init__(self, ctx: Context | None, token):
        self.ctx, self.token = ctx, token
        self.done: float = 0.0
        self.total: float | None = None
        self._lock = threading.Lock()

    def __call__(self, message: str, done: float | None, total: float | None) -> None:
        if self.ctx is None:
            return
        with self._lock:
            if done is not None:
                self.done = float(done)
            if total is not None:
                self.total = float(total)
            p, t = self.done, self.total
        try:
            anyio.from_thread.run(self.ctx.report_progress, p, t, message, token=self.token)
        except Exception:  # noqa: BLE001 - a lost progress line must never fail the tool
            pass


def wrap_tool(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Async MCP tool around sync `fn`: same name/doc/params, plus a `ctx: Context` the server injects."""
    sig = inspect.signature(fn, eval_str=True)
    if CTX_PARAM in sig.parameters:
        raise ValueError(f"{fn.__name__}: parameter name '{CTX_PARAM}' is reserved")
    hints = typing.get_type_hints(fn)

    @functools.wraps(fn)
    async def tool(**kwargs: Any) -> dict[str, Any]:
        ctx = kwargs.pop(CTX_PARAM, None)
        bridge = _Bridge(ctx, anyio.lowlevel.current_token())

        def work() -> dict[str, Any]:
            with progress.track(sink=bridge) as t:      # set inside the worker thread: no reliance on context copying
                result = fn(**kwargs)
            if not isinstance(result, dict):
                result = {"result": result}
            return {**result, **t.usage()}

        try:
            return await anyio.to_thread.run_sync(work)
        except Exception as e:  # noqa: BLE001
            # MCP hides an unexpected exception's text from the caller; these services are private (Cloud Run IAM) and
            # the orchestrator records the reason on the run, so pass it on as a deliberate ToolError.
            log.error("tool failed", run_id=kwargs.get("run_id"), fields={"tool": fn.__name__,
                                                                          "error": f"{type(e).__name__}: {e}"[:500]})
            raise ToolError(f"{type(e).__name__}: {str(e)[:500]}") from e

    params = [p for p in sig.parameters.values()]
    params.append(inspect.Parameter(CTX_PARAM, inspect.Parameter.KEYWORD_ONLY, default=None, annotation=Context))
    tool.__signature__ = sig.replace(parameters=params, return_annotation=dict[str, Any])  # type: ignore[attr-defined]
    tool.__annotations__ = {**{k: v for k, v in hints.items() if k != "return"}, CTX_PARAM: Context,
                            "return": dict[str, Any]}
    del tool.__wrapped__          # inspect.signature must use __signature__, not follow back to fn
    return tool


def build_mcp_server(name: str, tools: list[Callable[..., Any]], instructions: str | None = None) -> MCPServer:
    """MCPServer with every function in `tools` registered through wrap_tool."""
    mcp = MCPServer(name=name, instructions=instructions)
    for fn in tools:
        mcp.add_tool(wrap_tool(fn), name=fn.__name__, description=inspect.getdoc(fn) or fn.__name__)
    return mcp

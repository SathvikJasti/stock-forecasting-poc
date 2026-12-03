"""Call an agent service's tool directly over MCP (streamable HTTP): no LLM, the tool's own dict comes back.

Base URL as in a2a_client.agent_url (local ports / Cloud Run / env AGENT_URL_<NAME>) + the agent's
`service.server.mcp_path`. Google ID token only for https URLs (same rule as a2a_client).
Verified against mcp 2.3.0 (infra/checks/check_mcp.py): the MCP transports use httpx2, not httpx.
"""
from __future__ import annotations

import inspect
from typing import Any, Awaitable, Callable, Optional, Union

import anyio
import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from shared import auth
from shared.config import service_cfg, settings

from a2a_client import agent_url

DEFAULT_MCP_PATH = "/mcp"
# on_progress(progress, total, message); may be sync or async
ProgressFn = Callable[[float, Optional[float], Optional[str]], Union[None, Awaitable[None]]]


class ToolError(RuntimeError):
    """The tool raised (MCP result with is_error) or returned no structured result."""


def mcp_url(name: str) -> str:
    path = (service_cfg(name).get("server") or {}).get("mcp_path", DEFAULT_MCP_PATH)
    return agent_url(name) + path


def _text(res) -> str:
    return " ".join(getattr(c, "text", "") or "" for c in (res.content or [])).strip()


async def call_tool(agent: str, tool: str, args: dict[str, Any], on_progress: ProgressFn | None = None,
                    timeout: float | None = None, url: str | None = None) -> dict:
    """Call `tool(**args)` on agent service `agent`; returns the tool's dict (structured_content).
    Progress notifications are passed to on_progress live, while the tool runs."""
    o = settings()["orchestrator"]
    timeout = float(timeout or o["step_timeout_s"])
    url = url or mcp_url(agent)
    if url.startswith("https://"):      # Cloud Run: ID token whose audience is the service's base URL
        from urllib.parse import urlsplit
        u = urlsplit(url)
        headers = {"Authorization": f"Bearer {auth.id_token_for(f'{u.scheme}://{u.netloc}')}"}
    else:
        headers = {}
    connect = float(o.get("mcp_connect_timeout_s", 30))

    async def progress_cb(p: float, total: float | None, message: str | None) -> None:
        if on_progress is None:
            return
        r = on_progress(p, total, message)
        if inspect.isawaitable(r):
            await r

    async with httpx2.AsyncClient(headers=headers, timeout=httpx2.Timeout(connect, read=timeout)) as http:
        async with streamable_http_client(url, http_client=http) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                res = await session.call_tool(tool, args, read_timeout_seconds=timeout, progress_callback=progress_cb)
    if res.is_error:
        raise ToolError(f"{agent}.{tool} failed: {_text(res)[:500]}")
    if not isinstance(res.structured_content, dict):
        raise ToolError(f"{agent}.{tool} returned no structured result: {_text(res)[:200]}")
    return res.structured_content


def call_tool_sync(agent: str, tool: str, args: dict[str, Any], on_progress: ProgressFn | None = None,
                   timeout: float | None = None, url: str | None = None) -> dict:
    """Blocking variant for code outside an event loop (scripts, threads)."""
    return anyio.run(lambda: call_tool(agent, tool, args, on_progress, timeout, url))

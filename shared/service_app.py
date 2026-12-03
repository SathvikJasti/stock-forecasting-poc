"""One Starlette app per agent service: A2A (ADK agent, for reasoning/chat) + MCP (the same tools, called directly by the
orchestrator pipeline, no LLM) + /healthz and /health.

    app = build_service_app(root_agent, [process_files], "data-steward")

Public host/port/protocol (what the A2A card advertises and what MCP accepts as Host): env A2A_HOST / A2A_PORT /
A2A_PROTOCOL, else `service.server.a2a_*` in config/services/<name>.yaml. On Cloud Run deploy.sh sets
A2A_HOST=<service>-<project-number>.<region>.run.app, A2A_PORT=443, A2A_PROTOCOL=https.
MCP path: `service.server.mcp_path` (exactly that path, no trailing slash: /mcp/ would 307 and break behind TLS).
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Any, Callable

from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from .config import service_cfg
from .mcp_tools import build_mcp_server

DEFAULT_MCP_PATH = "/mcp"


def server_settings(service: str) -> dict:
    """{host, port, protocol, mcp_path} from env, falling back to the service's config."""
    srv = service_cfg(service).get("server") or {}
    return {"host": os.environ.get("A2A_HOST", srv.get("a2a_host", "localhost")),
            "port": int(os.environ.get("A2A_PORT", srv.get("a2a_port", 8080))),
            "protocol": os.environ.get("A2A_PROTOCOL", srv.get("a2a_protocol", "http")),
            "mcp_path": srv.get("mcp_path", DEFAULT_MCP_PATH)}


def transport_security(host: str) -> TransportSecuritySettings:
    """DNS-rebinding guard that still accepts the public Cloud Run host (without it Cloud Run requests get 421)."""
    hosts = [host, f"{host}:*", "localhost:*", "127.0.0.1:*"]
    origins = [f"https://{host}", f"http://{host}:*", "http://localhost:*", "http://127.0.0.1:*"]
    return TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=origins)


def _ok(request):
    return PlainTextResponse("ok")


def build_service_app(agent, tools: list[Callable[..., Any]], service: str):
    from google.adk.a2a.utils.agent_to_a2a import to_a2a

    cfg = server_settings(service)
    mcp = build_mcp_server(service, tools, instructions=service_cfg(service).get("description"))
    mcp_app = mcp.streamable_http_app(streamable_http_path=cfg["mcp_path"], stateless_http=True,
                                      transport_security=transport_security(cfg["host"]))

    @asynccontextmanager
    async def lifespan(app):            # to_a2a runs this after its own A2A setup
        async with mcp.session_manager.run():
            yield

    app = to_a2a(agent, host=cfg["host"], port=cfg["port"], protocol=cfg["protocol"], lifespan=lifespan)
    app.routes.extend(mcp_app.routes)   # the single Route(mcp_path, StreamableHTTPASGIApp)
    app.routes.append(Route("/healthz", _ok))
    app.routes.append(Route("/health", _ok))   # Cloud Run's frontend reserves /healthz externally
    app.state.mcp = mcp
    return app

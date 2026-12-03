"""Check 4: MCP (streamable HTTP) at /mcp in the same Starlette app as the ADK A2A agent.

Verified against mcp 2.3.0 + google-adk 2.15.0 (mcp 2.x: FastMCP is now mcp.server.mcpserver.MCPServer).

usage:
  python check_mcp.py                 # start an in-process server (A2A hello agent + MCP) and test it
  python check_mcp.py --stateful      # same, with MCP sessions (default is stateless, for Cloud Run)
  python check_mcp.py --url <base>    # client part only, against a deployed service exposing `count`
                                      # (https => Google ID token from gcloud)
"""
import argparse, socket, sys, threading, time
from typing import Any
from contextlib import asynccontextmanager

import anyio
import anyio.from_thread
import anyio.to_thread
import httpx2  # mcp 2.x transports use httpx2, not httpx
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.transport_security import TransportSecuritySettings

MCP_PATH = "/mcp"
FAKE_CLOUD_RUN_HOST = "stockpoc-check-000000000000.us-central1.run.app"


# ---------------------------------------------------------------- server
def build_app(stateless: bool, public_host: str):
    from google.adk.a2a.utils.agent_to_a2a import to_a2a
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent / "a2a_hello"))
    from main import HelloAgent  # dummy ADK agent, no LLM

    mcp = MCPServer(name="check-mcp")

    @mcp.tool()
    async def count(n: int, delay: float = 0.2, ctx: Context = None) -> dict[str, Any]:
        """Async tool: count to n, reporting progress and a log line per step."""
        for i in range(1, n + 1):
            await anyio.sleep(delay)
            await ctx.report_progress(i, n, f"step {i}/{n}")
            await ctx.info(f"counted {i}")
        return {"counted": n, "ok": True}

    def blocking_count(n: int, delay: float, on_step) -> dict[str, Any]:
        """Plain blocking function, like the services' tools (BigQuery calls etc.)."""
        for i in range(1, n + 1):
            time.sleep(delay)
            on_step(i, n)
        return {"counted": n, "ok": True}

    @mcp.tool()
    async def count_in_thread(n: int, delay: float = 0.2, ctx: Context = None) -> dict[str, Any]:
        """Async wrapper: blocking work in a worker thread, progress bridged back to the loop."""
        def on_step(i, total):
            anyio.from_thread.run(ctx.report_progress, i, total, f"thread step {i}/{total}")
        return await anyio.to_thread.run_sync(blocking_count, n, delay, on_step)

    @mcp.tool()
    def count_sync(n: int, delay: float = 0.2) -> dict[str, Any]:
        """Plain sync tool (no ctx): MCPServer runs it via anyio.to_thread.run_sync."""
        return blocking_count(n, delay, lambda i, t: None)

    # Must be called before mcp.session_manager exists. Route is exactly MCP_PATH (no Mount, so no
    # /mcp -> /mcp/ redirect). Explicit transport_security: the default (host=127.0.0.1) would reject
    # any Host header other than localhost, i.e. every request on Cloud Run (421).
    mcp_app = mcp.streamable_http_app(
        streamable_http_path=MCP_PATH,
        stateless_http=stateless,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[public_host, "localhost:*", "127.0.0.1:*"],
            allowed_origins=[f"https://{public_host}", "http://localhost:*", "http://127.0.0.1:*"],
        ),
    )

    @asynccontextmanager
    async def lifespan(app):  # to_a2a composes this after its own A2A setup
        async with mcp.session_manager.run():
            yield

    agent = HelloAgent(name="hello_agent", description="Replies hello.")
    app = to_a2a(agent, host="localhost", port=0, protocol="http", lifespan=lifespan)
    app.routes.extend(mcp_app.routes)  # the single Route(MCP_PATH, StreamableHTTPASGIApp)
    return app


def start_server(app) -> tuple[str, uvicorn.Server]:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if server.started:
            return f"http://127.0.0.1:{port}", server
        time.sleep(0.1)
    raise RuntimeError("uvicorn did not start")


# ---------------------------------------------------------------- client
async def call_with_progress(base: str, headers: dict, tool: str, n: int):
    progress, logs = [], []

    async def on_progress(p: float, total: float | None, message: str | None) -> None:
        progress.append((p, total, message, time.monotonic()))

    async def on_log(params) -> None:  # mcp.types.LoggingMessageNotificationParams
        logs.append(params.data)

    async with httpx2.AsyncClient(headers=headers, timeout=httpx2.Timeout(30, read=600)) as http:
        async with streamable_http_client(f"{base}{MCP_PATH}", http_client=http) as (read, write):
            async with ClientSession(read, write, logging_callback=on_log) as session:
                init = await session.initialize()
                tools = [t.name for t in (await session.list_tools()).tools]
                t0 = time.monotonic()
                res = await session.call_tool(tool, {"n": n, "delay": 0.2},
                                              read_timeout_seconds=600, progress_callback=on_progress)
                t1 = time.monotonic()
    return init, tools, res, progress, logs, t0, t1


def check(ok: bool, label: str, fails: list) -> None:
    print(f"  [{'ok' if ok else 'FAIL'}] {label}")
    if not ok:
        fails.append(label)


async def client_checks(base: str, headers: dict, local: bool) -> int:
    fails: list = []
    n = 5
    tools_to_test = ["count", "count_in_thread"] if local else ["count"]
    for tool in tools_to_test:
        print(f"-- call_tool {tool}(n={n})")
        init, tools, res, progress, logs, t0, t1 = await call_with_progress(base, headers, tool, n)
        print(f"  protocol={init.protocol_version} tools={tools}")
        print(f"  is_error={res.is_error} structured_content={res.structured_content}")
        print(f"  content[0]={res.content[0].type}: {getattr(res.content[0], 'text', '')!r}")
        print(f"  progress={[(p, t, m) for p, t, m, _ in progress]}")
        print(f"  logs={logs}")
        check(not res.is_error and res.structured_content == {"counted": n, "ok": True},
              "dict result in structured_content", fails)
        check([p for p, *_ in progress] == [float(i) for i in range(1, n + 1)], "progress 1..n in order", fails)
        check(bool(progress) and progress[0][3] < t1 - 0.5, "first progress arrived live (before result)", fails)
        if tool == "count":
            check(logs == [f"counted {i}" for i in range(1, n + 1)], "log notifications received", fails)

    async with httpx2.AsyncClient(headers=headers, timeout=30) as http:
        r = await http.get(f"{base}/.well-known/agent-card.json")
        print(f"-- agent card -> {r.status_code} name={r.json().get('name') if r.status_code == 200 else None}")
        check(r.status_code == 200, "agent card still served", fails)

        if local:
            # Event loop not blocked by a plain sync tool: the agent card answers while it sleeps.
            async def slow_sync():
                async with streamable_http_client(f"{base}{MCP_PATH}", http_client=http) as (rd, wr):
                    async with ClientSession(rd, wr) as s:
                        await s.initialize()
                        return await s.call_tool("count_sync", {"n": 10, "delay": 0.2})  # ~2 s
            lat = []
            async with anyio.create_task_group() as tg:
                box = {}
                async def run_slow():
                    box["res"] = await slow_sync()
                tg.start_soon(run_slow)
                await anyio.sleep(0.6)
                t = time.monotonic()
                await http.get(f"{base}/.well-known/agent-card.json")
                lat.append(time.monotonic() - t)
            print(f"-- count_sync result={box['res'].structured_content}; card latency during it {lat[0]*1000:.0f} ms")
            check(box["res"].structured_content == {"counted": 10, "ok": True} and lat[0] < 0.5,
                  "plain sync tool runs in a thread (loop not blocked)", fails)

            # Host header check: Cloud Run host allowed, unknown host rejected (DNS-rebinding guard).
            body = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
            hdr = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
            r_ok = await http.post(f"{base}{MCP_PATH}", json=body, headers={**hdr, "Host": FAKE_CLOUD_RUN_HOST})
            r_bad = await http.post(f"{base}{MCP_PATH}", json=body, headers={**hdr, "Host": "evil.example"})
            r_slash = await http.post(f"{base}{MCP_PATH}/", json=body, headers=hdr)
            print(f"-- Host {FAKE_CLOUD_RUN_HOST} -> {r_ok.status_code}; evil.example -> {r_bad.status_code}; "
                  f"POST {MCP_PATH}/ -> {r_slash.status_code}")
            check(r_ok.status_code != 421 and r_bad.status_code == 421, "allowed_hosts honoured", fails)

    print("[PASS] MCP over streamable HTTP alongside A2A" if not fails else f"[FAIL] {fails}")
    return 0 if not fails else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", help="base URL of a deployed service (client checks only)")
    ap.add_argument("--stateful", action="store_true", help="MCP sessions instead of stateless_http")
    args = ap.parse_args()
    if args.url:
        base = args.url.rstrip("/")
        headers = {}
        if base.startswith("https://"):
            from _common import identity_token
            headers["Authorization"] = f"Bearer {identity_token(base)}"
        return anyio.run(client_checks, base, headers, False)
    app = build_app(stateless=not args.stateful, public_host=FAKE_CLOUD_RUN_HOST)
    base, server = start_server(app)
    print(f"server at {base} (stateless_http={not args.stateful})")
    try:
        return anyio.run(client_checks, base, {}, True)
    finally:
        server.should_exit = True


if __name__ == "__main__":
    sys.exit(main())

"""MCP pipeline transport + run events: buffer, events endpoint, and an in-process MCP round trip
(shared/service_app.py + shared/mcp_tools.py server, mcp_client.py client) with a dummy tool."""
import asyncio
import socket
import threading
import time
from typing import AsyncGenerator

import pytest

import pipeline
from runs import MemoryRunStore, RunEvents

from test_orchestrator import OK


# ------------------------------------------------------------------ event buffer

class FakePersister:
    def __init__(self):
        self.resets, self.rows = [], []

    def reset(self, run_id):
        self.resets.append(run_id)

    def write(self, rows):
        self.rows.extend(rows)

    def read(self, run_id, after):
        return [r for r in self.rows if r["run_id"] == run_id and r["seq"] > after]


def test_event_buffer_seq_after_flush_and_eviction():
    p = FakePersister()
    ev = RunEvents(p, max_runs=2)
    ev.start("r1", [])
    ev.start("r1", [{"step": "load", "llm_calls": 1, "llm_tokens": 10}])   # pre-registered: no second reset
    assert p.resets == ["r1"]
    for i in range(3):
        ev.add("r1", "load", "progress", message=f"m{i}", pct=i * 10)
    r = ev.read("r1", after=0)
    assert [e["seq"] for e in r["events"]] == [1, 2] and r["status"] == "running"
    assert r["llm_calls"] == 1 and r["llm_tokens"] == 10 and isinstance(r["events"][0]["ts"], str)
    ev.flush("r1")
    ev.add("r1", "load", "done")
    ev.flush("r1")
    assert [x["seq"] for x in p.rows] == [0, 1, 2, 3] and p.rows[0]["run_id"] == "r1"
    ev.snapshot("r1", status="completed")
    ev.start("r2", [])
    ev.start("r3", [])                      # over max_runs: oldest finished run (r1) evicted
    assert ev.read("r1") is None and ev.read("r2") is not None and ev.read("r3") is not None
    ev.start("r2", [])                      # still running and no events: kept, no reset
    assert p.resets == ["r1", "r2", "r3"]


# ------------------------------------------------------------------ pipeline over the MCP path (fake call_tool)

def _mcp_pipeline(replies):
    store, calls = MemoryRunStore(), []
    events = RunEvents(FakePersister())
    clock = iter(range(0, 1000, 2)).__next__

    async def call_tool(agent, tool, args, on_progress):
        calls.append((agent, tool, args))
        on_progress(1, 2, f"{tool} half")
        on_progress(2, 2, f"{tool} done")
        r = replies[agent]
        if isinstance(r, Exception):
            raise r
        return r

    store.create("r1", ["gs://b/raw/r1/a.xlsx"])
    p = pipeline.Pipeline(store, None, lambda run_id: f"gs://b/output/{run_id}/summary.xlsx",
                          clock=lambda: float(clock()), call_tool=call_tool, events=events)
    return p, store, events, calls


def test_mcp_pipeline_calls_tools_records_events_and_llm_usage():
    replies = {**OK, "data-steward": {**OK["data-steward"], "llm_calls": 2, "llm_tokens": 900}}
    p, store, events, calls = _mcp_pipeline(replies)
    r = asyncio.run(p.run("r1", ["gs://b/raw/r1/a.xlsx"]))
    assert [c[1] for c in calls] == ["process_files", "run_forecast_pipeline", "compute_plan", "compute_transport"]
    assert calls[0][2] == {"run_id": "r1", "sources": ["gs://b/raw/r1/a.xlsx"]} and calls[1][2] == {"run_id": "r1"}
    assert r["status"] == "completed" and all(s["seconds"] == 2.0 for s in r["steps"])
    assert r["steps"][0]["llm_calls"] == 2 and r["steps"][0]["llm_tokens"] == 900 and r["steps"][1]["llm_calls"] == 0
    e = events.read("r1")
    assert e["status"] == "completed" and e["llm_calls"] == 2 and e["llm_tokens"] == 900
    step_keys = {s["step"] for s in e["steps"]}
    assert all(x["step"] in step_keys for x in e["events"])          # UI attaches events to steps by this key
    load = [x for x in e["events"] if x["step"] == "load"]
    assert [x["status"] for x in load] == ["running", "progress", "progress", "done"]
    assert load[1]["pct"] == 50.0 and load[1]["sub_step"] == "process_files half" and load[-1]["seconds"] == 2.0
    assert [x["seq"] for x in e["events"]] == list(range(len(e["events"])))
    assert len(events.persister.rows) == len(e["events"])           # flushed at step ends / run end


def test_mcp_pipeline_failure_event_and_status():
    p, store, events, calls = _mcp_pipeline({**OK, "stock-planner": RuntimeError("boom")})
    r = asyncio.run(p.run("r1", []))
    assert r["status"] == "failed" and len(calls) == 3
    e = events.read("r1")
    assert e["status"] == "failed" and e["events"][-1]["status"] == "failed" and "boom" in e["events"][-1]["message"]
    assert e["events"][-1]["step"] == "plan"


# ------------------------------------------------------------------ events endpoint

def test_events_endpoint(monkeypatch):
    from fastapi.testclient import TestClient
    import api
    import service
    store, persister = MemoryRunStore(), FakePersister()
    events = RunEvents(persister)
    monkeypatch.setattr(service, "_store", store)
    monkeypatch.setattr(service, "_events", events)
    p = pipeline.Pipeline(store, None, lambda rid: "gs://b/o.xlsx", call_tool=_mcp_pipeline(OK)[0].call_tool,
                          events=events)
    store.create("r1", [])
    asyncio.run(p.run("r1", []))
    c = TestClient(api.app)
    r = c.get("/runs/r1/events").json()
    assert set(r) == {"run_id", "status", "events", "steps", "llm_calls", "llm_tokens"} and r["status"] == "completed"
    assert set(r["events"][0]) == {"seq", "ts", "step", "sub_step", "status", "message", "pct", "seconds", "llm_calls",
                                   "llm_tokens"}
    n = len(r["events"])
    tail = c.get("/runs/r1/events", params={"after": n - 3}).json()["events"]
    assert [x["seq"] for x in tail] == [n - 2, n - 1]
    assert r["steps"] == c.get("/runs/r1").json()["steps"]
    miss = c.get("/runs/nope/events")
    assert miss.status_code == 404 and "nope" in miss.json()["detail"] and "not found" in miss.json()["detail"]
    # not in memory (other instance / restart): run store + persisted events
    events._runs.clear()
    r2 = c.get("/runs/r1/events", params={"after": 1}).json()
    assert r2["status"] == "completed" and [x["seq"] for x in r2["events"]] == list(range(2, n))


def test_pipeline_transport_setting(monkeypatch):
    import service
    monkeypatch.delenv("PIPELINE_TRANSPORT", raising=False)
    assert service.pipeline_transport() == "mcp"
    monkeypatch.setenv("PIPELINE_TRANSPORT", "a2a")
    assert service.pipeline_transport() == "a2a" and service.make_pipeline(MemoryRunStore()).call_tool is None
    monkeypatch.setenv("PIPELINE_TRANSPORT", "smoke")
    with pytest.raises(ValueError):
        service.pipeline_transport()


# ------------------------------------------------------------------ real MCP round trip, in process

def dummy_count(run_id: str, n: int, sources: list[str] | None = None, delay: float = 0.05) -> dict:
    """Dummy tool: count to n with progress, count fake LLM usage."""
    from shared import progress
    for i in range(1, n + 1):
        time.sleep(delay)
        progress.report(f"step {i}/{n}", i, n)
    progress.report("no numbers")                            # message-only report
    t = threading.Thread(target=lambda: progress.report("from a helper thread"))   # no tracker there: no-op
    t.start(); t.join()
    progress.add_llm(calls=1, tokens=42)
    return {"run_id": run_id, "status": "ok", "counted": n, "sources": sources or []}


def dummy_fail(run_id: str) -> dict:
    """Dummy tool that raises."""
    raise ValueError("bad input")


@pytest.fixture(scope="module")
def mcp_base():
    import uvicorn
    from google.adk.agents import BaseAgent
    from google.adk.events import Event
    from shared.service_app import build_service_app

    class Quiet(BaseAgent):
        async def _run_async_impl(self, ctx) -> AsyncGenerator[Event, None]:
            yield Event(author=self.name)

    app = build_service_app(Quiet(name="quiet", description="test"), [dummy_count, dummy_fail], "transport")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.1)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True


def test_mcp_round_trip_progress_usage_and_schema(mcp_base):
    import httpx
    import mcp_client
    seen = []

    async def go():
        async def on_progress(p, total, msg):
            seen.append((p, total, msg, time.monotonic()))
        res = await mcp_client.call_tool("transport", "dummy_count", {"run_id": "r1", "n": 4, "sources": ["a", "b"]},
                                         on_progress, timeout=30, url=mcp_base + "/mcp")
        return res, time.monotonic()

    res, t_end = asyncio.run(go())
    assert res == {"run_id": "r1", "status": "ok", "counted": 4, "sources": ["a", "b"], "llm_calls": 1, "llm_tokens": 42}
    assert [(p, t, m) for p, t, m, _ in seen] == [(1.0, 4.0, "step 1/4"), (2.0, 4.0, "step 2/4"), (3.0, 4.0, "step 3/4"),
                                                   (4.0, 4.0, "step 4/4"), (4.0, 4.0, "no numbers")]
    assert seen[0][3] < t_end                                  # live, before the result
    # sync wrapper + typed input schema from the plain function
    assert mcp_client.call_tool_sync("transport", "dummy_count", {"run_id": "r2", "n": 1}, url=mcp_base + "/mcp",
                                     timeout=30)["counted"] == 1
    with pytest.raises(mcp_client.ToolError, match="bad input"):
        mcp_client.call_tool_sync("transport", "dummy_fail", {"run_id": "r"}, url=mcp_base + "/mcp", timeout=30)
    with pytest.raises(mcp_client.ToolError):                  # n must be an int
        mcp_client.call_tool_sync("transport", "dummy_count", {"run_id": "r", "n": "x"}, url=mcp_base + "/mcp", timeout=30)
    assert httpx.get(mcp_base + "/healthz").text == "ok" and httpx.get(mcp_base + "/health").status_code == 200
    assert httpx.get(mcp_base + "/.well-known/agent-card.json").status_code == 200


def test_wrapped_tool_schema_matches_function():
    from shared.mcp_tools import build_mcp_server

    async def go():
        return {t.name: t for t in await build_mcp_server("x", [dummy_count]).list_tools()}
    tools = asyncio.run(go())
    schema = tools["dummy_count"].input_schema if hasattr(tools["dummy_count"], "input_schema") else tools["dummy_count"].inputSchema
    assert set(schema["properties"]) == {"run_id", "n", "sources", "delay"} and set(schema["required"]) == {"run_id", "n"}
    assert schema["properties"]["n"]["type"] == "integer"
    assert "count to n" in tools["dummy_count"].description


def test_mcp_url_uses_agent_url_and_config_path(monkeypatch):
    import mcp_client
    monkeypatch.delenv("AGENTS_MODE", raising=False)
    assert mcp_client.mcp_url("forecaster") == "http://localhost:8102/mcp"
    monkeypatch.setenv("AGENTS_MODE", "cloud_run")
    assert mcp_client.mcp_url("transport") == "https://stockpoc-transport-246427074276.us-central1.run.app/mcp"

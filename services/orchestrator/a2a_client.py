"""Call an agent service over A2A (ADK RemoteA2aAgent) and return the JSON object it replies with."""
import json
import os
import re
import uuid

import httpx
from google.adk.agents.remote_a2a_agent import RemoteA2aAgent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from shared import auth
from shared.config import settings

CARD_PATH = "/.well-known/agent-card.json"


def agent_url(name: str) -> str:
    """Base URL of an agent service. Env AGENT_URL_<NAME> wins, then AGENTS_MODE / settings."""
    env = os.environ.get("AGENT_URL_" + name.upper().replace("-", "_"))
    if env:
        return env.rstrip("/")
    s = settings()
    mode = os.environ.get("AGENTS_MODE", s["orchestrator"]["agents_mode"])
    if mode == "local":
        return f"http://localhost:{s['orchestrator']['local_ports'][name]}"
    return f"https://stockpoc-{name}-{s['project_number']}.{s['region']}.run.app"


def extract_json(text: str) -> dict:
    """The agent is told to reply with only JSON; tolerate code fences or stray words around it."""
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        a, b = t.find("{"), t.rfind("}")
        if a >= 0 and b > a:
            return json.loads(t[a:b + 1])
        raise ValueError(f"agent reply is not JSON: {text[:200]!r}")


async def call_agent(name: str, message: str, timeout: float | None = None) -> dict:
    """Send `message` to agent service `name`; returns its JSON reply. Uses a Google ID token for https URLs."""
    base = agent_url(name)
    timeout = timeout or settings()["orchestrator"]["step_timeout_s"]
    headers = {"Authorization": f"Bearer {auth.id_token_for(base)}"} if base.startswith("https://") else {}
    async with httpx.AsyncClient(headers=headers, timeout=timeout) as http:
        remote = RemoteA2aAgent(name=name.replace("-", "_") + "_remote", agent_card=base + CARD_PATH, httpx_client=http,
                                timeout=timeout)
        svc = InMemorySessionService()
        runner = Runner(agent=remote, app_name="orchestrator", session_service=svc)
        sid = uuid.uuid4().hex
        await svc.create_session(app_name="orchestrator", user_id="orchestrator", session_id=sid)
        last = ""
        async for ev in runner.run_async(user_id="orchestrator", session_id=sid,
                                         new_message=types.Content(role="user", parts=[types.Part(text=message)])):
            if ev.content and ev.content.parts:
                t = "".join(p.text or "" for p in ev.content.parts if p.text and not getattr(p, "thought", False))
                if t.strip():
                    last = t              # replies can arrive twice (partial + final): keep the last
        if not last:
            raise RuntimeError(f"{name} returned no reply")
        return extract_json(last)

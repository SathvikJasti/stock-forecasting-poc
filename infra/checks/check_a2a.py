"""Check 3: call the hello A2A service from a local RemoteA2aAgent, with a Google ID token.

usage: python check_a2a.py [SERVICE_URL]   (default http://localhost:8080, no auth header)
"""
import asyncio, sys
import httpx
from google.adk.agents.remote_a2a_agent import RemoteA2aAgent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from _common import identity_token

url = (sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8080").rstrip("/")
headers = {}
if url.startswith("https://"):
    headers["Authorization"] = f"Bearer {identity_token(url)}"
card_url = f"{url}/.well-known/agent-card.json"


async def main() -> int:
    async with httpx.AsyncClient(headers=headers, timeout=60) as http:
        r = await http.get(card_url)
        print(f"agent card GET {card_url} -> {r.status_code}")
        r.raise_for_status()
        print("card interfaces:", r.json().get("supportedInterfaces"))
        remote = RemoteA2aAgent(name="hello_remote", agent_card=card_url, httpx_client=http)
        svc = InMemorySessionService()
        runner = Runner(agent=remote, app_name="a2a_check", session_service=svc)
        await svc.create_session(app_name="a2a_check", user_id="u", session_id="s")
        out = []
        async for ev in runner.run_async(
            user_id="u", session_id="s",
            new_message=types.Content(role="user", parts=[types.Part(text="ping")]),
        ):
            if ev.content and ev.content.parts:
                out += [p.text for p in ev.content.parts if p.text]
        print("reply:", out)
        if any("hello from A2A" in t for t in out):
            print("[PASS] A2A round trip")
            return 0
        print("[FAIL] no expected reply")
        return 1


sys.exit(asyncio.run(main()))

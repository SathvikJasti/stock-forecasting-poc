"""Hello agent exposed over A2A (no LLM: plumbing check only)."""
import os
from typing import AsyncGenerator
from google.adk.agents import BaseAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event
from google.adk.a2a.utils.agent_to_a2a import to_a2a
from google.genai import types
from starlette.responses import PlainTextResponse
from starlette.routing import Route


class HelloAgent(BaseAgent):
    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        text = ""
        if ctx.user_content and ctx.user_content.parts:
            text = " ".join(p.text or "" for p in ctx.user_content.parts)
        yield Event(
            author=self.name,
            content=types.Content(role="model", parts=[types.Part(text=f"hello from A2A; you said: {text}")]),
        )


agent = HelloAgent(name="hello_agent", description="Replies hello and echoes the input.")

# Public URL advertised in the agent card (Cloud Run: https on 443). Local: http://localhost:8080
host = os.environ.get("A2A_HOST", "localhost")
port = int(os.environ.get("A2A_PORT", "8080"))
protocol = os.environ.get("A2A_PROTOCOL", "http")
app = to_a2a(agent, host=host, port=port, protocol=protocol)
app.routes.append(Route("/healthz", lambda r: PlainTextResponse("ok")))

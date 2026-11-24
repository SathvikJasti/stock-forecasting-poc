"""Serve the Data Steward over A2A. Cloud Run: set A2A_HOST=<service>-<project-number>.<region>.run.app,
A2A_PORT=443, A2A_PROTOCOL=https so the agent card advertises the public URL."""
import os

from google.adk.a2a.utils.agent_to_a2a import to_a2a
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from agent import root_agent

app = to_a2a(
    root_agent,
    host=os.environ.get("A2A_HOST", "localhost"),
    port=int(os.environ.get("A2A_PORT", "8080")),
    protocol=os.environ.get("A2A_PROTOCOL", "http"),
)
app.routes.append(Route("/healthz", lambda request: PlainTextResponse("ok")))

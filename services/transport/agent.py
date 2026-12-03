"""Transport agent (ADK). The LLM only calls compute_transport and relays its JSON; all maths is in shipping.py.
Costs are national-average benchmarks, not carrier quotes."""
import os

from google.adk.agents import LlmAgent

from shared.adk_model import make_model
from shared.config import prompt, service_cfg, settings
from tools import compute_transport

_s = settings()
os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "true")
os.environ.setdefault("GOOGLE_CLOUD_PROJECT", _s["project"])
os.environ.setdefault("GOOGLE_CLOUD_LOCATION", _s["model_location"])

_svc = service_cfg("transport")

root_agent = LlmAgent(
    name="transport",
    model=make_model(service="transport"),
    description=_svc["description"],
    instruction=prompt("transport"),
    tools=[compute_transport],
)

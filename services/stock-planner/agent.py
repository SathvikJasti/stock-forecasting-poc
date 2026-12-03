"""Stock Planner agent (ADK). The LLM only calls compute_plan and relays its JSON; all maths is in policy.py."""
import os

from google.adk.agents import LlmAgent

from shared.adk_model import make_model
from shared.config import prompt, service_cfg, settings
from tools import compute_plan

_s = settings()
os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "true")
os.environ.setdefault("GOOGLE_CLOUD_PROJECT", _s["project"])
os.environ.setdefault("GOOGLE_CLOUD_LOCATION", _s["model_location"])

_svc = service_cfg("stock-planner")

root_agent = LlmAgent(
    name="stock_planner",
    model=make_model(service="stock-planner"),
    description=_svc["description"],
    instruction=prompt("stock-planner"),
    tools=[compute_plan],
)

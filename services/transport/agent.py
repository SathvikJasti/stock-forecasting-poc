"""Transport agent (ADK). The LLM only calls compute_transport and relays its JSON; all maths is in shipping.py.
Costs are national-average benchmarks, not carrier quotes."""
import os

from google.adk.agents import LlmAgent

from shared.adk_model import make_model
from shared.config import settings
from tools import compute_transport

_s = settings()
os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "true")
os.environ.setdefault("GOOGLE_CLOUD_PROJECT", _s["project"])
os.environ.setdefault("GOOGLE_CLOUD_LOCATION", _s["model_location"])

INSTRUCTION = """You are the Transport advisor for a stock forecasting pipeline.
You receive a run_id whose stock plan is already in BigQuery.
Call compute_transport exactly once with that run_id.
Then reply with ONLY the JSON object the tool returned: no extra text, and never change or compute any numbers.
If asked, remind the user that costs are benchmark national freight averages, not quotes."""

root_agent = LlmAgent(
    name="transport",
    model=make_model("MODEL_FLASH"),
    description="For every drug that needs reordering, compares standard (truck) and express (air) shipping on days and "
                "benchmark cost and recommends one. Returns a short JSON summary.",
    instruction=INSTRUCTION,
    tools=[compute_transport],
)

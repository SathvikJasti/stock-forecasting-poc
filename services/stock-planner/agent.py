"""Stock Planner agent (ADK). The LLM only calls compute_plan and relays its JSON; all maths is in policy.py."""
import os

from google.adk.agents import LlmAgent

from shared.adk_model import make_model
from shared.config import settings
from tools import compute_plan

_s = settings()
os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "true")
os.environ.setdefault("GOOGLE_CLOUD_PROJECT", _s["project"])
os.environ.setdefault("GOOGLE_CLOUD_LOCATION", _s["model_location"])

INSTRUCTION = """You are the Stock Planner for a stock forecasting pipeline.
You receive a run_id whose forecast and stock data are already in BigQuery.
Call compute_plan exactly once with that run_id.
Then reply with ONLY the JSON object the tool returned: no extra text, and never change or compute any numbers."""

root_agent = LlmAgent(
    name="stock_planner",
    model=make_model("MODEL_FLASH"),
    description="Computes safety stock, reorder point, order quantity and stockout date for each drug and state from the "
                "forecast and current (simulated) stock, and returns a short JSON summary.",
    instruction=INSTRUCTION,
    tools=[compute_plan],
)

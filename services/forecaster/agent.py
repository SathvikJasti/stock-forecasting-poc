"""Forecaster agent (ADK). The LLM only calls the pipeline tool and relays its JSON; every number is produced by
BigQuery AI.FORECAST and SQL in tools.py."""
import os

from google.adk.agents import LlmAgent

from shared.adk_model import make_model
from shared.config import settings
from tools import run_forecast_pipeline

_s = settings()
os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "true")
os.environ.setdefault("GOOGLE_CLOUD_PROJECT", _s["project"])
os.environ.setdefault("GOOGLE_CLOUD_LOCATION", _s["model_location"])

INSTRUCTION = """You are the Forecaster for a stock forecasting pipeline.
You receive a run_id whose demand data is already loaded in BigQuery.
Call run_forecast_pipeline exactly once with that run_id.
Then reply with ONLY the JSON object the tool returned: no extra text, and never change or compute any numbers."""

root_agent = LlmAgent(
    name="forecaster",
    model=make_model("MODEL_FLASH"),
    description="Forecasts the next 4 quarters of demand per drug and state (P10/P50/P90) with BigQuery AI.FORECAST "
                "(TimesFM), runs a 4-quarter hold-out backtest (WAPE) and returns a short JSON summary.",
    instruction=INSTRUCTION,
    tools=[run_forecast_pipeline],
)

"""Forecaster agent (ADK). The LLM only calls the pipeline tool and relays its JSON; every number is produced by
BigQuery AI.FORECAST and SQL in tools.py."""
import os

from google.adk.agents import LlmAgent

from shared.adk_model import make_model
from shared.config import prompt, service_cfg, settings
from tools import run_forecast_pipeline

_s = settings()
os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "true")
os.environ.setdefault("GOOGLE_CLOUD_PROJECT", _s["project"])
os.environ.setdefault("GOOGLE_CLOUD_LOCATION", _s["model_location"])

_svc = service_cfg("forecaster")

root_agent = LlmAgent(
    name="forecaster",
    model=make_model(service="forecaster"),
    description=_svc["description"],
    instruction=prompt("forecaster"),
    tools=[run_forecast_pipeline],
)

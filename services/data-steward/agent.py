"""Data Steward agent (ADK). The LLM only decides to call the tool and relays its JSON; the heavy lifting
(layout reuse, LLM header mapping proposal, parsing, validation, loading) is plain Python in tools.py."""
import os

from google.adk.agents import LlmAgent

from shared.adk_model import make_model
from shared.config import settings
from tools import process_files

_s = settings()
# ADK's Gemini client reads these (Vertex AI, global location for the Gemini 3.x models).
os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "true")
os.environ.setdefault("GOOGLE_CLOUD_PROJECT", _s["project"])
os.environ.setdefault("GOOGLE_CLOUD_LOCATION", _s["model_location"])

INSTRUCTION = """You are the Data Steward for a stock forecasting pipeline.
You receive a run_id and one or more Cloud Storage URIs of uploaded Excel files (demand or stock data).
Call the process_files tool exactly once with the run_id and all URIs.
Then reply with ONLY the JSON object the tool returned: no extra text, and never change or compute any numbers."""

root_agent = LlmAgent(
    name="data_steward",
    model=make_model("MODEL_FLASH"),
    description="Reads uploaded Excel files, maps their headers to the demand/stock schema, validates the rows and loads "
                "them into BigQuery for a run_id. Returns a short JSON summary per file.",
    instruction=INSTRUCTION,
    tools=[process_files],
)

"""Data Steward agent (ADK). The LLM only decides to call the tool and relays its JSON; the heavy lifting
(layout reuse, LLM header mapping proposal, parsing, validation, loading) is plain Python in tools.py."""
import os

from google.adk.agents import LlmAgent

from shared.adk_model import make_model
from shared.config import prompt, service_cfg, settings
from tools import assemble_run, ingest_file, process_files

_s = settings()
# ADK's Gemini client reads these (Vertex AI, global location for the Gemini 3.x models).
os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "true")
os.environ.setdefault("GOOGLE_CLOUD_PROJECT", _s["project"])
os.environ.setdefault("GOOGLE_CLOUD_LOCATION", _s["model_location"])

_svc = service_cfg("data-steward")

root_agent = LlmAgent(
    name="data_steward",
    model=make_model(service="data-steward"),
    description=_svc["description"],
    instruction=prompt("data-steward"),
    tools=[process_files, ingest_file, assemble_run],
)

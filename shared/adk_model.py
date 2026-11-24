"""ADK Gemini model on Vertex AI in the configured location. Uses ADC (Cloud Run); on a workstation without ADC it
falls back to the gcloud CLI login so the agents can be run and tested locally."""
import google.auth
import google.auth.exceptions
from google.adk.models import Gemini
from google.genai import types

from . import auth
from .config import settings


def make_model(model_key: str = "MODEL_FLASH") -> Gemini:
    s = settings()
    kw = {"vertexai": True, "project": s["project"], "location": s["model_location"]}
    try:
        google.auth.default()
    except google.auth.exceptions.DefaultCredentialsError:
        kw["credentials"] = auth.credentials()
    # Vertex returns 429 RESOURCE_EXHAUSTED under bursts; retry with exponential backoff instead of failing the step.
    retry = types.HttpRetryOptions(attempts=6, initial_delay=2.0, max_delay=40.0, exp_base=2.0,
                                   http_status_codes=[429, 500, 503, 504])
    return Gemini(model=s["models"][model_key], client_kwargs=kw, retry_options=retry)

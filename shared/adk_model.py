"""ADK Gemini model on Vertex AI in the configured location. Uses ADC (Cloud Run); on a workstation without ADC it
falls back to the gcloud CLI login so the agents can be run and tested locally."""
import google.auth
import google.auth.exceptions
from google.adk.models import Gemini
from google.genai import types

from . import auth
from .config import retry_cfg, service_cfg, settings


def make_model(model_key: str | None = None, service: str | None = None) -> Gemini:
    """Gemini for `service` (default $SERVICE_NAME): model key from its config (`service.model`) unless `model_key` is given."""
    s = settings()
    model_key = model_key or service_cfg(service)["model"]
    kw = {"vertexai": True, "project": s["project"], "location": s["model_location"]}
    try:
        google.auth.default()
    except google.auth.exceptions.DefaultCredentialsError:
        kw["credentials"] = auth.credentials()
    # Vertex returns 429 RESOURCE_EXHAUSTED under bursts; retry with exponential backoff instead of failing the step.
    r = retry_cfg("gemini", service)
    retry = types.HttpRetryOptions(attempts=r["attempts"], initial_delay=r["initial_delay"], max_delay=r["max_delay"],
                                   exp_base=r["exp_base"], http_status_codes=r["http_status_codes"])
    return Gemini(model=s["models"][model_key], client_kwargs=kw, retry_options=retry)

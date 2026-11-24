"""Orchestrator entrypoint: `uvicorn main:app`. REST API (api.py); the root LLM agent powers POST /chat."""
from api import app  # noqa: F401

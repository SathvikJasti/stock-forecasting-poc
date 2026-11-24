"""Thin client for the orchestrator REST API and for uploading raw files to Cloud Storage. No business logic."""
import os

import httpx

from shared import gcs
from shared.config import settings
from util import safe_filename


def orchestrator_url() -> str:
    return os.environ.get("ORCHESTRATOR_URL", "http://localhost:8100").rstrip("/")


def _headers(base: str) -> dict:
    """Cloud Run IAM: call the orchestrator with this service's Google ID token (https only; local http needs none)."""
    if base.startswith("https://"):
        from shared import auth
        return {"Authorization": f"Bearer {auth.id_token_for(base)}"}
    return {}


class OrchestratorClient:
    def __init__(self, base_url: str | None = None, transport: httpx.BaseTransport | None = None):
        self.base = (base_url or orchestrator_url()).rstrip("/")
        self.http = httpx.Client(base_url=self.base, timeout=300, transport=transport)

    def _req(self, method: str, path: str, **kw) -> httpx.Response:
        r = self.http.request(method, path, headers=_headers(self.base), **kw)
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail", r.text)
            except ValueError:
                detail = r.text
            raise RuntimeError(f"{r.status_code}: {detail}")
        return r

    def create_run(self, run_id: str) -> dict:
        return self._req("POST", "/runs", json={"run_id": run_id}).json()

    def get_run(self, run_id: str) -> dict:
        return self._req("GET", f"/runs/{run_id}").json()

    def summary_bytes(self, run_id: str) -> bytes:
        return self._req("GET", f"/runs/{run_id}/summary/download").content

    def chat(self, run_id: str, message: str, session_id: str | None = None) -> dict:
        return self._req("POST", "/chat", json={"run_id": run_id, "message": message, "session_id": session_id}).json()


def upload_raw(run_id: str, files: list[tuple[str, bytes]]) -> list[str]:
    """Write the uploaded .xlsx files to gs://<bucket>/raw/<run_id>/ and return their URIs."""
    bucket = settings()["bucket"]
    uris = []
    for name, data in files:
        uri = f"gs://{bucket}/raw/{run_id}/{safe_filename(name)}"
        gcs.write_bytes(uri, data, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        uris.append(uri)
    return uris

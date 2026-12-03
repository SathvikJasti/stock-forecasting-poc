"""Thin client for the orchestrator REST API and for uploading raw files to Cloud Storage. No business logic."""
import os

import httpx

from shared import gcs
from shared.config import settings
import util
from util import safe_filename


def orchestrator_url() -> str:
    return os.environ.get("ORCHESTRATOR_URL", "http://localhost:8100").rstrip("/")


def _headers(base: str) -> dict:
    """Cloud Run IAM: call the orchestrator with this service's Google ID token (https only; local http needs none)."""
    if base.startswith("https://"):
        from shared import auth
        return {"Authorization": f"Bearer {auth.id_token_for(base)}"}
    return {}


class ApiError(RuntimeError):
    """HTTP error from the orchestrator; `status` lets the UI show a friendly message for 404 / 409."""
    def __init__(self, status: int, detail):
        super().__init__(f"{status}: {detail}")
        self.status, self.detail = status, detail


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
            raise ApiError(r.status_code, detail)
        return r

    # ---- workspaces (v2 contract)
    def list_workspaces(self) -> list[dict]:
        return self._req("GET", "/workspaces").json()

    def create_workspace(self, title: str | None = None) -> dict:
        return self._req("POST", "/workspaces", json={"title": title} if title else {}).json()

    def get_workspace(self, workspace_id: str) -> dict:
        return self._req("GET", f"/workspaces/{workspace_id}").json()

    def rename_workspace(self, workspace_id: str, title: str) -> dict:
        return self._req("PATCH", f"/workspaces/{workspace_id}", json={"title": title}).json()

    def delete_workspace(self, workspace_id: str) -> None:
        self._req("DELETE", f"/workspaces/{workspace_id}")

    def add_files(self, workspace_id: str, gcs_uris: list[str]) -> dict:
        return self._req("POST", f"/workspaces/{workspace_id}/files", json={"gcs_uris": gcs_uris}).json()

    def remove_file(self, workspace_id: str, file_id: str) -> None:
        self._req("DELETE", f"/workspaces/{workspace_id}/files/{file_id}")

    def get_version(self, workspace_id: str, version: int) -> dict:
        return self._req("GET", f"/workspaces/{workspace_id}/versions/{version}").json()

    def version_summary_bytes(self, workspace_id: str, version: int) -> bytes:
        return self._req("GET", f"/workspaces/{workspace_id}/versions/{version}/summary/download").content

    def workspace_chat(self, workspace_id: str) -> list[dict]:
        r = self._req("GET", f"/workspaces/{workspace_id}/chat").json()
        return r.get("messages", []) if isinstance(r, dict) else r

    def workspace_ask(self, workspace_id: str, message: str, context: dict | None = None, version: int | None = None) -> dict:
        body = {"workspace_id": workspace_id, "message": message}
        if version is not None:
            body["version"] = int(version)
        if context:
            body["context"] = context
        return self._req("POST", "/chat", json=body).json()

    # ---- dashboard (Phase 3 contract)
    def dashboard(self, workspace_id: str, version: int | None = None) -> dict:
        params = {"version": version} if version is not None else None
        return self._req("GET", f"/workspaces/{workspace_id}/dashboard", params=params).json()

    def series(self, workspace_id: str, state: str, drug: str, version: int | None = None) -> dict:
        params = {"state": state, "drug": drug}
        if version is not None:
            params["version"] = version
        return self._req("GET", f"/workspaces/{workspace_id}/dashboard/series", params=params).json()

    def whatif(self, workspace_id: str, version: int | None, params: dict) -> dict:
        body = {k: v for k, v in params.items() if v is not None}
        if version is not None:
            body["version"] = version
        return self._req("POST", f"/workspaces/{workspace_id}/whatif", json=body).json()

    def create_run(self, run_id: str) -> dict:
        return self._req("POST", "/runs", json={"run_id": run_id}).json()

    def get_run(self, run_id: str) -> dict:
        return self._req("GET", f"/runs/{run_id}").json()

    def run_events(self, run_id: str, after: int = -1) -> dict | None:
        """New progress events since `after` plus step list and LLM counters; None if the orchestrator has no
        /events endpoint (older version), so the caller can fall back to get_run."""
        r = self.http.request("GET", f"/runs/{run_id}/events", params={"after": after}, headers=_headers(self.base))
        if r.status_code == 404:
            try:
                missing_run = "not found" in str(r.json().get("detail", "")).lower() and run_id in str(r.json().get("detail", ""))
            except ValueError:
                missing_run = False
            if not missing_run:
                return None
        if r.status_code >= 400:
            raise RuntimeError(f"{r.status_code}: {r.text}")
        return r.json()

    def summary_bytes(self, run_id: str) -> bytes:
        return self._req("GET", f"/runs/{run_id}/summary/download").content

    def chat(self, run_id: str, message: str, session_id: str | None = None, context: dict | None = None) -> dict:
        body = {"run_id": run_id, "message": message, "session_id": session_id}
        if context:
            body["context"] = context
        return self._req("POST", "/chat", json=body).json()


def upload_raw(run_id: str, files: list[tuple[str, bytes]]) -> list[str]:
    """Write the uploaded files to gs://<bucket>/raw/<run_id>/ and return their URIs."""
    bucket = settings()["bucket"]
    uris = []
    for name, data in files:
        uri = f"gs://{bucket}/raw/{run_id}/{safe_filename(name)}"
        gcs.write_bytes(uri, data, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        uris.append(uri)
    return uris


def allowed_extensions() -> tuple[str, ...]:
    """Uploader types: the shared `accepted_formats` in config/base.yaml (a ui.allowed_extensions override still wins)."""
    return tuple((settings().get("ui") or {}).get("allowed_extensions") or settings().get("accepted_formats") or [".xlsx"])


def upload_workspace_files(workspace_id: str, files: list[tuple[str, bytes]]) -> list[str]:
    """Write files to gs://<bucket>/<raw/<workspace_id>/<file_id>__<safe_name>> and return their URIs (content-addressed,
    so re-uploading the same bytes under the same name overwrites the same object)."""
    bucket = settings()["bucket"]
    allowed = allowed_extensions()
    uris = []
    for name, data in files:
        uri = f"gs://{bucket}/{util.raw_object_name(workspace_id, data, name, allowed)}"
        gcs.write_bytes(uri, data, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        uris.append(uri)
    return uris

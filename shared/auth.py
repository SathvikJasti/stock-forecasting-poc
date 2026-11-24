"""Credentials and Google ID tokens.

On Cloud Run: metadata server (ADC). Locally without ADC: falls back to the gcloud CLI login.
"""
import shutil
import subprocess
import threading
import time

import google.auth
import google.auth.exceptions
import google.auth.transport.requests
import google.oauth2.credentials
from google.oauth2 import id_token


def _gcloud(*a: str) -> str:
    exe = shutil.which("gcloud") or shutil.which("gcloud.cmd")
    return subprocess.check_output([exe, *a], text=True).strip()


_cache: dict = {}
_lock = threading.Lock()
_GCLOUD_TOKEN_TTL = 45 * 60      # gcloud access tokens last 60 min


def credentials(scopes=("https://www.googleapis.com/auth/cloud-platform",)):
    """ADC credentials (auto-refreshing, cached for the process) or, without ADC, a cached gcloud CLI token.
    Cached because each lookup without ADC probes the metadata server and runs gcloud (~10 s on a workstation)."""
    with _lock:
        hit = _cache.get("creds")
        if hit and (hit[1] is None or time.time() - hit[1] < _GCLOUD_TOKEN_TTL):
            return hit[0]
        try:
            creds, _ = google.auth.default(scopes=list(scopes))
            _cache["creds"] = (creds, None)
        except google.auth.exceptions.DefaultCredentialsError:
            creds = google.oauth2.credentials.Credentials(_gcloud("auth", "print-access-token"))
            _cache["creds"] = (creds, time.time())
        return creds


def id_token_for(audience: str) -> str:
    """Google ID token for calling another Cloud Run service (audience = its URL)."""
    try:
        return id_token.fetch_id_token(google.auth.transport.requests.Request(), audience)
    except Exception:  # local dev with a user account
        return _gcloud("auth", "print-identity-token")

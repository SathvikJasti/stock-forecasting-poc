"""Shared helpers for Phase 0 checks. Uses the gcloud CLI login (no ADC required)."""
import subprocess, shutil, pathlib, yaml
import google.oauth2.credentials

ROOT = pathlib.Path(__file__).resolve().parents[2]
CFG = yaml.safe_load((ROOT / "config" / "settings.yaml").read_text())
GCLOUD = shutil.which("gcloud") or shutil.which("gcloud.cmd")


def _gcloud(*args: str) -> str:
    return subprocess.check_output([GCLOUD, *args], text=True, shell=False).strip()


def access_token() -> str:
    return _gcloud("auth", "print-access-token")


def identity_token(audience: str) -> str:
    """ID token for the active gcloud user account (user accounts: --audiences is unsupported
    for impersonation-less calls, so Cloud Run accepts the default token for the service URL)."""
    return _gcloud("auth", "print-identity-token")


def credentials():
    return google.oauth2.credentials.Credentials(access_token())

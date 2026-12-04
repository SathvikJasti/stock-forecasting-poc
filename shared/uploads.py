"""Upload naming contract shared by the UI and the orchestrator's upload endpoint:
gs://<bucket>/raw/<workspace_id>/<file_id>__<safe_name>, file_id = sha256(bytes)[:16]."""
import hashlib
import re


def safe_filename(name: str, allowed: tuple[str, ...] = (".xlsx",)) -> str:
    """Basename only, restricted characters, extension must be one of `allowed` (config accepted_formats)."""
    base = re.split(r"[\/]", name or "")[-1]
    base = re.sub(r"[^A-Za-z0-9._ -]", "_", base).strip()
    if not base.lower().endswith(tuple(a.lower() for a in allowed)):
        raise ValueError(f"only {', '.join(allowed)} files are accepted: {name}")
    return base


def file_id(data: bytes) -> str:
    """Content id: sha256(bytes)[:16]."""
    return hashlib.sha256(data).hexdigest()[:16]


def raw_object_name(workspace_id: str, data: bytes, name: str, allowed: tuple[str, ...] = (".xlsx",)) -> str:
    """Object path under the bucket: raw/<workspace_id>/<file_id>__<safe_name>."""
    return f"raw/{workspace_id}/{file_id(data)}__{safe_filename(name, allowed)}"

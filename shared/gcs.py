"""Cloud Storage helpers. Local paths are accepted wherever a gs:// URI is (tests, local runs)."""
import pathlib
from urllib.parse import urlparse

from . import auth
from .config import settings


def read_bytes(uri: str) -> bytes:
    if not uri.startswith("gs://"):
        return pathlib.Path(uri).read_bytes()
    from google.cloud import storage

    u = urlparse(uri)
    client = storage.Client(project=settings()["project"], credentials=auth.credentials())
    return client.bucket(u.netloc).blob(u.path.lstrip("/")).download_as_bytes()


def write_bytes(uri: str, data: bytes, content_type: str = "application/octet-stream") -> None:
    if not uri.startswith("gs://"):
        p = pathlib.Path(uri)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return
    from google.cloud import storage

    u = urlparse(uri)
    client = storage.Client(project=settings()["project"], credentials=auth.credentials())
    client.bucket(u.netloc).blob(u.path.lstrip("/")).upload_from_string(data, content_type)


def basename(uri: str) -> str:
    if uri.startswith("gs://"):
        return pathlib.PurePosixPath(urlparse(uri).path).name
    return pathlib.Path(uri).name

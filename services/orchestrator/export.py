"""Build the summary workbook for a run, store it in Cloud Storage and hand out a download link."""
import datetime

from shared import auth, gcs
from shared.config import settings
from shared.logging import get_logger

import queries
import summary

log = get_logger("orchestrator")


def output_uri(run_id: str) -> str:
    return f"gs://{settings()['bucket']}/output/{run_id}/summary.xlsx"


def build_and_upload(run_id: str) -> str:
    plan, forecast, meta = queries.summary_data(run_id)
    data = summary.build_summary_xlsx(plan, forecast, meta)
    uri = output_uri(run_id)
    gcs.write_bytes(uri, data, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    log.info("summary uploaded", run_id=run_id, fields={"uri": uri, "bytes": len(data), "rows": len(plan)})
    return uri


def signed_url(uri: str) -> str | None:
    """V4 signed URL (IAM signBlob as the orchestrator SA). None if this identity may not sign: callers then fall back to the
    authenticated download endpoint."""
    try:
        from urllib.parse import urlparse
        from google.cloud import storage
        s = settings()
        creds = auth.credentials()
        if not creds.valid:
            import google.auth.transport.requests
            creds.refresh(google.auth.transport.requests.Request())
        u = urlparse(uri)
        client = storage.Client(project=s["project"], credentials=creds)
        return client.bucket(u.netloc).blob(u.path.lstrip("/")).generate_signed_url(
            version="v4", expiration=datetime.timedelta(minutes=s["orchestrator"]["signed_url_minutes"]),
            service_account_email=f"stockpoc-orchestrator@{s['project']}.iam.gserviceaccount.com", access_token=creds.token)
    except Exception as e:  # noqa: BLE001
        log.warning("signed url unavailable", fields={"error": str(e)[:200]})
        return None

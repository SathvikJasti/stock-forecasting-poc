"""Build the summary workbook for a run, store it in Cloud Storage and hand out a download link."""
import datetime

from shared import auth, gcs
from shared.config import service_account, settings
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


def build_version_summary(run_id: str, info: dict) -> tuple[str, dict]:
    """Workspace version: diff against the previous completed version (info prev_run_id / prev_version) + workbook with
    the version tabs. Returns (output_uri, diff)."""
    from shared.bq import BigQuerySink
    import diff as diffmod
    sink = BigQuerySink()
    plan, forecast, meta = queries.summary_data(run_id, sink)
    if info.get("prev_run_id"):
        before = queries.plan_rows(info["prev_run_id"], sink)
        d = diffmod.compute_diff(before, plan, settings()["orchestrator"].get("diff"), info.get("prev_version"),
                                 info.get("version"), info.get("trigger"))
    else:
        d = diffmod.first_version(info.get("version"))
    data = summary.build_summary_xlsx(plan, forecast, meta, version_info={**info, "diff": d})
    uri = output_uri(run_id)
    gcs.write_bytes(uri, data, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    log.info("version summary uploaded", run_id=run_id, fields={"uri": uri, "bytes": len(data), "rows": len(plan),
                                                                "diff": d.get("headline")})
    return uri, d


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
            service_account_email=service_account("orchestrator"), access_token=creds.token)
    except Exception as e:  # noqa: BLE001
        log.warning("signed url unavailable", fields={"error": str(e)[:200]})
        return None

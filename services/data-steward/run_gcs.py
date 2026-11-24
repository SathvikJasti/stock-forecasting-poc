"""Run the Data Steward pipeline for a run_id against real GCS + BigQuery (from a workstation, not Cloud Run).
usage: python run_gcs.py <run_id> <gs://.../file.xlsx> ..."""
import json, pathlib, sys
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path[:0] = [str(pathlib.Path(__file__).parent), str(ROOT)]
from shared.bq import BigQuerySink
import tools

run_id, uris = sys.argv[1], sys.argv[2:]
sink = BigQuerySink(); sink.ensure_tables()
for u in uris:
    r = tools.process_file(run_id, u, sink)
    print(json.dumps({k: r[k] for k in ("file", "type", "rows_loaded", "rows_quarantined", "mapping_source", "status", "message")}))
print("BigQuery rows for", run_id, "-> demand:", sink.count("demand", run_id), " stock:", sink.count("stock", run_id))

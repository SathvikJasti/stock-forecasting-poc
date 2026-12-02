"""Run the full Data Steward pipeline locally (real Gemini mapping call, local sink instead of BigQuery/GCS).
usage: python run_local.py [run_id]   -> rows persisted under .local_sink/ (git-ignored)"""
import json, pathlib, sys
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path[:0] = [str(pathlib.Path(__file__).parent), str(ROOT)]
from shared.bq import LocalSink
import tools

run_id = sys.argv[1] if len(sys.argv) > 1 else "local-demo"
sink = LocalSink(str(ROOT / ".local_sink"))
files = [str(ROOT / "data" / "demo" / n) for n in ["demand_NY.xlsx", "demand_NJ.xlsx", "demand_CA.xlsx", "stock_levels.xlsx"]]
for r in tools._process(run_id, files, sink):
    print(json.dumps({k: r[k] for k in ("file", "type", "rows_loaded", "rows_quarantined", "mapping_source", "status", "message")}))
print("row counts for run", run_id, "-> demand:", sink.count("demand", run_id), " stock:", sink.count("stock", run_id))

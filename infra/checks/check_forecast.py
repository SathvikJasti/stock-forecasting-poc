"""Check 2: tiny AI.FORECAST on a toy table (2 series x 20 quarterly points, horizon 4, 80% interval)."""
import sys
from google.cloud import bigquery
from _common import CFG, credentials

client = bigquery.Client(project=CFG["project"], credentials=credentials(), location=CFG["bq_location"])
toy = """(SELECT sid, DATE_ADD(DATE '2020-01-01', INTERVAL i QUARTER) AS quarter_start,
       CAST(100 * IF(sid='A', 1, 3) + 5*i + 10*MOD(i,4) AS FLOAT64) AS units
FROM UNNEST(['A','B']) sid, UNNEST(GENERATE_ARRAY(0,19)) i)"""  # inline: no dataset needed

def run(model_arg):
    m = f", model => '{model_arg}'" if model_arg else ""
    sql = f"""
    SELECT * FROM AI.FORECAST(
      {toy},
      data_col => 'units', timestamp_col => 'quarter_start', id_cols => ['sid'],
      horizon => 4, confidence_level => 0.8{m})
    ORDER BY sid, forecast_timestamp"""
    return client.query(sql).to_dataframe()

ok = True
for model_arg in [None, "TimesFM 2.0", "TimesFM 2.5", "TimesFM 3.0"]:
    try:
        df = run(model_arg)
        print(f"[PASS] model={model_arg or '(default)'}: {len(df)} rows; columns={list(df.columns)}")
        if model_arg in (None,) :
            print(df.to_string())
    except Exception as e:  # noqa: BLE001
        msg = str(e).splitlines()[0][:300]
        print(f"[{'FAIL' if model_arg is None else 'N/A '}] model={model_arg or '(default)'}: {msg}")
        if model_arg is None:
            ok = False
sys.exit(0 if ok else 1)

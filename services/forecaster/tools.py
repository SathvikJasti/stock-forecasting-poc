"""Forecaster tools. All numbers come from BigQuery AI.FORECAST (TimesFM) and SQL; the LLM never does arithmetic.

Signature confirmed in Phase 0 (see CLAUDE.md):
  AI.FORECAST((query), data_col=>, timestamp_col=>, id_cols=>[..], horizon=>, confidence_level=>, model=>)
  -> id cols, forecast_timestamp, forecast_value (P50), confidence_level, prediction_interval_lower_bound,
     prediction_interval_upper_bound, ai_forecast_status
With confidence_level 0.8 the interval is P10..P90.
"""
import math
from typing import Optional

from shared import auth
from shared.config import settings
from shared.logging import get_logger

log = get_logger("forecaster")


# --------------------------------------------------------------------------- pure helpers (unit-tested)

def wape(actual: list[float], forecast: list[float]) -> Optional[float]:
    """Weighted absolute percentage error = sum|a-f| / sum|a|. None if the actuals are all zero."""
    if len(actual) != len(forecast):
        raise ValueError("length mismatch")
    denom = sum(abs(a) for a in actual)
    return None if denom == 0 else sum(abs(a - f) for a, f in zip(actual, forecast)) / denom


def order_quantiles(lower: float, p50: float, upper: float) -> tuple[float, float, float, bool]:
    """Enforce P10 <= P50 <= P90 (AI.FORECAST can return crossing quantiles). Returns (p10, p50, p90, adjusted)."""
    p10, p90 = min(lower, p50, upper), max(lower, p50, upper)
    return p10, p50, p90, (p10, p90) != (lower, upper)


def _ai_forecast(source_sql: str) -> str:
    f = settings()["forecast"]
    return (f"AI.FORECAST(({source_sql}), data_col => 'units', timestamp_col => 'quarter_start', "
            f"id_cols => ['state', 'drug'], horizon => {int(f['horizon_quarters'])}, "
            f"confidence_level => {float(f['confidence_level'])}, model => '{f['model']}')")


def forecast_sql(project: str, dataset: str) -> str:
    """DELETE + INSERT of the forecast for @run_id. P10/P90 are clamped around P50 and flagged if they crossed."""
    return f"""
DELETE FROM `{project}.{dataset}.forecast` WHERE run_id = @run_id;
INSERT INTO `{project}.{dataset}.forecast`
  (run_id, state, drug, quarter_start, p10, p50, p90, backtest_wape, quantile_adjusted)
SELECT @run_id, state, drug, DATE(forecast_timestamp),
       LEAST(prediction_interval_lower_bound, forecast_value, prediction_interval_upper_bound),
       forecast_value,
       GREATEST(prediction_interval_lower_bound, forecast_value, prediction_interval_upper_bound),
       CAST(NULL AS FLOAT64),
       prediction_interval_lower_bound > forecast_value OR prediction_interval_upper_bound < forecast_value
FROM {_ai_forecast(f"SELECT state, drug, quarter_start, units FROM `{project}.{dataset}.demand` WHERE run_id = @run_id")}
WHERE IFNULL(ai_forecast_status, '') = '';
"""


def backtest_sql(project: str, dataset: str) -> str:
    """Hold out each series' last 4 quarters, forecast them, and set backtest_wape = sum|actual-forecast| / sum|actual|."""
    h = int(settings()["forecast"]["horizon_quarters"])
    return f"""
UPDATE `{project}.{dataset}.forecast` AS f
SET backtest_wape = w.wape
FROM (
  WITH hist AS (
    SELECT state, drug, quarter_start, units FROM `{project}.{dataset}.demand` WHERE run_id = @run_id),
  cutoff AS (
    SELECT state, drug, DATE_SUB(MAX(quarter_start), INTERVAL {h} QUARTER) AS train_end FROM hist GROUP BY 1, 2),
  train AS (
    SELECT h.state, h.drug, h.quarter_start, h.units FROM hist h JOIN cutoff c USING (state, drug)
    WHERE h.quarter_start <= c.train_end),
  bt AS (
    SELECT state, drug, DATE(forecast_timestamp) AS quarter_start, forecast_value AS fc
    FROM {_ai_forecast("SELECT state, drug, quarter_start, units FROM train")}
    WHERE IFNULL(ai_forecast_status, '') = '')
  SELECT bt.state, bt.drug, SAFE_DIVIDE(SUM(ABS(h.units - bt.fc)), SUM(ABS(h.units))) AS wape
  FROM bt JOIN hist h USING (state, drug, quarter_start)
  GROUP BY 1, 2
) AS w
WHERE f.run_id = @run_id AND f.state = w.state AND f.drug = w.drug;
"""


# --------------------------------------------------------------------------- BigQuery plumbing

def _client():
    from google.cloud import bigquery
    s = settings()
    return bigquery, bigquery.Client(project=s["project"], credentials=auth.credentials(), location=s["bq_location"])


def _run(sql: str, run_id: str):
    bq, c = _client()
    job = c.query(sql, job_config=bq.QueryJobConfig(query_parameters=[bq.ScalarQueryParameter("run_id", "STRING", run_id)]))
    job.result()
    return job


def _rows(sql: str, run_id: str) -> list[dict]:
    bq, c = _client()
    cfg = bq.QueryJobConfig(query_parameters=[bq.ScalarQueryParameter("run_id", "STRING", run_id)])
    return [dict(r) for r in c.query(sql, job_config=cfg).result()]


def _t(name: str) -> str:
    s = settings()
    return f"`{s['project']}.{s['dataset']}.{name}`"


# --------------------------------------------------------------------------- tools

def run_forecast(run_id: str) -> dict:
    """One AI.FORECAST call over `demand` for this run: 4 quarters per drug x state with P10/P50/P90."""
    s = settings()
    if not _rows(f"SELECT 1 AS x FROM {_t('demand')} WHERE run_id = @run_id LIMIT 1", run_id):
        return {"run_id": run_id, "status": "failed", "message": "no demand rows for this run_id"}
    job = _run(forecast_sql(s["project"], s["dataset"]), run_id)
    n = _rows(f"SELECT COUNT(*) AS n, COUNTIF(quantile_adjusted) AS adj FROM {_t('forecast')} WHERE run_id = @run_id", run_id)[0]
    log.info("forecast written", run_id=run_id, fields={"rows": n["n"], "quantile_adjusted": n["adj"], "job": job.job_id})
    return {"run_id": run_id, "status": "ok", "forecast_rows": n["n"], "quantile_adjusted_rows": n["adj"]}


def run_backtest(run_id: str) -> dict:
    """Backtest with the last 4 quarters held out; writes backtest_wape per series (computed in SQL)."""
    s = settings()
    _run(backtest_sql(s["project"], s["dataset"]), run_id)
    r = _rows(f"""SELECT COUNT(DISTINCT CONCAT(state, '|', drug)) AS series,
                         COUNT(DISTINCT IF(backtest_wape IS NOT NULL, CONCAT(state, '|', drug), NULL)) AS with_wape
                  FROM {_t('forecast')} WHERE run_id = @run_id""", run_id)[0]
    log.info("backtest written", run_id=run_id, fields=r)
    return {"run_id": run_id, "status": "ok", "series": r["series"], "series_with_wape": r["with_wape"]}


def forecast_summary(run_id: str) -> dict:
    """Counts, median WAPE, quantile-order check and the 5 fastest-rising drugs (next 4 quarters P50 vs last 4 actual)."""
    c = _rows(f"""
      WITH s AS (SELECT state, drug, ANY_VALUE(backtest_wape) AS w FROM {_t('forecast')} WHERE run_id = @run_id GROUP BY 1, 2)
      SELECT (SELECT COUNT(*) FROM {_t('forecast')} WHERE run_id = @run_id) AS forecast_rows,
             (SELECT COUNT(*) FROM s) AS series,
             (SELECT COUNTIF(NOT (p10 <= p50 AND p50 <= p90)) FROM {_t('forecast')} WHERE run_id = @run_id) AS order_violations,
             (SELECT COUNTIF(quantile_adjusted) FROM {_t('forecast')} WHERE run_id = @run_id) AS quantile_adjusted_rows,
             (SELECT COUNTIF(w IS NOT NULL) FROM s) AS series_with_wape,
             (SELECT APPROX_QUANTILES(w, 100)[OFFSET(50)] FROM s) AS median_wape_approx,
             (SELECT AVG(w) FROM (SELECT w, ROW_NUMBER() OVER (ORDER BY w) AS rn, COUNT(*) OVER () AS n
                                  FROM s WHERE w IS NOT NULL) WHERE rn IN (FLOOR((n + 1) / 2), CEIL((n + 1) / 2))) AS median_wape
    """, run_id)[0]
    rising = _rows(f"""
      WITH last4 AS (
        SELECT state, drug, SUM(units) AS u FROM (
          SELECT state, drug, units, ROW_NUMBER() OVER (PARTITION BY state, drug ORDER BY quarter_start DESC) AS rn
          FROM {_t('demand')} WHERE run_id = @run_id) WHERE rn <= 4 GROUP BY 1, 2),
      next4 AS (SELECT state, drug, SUM(p50) AS f FROM {_t('forecast')} WHERE run_id = @run_id GROUP BY 1, 2)
      SELECT drug, ROUND(SUM(f) / SUM(u) - 1, 4) AS growth_vs_last_4q
      FROM next4 JOIN last4 USING (state, drug) GROUP BY drug ORDER BY growth_vs_last_4q DESC LIMIT 5""", run_id)
    out = {"run_id": run_id, **{k: (round(v, 4) if isinstance(v, float) else v) for k, v in c.items()},
           "top_rising_drugs": rising}
    return out


def run_forecast_pipeline(run_id: str) -> dict:
    """Forecast, backtest, then summarise. Returns a short JSON summary (no data)."""
    f = run_forecast(run_id)
    if f["status"] != "ok":
        return f
    b = run_backtest(run_id)
    return {"status": "ok", **forecast_summary(run_id), "backtest": b}

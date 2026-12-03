"""Forecaster tools. All numbers come from BigQuery AI.FORECAST (TimesFM) and SQL; the LLM never does arithmetic.

Signature confirmed in Phase 0 (see CLAUDE.md):
  AI.FORECAST((query), data_col=>, timestamp_col=>, id_cols=>[..], horizon=>, confidence_level=>, model=>)
  -> id cols, forecast_timestamp, forecast_value (P50), confidence_level, prediction_interval_lower_bound,
     prediction_interval_upper_bound, ai_forecast_status
With confidence_level 0.8 the interval is P10..P90.

Speed: the forecast and the hold-out backtest are two independent read-only SELECT jobs submitted together (they run
concurrently in BigQuery; a multi-statement script would run them one after the other). Each lands in its job's
anonymous result table (no staging table to create or clean up); one final DELETE + INSERT writes the forecast table.

Cache (forecast.cache_enabled): verified on real BigQuery (2026-12-03, run-20261125-01) that AI.FORECAST TimesFM 3.0
gives bit-identical forecast and backtest values for a series whether it is forecast alone, in a 10-series subset or
with all 90 series, and that repeated full runs are deterministic. So results are cached per series in forecast_cache,
keyed by (state, drug, data_hash, model, horizon, confidence), data_hash = SHA-256 of that series' (quarter_start,
units) rows. Only series without a cache row ("misses") go through the two AI.FORECAST jobs; the run's forecast rows
are then copied from the cache.
"""
import time
from typing import Optional

from shared import auth, progress
from shared.config import settings, table, table_name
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
    ids = ", ".join(f"'{c}'" for c in f["id_cols"])
    return (f"AI.FORECAST(({source_sql}), data_col => '{f['data_col']}', timestamp_col => '{f['timestamp_col']}', "
            f"id_cols => [{ids}], horizon => {int(f['horizon_quarters'])}, "
            f"confidence_level => {float(f['confidence_level'])}, model => '{f['model']}')")


SERIES_KEY = "CONCAT(state, '|', drug)"     # one series = one (state, drug); also the key of the @series filter


def series_key(state: str, drug: str) -> str:
    return f"{state}|{drug}"


def _demand_source(project: str, dataset: str, only_series: bool = False) -> str:
    """Demand rows of @run_id; with only_series, just the series listed in the ARRAY<STRING> param @series."""
    f = settings()["forecast"]
    cols = ", ".join([*f["id_cols"], f["timestamp_col"], f["data_col"]])
    extra = f" AND {SERIES_KEY} IN UNNEST(@series)" if only_series else ""
    return f"SELECT {cols} FROM `{project}.{dataset}.{table_name('demand')}` WHERE run_id = @run_id{extra}"


def forecast_select_sql(project: str, dataset: str, only_series: bool = False) -> str:
    """Job 1 (read-only SELECT): the forecast for @run_id. P10/P90 are clamped around P50 and flagged if they crossed.
    The result lands in the job's anonymous result table; merge_sql() writes it into the forecast table."""
    return f"""
SELECT state, drug, DATE(forecast_timestamp) AS quarter_start,
       LEAST(prediction_interval_lower_bound, forecast_value, prediction_interval_upper_bound) AS p10,
       forecast_value AS p50,
       GREATEST(prediction_interval_lower_bound, forecast_value, prediction_interval_upper_bound) AS p90,
       prediction_interval_lower_bound > forecast_value OR prediction_interval_upper_bound < forecast_value
         AS quantile_adjusted
FROM {_ai_forecast(_demand_source(project, dataset, only_series))}
WHERE IFNULL(ai_forecast_status, '') = ''
"""


def backtest_select_sql(project: str, dataset: str, only_series: bool = False) -> str:
    """Job 2 (read-only SELECT, runs concurrently with job 1): hold out each series' last `horizon` quarters, forecast
    them, and return wape = sum|actual-forecast| / sum|actual| per (state, drug)."""
    h = int(settings()["forecast"]["horizon_quarters"])
    return f"""
WITH hist AS (
  {_demand_source(project, dataset, only_series)}),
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
"""


def merge_sql(forecast_tbl: str, backtest_tbl: str) -> str:
    """One final script: replace the run's rows in the forecast table with job 1's rows, backtest_wape joined from job 2
    (NULL for a series the backtest could not score, exactly like the former UPDATE left it).
    forecast_tbl / backtest_tbl are fully qualified ids of the two jobs' result tables."""
    f = table("forecast")
    return f"""
DELETE FROM `{f}` WHERE run_id = @run_id;
INSERT INTO `{f}`
  (run_id, state, drug, quarter_start, p10, p50, p90, backtest_wape, quantile_adjusted)
SELECT @run_id, fc.state, fc.drug, fc.quarter_start, fc.p10, fc.p50, fc.p90, bt.wape, fc.quantile_adjusted
FROM `{forecast_tbl}` AS fc
LEFT JOIN `{backtest_tbl}` AS bt USING (state, drug);
"""


def cache_key_params() -> dict:
    """The model settings that are part of the cache key (query params @model, @horizon, @confidence)."""
    f = settings()["forecast"]
    return {"model": str(f["model"]), "horizon": int(f["horizon_quarters"]), "confidence": float(f["confidence_level"])}


def series_hash_sql() -> str:
    """Read-only SELECT: one row per series of @run_id with data_hash (fingerprint of exactly the columns AI.FORECAST
    reads: timestamp + value in time order; %.17g round-trips a FLOAT64) and whether forecast_cache already holds that
    hash for the current model settings."""
    f = settings()["forecast"]
    ts, val = f["timestamp_col"], f["data_col"]
    cache, demand = table("forecast_cache"), table("demand")
    return f"""
WITH h AS (
  SELECT state, drug,
         TO_HEX(SHA256(STRING_AGG(FORMAT('%t|%s', {ts}, IFNULL(FORMAT('%.17g', {val}), 'NULL')), ','
                                  ORDER BY {ts}, {val}))) AS data_hash
  FROM `{demand}` WHERE run_id = @run_id
  GROUP BY state, drug),
c AS (
  SELECT DISTINCT state, drug, data_hash FROM `{cache}`
  WHERE model = @model AND horizon = @horizon AND confidence = @confidence)
SELECT h.state, h.drug, h.data_hash, c.data_hash IS NOT NULL AS cached
FROM h LEFT JOIN c USING (state, drug, data_hash)
ORDER BY state, drug
"""


def cache_insert_sql(keys_tbl: str, forecast_tbl: str, backtest_tbl: str) -> str:
    """Add the miss series' fresh results (job 1 rows, WAPE from job 2) to forecast_cache under their data_hash.
    keys_tbl = result table of series_hash_sql(); the other two = result tables of the AI.FORECAST jobs."""
    cache = table("forecast_cache")
    return f"""
INSERT INTO `{cache}`
  (state, drug, data_hash, model, horizon, confidence, quarter_start, p10, p50, p90, backtest_wape, quantile_adjusted,
   created_at)
SELECT fc.state, fc.drug, k.data_hash, @model, @horizon, @confidence, fc.quarter_start, fc.p10, fc.p50, fc.p90, bt.wape,
       fc.quantile_adjusted, CURRENT_TIMESTAMP()
FROM `{forecast_tbl}` AS fc
JOIN `{keys_tbl}` AS k USING (state, drug)
LEFT JOIN `{backtest_tbl}` AS bt USING (state, drug)
WHERE NOT k.cached;
"""


def forecast_from_cache_sql(keys_tbl: str) -> str:
    """Replace the run's forecast rows with the cached rows of each series' current data_hash (same row shape as
    merge_sql). If two runs cached the same key concurrently, the newest row per quarter wins (values are identical)."""
    f, cache = table("forecast"), table("forecast_cache")
    return f"""
DELETE FROM `{f}` WHERE run_id = @run_id;
INSERT INTO `{f}`
  (run_id, state, drug, quarter_start, p10, p50, p90, backtest_wape, quantile_adjusted)
SELECT @run_id, c.state, c.drug, c.quarter_start, c.p10, c.p50, c.p90, c.backtest_wape, c.quantile_adjusted
FROM `{keys_tbl}` AS k
JOIN `{cache}` AS c
  ON c.state = k.state AND c.drug = k.drug AND c.data_hash = k.data_hash
 AND c.model = @model AND c.horizon = @horizon AND c.confidence = @confidence
WHERE TRUE
QUALIFY ROW_NUMBER() OVER (PARTITION BY c.state, c.drug, c.quarter_start ORDER BY c.created_at DESC) = 1;
"""


# --------------------------------------------------------------------------- BigQuery plumbing

def _client():
    from google.cloud import bigquery
    s = settings()
    return bigquery, bigquery.Client(project=s["project"], credentials=auth.credentials(), location=s["bq_location"])


def _param(bq, name: str, value):
    if isinstance(value, (list, tuple)):
        return bq.ArrayQueryParameter(name, "STRING", list(value))
    kind = ("BOOL" if isinstance(value, bool) else "INT64" if isinstance(value, int)
            else "FLOAT64" if isinstance(value, float) else "STRING")
    return bq.ScalarQueryParameter(name, kind, value)


def _job_config(bq, run_id: str, params: Optional[dict] = None):
    return bq.QueryJobConfig(
        query_parameters=[_param(bq, k, v) for k, v in {"run_id": run_id, **(params or {})}.items()])


def _submit(sql: str, run_id: str, params: Optional[dict] = None):
    """Start a query job without waiting for it. params: extra named query params (a list -> ARRAY<STRING>)."""
    bq, c = _client()
    return c.query(sql, job_config=_job_config(bq, run_id, params))


def _run(sql: str, run_id: str, params: Optional[dict] = None):
    job = _submit(sql, run_id, params)
    job.result()
    return job


def _rows(sql: str, run_id: str, params: Optional[dict] = None) -> list[dict]:
    return [dict(r) for r in _submit(sql, run_id, params).result()]


def _dest(job) -> str:
    d = job.destination
    return f"{d.project}.{d.dataset_id}.{d.table_id}"


def _t(name: str) -> str:
    return f"`{table(name)}`"        # logical name -> `project.dataset.table` from config


# --------------------------------------------------------------------------- tools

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


def _forecast_jobs(run_id: str, misses: Optional[list[str]]) -> tuple:
    """Submit forecast + backtest together (over the listed series only, or all series when misses is None) and wait."""
    s = settings()
    only = misses is not None
    params = {"series": misses} if only else None
    fc_job = _submit(forecast_select_sql(s["project"], s["dataset"], only), run_id, params)
    bt_job = _submit(backtest_select_sql(s["project"], s["dataset"], only), run_id, params)
    try:
        fc_job.result()
        bt_job.result()
    except Exception:
        for j in (fc_job, bt_job):     # don't leave the other AI.FORECAST job running
            try:
                j.cancel()
            except Exception:  # noqa: BLE001
                pass
        raise
    return fc_job, bt_job


def run_forecast_pipeline(run_id: str) -> dict:
    """Forecast + hold-out backtest (two AI.FORECAST jobs submitted together, only for series whose demand is not in
    forecast_cache yet), one write into forecast, then a summary. Returns a short JSON summary (no data) including
    cache_hits / cache_misses (series counts)."""
    f = settings()["forecast"]
    use_cache = bool(f.get("cache_enabled", True))
    steps = 3
    progress.report("Checking demand rows" + (" and forecast cache" if use_cache else ""), 0, steps)
    t0 = time.monotonic()
    keys_job, kp = None, cache_key_params()
    if use_cache:
        keys_job = _submit(series_hash_sql(), run_id, kp)
        keys = [dict(r) for r in keys_job.result()]
        n = len(keys)
        misses: Optional[list[str]] = [series_key(k["state"], k["drug"]) for k in keys if not k["cached"]]
    else:
        n = _rows(f"SELECT COUNT(DISTINCT {SERIES_KEY}) AS series FROM {_t('demand')} WHERE run_id = @run_id",
                  run_id)[0]["series"]
        misses = None
    if not n:
        return {"run_id": run_id, "status": "failed", "message": "no demand rows for this run_id"}
    n_miss = n if misses is None else len(misses)
    hits = n - n_miss
    h = int(f["horizon_quarters"])
    if use_cache:
        progress.report(f"All {n} series cached — no AI.FORECAST needed" if not n_miss
                        else f"{n} series: {hits} cached, {n_miss} to forecast", 1, steps)
    jobs, t_jobs = [], 0.0
    if n_miss:
        progress.report(f"Forecasting {n_miss} series × {h} quarters ({f['model']}) + hold-out backtest in parallel",
                        1, steps)
        t1 = time.monotonic()
        fc_job, bt_job = _forecast_jobs(run_id, misses)
        t_jobs = time.monotonic() - t1
        jobs += [fc_job.job_id, bt_job.job_id]
    progress.report("Writing forecast" + (" from cache" if use_cache else ""), 2, steps)
    if use_cache:
        sql = forecast_from_cache_sql(_dest(keys_job))
        if n_miss:
            sql = cache_insert_sql(_dest(keys_job), _dest(fc_job), _dest(bt_job)) + sql
        write = _run(sql, run_id, kp)
    else:
        write = _run(merge_sql(_dest(fc_job), _dest(bt_job)), run_id)
    jobs.append(write.job_id)
    out = forecast_summary(run_id)
    log.info("forecast written", run_id=run_id,
             fields={"rows": out["forecast_rows"], "quantile_adjusted": out["quantile_adjusted_rows"],
                     "series_with_wape": out["series_with_wape"], "cache_hits": hits, "cache_misses": n_miss,
                     "jobs_s": round(t_jobs, 1), "total_s": round(time.monotonic() - t0, 1), "jobs": jobs})
    w = out.get("median_wape")
    progress.report(f"Done: median WAPE {w:.1%}" if w is not None else "Done: no backtest WAPE", steps, steps)
    backtest = {"run_id": run_id, "status": "ok", "series": out["series"], "series_with_wape": out["series_with_wape"]}
    return {"status": "ok", **out, "cache_hits": hits, "cache_misses": n_miss, "backtest": backtest}

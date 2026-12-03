import pytest

import tools


def test_wape_basic():
    assert tools.wape([100, 100], [90, 120]) == pytest.approx(30 / 200)


def test_wape_perfect_and_zero_actuals():
    assert tools.wape([5, 5], [5, 5]) == 0
    assert tools.wape([0, 0], [1, 2]) is None


def test_wape_length_mismatch():
    with pytest.raises(ValueError):
        tools.wape([1, 2], [1])


def test_order_quantiles_unchanged_when_ordered():
    assert tools.order_quantiles(8, 10, 12) == (8, 10, 12, False)


def test_order_quantiles_fixes_crossing():
    # the toy-data case seen in Phase 0: lower bound above the median
    p10, p50, p90, adj = tools.order_quantiles(232.96, 231.28, 243.70)
    assert (p10, p50, p90, adj) == (231.28, 231.28, 243.70, True)
    p10, p50, p90, adj = tools.order_quantiles(1, 10, 9)   # upper below median
    assert (p10, p50, p90, adj) == (1, 10, 10, True)


def test_forecast_select_uses_confirmed_signature_config_and_clamp():
    sql = tools.forecast_select_sql("proj", "ds")
    for frag in ["AI.FORECAST(", "data_col => 'units'", "timestamp_col => 'quarter_start'", "id_cols => ['state', 'drug']",
                 "horizon => 4", "confidence_level => 0.8", "model => 'TimesFM 3.0'", "run_id = @run_id",
                 "FROM `proj.ds.demand`", "GREATEST(", "LEAST(", "AS quantile_adjusted",
                 "IFNULL(ai_forecast_status, '') = ''"]:
        assert frag in sql
    # read-only: job 1 must not write, so it can run concurrently with the backtest
    for dml in ["DELETE", "INSERT", "UPDATE", "MERGE"]:
        assert dml not in sql.upper()


def test_backtest_select_holds_out_horizon_and_computes_wape_in_sql():
    sql = tools.backtest_select_sql("proj", "ds")
    assert "INTERVAL 4 QUARTER" in sql and "h.quarter_start <= c.train_end" in sql
    assert "SAFE_DIVIDE(SUM(ABS(h.units - bt.fc)), SUM(ABS(h.units))) AS wape" in sql
    assert "AI.FORECAST(" in sql and "FROM `proj.ds.demand`" in sql and "model => 'TimesFM 3.0'" in sql
    for dml in ["DELETE", "INSERT", "UPDATE", "MERGE"]:          # no longer an UPDATE of forecast
        assert dml not in sql.upper()


def test_horizon_comes_from_config(monkeypatch):
    s = dict(tools.settings())
    s["forecast"] = {**s["forecast"], "horizon_quarters": 2, "model": "TimesFM 2.5"}
    monkeypatch.setattr(tools, "settings", lambda: s)
    assert "INTERVAL 2 QUARTER" in tools.backtest_select_sql("p", "d")
    assert "horizon => 2" in tools.forecast_select_sql("p", "d") and "model => 'TimesFM 2.5'" in tools.forecast_select_sql("p", "d")


def test_merge_sql_replaces_run_rows_and_left_joins_wape():
    from shared.config import table
    sql = tools.merge_sql("p._anon.fc", "p._anon.bt")
    f = table("forecast")
    assert sql.index(f"DELETE FROM `{f}` WHERE run_id = @run_id") < sql.index(f"INSERT INTO `{f}`")
    assert "(run_id, state, drug, quarter_start, p10, p50, p90, backtest_wape, quantile_adjusted)" in sql
    assert "FROM `p._anon.fc` AS fc" in sql and "LEFT JOIN `p._anon.bt` AS bt USING (state, drug)" in sql
    assert "bt.wape" in sql and "fc.quantile_adjusted" in sql


class _Job:
    def __init__(self, name, log, rows=None):
        self.name, self.log, self.rows, self.job_id = name, log, rows or [], name
        self.destination = type("D", (), {"project": "p", "dataset_id": "_anon", "table_id": name})()

    def result(self):
        self.log.append(("wait", self.name))
        return self.rows


_SUMMARY = {"run_id": "r", "forecast_rows": 360, "series": 90, "order_violations": 0, "quantile_adjusted_rows": 0,
            "series_with_wape": 90, "median_wape_approx": 0.09, "median_wape": 0.092, "top_rising_drugs": []}


def _keys(n_cached, n_total=90):
    return [{"state": "NY", "drug": f"D{i:02d}", "data_hash": f"h{i}", "cached": i < n_cached} for i in range(n_total)]


def _fake_bq(monkeypatch, keys=None, series=90):
    """Patch _submit; classify each SQL, record (submit|wait, name) and the params of each submit."""
    log, calls = [], {}

    def submit(sql, run_id, params=None):
        if "AS data_hash" in sql:
            name, rows = "keys", keys
        elif "COUNT(DISTINCT" in sql and "series FROM" in sql:
            name, rows = "check", [{"series": series}]
        elif "INSERT INTO" in sql:
            name, rows = "write", []
        elif "SAFE_DIVIDE" in sql:
            name, rows = "backtest", []
        else:
            name, rows = "forecast", []
        log.append(("submit", name))
        calls[name] = (sql, params)
        return _Job(name, log, rows)

    monkeypatch.setattr(tools, "_submit", submit)
    monkeypatch.setattr(tools, "forecast_summary", lambda run_id: dict(_SUMMARY))
    return log, calls


def _cache_off(monkeypatch):
    s = dict(tools.settings())
    s["forecast"] = {**s["forecast"], "cache_enabled": False}
    monkeypatch.setattr(tools, "settings", lambda: s)


def test_cache_enabled_in_config():
    assert tools.settings()["forecast"]["cache_enabled"] is True


def test_pipeline_cache_off_submits_both_jobs_before_waiting_and_reports_progress(monkeypatch):
    from shared import progress
    _cache_off(monkeypatch)
    log, calls = _fake_bq(monkeypatch)
    msgs = []
    with progress.track(sink=lambda m, d, t: msgs.append((m, d, t))):
        out = tools.run_forecast_pipeline("r")
    i = log.index(("submit", "forecast"))
    assert log[i:i + 4] == [("submit", "forecast"), ("submit", "backtest"), ("wait", "forecast"), ("wait", "backtest")]
    assert log[-2:] == [("submit", "write"), ("wait", "write")]
    sql = calls["write"][0]
    assert "`p._anon.forecast`" in sql and "`p._anon.backtest`" in sql and "forecast_cache" not in sql
    assert "@series" not in calls["forecast"][0]                       # all series
    assert out["status"] == "ok" and out["backtest"] == {"run_id": "r", "status": "ok", "series": 90, "series_with_wape": 90}
    assert (out["cache_hits"], out["cache_misses"]) == (0, 90)
    for k in ("forecast_rows", "series", "median_wape", "order_violations", "quantile_adjusted_rows"):   # orchestrator brief()
        assert k in out
    assert [d for _, d, _ in msgs] == [0, 1, 2, 3] and all(t == 3 for _, _, t in msgs)
    assert msgs[1][0] == "Forecasting 90 series × 4 quarters (TimesFM 3.0) + hold-out backtest in parallel"
    assert msgs[-1][0] == "Done: median WAPE 9.2%"


def test_pipeline_partial_cache_forecasts_only_misses(monkeypatch):
    from shared import progress
    log, calls = _fake_bq(monkeypatch, keys=_keys(84))
    msgs = []
    with progress.track(sink=lambda m, d, t: msgs.append((m, d, t))):
        out = tools.run_forecast_pipeline("r")
    assert log[:2] == [("submit", "keys"), ("wait", "keys")]
    assert calls["keys"][1] == {"model": "TimesFM 3.0", "horizon": 4, "confidence": 0.8}
    i = log.index(("submit", "forecast"))
    assert log[i:i + 4] == [("submit", "forecast"), ("submit", "backtest"), ("wait", "forecast"), ("wait", "backtest")]
    misses = [f"NY|D{i:02d}" for i in range(84, 90)]
    for job in ("forecast", "backtest"):
        sql, params = calls[job]
        assert "IN UNNEST(@series)" in sql and params == {"series": misses}
    sql, params = calls["write"]
    assert sql.index("INSERT INTO `" + tools.table("forecast_cache")) < sql.index("DELETE FROM")
    assert "`p._anon.keys`" in sql and "`p._anon.forecast`" in sql and "`p._anon.backtest`" in sql
    assert params == {"model": "TimesFM 3.0", "horizon": 4, "confidence": 0.8}
    assert (out["cache_hits"], out["cache_misses"]) == (84, 6)
    texts = [m for m, _, _ in msgs]
    assert "90 series: 84 cached, 6 to forecast" in texts
    assert "Forecasting 6 series × 4 quarters (TimesFM 3.0) + hold-out backtest in parallel" in texts


def test_pipeline_all_cached_skips_ai_forecast(monkeypatch):
    from shared import progress
    log, calls = _fake_bq(monkeypatch, keys=_keys(90))
    msgs = []
    with progress.track(sink=lambda m, d, t: msgs.append((m, d, t))):
        out = tools.run_forecast_pipeline("r")
    assert "forecast" not in calls and "backtest" not in calls            # no AI.FORECAST job at all
    assert [n for _, n in log] == ["keys", "keys", "write", "write"]
    sql = calls["write"][0]
    assert "INSERT INTO `" + tools.table("forecast_cache") not in sql      # nothing new to cache
    assert "DELETE FROM `" + tools.table("forecast") + "` WHERE run_id = @run_id" in sql
    assert (out["cache_hits"], out["cache_misses"]) == (90, 0) and out["status"] == "ok"
    for k in ("forecast_rows", "series", "median_wape", "order_violations", "quantile_adjusted_rows", "backtest"):
        assert k in out
    assert "All 90 series cached — no AI.FORECAST needed" in [m for m, _, _ in msgs]
    assert not any(m.startswith("Forecasting") for m, _, _ in msgs)


def test_pipeline_fails_without_demand(monkeypatch):
    _fake_bq(monkeypatch, keys=[])
    out = tools.run_forecast_pipeline("r")
    assert out["status"] == "failed" and "no demand rows" in out["message"]
    _cache_off(monkeypatch)
    _fake_bq(monkeypatch, series=0)
    assert tools.run_forecast_pipeline("r")["status"] == "failed"


def test_series_hash_sql_hashes_only_forecast_inputs_and_keys_on_model_settings():
    sql = tools.series_hash_sql()
    assert "TO_HEX(SHA256(STRING_AGG(FORMAT('%t|%s', quarter_start, IFNULL(FORMAT('%.17g', units), 'NULL'))" in sql
    assert "ORDER BY quarter_start, units" in sql and "GROUP BY state, drug" in sql
    for col in ("prescriptions", "dollars", "source_file"):                # don't affect AI.FORECAST
        assert col not in sql
    assert f"FROM `{tools.table('demand')}` WHERE run_id = @run_id" in sql
    assert "model = @model AND horizon = @horizon AND confidence = @confidence" in sql
    assert "AS cached" in sql
    for dml in ["DELETE", "INSERT", "UPDATE", "MERGE"]:
        assert dml not in sql.upper()


def test_cache_sql_shapes():
    ins = tools.cache_insert_sql("p._anon.k", "p._anon.fc", "p._anon.bt")
    assert f"INSERT INTO `{tools.table('forecast_cache')}`" in ins
    assert ("(state, drug, data_hash, model, horizon, confidence, quarter_start, p10, p50, p90, backtest_wape, "
            "quantile_adjusted,") in ins
    assert "JOIN `p._anon.k` AS k USING (state, drug)" in ins and "LEFT JOIN `p._anon.bt` AS bt USING (state, drug)" in ins
    assert "WHERE NOT k.cached" in ins and "@model, @horizon, @confidence" in ins
    w = tools.forecast_from_cache_sql("p._anon.k")
    f = tools.table("forecast")
    assert w.index(f"DELETE FROM `{f}` WHERE run_id = @run_id") < w.index(f"INSERT INTO `{f}`")
    assert "(run_id, state, drug, quarter_start, p10, p50, p90, backtest_wape, quantile_adjusted)" in w
    assert "c.data_hash = k.data_hash" in w and "c.model = @model AND c.horizon = @horizon AND c.confidence = @confidence" in w
    assert "QUALIFY ROW_NUMBER() OVER (PARTITION BY c.state, c.drug, c.quarter_start" in w


def test_only_series_filter_in_both_jobs():
    for sql in (tools.forecast_select_sql("p", "d", True), tools.backtest_select_sql("p", "d", True)):
        assert "AND CONCAT(state, '|', drug) IN UNNEST(@series)" in sql
    assert "@series" not in tools.forecast_select_sql("p", "d")
    assert tools.series_key("NY", "ATORVASTAT") == "NY|ATORVASTAT"

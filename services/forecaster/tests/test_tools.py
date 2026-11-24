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


def test_forecast_sql_uses_confirmed_signature_and_config():
    sql = tools.forecast_sql("proj", "ds")
    for frag in ["AI.FORECAST(", "data_col => 'units'", "timestamp_col => 'quarter_start'", "id_cols => ['state', 'drug']",
                 "horizon => 4", "confidence_level => 0.8", "model => 'TimesFM 3.0'", "run_id = @run_id",
                 "DELETE FROM `proj.ds.forecast`", "GREATEST(", "LEAST("]:
        assert frag in sql


def test_backtest_sql_holds_out_four_quarters_and_computes_wape_in_sql():
    sql = tools.backtest_sql("proj", "ds")
    assert "INTERVAL 4 QUARTER" in sql
    assert "SAFE_DIVIDE(SUM(ABS(h.units - bt.fc)), SUM(ABS(h.units)))" in sql
    assert "AI.FORECAST(" in sql and "UPDATE `proj.ds.forecast`" in sql

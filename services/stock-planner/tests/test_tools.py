from datetime import date

import tools

CFG = {"planner": {"service_level": 0.95, "review_days": 30, "quarter_days": 91, "z_p10_p90": 1.2816, "as_of": None}}


def _fc(state, drug, p10=800, p50=1000, p90=1200, q=date(2026, 1, 1)):
    return {"state": state, "drug": drug, "quarter_start": q, "p10": p10, "p50": p50, "p90": p90}


def _st(state, drug, on_hand, lead=9):
    return {"state": state, "drug": drug, "on_hand": on_hand, "lead_time_days": lead}


def test_join_and_as_of_default_is_first_forecast_quarter():
    rows, meta = tools.build_plan_rows("r", [_fc("NY", "A"), _fc("NJ", "A")], [_st("NY", "A", 100), _st("NJ", "A", 10_000)], CFG)
    assert meta["as_of"] == "2026-01-01" and [r["state"] for r in rows] == ["NJ", "NY"]
    by = {r["state"]: r for r in rows}
    assert by["NY"]["order_now"] is True and by["NJ"]["order_now"] is False and by["NJ"]["order_qty"] == 0


def test_missing_sides_are_counted_not_guessed():
    rows, meta = tools.build_plan_rows("r", [_fc("NY", "A"), _fc("NY", "B")], [_st("NY", "A", 1), _st("CA", "C", 1)], CFG)
    assert len(rows) == 1 and meta["missing_stock"] == 1 and meta["missing_forecast"] == 1


def test_configured_as_of_wins():
    cfg = {"planner": {**CFG["planner"], "as_of": "2026-11-26"}}
    rows, meta = tools.build_plan_rows("r", [_fc("NY", "A")], [_st("NY", "A", 100)], cfg)
    assert meta["as_of"] == "2026-11-26" and rows[0]["stockout_date"] == "2026-12-03"


def test_empty_forecast():
    assert tools.build_plan_rows("r", [], [_st("NY", "A", 1)], CFG)[0] == []

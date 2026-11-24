from datetime import date

import tools

BENCH = {"truck": {"cost_per_ton_mile_usd": 0.27, "median_distance_mi": 73, "value_per_kg_usd": 65.0, "source": "s"},
         "air": {"cost_per_ton_mile_usd": 1.54, "median_distance_mi": 679, "value_per_kg_usd": 65.0, "source": "s"}}
TCFG = {"kg_per_short_ton": 907.185, "express_days": 2, "lane_distance_policy": "shared_air_median",
        "ground_days_by_distance": [{"max_mi": 150, "days": 1}, {"max_mi": 1000, "days": 3}, {"max_mi": 99999, "days": 6}]}
AS_OF = date(2026, 1, 1)


def _plan(state, drug, order_now=True, qty=1_000_000, stockout=date(2026, 1, 12)):
    return {"state": state, "drug": drug, "order_now": order_now, "order_qty": qty, "stockout_date": stockout}


def _stock(state, drug, lead=10, price=0.5):
    return {"state": state, "drug": drug, "lead_time_days": lead, "unit_price": price}


def test_only_order_now_rows_get_options_and_days_use_as_of():
    rows, meta = tools.build_options("r", [_plan("NY", "A"), _plan("NY", "B", order_now=False, qty=0)],
                                     [_stock("NY", "A"), _stock("NY", "B")], BENCH, AS_OF, TCFG)
    assert [r["drug"] for r in rows] == ["A"] and rows[0]["days_until_stockout"] == 11
    assert rows[0]["recommended"] == "express"            # standard = 10 + 3 = 13 > 11


def test_missing_price_is_skipped_and_counted():
    rows, meta = tools.build_options("r", [_plan("NY", "A")], [_stock("NY", "A", price=None)], BENCH, AS_OF, TCFG)
    assert rows == [] and meta["skipped_no_price"] == 1


def test_no_stockout_date_means_standard():
    rows, _ = tools.build_options("r", [_plan("NY", "A", stockout=None)], [_stock("NY", "A")], BENCH, AS_OF, TCFG)
    assert rows[0]["recommended"] == "standard" and rows[0]["days_until_stockout"] is None

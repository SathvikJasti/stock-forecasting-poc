"""diff.py: what changed between two versions' plan+transport rows."""
from datetime import date

import diff

CFG = {"stockout_earlier_days": 7, "stockout_earlier_high_days": 30, "order_qty_change_pct": 10,
       "order_qty_change_high_pct": 50, "max_items": 200}


def r(state, drug, order=False, qty=0.0, so=None, rec=None):
    return {"state": state, "drug": drug, "order_now": order, "order_qty": qty, "stockout_date": so, "recommended": rec}


def types(d):
    return [(i["type"], i["state"], i["drug"]) for i in d["items"]]


def test_identical_rows_no_changes():
    rows = [r("NY", "A", True, 100, date(2026, 1, 20), "express"), r("NJ", "B")]
    d = diff.compute_diff(rows, rows, CFG, 1, 2)
    assert d["items"] == [] and d["total_items"] == 0 and not d["first_version"]
    assert d["headline"] == "v2 vs v1: no changes to the stock plan."
    assert set(d["counts"]) == set(diff.TYPES) and all(v == 0 for v in d["counts"].values())


def test_new_stockout_and_cleared():
    before = [r("NY", "A"), r("NJ", "B", True, 50, date(2026, 1, 5), "standard")]
    after = [r("NY", "A", True, 120, date(2026, 1, 14), "express"), r("NJ", "B")]
    d = diff.compute_diff(before, after, CFG, 1, 2)
    new = [i for i in d["items"] if i["type"] == "new_stockout"][0]
    assert new["severity"] == "high" and new["state"] == "NY" and new["drug"] == "A"
    assert new["before"]["order_now"] is False and new["after"] == {"order_now": True, "order_qty": 120.0,
                                                                    "stockout_date": "2026-01-14", "recommended": "express"}
    assert new["text"] == "NY A: now needs reordering (stock-out 2026-01-14), order 120 units"
    cl = [i for i in d["items"] if i["type"] == "cleared"][0]
    assert cl["severity"] == "low" and cl["state"] == "NJ"
    assert d["counts"]["new_stockout"] == 1 and d["counts"]["cleared"] == 1
    assert d["items"][0]["type"] == "new_stockout"                       # high severity first


def test_stockout_earlier_thresholds():
    before = [r("NY", "A", True, 100, date(2026, 3, 1)), r("NY", "B", True, 100, date(2026, 3, 1)),
              r("NY", "C", True, 100, date(2026, 3, 1)), r("NY", "D", True, 100, date(2026, 3, 1))]
    after = [r("NY", "A", True, 100, date(2026, 2, 22)),      # 7 days: not more than 7 -> nothing
             r("NY", "B", True, 100, date(2026, 2, 21)),      # 8 days -> medium
             r("NY", "C", True, 100, date(2026, 1, 15)),      # 45 days -> high
             r("NY", "D", True, 100, date(2026, 3, 20))]      # later -> nothing
    d = diff.compute_diff(before, after, CFG, 1, 2)
    items = {i["drug"]: i for i in d["items"] if i["type"] == "stockout_earlier"}
    assert set(items) == {"B", "C"}
    assert items["B"]["severity"] == "medium" and items["C"]["severity"] == "high"
    assert "45 days earlier (2026-03-01 -> 2026-01-15)" in items["C"]["text"]


def test_dates_as_iso_strings_are_accepted():
    d = diff.compute_diff([r("NY", "A", True, 100, "2026-03-01")], [r("NY", "A", True, 100, "2026-01-01T00:00:00")], CFG)
    assert types(d) == [("stockout_earlier", "NY", "A")]


def test_order_qty_change_thresholds_and_sign():
    before = [r("CA", "A", True, 100), r("CA", "B", True, 100), r("CA", "C", True, 100), r("CA", "D", True, 100),
              r("CA", "E", False, 0)]
    after = [r("CA", "A", True, 110), r("CA", "B", True, 111), r("CA", "C", True, 40), r("CA", "D", True, 260),
             r("CA", "E", False, 0)]
    d = diff.compute_diff(before, after, CFG, 2, 3)
    items = {i["drug"]: i for i in d["items"] if i["type"] == "order_qty_change"}
    assert set(items) == {"B", "C", "D"}                      # exactly 10 % is not "above"
    assert items["B"]["severity"] == "low" and items["C"]["severity"] == "medium" and items["D"]["severity"] == "medium"
    assert items["C"]["text"] == "CA C: order quantity 100 -> 40 units (-60%)"
    assert "+160%" in items["D"]["text"]


def test_order_qty_ignored_when_not_ordering_in_both():
    d = diff.compute_diff([r("CA", "A", False, 0)], [r("CA", "A", True, 500)], CFG)
    assert [i["type"] for i in d["items"]] == ["new_stockout"]


def test_mode_switch_severity():
    before = [r("NY", "A", True, 100, None, "standard"), r("NY", "B", True, 100, None, "express")]
    after = [r("NY", "A", True, 100, None, "express"), r("NY", "B", True, 100, None, "standard")]
    d = diff.compute_diff(before, after, CFG)
    items = {i["drug"]: i for i in d["items"]}
    assert items["A"]["type"] == "mode_switch" and items["A"]["severity"] == "high"
    assert items["B"]["severity"] == "medium" and items["B"]["text"] == "NY B: transport express -> standard"


def test_mode_switch_not_reported_when_order_disappears():
    d = diff.compute_diff([r("NY", "A", True, 100, None, "express")], [r("NY", "A", False, 0, None, None)], CFG)
    assert [i["type"] for i in d["items"]] == ["cleared"]


def test_series_added_and_removed():
    before = [r("NY", "A"), r("CA", "X", True, 10, date(2026, 1, 3), "express"), r("CA", "Y")]
    after = [r("NY", "A"), r("NJ", "N", True, 30, date(2026, 1, 9), "standard"), r("NJ", "M")]
    d = diff.compute_diff(before, after, CFG, 1, 2)
    assert d["counts"]["series_removed"] == 2 and d["counts"]["series_added"] == 2
    assert d["counts"]["new_stockout"] == 1                   # new series that needs ordering
    removed = [i for i in d["items"] if i["type"] == "series_removed"]
    assert {i["drug"] for i in removed} == {"X", "Y"} and all(i["severity"] == "medium" and i["after"] is None for i in removed)
    added = [i for i in d["items"] if i["type"] == "series_added"]
    assert all(i["severity"] == "low" and i["before"] is None for i in added)
    assert d["headline"] == "v2 vs v1: 1 new drug to reorder, 2 series removed, 2 series added."


def test_ordering_severity_then_type_then_key():
    before = [r("NY", "A"), r("NJ", "B"), r("CA", "C", True, 10)]
    after = [r("NY", "A", True, 10), r("NJ", "B", True, 10), r("CA", "C", False, 0), r("CA", "Z")]
    d = diff.compute_diff(before, after, CFG)
    assert types(d) == [("new_stockout", "NJ", "B"), ("new_stockout", "NY", "A"), ("cleared", "CA", "C"),
                        ("series_added", "CA", "Z")]
    assert d["severity_counts"] == {"high": 2, "medium": 0, "low": 2}


def test_max_items_truncates_but_counts_everything():
    before = [r("NY", f"D{i}") for i in range(10)]
    d = diff.compute_diff(before, [], {**CFG, "max_items": 3, "group_min": 99}, 1, 2)
    assert len(d["items"]) == 3 and d["total_items"] == 10 and d["truncated"] and d["counts"]["series_removed"] == 10
    assert d["headline"] == "v2 vs v1: 10 series removed."


def test_first_version_and_summary_of_and_defaults():
    f = diff.first_version(1)
    assert f["first_version"] is True and f["items"] == [] and f["to_version"] == 1 and "First version" in f["headline"]
    s = diff.summary_of(diff.compute_diff([r("NY", "A")], [], None, 1, 2))      # cfg None -> defaults
    assert "items" not in s and s["counts"]["series_removed"] == 1 and s["headline"].startswith("v2 vs v1")
    assert diff.summary_of(None) is None


def test_result_is_json_serialisable():
    import json
    d = diff.compute_diff([r("NY", "A", False, 0, date(2026, 2, 1))], [r("NY", "A", True, 1.25, date(2026, 1, 1), "express")], CFG)
    json.dumps(d)


def test_series_removed_grouped_per_state_above_group_min():
    before = [r("CA", f"D{i}") for i in range(6)] + [r("NY", "A"), r("NY", "B")]
    d = diff.compute_diff(before, [], {**CFG, "group_min": 5}, 1, 2, trigger="removed demand_CA.xlsx; added x.xlsx")
    ca = [i for i in d["items"] if i["state"] == "CA"]
    assert len(ca) == 1 and ca[0]["type"] == "series_removed" and ca[0]["drug"] is None and ca[0]["count"] == 6
    assert ca[0]["drugs"] == [f"D{i}" for i in range(6)]
    assert ca[0]["text"] == "CA: 6 series no longer in this version (demand_CA.xlsx removed)"
    assert len([i for i in d["items"] if i["state"] == "NY"]) == 2          # below the threshold: individual
    assert d["counts"]["series_removed"] == 8 and "8 series removed" in d["headline"]
    d2 = diff.compute_diff(before, [], {**CFG, "group_min": 5}, 1, 2)
    assert [i["text"] for i in d2["items"] if i["state"] == "CA"] == ["CA: 6 series no longer in this version"]


def test_series_added_grouped():
    after = [r("NJ", f"D{i}") for i in range(5)]
    d = diff.compute_diff([], after, {**CFG, "group_min": 5}, 1, 2, trigger="added demand_NJ.xlsx")
    assert [(i["type"], i["count"]) for i in d["items"]] == [("series_added", 5)]
    assert d["items"][0]["text"] == "NJ: 5 series new in this version (demand_NJ.xlsx added)"

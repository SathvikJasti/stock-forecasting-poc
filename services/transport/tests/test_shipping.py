import pytest

import shipping

BANDS = [{"max_mi": 150, "days": 1}, {"max_mi": 500, "days": 2}, {"max_mi": 1000, "days": 3}, {"max_mi": 99999, "days": 6}]
BENCH = {"truck": {"cost_per_ton_mile_usd": 0.27, "median_distance_mi": 73, "value_per_kg_usd": 65.0},
         "air": {"cost_per_ton_mile_usd": 1.54, "median_distance_mi": 679, "value_per_kg_usd": 65.0}}
CFG = {"kg_per_short_ton": 907.185, "express_days": 2, "lane_distance_policy": "shared_air_median",
       "ground_days_by_distance": BANDS}


@pytest.mark.parametrize("mi,days", [(0, 1), (150, 1), (151, 2), (500, 2), (679, 3), (1000, 3), (1001, 6), (3000, 6)])
def test_ground_days_bands(mi, days):
    assert shipping.ground_days(mi, BANDS) == days


def test_ground_days_errors():
    with pytest.raises(ValueError):
        shipping.ground_days(-1, BANDS)
    with pytest.raises(ValueError):
        shipping.ground_days(10**6, BANDS)


def test_shipment_tons():
    # 1,000,000 units * $0.50 = $500,000 / $65 per kg = 7692.3 kg / 907.185 = 8.4797 short tons
    assert shipping.shipment_tons(1_000_000, 0.5, 65) == pytest.approx(8.4797, abs=1e-3)
    assert shipping.shipment_tons(0, 0.5, 65) == 0


def test_shipment_tons_errors():
    with pytest.raises(ValueError):
        shipping.shipment_tons(1, 1, 0)
    with pytest.raises(ValueError):
        shipping.shipment_tons(-1, 1, 65)


def test_mode_cost():
    assert shipping.mode_cost(8.4797, 679, 1.54) == pytest.approx(8866.9, abs=1)
    assert shipping.mode_cost(0, 679, 1.54) == 0


def test_lane_distance_policies():
    assert shipping.lane_distances(BENCH, "shared_air_median") == (679, 679)
    assert shipping.lane_distances(BENCH, "per_mode") == (73, 679)
    with pytest.raises(ValueError):
        shipping.lane_distances(BENCH, "bogus")


def test_standard_recommended_when_it_arrives_before_stockout():
    r = shipping.transport_option(1_000_000, 0.5, 10, 30, BENCH, CFG)     # std = 10+3 = 13 <= 30
    assert r["recommended"] == "standard" and r["std_days"] == 13 and r["exp_days"] == 12
    assert r["express_still_late"] is False
    assert r["extra_cost_usd"] == pytest.approx(r["exp_cost_usd"] - r["std_cost_usd"])
    assert r["extra_cost_usd"] > 0                                         # air costs more per ton-mile


def test_express_recommended_when_standard_would_be_late():
    r = shipping.transport_option(1_000_000, 0.5, 10, 12, BENCH, CFG)     # std 13 > 12 >= exp 12
    assert r["recommended"] == "express" and r["express_still_late"] is False


def test_express_recommended_but_still_late_is_flagged():
    r = shipping.transport_option(1_000_000, 0.5, 10, 5, BENCH, CFG)      # even express (12) misses day 5
    assert r["recommended"] == "express" and r["express_still_late"] is True


def test_boundary_standard_arrives_on_stockout_day():
    r = shipping.transport_option(1_000_000, 0.5, 10, 13, BENCH, CFG)
    assert r["recommended"] == "standard"


def test_no_stockout_means_standard():
    r = shipping.transport_option(1_000_000, 0.5, 10, None, BENCH, CFG)
    assert r["recommended"] == "standard" and r["express_still_late"] is False


def test_per_mode_policy_matches_original_spec_and_makes_express_never_faster():
    cfg = {**CFG, "lane_distance_policy": "per_mode"}
    r = shipping.transport_option(1_000_000, 0.5, 10, 11, BENCH, cfg)     # truck 73mi = 1 day -> std 11, express 12
    assert r["std_days"] == 11 and r["exp_days"] == 12 and r["recommended"] == "standard"


def test_zero_order_costs_nothing():
    r = shipping.transport_option(0, 0.5, 10, 30, BENCH, CFG)
    assert r["std_cost_usd"] == 0 and r["exp_cost_usd"] == 0 and r["extra_cost_usd"] == 0

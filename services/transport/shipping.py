"""Transport maths: pure functions, no I/O, no LLM. Formulas from CLAUDE.md.

  tons       = order_qty * unit_price / value_per_kg / 907.185          (US short tons, matches BTS ton-miles)
  cost(mode) = tons * distance_mi * cost_per_ton_mile(mode)
  standard arrival = lead_time_days + ground_days(distance);   express arrival = lead_time_days + express_days
  recommend standard if standard arrival <= days until stockout, else express;  extra_cost = express - standard

Distances: see transport.lane_distance_policy in settings.yaml (shared reference lane vs each mode's own median).
Costs are national-average benchmarks, not quotes.
"""
from typing import Optional


def ground_days(distance_mi: float, bands: list[dict]) -> int:
    """Days of ground transit for a distance, from bands [{max_mi, days}] (smallest band whose max_mi >= distance)."""
    if distance_mi < 0:
        raise ValueError("distance cannot be negative")
    for b in sorted(bands, key=lambda b: b["max_mi"]):
        if distance_mi <= b["max_mi"]:
            return int(b["days"])
    raise ValueError("no distance band covers this distance")


def shipment_tons(order_qty: float, unit_price: float, value_per_kg: float, kg_per_short_ton: float = 907.185) -> float:
    """Weight of an order in short tons, from its dollar value and the benchmark value per kg."""
    if order_qty < 0 or unit_price < 0:
        raise ValueError("order_qty and unit_price cannot be negative")
    if value_per_kg <= 0:
        raise ValueError("value_per_kg must be positive")
    return order_qty * unit_price / value_per_kg / kg_per_short_ton


def mode_cost(tons: float, distance_mi: float, cost_per_ton_mile: float) -> float:
    return tons * distance_mi * cost_per_ton_mile


def lane_distances(benchmarks: dict, policy: str) -> tuple[float, float]:
    """(standard/truck distance, express/air distance) in miles under the chosen policy."""
    truck, air = benchmarks["truck"]["median_distance_mi"], benchmarks["air"]["median_distance_mi"]
    if policy == "shared_air_median":
        return air, air
    if policy == "per_mode":
        return truck, air
    raise ValueError(f"unknown lane_distance_policy '{policy}'")


def transport_option(order_qty: float, unit_price: float, lead_time_days: int, days_until_stockout: Optional[int],
                     benchmarks: dict, tcfg: dict) -> dict:
    """Standard vs express for one order. benchmarks = {'truck': {...}, 'air': {...}} rows of transport_benchmarks."""
    tons = shipment_tons(order_qty, unit_price, benchmarks["truck"]["value_per_kg_usd"], tcfg["kg_per_short_ton"])
    d_std, d_exp = lane_distances(benchmarks, tcfg["lane_distance_policy"])
    std_days = lead_time_days + ground_days(d_std, tcfg["ground_days_by_distance"])
    exp_days = lead_time_days + int(tcfg["express_days"])
    std_cost = mode_cost(tons, d_std, benchmarks["truck"]["cost_per_ton_mile_usd"])
    exp_cost = mode_cost(tons, d_exp, benchmarks["air"]["cost_per_ton_mile_usd"])
    standard_ok = days_until_stockout is None or std_days <= days_until_stockout
    return {
        "tons": tons,
        "std_days": std_days, "std_cost_usd": std_cost,
        "exp_days": exp_days, "exp_cost_usd": exp_cost,
        "recommended": "standard" if standard_ok else "express",
        "extra_cost_usd": exp_cost - std_cost,
        "days_until_stockout": days_until_stockout,
        # even express arrives after the stock-out: the order is late whatever the mode
        "express_still_late": days_until_stockout is not None and exp_days > days_until_stockout,
    }

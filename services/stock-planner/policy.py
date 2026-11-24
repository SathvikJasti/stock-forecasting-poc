"""Stock policy maths: pure functions, no I/O, no LLM. Formulas from CLAUDE.md.

  d      = P50_quarter / quarter_days            d90 = P90_quarter / quarter_days
  sigma_quarter = (P90 - P10) / (2 * 1.2816);    sigma_day = sigma_quarter / sqrt(quarter_days)
  SS     = z * sigma_day * sqrt(L)               (L = lead_time_days, z from the service level)
  ROP    = d * L + SS
  S      = ROP + d * review_days                 (order-up-to level)
  order_now = on_hand <= ROP  (and something to order);  order_qty = max(0, S - on_hand)
  stockout_date = as_of + on_hand / d90
"""
from datetime import date, timedelta
from math import floor, sqrt
from statistics import NormalDist
from typing import Optional


def z_for_service_level(service_level: float) -> float:
    if not 0.5 <= service_level < 1:
        raise ValueError("service_level must be in [0.5, 1)")
    return NormalDist().inv_cdf(service_level)


def daily_rate(quarter_total: float, quarter_days: int = 91) -> float:
    if quarter_total < 0:
        raise ValueError("forecast cannot be negative")
    return quarter_total / quarter_days


def sigma_day(p10: float, p90: float, quarter_days: int = 91, z_p10_p90: float = 1.2816) -> float:
    if p90 < p10:
        raise ValueError("p90 below p10")
    return (p90 - p10) / (2 * z_p10_p90) / sqrt(quarter_days)


def safety_stock(z: float, sigma_d: float, lead_time_days: float) -> float:
    if lead_time_days < 0:
        raise ValueError("lead time cannot be negative")
    return z * sigma_d * sqrt(lead_time_days)


def reorder_point(d: float, lead_time_days: float, ss: float) -> float:
    return d * lead_time_days + ss


def order_up_to(rop: float, d: float, review_days: float) -> float:
    return rop + d * review_days


def stockout_date(as_of: date, on_hand: float, d90: float) -> Optional[date]:
    """Date the stock runs out at the P90 (high) demand rate; None when demand is zero (never)."""
    if on_hand < 0:
        raise ValueError("on_hand cannot be negative")
    if d90 <= 0:
        return None
    return as_of + timedelta(days=floor(on_hand / d90))


def plan_for(on_hand: float, lead_time_days: int, p10: float, p50: float, p90: float, as_of: date, *,
             service_level: float = 0.95, review_days: int = 30, quarter_days: int = 91,
             z_p10_p90: float = 1.2816) -> dict:
    """Full plan for one drug x state from next-quarter P10/P50/P90 and current stock."""
    if on_hand < 0:
        raise ValueError("on_hand cannot be negative")
    z = z_for_service_level(service_level)
    d, d90 = daily_rate(p50, quarter_days), daily_rate(p90, quarter_days)
    ss = safety_stock(z, sigma_day(p10, p90, quarter_days, z_p10_p90), lead_time_days)
    rop = reorder_point(d, lead_time_days, ss)
    s = order_up_to(rop, d, review_days)
    qty = max(0.0, s - on_hand)
    return {
        "avg_monthly_use": p50 / 3,
        "safety_stock": ss,
        "reorder_point": rop,
        "order_now": on_hand <= rop and qty > 0,   # nothing to buy (e.g. zero demand and no stock) is not an order
        "order_qty": qty if on_hand <= rop else 0.0,
        "stockout_date": stockout_date(as_of, on_hand, d90),
        "order_up_to": s,
    }

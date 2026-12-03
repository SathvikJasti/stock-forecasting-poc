"""Pure data shaping for the Dashboard tab (display only: every number comes from the orchestrator, nothing is computed here
beyond sorting, filtering, capping and formatting)."""

MODE_STANDARD, MODE_EXPRESS, MODE_NONE = "Standard", "Express", "No order"


# ----------------------------------------------------------------------------- formatting

def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def fmt_int(v) -> str:
    v = _num(v)
    return "–" if v is None else f"{v:,.0f}"


def fmt_money(v) -> str:
    """$1.2M, $12.3K, $950."""
    v = _num(v)
    if v is None:
        return "–"
    sign, a = ("-" if v < 0 else ""), abs(v)
    if a >= 1e9:
        return f"{sign}${a / 1e9:.1f}B"
    if a >= 1e6:
        return f"{sign}${a / 1e6:.1f}M"
    if a >= 1e4:
        return f"{sign}${a / 1e3:.1f}K"
    return f"{sign}${a:,.0f}"


def caveat_banner(notes: dict) -> str:
    """'Stock levels are SIMULATED · transport costs: benchmark: ... , not quotes' (same wording as the Files tab)."""
    t = str(notes.get("transport") or "").strip()
    if t and "not quotes" not in t.lower():
        t += ", not quotes"
    return " · ".join(x for x in (str(notes.get("stock") or "").strip(), f"transport costs: {t}" if t else "") if x)


def chart_date(v):
    """A date for a Vega-Lite temporal field, read as LOCAL midnight. A bare 'YYYY-MM-DD' is parsed by JavaScript as UTC
    midnight and then shown in the viewer's time zone, i.e. one day early anywhere west of UTC (Jan 02 drawn as Jan 01)."""
    if isinstance(v, str) and len(v) == 10:
        return v + "T00:00:00"
    return v


def fmt_timestamp(v) -> str:
    """'2026-12-03T16:41:51.66+00:00' -> '2026-12-03 16:41 UTC' (as stored; no time-zone conversion)."""
    if not isinstance(v, str) or len(v) < 16:
        return v or ""
    return v[:10] + " " + v[11:16] + (" UTC" if v.endswith(("+00:00", "Z")) else "")


def fmt_pct(v, digits: int = 1) -> str:
    """Input is a fraction (0.092 -> 9.2%)."""
    v = _num(v)
    return "–" if v is None else f"{v * 100:.{digits}f}%"



def delta_text(key: str, v) -> str | None:
    """Delta for a what-if tile ('+3', '-$1.2M', '+0.5 pts'); None when zero so st.metric shows no arrow."""
    v = _num(v)
    if v is None or v == 0:
        return None
    if key in ("extra_express_cost_usd", "order_value_usd"):
        return ("+" if v > 0 else "") + fmt_money(v)
    if key == "median_wape":
        return ("+" if v > 0 else "") + f"{v * 100:.1f} pts"
    return ("+" if v > 0 else "") + f"{v:,.0f}"


def kpi_text(key: str, v) -> str:
    if key in ("extra_express_cost_usd", "order_value_usd"):
        return fmt_money(v)
    if key == "median_wape":
        return fmt_pct(v)
    return fmt_int(v)


def stockout_label(window_days: int) -> str:
    return f"Possible stock-outs ≤{window_days} days"


# (key, label, help) in display order; label sentence case, no trailing colon
def kpi_defs(window_days: int = 30) -> list[tuple[str, str, str]]:
    return [
        ("order_now", "Drugs to order now", "Series at or below the reorder point"),
        ("stockouts_30d", stockout_label(window_days), "High-demand case: stock-out dates assume P90 demand, while 'order now' uses the reorder point, so this can be larger than drugs to order now. Stock levels are SIMULATED."),
        ("express", "Express shipments", "Reorders where standard shipping would arrive after the stock-out"),
        ("extra_express_cost_usd", "Extra cost of express", "Express minus standard, benchmark: US national freight averages (BTS, CFS 2022), not quotes"),
        ("order_value_usd", "Order value", "Order quantity x unit price (unit price is SIMULATED)"),
        ("median_wape", "Median backtest WAPE", "Median error of the forecast on each series' held-out last 4 quarters"),
        ("series", "Series", "Drug x state combinations in the plan"),
    ]


# what-if tiles: key -> True when an increase is bad (delta shown red); None = neutral
WHATIF_KEYS = [("order_now", True), ("stockouts_30d", True), ("express", True), ("extra_express_cost_usd", True),
               ("order_value_usd", True), ("series", None)]


def kpi_tiles(kpis: dict, window_days: int = 30) -> list[dict]:
    return [{"key": k, "label": label, "value": kpi_text(k, (kpis or {}).get(k)), "help": h} for k, label, h in kpi_defs(window_days)]


def state_tiles(states: list[dict]) -> list[dict]:
    return [{"state": s.get("state", "?"), "series": fmt_int(s.get("series")), "order_now": fmt_int(s.get("order_now")),
             "express": fmt_int(s.get("express")), "stockouts_30d": fmt_int(s.get("stockouts_30d"))} for s in states or []]


# ----------------------------------------------------------------------------- chart helpers

def drug_label(row: dict) -> str:
    return f"{row.get('state', '?')} · {row.get('drug', '?')}"


def mode_of(row: dict) -> str:
    rec = (row.get("recommended") or "").strip().lower()
    if rec == "express":
        return MODE_EXPRESS
    if rec == "standard":
        return MODE_STANDARD
    return MODE_NONE


def timeline_rows(stockouts: list[dict], window_days: int = 30, max_rows: int = 40) -> list[dict]:
    """Rows with a stock-out date that fall inside the window or need an order now; earliest first; capped."""
    rows = []
    for r in stockouts or []:
        if not r.get("stockout_date"):
            continue
        days = _num(r.get("days_until_stockout"))
        if not (r.get("order_now") or (days is not None and days <= window_days)):
            continue
        rows.append({"label": drug_label(r), "state": r.get("state"), "drug": r.get("drug"), "stockout_date": r["stockout_date"],
                     "days_until_stockout": days, "order_now": bool(r.get("order_now")), "mode": mode_of(r),
                     "order_qty": _num(r.get("order_qty"))})
    rows.sort(key=lambda x: (x["stockout_date"], x["label"]))
    return rows[:max_rows]


def series_options(dash: dict) -> dict[str, list[str]]:
    """state -> sorted drugs, from every list in the dashboard payload that names a state and drug."""
    out: dict[str, set] = {}
    for key in ("stockouts", "transport", "risks"):
        for r in dash.get(key) or []:
            if r.get("state") and r.get("drug"):
                out.setdefault(r["state"], set()).add(r["drug"])
    return {s: sorted(d) for s, d in sorted(out.items())}


def default_series(dash: dict, options: dict[str, list[str]]) -> tuple[str, str] | None:
    """First transport (reorder) row, else first stock-out, else first option."""
    for key in ("transport", "stockouts", "risks"):
        for r in dash.get(key) or []:
            if r.get("state") in options and r.get("drug") in options[r["state"]]:
                return r["state"], r["drug"]
    for s, ds in options.items():
        if ds:
            return s, ds[0]
    return None


def fan_data(series: dict) -> dict:
    """History rows, forecast rows (p10/p50/p90) and the forecast start (first forecast quarter)."""
    hist = [{"quarter_start": h["quarter_start"], "units": h.get("units"), "series": "History (actual units)"} for h in series.get("history") or []
            if h.get("quarter_start") and _num(h.get("units")) is not None]
    fc = [{"quarter_start": f["quarter_start"], "p10": f.get("p10"), "p50": f.get("p50"), "p90": f.get("p90")}
          for f in series.get("forecast") or [] if f.get("quarter_start")]
    return {"history": hist, "forecast": fc, "forecast_start": fc[0]["quarter_start"] if fc else None}


def transport_rows(transport: list[dict], max_rows: int = 30) -> list[dict]:
    """Drugs being reordered, most urgent first (fewest days until stock-out)."""
    rows = [r for r in transport or [] if r.get("recommended")]
    rows = sorted(rows, key=lambda r: (_num(r.get("days_until_stockout")) if _num(r.get("days_until_stockout")) is not None else 1e9, drug_label(r)))
    return rows[:max_rows]


def transport_dots(rows: list[dict]) -> list[dict]:
    """Three marks per drug on one day axis: standard arrival, express arrival, days until stock-out."""
    out = []
    for r in rows:
        lab = drug_label(r)
        for measure, key in (("Standard arrival", "std_days"), ("Express arrival", "exp_days"), ("Days until stock-out", "days_until_stockout")):
            v = _num(r.get(key))
            if v is not None:
                out.append({"label": lab, "measure": measure, "days": v})
    return out


def transport_table(rows: list[dict]) -> list[dict]:
    return [{"Drug": drug_label(r), "Recommended": mode_of(r), "Standard days": _num(r.get("std_days")), "Express days": _num(r.get("exp_days")),
             "Standard cost": fmt_money(r.get("std_cost_usd")), "Express cost": fmt_money(r.get("exp_cost_usd")),
             "Extra cost of express": fmt_money(r.get("extra_cost_usd")),
             "Still late": "Yes" if r.get("express_still_late") else ""} for r in rows]


def risk_table(risks: list[dict], max_rows: int = 15) -> list[dict]:
    return [{"Drug": drug_label(r), "Stock-out date": r.get("stockout_date"), "Days until stock-out": _num(r.get("days_until_stockout")),
             "Order now": "Yes" if r.get("order_now") else "", "Order quantity": round(_num(r.get("order_qty")) or 0),
             "Shipping": mode_of(r)} for r in (risks or [])[:max_rows]]


def trend_rows(trend: list[dict]) -> list[dict]:
    return [{"version": f"v{t.get('version')}", "order_now": t.get("order_now"), "express": t.get("express"), "series": t.get("series"),
             "finished_at": fmt_timestamp(t.get("finished_at"))} for t in sorted(trend or [], key=lambda t: t.get("version") or 0)]


def quality_rows(quality: list[dict]) -> list[dict]:
    out = []
    for q in quality or []:
        quar = q.get("rows_quarantined") or 0
        reasons = q.get("top_reasons") or []
        if isinstance(reasons, dict):
            reasons = [f"{k} ({v})" for k, v in reasons.items()]
        elif reasons and isinstance(reasons[0], dict):
            reasons = [f"{x.get('reason')} ({x.get('count')})" if x.get("count") is not None else str(x.get("reason")) for x in reasons]
        out.append({"File": q.get("name"), "Kind": q.get("kind"), "Rows loaded": q.get("rows_loaded"),
                    "Quarantined": "✓ none" if quar == 0 else str(quar), "Mapping": q.get("mapping_source"),
                    "Top reasons": "; ".join(str(x) for x in reasons[:3]) if quar else ""})
    return out


# ----------------------------------------------------------------------------- what-if

def whatif_request(service_level, review_days, lead_delta, demand_pct) -> dict:
    return {"service_level": service_level, "review_days": review_days, "lead_time_delta_days": lead_delta,
            "demand_scale": round(1 + demand_pct / 100, 4)}


def whatif_tiles(res: dict, window_days: int = 30) -> list[dict]:
    """Scenario value with a delta vs baseline for each KPI. `inverse`: an increase is bad."""
    base, scen, delta = (res.get(k) or {} for k in ("baseline", "scenario", "delta"))
    b, s, d = (x.get("kpis", x) if isinstance(x, dict) else {} for x in (base, scen, delta))
    labels = {k: lab for k, lab, _ in kpi_defs(window_days)}
    out = []
    for key, bad_up in WHATIF_KEYS:
        out.append({"key": key, "label": labels[key], "scenario": kpi_text(key, s.get(key)), "baseline": kpi_text(key, b.get(key)),
                    "delta": delta_text(key, d.get(key)), "inverse": bool(bad_up)})
    return out


def _side(x: dict | None) -> str:
    x = x or {}
    parts = []
    if x.get("order_now") is not None:
        parts.append("order" if x["order_now"] else "no order")
    if x.get("order_qty") is not None:
        parts.append(f"qty {x['order_qty']:,.0f}")
    if x.get("recommended"):
        parts.append(str(x["recommended"]))
    if x.get("stockout_date"):
        parts.append(f"stock-out {x['stockout_date']}")
    return ", ".join(parts) or "–"


KIND_LABELS = {"decision": "Decision", "quantity": "Quantity"}


def date_only_count(changed: list[dict]) -> int:
    return sum(1 for c in changed or [] if c.get("kind") == "date")


def changed_rows(changed: list[dict], max_rows: int = 200) -> list[dict]:
    """Rows whose decision or order quantity changed (date-only moves are counted separately, see date_only_count)."""
    keep = [c for c in changed or [] if c.get("kind") != "date"]
    return [{"Drug": drug_label(c), "Change": KIND_LABELS.get(c.get("kind"), ""), "Before": _side(c.get("before")), "After": _side(c.get("after"))}
            for c in keep[:max_rows]]


# ----------------------------------------------------------------------------- ask about this chart

def cap_rows(rows: list[dict], max_rows: int) -> list[dict]:
    return list(rows or [])[:max(0, int(max_rows))]


def display_number(v):
    """Chart numbers as shown to people: units and dollars as whole numbers (25253509.93 -> 25253510), small values to 3
    decimals. Rounding for display only, so the chat repeats readable numbers instead of float noise."""
    if isinstance(v, float):
        return int(round(v)) if abs(v) >= 100 else round(v, 3)
    if isinstance(v, dict):
        return {k: display_number(x) for k, x in v.items()}
    if isinstance(v, list):
        return [display_number(x) for x in v]
    return v


def chart_context(chart: str, title: str, rows: list[dict], notes: dict | None, max_rows: int) -> dict:
    """Chat context sent with 'Ask about this chart': the chart's own data (capped, numbers rounded for display) plus the
    caveat notes."""
    capped = display_number(cap_rows(rows, max_rows))
    return {"chart": chart, "title": title, "rows": capped, "rows_total": len(rows or []), "notes": display_number(notes or {})}


def chart_question(title: str) -> str:
    return f"Explain this chart for a stakeholder: {title}"

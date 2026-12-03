"""Summary workbook (openpyxl). Pure: takes plain dicts/lists, returns bytes. No BigQuery, no LLM.

Tabs: "Stock plan" (one row per drug x state, last line = transport summary), "Forecast detail", "Sources and assumptions".
For a workspace version (version_info given) three more tabs follow "Stock plan": "What changed" (diff items, colored by
severity), "Files in this version", "Data quality"; the workspace title and version go in every sheet's print header.
US data only. Stock columns are SIMULATED and labelled so; transport numbers are labelled as benchmarks, not quotes.
"""
import io
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

SIM_FILL = PatternFill("solid", fgColor="FFF2CC")       # light yellow: SIMULATED columns
HEAD_FILL = PatternFill("solid", fgColor="D9E1F2")
BOLD = Font(bold=True)
USD, NUM, PCT, DATE = '"$"#,##0.00', "#,##0", "0.0%", "yyyy-mm-dd"

# (header, row key, number format, simulated?)
PLAN_COLUMNS = [
    ("Product", "drug", None, False),
    ("State", "state", None, False),
    ("Stock on hand (SIMULATED)", "on_hand", NUM, True),
    ("Avg monthly use", "avg_monthly_use", NUM, False),
    ("Next quarter forecast P50", "p50", NUM, False),
    ("Next quarter P10", "p10", NUM, False),
    ("Next quarter P90", "p90", NUM, False),
    ("Backtest WAPE", "backtest_wape", PCT, False),
    ("Safety stock", "safety_stock", NUM, False),
    ("Reorder point", "reorder_point", NUM, False),
    ("Order now", "order_now", None, False),
    ("Order qty", "order_qty", NUM, False),
    ("Stockout date", "stockout_date", DATE, False),
    ("Current min (SIMULATED)", "current_min", NUM, True),
    ("Current max (SIMULATED)", "current_max", NUM, True),
    ("Standard days", "std_days", "0", False),
    ("Standard cost (USD, benchmark)", "std_cost_usd", USD, False),
    ("Express days", "exp_days", "0", False),
    ("Express cost (USD, benchmark)", "exp_cost_usd", USD, False),
    ("Recommended", "recommended", None, False),
    ("Extra cost of express (USD, benchmark)", "extra_cost_usd", USD, False),
]


def transport_summary_line(plan_rows: list[dict]) -> str:
    express = [r for r in plan_rows if r.get("recommended") == "express"]
    standard = [r for r in plan_rows if r.get("recommended") == "standard"]
    extra = sum(r["extra_cost_usd"] for r in express)
    shown = Decimal(str(extra)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)      # 300.5 -> 301, not banker's 300
    return (f"Transport: {len(express)} by express, {len(standard)} by standard; "
            f"extra cost of express ${shown:,} (benchmark: US national freight averages).")


def sort_plan(rows: list[dict]) -> list[dict]:
    """Reorder-now rows first (earliest stockout first), then the rest by state and product."""
    far = datetime.max.date()
    return sorted(rows, key=lambda r: (not r["order_now"], r["stockout_date"] or far if r["order_now"] else far,
                                       r["state"], r["drug"]))


def _put(ws, row, col, value, fmt=None, fill=None):
    c = ws.cell(row=row, column=col, value=value)
    if fmt:
        c.number_format = fmt
    if fill:
        c.fill = fill
    return c


def build_summary_xlsx(plan_rows: list[dict], forecast_rows: list[dict], meta: dict,
                       version_info: dict | None = None) -> bytes:
    """meta: run_id, as_of, service_level, review_days, benchmark_label, forecast_model, express_days, lane_distance_mi,
    lane_policy, ground_note, generated_at (optional).
    version_info (workspace versions only): workspace_id, title, version, files (workspace_files rows), overlaps
    (assemble_run overlaps), diff (diff.compute_diff / diff.first_version)."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Stock plan"
    rows = sort_plan(plan_rows)

    for j, (h, _, _, sim) in enumerate(PLAN_COLUMNS, start=1):
        c = _put(ws, 1, j, h, fill=SIM_FILL if sim else HEAD_FILL)
        c.font = BOLD
        c.alignment = Alignment(wrap_text=True, vertical="center")
        ws.column_dimensions[get_column_letter(j)].width = 14 if j > 2 else 16
    ws.row_dimensions[1].height = 45
    for i, r in enumerate(rows, start=2):
        for j, (_, key, fmt, sim) in enumerate(PLAN_COLUMNS, start=1):
            v = r.get(key)
            if key == "order_now":
                v = "YES" if v else "no"
            _put(ws, i, j, v, fmt, SIM_FILL if sim else None)
    ws.freeze_panes = "C2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(PLAN_COLUMNS))}{len(rows) + 1}"
    last = len(rows) + 3                                   # one blank row, then the transport summary as the last line
    c = _put(ws, last, 1, transport_summary_line(rows))
    c.font = BOLD

    if version_info:
        _version_tabs(wb, version_info)

    fd = wb.create_sheet("Forecast detail")
    heads = ["Product", "State", "Quarter start", "P10", "P50", "P90"]
    for j, h in enumerate(heads, start=1):
        c = _put(fd, 1, j, h, fill=HEAD_FILL)
        c.font = BOLD
        fd.column_dimensions[get_column_letter(j)].width = 16
    for i, r in enumerate(sorted(forecast_rows, key=lambda r: (r["drug"], r["state"], r["quarter_start"])), start=2):
        for j, (k, fmt) in enumerate([("drug", None), ("state", None), ("quarter_start", DATE), ("p10", NUM), ("p50", NUM),
                                      ("p90", NUM)], start=1):
            _put(fd, i, j, r[k], fmt)
    fd.freeze_panes = "A2"

    sa = wb.create_sheet("Sources and assumptions")
    sa.column_dimensions["A"].width = 34
    sa.column_dimensions["B"].width = 120
    gen = meta.get("generated_at") or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        ("Run", f"{meta['run_id']} (generated {gen})"),
        *([("Workspace", version_title(version_info))] if version_info else []),
        ("", ""),
        ("DATA SOURCES", ""),
        ("Demand", "CMS Medicaid State Drug Utilization Data (SDUD), NY, NJ and CA, quarterly 2015 Q1 to 2025 Q4; "
                   "fee-for-service and managed-care utilization summed. Real, public US data."),
        ("Stock levels", "SIMULATED. On-hand stock, lead times, current min and max are synthetic values generated for "
                         "demonstration. They are not real inventory. Columns are shaded and labelled SIMULATED."),
        ("Freight cost and distance", "US Census Bureau / BTS Commodity Flow Survey 2022, pharmaceutical products (SCTG 21): "
                                      "weighted median distance by mode and value per kg; BTS Table 3-21 average freight revenue "
                                      "per ton-mile (2022, truck and domestic air)."),
        ("Transit days", "Carrier service standards, assumed typical values (not carrier quotes): " + meta["ground_note"] +
                         f"; express (air) {meta['express_days']} days after the supplier lead time."),
        ("", ""),
        ("METHOD", ""),
        ("Forecast", f"BigQuery AI.FORECAST with {meta['forecast_model']}, next 4 quarters per drug and state; P10 and P90 "
                     "are the 80% prediction interval, P50 the median. Quantiles are ordered P10 <= P50 <= P90."),
        ("Backtest WAPE", "Each series' last 4 quarters are held out and forecast from earlier data; WAPE = sum of absolute "
                          "errors / sum of actuals. Lower is better."),
        ("Planning date", f"{meta['as_of']} (first day after the last actual quarter). Stockout dates are relative to it."),
        ("Daily demand d", "next-quarter P50 / 91; high-demand rate d90 = next-quarter P90 / 91"),
        ("Safety stock", f"z x sigma_day x sqrt(lead time), z = {meta['z']:.3f} for a {meta['service_level']:.0%} service "
                         "level; sigma_day = ((P90 - P10) / (2 x 1.2816)) / sqrt(91)"),
        ("Reorder point", "d x lead time + safety stock"),
        ("Order now / order qty", f"Order now when stock on hand <= reorder point. Order quantity = (reorder point + d x "
                                  f"{meta['review_days']} review days) - stock on hand."),
        ("Stockout date", "planning date + stock on hand / d90"),
        ("Transport", "tons = order qty x unit price / value per kg / 907.185; cost = tons x distance x cost per ton-mile. "
                      f"Both modes are priced on one reference lane of {meta['lane_distance_mi']:.0f} miles "
                      f"({meta['lane_policy']}). Standard arrival = lead time + ground days; express arrival = lead time + "
                      f"{meta['express_days']} days. Standard is recommended if it arrives on or before the stockout date, "
                      "otherwise express."),
        ("", ""),
        ("CAVEATS", ""),
        ("Benchmarks, not quotes", meta["benchmark_label"] + ". Costs are national averages for planning comparison only."),
        ("Product names", "SDUD product names are truncated to 10 characters by the source."),
    ]
    for i, (a, b) in enumerate(lines, start=1):
        ca, cb = sa.cell(row=i, column=1, value=a), sa.cell(row=i, column=2, value=b)
        cb.alignment = Alignment(wrap_text=True, vertical="top")
        ca.alignment = Alignment(vertical="top")
        if a and not b:
            ca.font = BOLD
        elif a:
            ca.font = BOLD
    if version_info:
        for sh in wb.worksheets:
            sh.oddHeader.center.text = version_title(version_info)[:250]
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ------------------------------------------------------------------ workspace version tabs

SEVERITY_FILL = {"high": PatternFill("solid", fgColor="F8CBAD"), "medium": PatternFill("solid", fgColor="FFE699"),
                 "low": PatternFill("solid", fgColor="E2EFDA")}
TYPE_LABEL = {"new_stockout": "New reorder", "cleared": "Reorder cleared", "stockout_earlier": "Stock-out earlier",
              "order_qty_change": "Order quantity changed", "mode_switch": "Transport switch",
              "series_added": "Series added", "series_removed": "Series removed"}


def version_title(vi: dict) -> str:
    name = vi.get("title") or vi.get("workspace_id")
    return f"Workspace: {name} ({vi.get('workspace_id')}), version v{vi.get('version')}"


def _state_text(s: dict | None) -> str:
    if not s:
        return ""
    parts = ["order now" if s.get("order_now") else "no order"]
    if s.get("order_now") and s.get("order_qty") is not None:
        parts.append(f"qty {s['order_qty']:,.0f}")
    if s.get("stockout_date"):
        parts.append(f"stock-out {s['stockout_date']}")
    if s.get("recommended"):
        parts.append(s["recommended"])
    return ", ".join(parts)


def _heads(ws, row: int, heads: list[tuple[str, int]]) -> None:
    for j, (h, width) in enumerate(heads, start=1):
        c = _put(ws, row, j, h, fill=HEAD_FILL)
        c.font = BOLD
        c.alignment = Alignment(wrap_text=True, vertical="center")
        ws.column_dimensions[get_column_letter(j)].width = width


def _title(ws, vi: dict, text: str) -> None:
    _put(ws, 1, 1, version_title(vi)).font = BOLD
    _put(ws, 2, 1, text)


def _version_tabs(wb, vi: dict) -> None:
    files = [f for f in (vi.get("files") or []) if f]
    d = vi.get("diff") or {}

    wc = wb.create_sheet("What changed")
    if d.get("first_version"):
        _title(wc, vi, "First version: nothing to compare yet.")
    else:
        _title(wc, vi, f"Compared with v{d.get('from_version')}. {d.get('headline', '')}")
    _heads(wc, 4, [("Severity", 10), ("Change", 22), ("State", 8), ("Product", 14), ("What changed", 60),
                   ("Before", 40), ("After", 40)])
    for i, it in enumerate(d.get("items") or [], start=5):
        fill = SEVERITY_FILL.get(it.get("severity"))
        vals = [it.get("severity"), TYPE_LABEL.get(it.get("type"), it.get("type")), it.get("state"),
                it.get("drug") or ", ".join(it.get("drugs") or []),      # grouped items list their drugs
                it.get("text"), _state_text(it.get("before")), _state_text(it.get("after"))]
        for j, v in enumerate(vals, start=1):
            _put(wc, i, j, v, fill=fill if j == 1 else None)
    if d.get("truncated"):
        _put(wc, wc.max_row + 2, 1, f"Showing {len(d.get('items') or [])} of {d.get('total_items')} changes "
                                    "(highest severity first).")
    wc.freeze_panes = "A5"

    ff = wb.create_sheet("Files in this version")
    _title(ff, vi, f"{len(files)} file(s) used in this version, in the order they were added (a later file wins on "
                   "overlapping rows). Stock levels are SIMULATED.")
    _heads(ff, 4, [("File", 34), ("Kind", 10), ("States", 12), ("Rows loaded", 12), ("Rows quarantined", 12),
                   ("Mapping source", 16), ("File id", 20)])
    for i, f in enumerate(files, start=5):
        q = f.get("quality") or {}
        vals = [f.get("name"), f.get("kind"), ", ".join(f.get("states") or []), f.get("rows_loaded"),
                f.get("rows_quarantined"), (q.get("mapping") or {}).get("source"), f.get("file_id")]
        for j, v in enumerate(vals, start=1):
            _put(ff, i, j, v, NUM if j in (4, 5) else None)
    ff.freeze_panes = "A5"

    dq = wb.create_sheet("Data quality")
    _title(dq, vi, "How each file was read: column mapping, quarantined rows and why.")
    _heads(dq, 4, [("File", 34), ("Rows quarantined", 12), ("Quarantine reasons", 50), ("Column mapping", 70),
                   ("Note", 50)])
    for i, f in enumerate(files, start=5):
        q = f.get("quality") or {}
        reasons = "; ".join(f"{k}: {v}" for k, v in (q.get("quarantine_reasons") or {}).items())
        fields = (q.get("mapping") or {}).get("fields") or {}
        mapping = "; ".join(f"{t} <- {(m or {}).get('header')}" +
                            (f" ({float(m['confidence']):.2f})" if (m or {}).get("confidence") is not None else "")
                            for t, m in fields.items())
        vals = [f.get("name"), f.get("rows_quarantined"), reasons or "none", mapping, q.get("message")]
        for j, v in enumerate(vals, start=1):
            c = _put(dq, i, j, v, NUM if j == 2 else None)
            c.alignment = Alignment(wrap_text=True, vertical="top")
    overlaps = vi.get("overlaps") or []
    if overlaps:
        names = {f.get("file_id"): f.get("name") for f in files}
        r = dq.max_row + 2
        _put(dq, r, 1, "Overlapping rows (the later file wins)").font = BOLD
        for k, o in enumerate(overlaps, start=r + 1):
            keys = o.get("keys")
            n = len(keys) if isinstance(keys, list) else keys
            _put(dq, k, 1, f"{names.get(o.get('file_id'), o.get('file_id'))} overridden by "
                           f"{names.get(o.get('overridden_by'), o.get('overridden_by'))}: {n} key(s)")
    dq.freeze_panes = "A5"

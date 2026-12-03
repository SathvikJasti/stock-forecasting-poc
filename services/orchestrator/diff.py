"""What changed between two versions of a workspace's stock plan. Pure: plain rows in, a JSON-able dict out. No LLM.

Inputs are plan+transport rows (queries.plan_rows: state, drug, order_now, order_qty, stockout_date, recommended, ...)
of the previous completed version and of the new one. Thresholds come from config (orchestrator.diff):
    stockout_earlier_days       report a stock-out date that moved earlier by more than this many days
    stockout_earlier_high_days  ... as severity high when it moved earlier by more than this
    order_qty_change_pct        report an order quantity change above this percent (both versions ordering)
    order_qty_change_high_pct   ... as severity medium above this percent (else low)
    group_min                   series_added / series_removed: when a state has at least this many, one grouped item
                                per state {state, drug: null, count, drugs: [...]} replaces the individual ones
    max_items                   keep at most this many items (highest severity first); counts are always complete

Item types (each item: {type, severity, state, drug, before, after, text}):
    new_stockout      order_now false -> true, or a new series that needs ordering             high
    cleared           order_now true -> false                                                  low
    stockout_earlier  stock-out date earlier by > N days                                       high | medium
    order_qty_change  order quantity changed by > X %                                          medium | low
    mode_switch       recommended transport standard <-> express                               high (to express) | medium
    series_added      drug x state present only in the new version                             low
    series_removed    drug x state present only in the previous version                        medium
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Iterable

TYPES = ["new_stockout", "stockout_earlier", "mode_switch", "series_removed", "order_qty_change", "cleared", "series_added"]
SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}
DEFAULTS = {"stockout_earlier_days": 7, "stockout_earlier_high_days": 30, "order_qty_change_pct": 10.0,
            "order_qty_change_high_pct": 50.0, "group_min": 5, "max_items": 200}

# phrases for the headline: (singular, plural)
_PHRASES = {
    "new_stockout": ("new drug to reorder", "new drugs to reorder"),
    "cleared": ("reorder cleared", "reorders cleared"),
    "stockout_earlier": ("earlier stock-out", "earlier stock-outs"),
    "order_qty_change": ("order quantity changed", "order quantities changed"),
    "mode_switch": ("transport switch", "transport switches"),
    "series_added": ("series added", "series added"),
    "series_removed": ("series removed", "series removed"),
}


def _date(v: Any) -> date | None:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v)[:10])


def _num(v: Any) -> float | None:
    return None if v is None else float(v)


def _snap(r: dict) -> dict:
    """The fields an item reports, JSON-able."""
    so = _date(r.get("stockout_date"))
    qty = _num(r.get("order_qty"))
    return {"order_now": bool(r.get("order_now")), "order_qty": None if qty is None else round(qty, 1),
            "stockout_date": so.isoformat() if so else None, "recommended": r.get("recommended")}


def _qty(v: float | None) -> str:
    return "0" if v is None else f"{v:,.0f}"


def _key(r: dict) -> tuple[str, str]:
    return (str(r["state"]), str(r["drug"]))


def _item(typ: str, sev: str, key: tuple[str, str], before: dict | None, after: dict | None, text: str) -> dict:
    return {"type": typ, "severity": sev, "state": key[0], "drug": key[1], "before": before, "after": after,
            "text": f"{key[0]} {key[1]}: {text}"}


def _trigger_files(trigger: str | None, verb: str) -> list[str]:
    """File names a trigger like "removed a.xlsx, b.xlsx; added c.xlsx" says were `verb` ("removed" | "added")."""
    names: list[str] = []
    for part in (trigger or "").split(";"):
        part = part.strip()
        if part.startswith(verb + " "):
            names += [n.strip() for n in part[len(verb) + 1:].split(", ") if n.strip()]
    return names


def _group(items: list[dict], typ: str, group_min: int, trigger: str | None) -> list[dict]:
    """Replace the `typ` items of every state that has >= group_min of them by one grouped item."""
    by_state: dict[str, list[dict]] = {}
    for i in items:
        if i["type"] == typ:
            by_state.setdefault(i["state"], []).append(i)
    big = {st: its for st, its in by_state.items() if len(its) >= group_min}
    if not big:
        return items
    verb = "removed" if typ == "series_removed" else "added"
    files = _trigger_files(trigger, verb)
    out = [i for i in items if not (i["type"] == typ and i["state"] in big)]
    for st, its in sorted(big.items()):
        what = "no longer in this version" if typ == "series_removed" else "new in this version"
        text = f"{st}: {len(its)} series {what}"
        if files:
            text += f" ({', '.join(files)} {verb})"
        out.append({"type": typ, "severity": its[0]["severity"], "state": st, "drug": None, "count": len(its),
                    "drugs": sorted(i["drug"] for i in its), "before": None, "after": None, "text": text})
    return out


def _compare(key, b: dict, a: dict, cfg: dict) -> list[dict]:
    """Items for one series present in both versions."""
    out, bs, as_ = [], _snap(b), _snap(a)
    if not bs["order_now"] and as_["order_now"]:
        extra = f" (stock-out {as_['stockout_date']})" if as_["stockout_date"] else ""
        out.append(_item("new_stockout", "high", key, bs, as_,
                         f"now needs reordering{extra}, order {_qty(as_['order_qty'])} units"))
    elif bs["order_now"] and not as_["order_now"]:
        out.append(_item("cleared", "low", key, bs, as_, "no longer needs reordering"))
    db, da = _date(b.get("stockout_date")), _date(a.get("stockout_date"))
    if db and da and (db - da).days > cfg["stockout_earlier_days"]:
        days = (db - da).days
        sev = "high" if days > cfg["stockout_earlier_high_days"] else "medium"
        out.append(_item("stockout_earlier", sev, key, bs, as_,
                         f"stock-out {days} days earlier ({db.isoformat()} -> {da.isoformat()})"))
    qb, qa = _num(b.get("order_qty")), _num(a.get("order_qty"))
    if bs["order_now"] and as_["order_now"] and qb and qa is not None:
        pct = 100.0 * (qa - qb) / qb
        if abs(pct) > cfg["order_qty_change_pct"]:
            sev = "medium" if abs(pct) > cfg["order_qty_change_high_pct"] else "low"
            out.append(_item("order_qty_change", sev, key, bs, as_,
                             f"order quantity {_qty(qb)} -> {_qty(qa)} units ({pct:+.0f}%)"))
    rb, ra = b.get("recommended"), a.get("recommended")
    if rb and ra and rb != ra:
        sev = "high" if ra == "express" else "medium"
        out.append(_item("mode_switch", sev, key, bs, as_, f"transport {rb} -> {ra}"))
    return out


def _order(items: Iterable[dict]) -> list[dict]:
    return sorted(items, key=lambda i: (SEVERITY_RANK[i["severity"]], TYPES.index(i["type"]), i["state"], i["drug"] or ""))


def headline(counts: dict[str, int], from_version: int | None, to_version: int | None) -> str:
    """One line built from the counts (no LLM)."""
    vs = f"v{to_version} vs v{from_version}" if from_version is not None and to_version is not None else "Changes"
    parts = []
    for t in TYPES:
        n = counts.get(t, 0)
        if n:
            one, many = _PHRASES[t]
            parts.append(f"{n} {one if n == 1 else many}")
    if not parts:
        return f"{vs}: no changes to the stock plan."
    return f"{vs}: " + ", ".join(parts) + "."


def first_version(version: int | None = None) -> dict:
    return {"first_version": True, "from_version": None, "to_version": version, "items": [],
            "counts": {t: 0 for t in TYPES}, "severity_counts": {"high": 0, "medium": 0, "low": 0},
            "total_items": 0, "truncated": False, "headline": "First version: nothing to compare yet."}


def compute_diff(before: list[dict], after: list[dict], cfg: dict | None = None,
                 from_version: int | None = None, to_version: int | None = None, trigger: str | None = None) -> dict:
    """{first_version: False, from_version, to_version, items, counts{type}, severity_counts, total_items, truncated,
    headline}. `before` = previous completed version's rows, `after` = the new version's rows. `trigger` (the version's
    "removed x; added y" text) names the files in grouped series items. counts count series (a grouped item counts
    its `count`), total_items and severity_counts count items."""
    c = {**DEFAULTS, **(cfg or {})}
    b = {_key(r): r for r in before}
    a = {_key(r): r for r in after}
    items: list[dict] = []
    for k in sorted(set(a) - set(b)):
        s = _snap(a[k])
        items.append(_item("series_added", "low", k, None, s, "new series in this version"))
        if s["order_now"]:
            extra = f" (stock-out {s['stockout_date']})" if s["stockout_date"] else ""
            items.append(_item("new_stockout", "high", k, None, s,
                               f"needs reordering{extra}, order {_qty(s['order_qty'])} units"))
    for k in sorted(set(b) - set(a)):
        items.append(_item("series_removed", "medium", k, _snap(b[k]), None, "no longer in this version"))
    for k in sorted(set(a) & set(b)):
        items.extend(_compare(k, b[k], a[k], c))
    for typ in ("series_removed", "series_added"):
        items = _group(items, typ, int(c["group_min"]), trigger)
    items = _order(items)
    counts = {t: sum(i.get("count", 1) for i in items if i["type"] == t) for t in TYPES}
    sev = {s: sum(1 for i in items if i["severity"] == s) for s in SEVERITY_RANK}
    limit = int(c["max_items"])
    return {"first_version": False, "from_version": from_version, "to_version": to_version, "items": items[:limit],
            "counts": counts, "severity_counts": sev, "total_items": len(items), "truncated": len(items) > limit,
            "headline": headline(counts, from_version, to_version)}


def summary_of(d: dict | None) -> dict | None:
    """The diff without its items (for version lists)."""
    if d is None:
        return None
    return {k: d.get(k) for k in ("first_version", "from_version", "to_version", "counts", "severity_counts",
                                  "total_items", "headline")}

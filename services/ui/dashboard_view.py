"""Dashboard tab: KPI tiles, per-state tiles, stock-out timeline, forecast fan chart, transport comparison, risks, version trend,
data quality and a what-if panel. All numbers come from the orchestrator (/dashboard, /dashboard/series, /whatif); this module
only draws them. Altair charts follow one palette: standard blue, express orange, history dark gray, status colours only for status."""
import altair as alt
import pandas as pd
import streamlit as st

import api_client
import dashboard_util as du
from shared.config import settings

BLUE, ORANGE, AQUA = "#2a78d6", "#eb6834", "#1baf7a"
BAND = "#c9ddf5"   # blue #2a78d6 at 0.2 opacity on white (solid so the legend swatch matches)
GRAY, NEUTRAL, GRID, CRITICAL = "#52514e", "#8a8984", "#e1e0d9", "#d03b3b"
MODE_DOMAIN = [du.MODE_STANDARD, du.MODE_EXPRESS, du.MODE_NONE]
MODE_RANGE = [BLUE, ORANGE, NEUTRAL]
DEFAULT_NOTES = {"stock": "Stock levels are SIMULATED.",
                 "transport": "Transport costs: benchmark, US national freight averages (BTS, CFS 2022), not quotes."}
DEFAULT_WHATIF = {"service_level": {"min": 0.80, "max": 0.99, "step": 0.01, "default": 0.95},
                  "review_days": {"min": 7, "max": 90, "step": 1, "default": 30},
                  "lead_time_delta_days": {"min": -14, "max": 30, "step": 1, "default": 0},
                  "demand_scale_pct": {"min": -30, "max": 50, "step": 5, "default": 0}}


def cfg() -> dict:
    s = settings()
    return {"dash": s.get("dashboard") or {}, "whatif": {**DEFAULT_WHATIF, **(s.get("whatif") or {})}}


def _style(chart: alt.Chart | alt.LayerChart, height: int) -> alt.Chart:
    return (chart.properties(height=height)
            .configure_axis(gridColor=GRID, gridWidth=0.5, domainColor=GRID, tickColor=GRID, labelColor=GRAY, titleColor=GRAY, labelFontSize=11)
            .configure_view(stroke=None)
            .configure_legend(labelColor=GRAY, titleColor=GRAY, orient="top", symbolSize=90))


def show(chart, height: int):
    st.altair_chart(_style(chart, height), width="stretch", theme=None)


# ----------------------------------------------------------------------------- fetch (completed versions never change)

@st.cache_data(show_spinner=False, max_entries=32)
def _dashboard(_c, ws_id: str, version: int) -> dict:
    return _c.dashboard(ws_id, version)


@st.cache_data(show_spinner=False, max_entries=128)
def _series(_c, ws_id: str, state: str, drug: str, version: int) -> dict:
    return _c.series(ws_id, state, drug, version)


def friendly_error(e: Exception) -> str:
    status = getattr(e, "status", None)
    if status == 409:
        return "No completed version yet. The dashboard appears once your files are loaded and the plan is built."
    if status == 404:
        return "This workspace or version was not found."
    return f"Could not load the dashboard: {e}"


# ----------------------------------------------------------------------------- ask about this chart

def ask_chart(client, ws_id: str, key: str, chart: str, title: str, rows: list[dict], notes: dict, max_rows: int):
    """Button under a chart: asks the chat to explain it from the chart's own data. The answer is shown inline and is also
    stored in the workspace chat by the orchestrator (see the Chat tab)."""
    answers = st.session_state.setdefault("chart_answers", {})
    akey = f"{ws_id}:{key}"
    if st.button("Ask about this chart", key=f"ask_{ws_id}_{key}", icon=":material/chat:", help="Sends this chart's data to the chat"):
        ctx = du.chart_context(chart, title, rows, notes, max_rows)
        try:
            with st.spinner("Asking..."):
                answers[akey] = client.workspace_ask(ws_id, du.chart_question(title), ctx, st.session_state.get(f"dver_{ws_id}")).get("reply") or "(no answer)"
        except Exception as e:  # noqa: BLE001
            answers[akey] = f"Sorry, that failed: {e}"
        # The Chat tab is drawn earlier in the script than this tab, so it still shows the history from before the question:
        # re-run the whole app (also out of a fragment) so the saved question and answer appear there too.
        st.rerun()
    if akey in answers:
        st.info(answers[akey])
        st.caption("This answer is also saved in the Chat tab.")


# ----------------------------------------------------------------------------- tiles

def render_kpis(kpis: dict, window: int):
    tiles = du.kpi_tiles(kpis, window)
    for row in (tiles[:4], tiles[4:]):
        for col, t in zip(st.columns(4), row):
            col.metric(t["label"], t["value"], help=t["help"], border=True)


def render_states(states: list[dict]):
    tiles = du.state_tiles(states)
    if not tiles:
        return
    st.markdown("##### By state")
    st.caption("Stock-outs here are possible stock-outs within the window, high-demand case (P90).")
    for col, t in zip(st.columns(len(tiles)), tiles):
        with col.container(border=True):
            st.markdown(f"**{t['state']}**")
            for c, (lab, val) in zip(st.columns(4), [("Series", t["series"]), ("Order now", t["order_now"]), ("Express", t["express"]), ("Stock-outs", t["stockouts_30d"])]):
                c.metric(lab, val)


# ----------------------------------------------------------------------------- charts

def timeline_chart(rows: list[dict], as_of: str | None, row_px: int):
    df = pd.DataFrame(rows)
    df["as_of"] = as_of or df["stockout_date"].min()
    for col in ("as_of", "stockout_date"):
        df[col] = df[col].map(du.chart_date)
    df["order_now"] = df["order_now"].map({True: "Yes", False: "No"})
    color = alt.Color("mode:N", title="Recommended shipping", scale=alt.Scale(domain=MODE_DOMAIN, range=MODE_RANGE), legend=alt.Legend(orient="top"))
    y = alt.Y("label:N", sort=[r["label"] for r in rows], title=None)
    tip = [alt.Tooltip("label:N", title="Drug"), alt.Tooltip("stockout_date:T", title="Stock-out date"),
           alt.Tooltip("days_until_stockout:Q", title="Days until stock-out"), alt.Tooltip("order_now:N", title="Order now"),
           alt.Tooltip("mode:N", title="Shipping"), alt.Tooltip("order_qty:Q", title="Order quantity", format=",.0f")]
    # one x title on both layers (two different titles are joined by Vega-Lite into "Date, Stock-out date ...")
    xtitle, xaxis = "Stock-out date (high-demand case P90, SIMULATED stock)", alt.Axis(format="%b %d", tickCount=8)
    rule = alt.Chart(df).mark_rule(strokeWidth=1, color=GRID).encode(y=y, x=alt.X("as_of:T", title=xtitle, axis=xaxis), x2="stockout_date:T")
    dots = alt.Chart(df).mark_point(filled=True, size=90, opacity=1).encode(x=alt.X("stockout_date:T", title=xtitle, axis=xaxis), y=y, color=color, tooltip=tip)
    return rule + dots, max(120, row_px * len(rows) + 70)


def fan_chart(fan: dict):
    hist, fc = pd.DataFrame(fan["history"]), pd.DataFrame(fan["forecast"])
    for df in (hist, fc):
        if not df.empty:
            df["quarter_start"] = df["quarter_start"].map(du.chart_date)
    domain = ["History (actual units)", "P50 forecast", "P10–P90 range"]
    color = alt.Color("series:N", title=None, scale=alt.Scale(domain=domain, range=[GRAY, BLUE, BAND]), legend=alt.Legend(orient="top"))
    x = alt.X("quarter_start:T", title="Quarter", axis=alt.Axis(format="%b %Y", labelAngle=0))
    y = alt.Y("units:Q", title="Units", scale=alt.Scale(zero=False), axis=alt.Axis(format="~s"))
    layers = []
    if not fc.empty:
        band = fc.assign(series=domain[2])
        layers.append(alt.Chart(band).mark_area(opacity=1).encode(x=x, y=alt.Y("p10:Q", title="Units", scale=alt.Scale(zero=False), axis=alt.Axis(format="~s")), y2="p90:Q", color=color,
                                                                     tooltip=[alt.Tooltip("quarter_start:T", title="Quarter starting", format="%b %d, %Y"), alt.Tooltip("p10:Q", title="P10", format=",.0f"),
                                                                              alt.Tooltip("p90:Q", title="P90", format=",.0f")]))
        p50 = fc.rename(columns={"p50": "units"}).assign(series=domain[1])
        layers.append(alt.Chart(p50).mark_line(strokeWidth=2, point=alt.OverlayMarkDef(size=64, filled=True)).encode(
            x=x, y=y, color=color, tooltip=[alt.Tooltip("quarter_start:T", title="Quarter starting", format="%b %d, %Y"), alt.Tooltip("units:Q", title="P50", format=",.0f")]))
        layers.append(alt.Chart(pd.DataFrame({"quarter_start": [du.chart_date(fan["forecast_start"])]})).mark_rule(strokeDash=[4, 4], color=GRAY, strokeWidth=1).encode(
            x=x, tooltip=[alt.Tooltip("quarter_start:T", title="Forecast starts")]))
    if not hist.empty:
        layers.append(alt.Chart(hist).mark_line(strokeWidth=2, point=alt.OverlayMarkDef(size=40, filled=True)).encode(
            x=x, y=y, color=color, tooltip=[alt.Tooltip("quarter_start:T", title="Quarter starting", format="%b %d, %Y"), alt.Tooltip("units:Q", title="Actual units", format=",.0f")]))
    return alt.layer(*layers), 340


def transport_chart(rows: list[dict], row_px: int):
    dots = du.transport_dots(rows)
    df = pd.DataFrame(dots)
    domain = ["Standard arrival", "Express arrival", "Days until stock-out"]
    color = alt.Color("measure:N", title=None, scale=alt.Scale(domain=domain, range=[BLUE, ORANGE, CRITICAL]), legend=alt.Legend(orient="top"))
    shape = alt.Shape("measure:N", scale=alt.Scale(domain=domain, range=["circle", "square", "diamond"]), legend=None)
    labels = list(dict.fromkeys(d["label"] for d in dots))
    chart = alt.Chart(df).mark_point(filled=True, size=90, opacity=1).encode(
        x=alt.X("days:Q", title="Days (benchmark estimates, not quotes)"), y=alt.Y("label:N", sort=labels, title=None), color=color, shape=shape,
        tooltip=[alt.Tooltip("label:N", title="Drug"), alt.Tooltip("measure:N", title="Measure"), alt.Tooltip("days:Q", title="Days", format=",.0f")])
    return chart, max(120, row_px * len(labels) + 70)


def trend_charts(rows: list[dict]):
    df = pd.DataFrame(rows)
    order = [r["version"] for r in rows]
    out = []
    for field, title, col in (("order_now", "Drugs to order now", BLUE), ("express", "Express shipments", ORANGE)):
        base = alt.Chart(df).encode(x=alt.X("version:N", sort=order, title="Version", axis=alt.Axis(labelAngle=0)), y=alt.Y(f"{field}:Q", title=title, axis=alt.Axis(tickMinStep=1)),
                                    tooltip=[alt.Tooltip("version:N", title="Version"), alt.Tooltip(f"{field}:Q", title=title), alt.Tooltip("finished_at:N", title="Finished")])
        out.append(base.mark_line(color=col, strokeWidth=2, point=alt.OverlayMarkDef(size=64, filled=True, color=col)))
    return out


# ----------------------------------------------------------------------------- sections

def section_timeline(client, ws_id, dash, c, notes):
    rows = du.timeline_rows(dash.get("stockouts"), c["dash"].get("stockout_window_days", 30), c["dash"].get("max_timeline_rows", 40))
    st.markdown("##### Stock-out timeline")
    window = c["dash"].get("stockout_window_days", 30)
    st.caption(f"Drugs to order now and possible stock-outs within {window} days (high-demand case: dates assume P90 demand), earliest first. Stock levels are SIMULATED.")
    if not rows:
        st.caption("No stock-outs inside the window.")
        return
    chart, h = timeline_chart(rows, dash.get("as_of"), c["dash"].get("chart_height_row_px", 22))
    show(chart, h)
    ask_chart(client, ws_id, "timeline", "stockout_timeline", "Stock-out timeline", rows, notes, c["dash"].get("chat_context_max_rows", 40))


def section_fan(client, ws_id, dash, c, notes, version):
    st.markdown("##### Forecast by drug")
    options = du.series_options(dash)
    pick = du.default_series(dash, options)
    if not pick:
        st.caption("No series to show.")
        return
    states = list(options)
    c1, c2 = st.columns(2)
    state = c1.selectbox("State", states, index=states.index(pick[0]), key=f"fan_state_{ws_id}")
    drugs = options[state]
    dkey = f"fan_drug_{ws_id}_{state}"
    drug = c2.selectbox("Drug", drugs, index=drugs.index(pick[1]) if state == pick[0] and pick[1] in drugs else 0, key=dkey)
    try:
        series = _series(client, ws_id, state, drug, version)
    except Exception as e:  # noqa: BLE001
        st.info("No forecast available for this series." if getattr(e, "status", None) == 404 else f"Could not load the series: {e}")
        return
    fan = du.fan_data(series)
    if not fan["forecast"] and not fan["history"]:
        st.caption("No forecast available for this series.")
        return
    chart, h = fan_chart(fan)
    show(chart, h)
    wape = series.get("backtest_wape")
    st.caption(f"Backtest WAPE for this series: {du.fmt_pct(wape)} (last 4 quarters held out). Shaded band is the P10–P90 forecast range; dashed line is where the forecast starts.")
    rows = [{"state": state, "drug": drug, "kind": "forecast", **f} for f in fan["forecast"]] + [{"state": state, "drug": drug, "kind": "history", **{k: v for k, v in x.items() if k != "series"}} for x in fan["history"]]
    ask_chart(client, ws_id, f"fan_{state}_{drug}", "forecast_fan", f"Forecast for {state} {drug}", rows, {**notes, "backtest_wape": du.fmt_pct(wape)}, c["dash"].get("chat_context_max_rows", 40))


def section_transport(client, ws_id, dash, c, notes):
    st.markdown("##### Transport: standard vs express")
    st.caption("Benchmark: US national freight averages (BTS, CFS 2022). Not quotes.")
    rows = du.transport_rows(dash.get("transport"), c["dash"].get("max_transport_rows", 30))
    if not rows:
        st.caption("Nothing needs reordering in this version.")
        return
    chart, h = transport_chart(rows, c["dash"].get("chart_height_row_px", 22))
    show(chart, h)
    st.dataframe(pd.DataFrame(du.transport_table(rows)), hide_index=True, width="stretch")
    ask_chart(client, ws_id, "transport", "transport_comparison", "Transport: standard vs express", rows, notes, c["dash"].get("chat_context_max_rows", 40))


def section_risks(dash, c):
    st.markdown("##### Top risks")
    rows = du.risk_table(dash.get("risks"), c["dash"].get("max_risk_rows", 15))
    if rows:
        st.caption("Series closest to a stock-out. Stock-out dates are the high-demand case (P90); stock levels are SIMULATED.")
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch",
                     column_config={"Order quantity": st.column_config.NumberColumn(format="localized")})
    else:
        st.caption("No risks to show.")


def section_trend(client, ws_id, dash, c, notes):
    st.markdown("##### Across versions")
    rows = du.trend_rows(dash.get("trend"))
    if not rows:
        st.caption("Trend appears once a version is complete.")
        return
    a, b = trend_charts(rows)
    c1, c2 = st.columns(2)
    with c1:
        show(a, 200)
    with c2:
        show(b, 200)
    ask_chart(client, ws_id, "trend", "version_trend", "Drugs to order now and express shipments by version", rows, notes, c["dash"].get("chat_context_max_rows", 40))


def section_quality(dash):
    st.markdown("##### Data quality")
    rows = du.quality_rows(dash.get("quality"))
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    else:
        st.caption("No file information for this version.")


# ----------------------------------------------------------------------------- what-if

def _wi_keys(ws_id: str) -> dict:
    return {k: f"wi_{ws_id}_{k}" for k in ("service_level", "review_days", "lead_time_delta_days", "demand_scale_pct")}


def _reset_whatif(ws_id: str, wcfg: dict):
    for name, key in _wi_keys(ws_id).items():
        st.session_state[key] = wcfg[name]["default"]
    st.session_state.pop(f"wi_result_{ws_id}", None)


def section_whatif(client, ws_id, version, c, notes):
    wcfg = c["whatif"]
    keys = _wi_keys(ws_id)
    window = c["dash"].get("stockout_window_days", 30)
    with st.expander("What if…", expanded=True):
        st.caption("Scenario only — nothing is saved. Recomputes the plan and transport with the same tested functions.")

        def slider(name: str, label: str, fmt: str | None = None):
            s = wcfg[name]
            return st.slider(label, s["min"], s["max"], s["default"], s["step"], key=keys[name], format=fmt)

        c1, c2 = st.columns(2)
        with c1:
            sl = slider("service_level", "Service level", "%.2f")
            rd = slider("review_days", "Review days")
        with c2:
            ld = slider("lead_time_delta_days", "Lead time change (days)", "%+d")
            dm = slider("demand_scale_pct", "Demand scale (%)", "%+d%%")
        b1, b2, _ = st.columns([1, 1, 4])
        run = b1.button("Run scenario", type="primary", key=f"wi_run_{ws_id}", icon=":material/play_arrow:")
        b2.button("Reset", key=f"wi_reset_{ws_id}", on_click=_reset_whatif, args=(ws_id, wcfg))
        rkey = f"wi_result_{ws_id}"
        if run:
            try:
                with st.spinner("Running scenario..."):
                    st.session_state[rkey] = client.whatif(ws_id, version, du.whatif_request(sl, rd, ld, dm))
            except Exception as e:  # noqa: BLE001
                st.session_state.pop(rkey, None)
                st.error(friendly_error(e) if getattr(e, "status", None) in (404, 409) else f"Scenario failed: {e}")
        res = st.session_state.get(rkey)
        if not res:
            return
        st.markdown("**Scenario vs baseline**")
        tiles = du.whatif_tiles(res, window)
        for row in (tiles[:3], tiles[3:]):
            for col, t in zip(st.columns(3), row):
                col.metric(t["label"], t["scenario"], delta=t["delta"], delta_color="inverse" if t["inverse"] else "off", help=f"Baseline: {t['baseline']}", border=True)
        st.caption("Baseline: " + " · ".join(f"{t['label'].lower()} {t['baseline']}" for t in tiles))
        changed = du.changed_rows(res.get("changed"))
        n_date = du.date_only_count(res.get("changed"))
        if changed:
            st.markdown(f"**Drugs with a changed decision or order quantity ({len(changed)})**")
            st.dataframe(pd.DataFrame(changed), hide_index=True, width="stretch")
        else:
            st.caption("No order decision or quantity changes with these settings.")
        if n_date:
            st.caption(f"+{n_date} drugs whose stock-out date moved (no change to the decision or quantity)")
        ctx_rows = [{"kpi": t["label"], "baseline": t["baseline"], "scenario": t["scenario"], "delta": t["delta"]} for t in tiles] + [c for c in (res.get("changed") or []) if c.get("kind") != "date"]
        ask_chart(client, ws_id, "whatif", "whatif_result", "What-if scenario vs baseline", ctx_rows, {**notes, "params": res.get("params"), "drugs_with_date_only_change": n_date},
                  c["dash"].get("chat_context_max_rows", 40))


# ----------------------------------------------------------------------------- tab

def render(client, ws_id: str, ws: dict, completed: list[dict], current: int | None):
    c = cfg()
    if not completed:
        st.caption("No completed version yet. The dashboard appears once your files are loaded and the plan is built.")
        return
    numbers = [v["version"] for v in completed]
    default = current if current in numbers else numbers[0]
    version = st.selectbox("Version", numbers, index=numbers.index(default), key=f"dver_{ws_id}",
                           format_func=lambda n: f"v{n}" + (" (current)" if n == current else "")) if len(numbers) > 1 else numbers[0]
    try:
        dash = _dashboard(client, ws_id, version)
    except Exception as e:  # noqa: BLE001
        st.info(friendly_error(e)) if getattr(e, "status", None) in (404, 409) else st.error(friendly_error(e))
        return
    notes = {**DEFAULT_NOTES, **(dash.get("notes") or {})}
    window = c["dash"].get("stockout_window_days", 30)
    st.markdown(f'<span class="sim-note">{du.caveat_banner(notes)}</span>', unsafe_allow_html=True)
    render_kpis(dash.get("kpis") or {}, window)
    render_states(dash.get("states") or [])
    section_timeline(client, ws_id, dash, c, notes)
    # fragments: changing the drug or a what-if slider re-runs only that section, not the whole app (all three tabs)
    st.fragment(section_fan)(client, ws_id, dash, c, notes, version)
    section_transport(client, ws_id, dash, c, notes)
    section_risks(dash, c)
    section_trend(client, ws_id, dash, c, notes)
    section_quality(dash)
    st.fragment(section_whatif)(client, ws_id, version, c, notes)

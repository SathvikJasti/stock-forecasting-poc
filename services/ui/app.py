"""Streamlit UI for the stock planning demo. Presentation only: files go to Cloud Storage, everything else is a call to the
orchestrator REST API (workspaces, files, versions, chat, run events). Single user, no login."""
import html
import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import streamlit as st

import api_client
import dashboard_view
import style
import util
from shared.config import settings

AGENT_NAME = "Stock Planning Agent"
AGENT_BLURB = ("Upload your demand and stock Excel files and it builds a stock plan: forecasts, safety stock, reorder points, "
               "and a standard vs express shipping recommendation per drug.")
STAGES = [("Data Steward", "reads any Excel layout, maps headers, validates and loads rows"),
          ("Forecaster", "next 4 quarters with BigQuery AI.FORECAST (TimesFM), plus a backtest"),
          ("Stock Planner", "safety stock, reorder point, order quantity, stockout date"),
          ("Transport", "standard (truck) vs express (air): days and benchmark cost")]
USER_NAME = os.environ.get("UI_USER_NAME", "Jasti Sathvik")   # single fixed user, no login
USER_INITIALS = "".join(w[0] for w in USER_NAME.split()[:2]).upper()
USER_AVATAR = style.user_avatar(USER_INITIALS)

st.set_page_config(page_title="AskAI - Stock Planning", page_icon="🔎", layout="wide", initial_sidebar_state="expanded")
st.markdown(style.CSS, unsafe_allow_html=True)


# ----------------------------------------------------------------------------- state

UI_CFG = settings().get("ui") or {}
EVENT_POLL_S = float(UI_CFG.get("progress_poll_s", 1))
WS_POLL_S = float(UI_CFG.get("workspace_poll_s", 2))
RECENT_SUBSTEPS = int(UI_CFG.get("recent_sub_steps", 3))
DISPLAY_TZ = UI_CFG.get("display_timezone") or "UTC"
SEVERITY_ORDER = tuple(UI_CFG.get("alert_severities") or ("high", "medium", "low"))
ALLOWED_EXT = api_client.allowed_extensions()
FILE_TYPES = [e.lstrip(".") for e in ALLOWED_EXT]
FORMATS_HELP = "XLSX, CSV, TSV, PDF (text), JSON, Parquet"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
FILES_TAB, CHAT_TAB, DASH_TAB = "Files & summary", "Chat", "Dashboard"


def init_state():
    ss = st.session_state
    ss.setdefault("current", None)          # workspace_id
    ss.setdefault("view", "home")
    ss.setdefault("agent_select", "Select an agent")
    ss.setdefault("pending", None)          # {"ws": id, "text": str}: a chat question not yet answered
    ss.setdefault("queue", [])
    ss.setdefault("notice", None)
    ss.setdefault("favs", set())            # favourites are per browser session (POC)
    ss.setdefault("run_events", {})         # run_id -> events seen so far
    ss.setdefault("upload_n", 0)            # bumps to clear the uploader after an upload
    ss.setdefault("confirm_remove", None)   # file_id awaiting confirmation
    ss.setdefault("confirm_delete", None)   # workspace_id awaiting "Delete chat" confirmation
    ss.setdefault("start_tab", FILES_TAB)
    if "client" not in ss:
        ss.client = api_client.OrchestratorClient()


def client() -> api_client.OrchestratorClient:
    return st.session_state.client


def go(view: str):
    st.session_state.view = view


def new_chat():
    st.session_state.view, st.session_state.current = "home", None
    st.session_state.agent_select = "Select an agent"


def open_workspace(ws_id: str, tab: str = FILES_TAB):
    ss = st.session_state
    ss.view, ss.current, ss.start_tab, ss.confirm_remove = "workspace", ws_id, tab, None
    ss.confirm_delete = None


def ask_delete(ws_id: str | None):
    st.session_state.confirm_delete = ws_id


def delete_chat(ws_id: str):
    """Soft-delete the workspace, then back to home (the rail list is re-fetched on the next run)."""
    ss = st.session_state
    try:
        client().delete_workspace(ws_id)
    except Exception as e:  # noqa: BLE001
        ss.notice = f"Could not delete this chat: {e}"
        ss.confirm_delete = None
        return
    ss.favs.discard(ws_id)
    ss.confirm_delete = None
    ss.pending = None if (ss.pending or {}).get("ws") == ws_id else ss.pending
    ss.queue = [q for q in ss.queue if not isinstance(q, dict) or q.get("ws") != ws_id]
    new_chat()
    ss.notice = None


def pick_agent(name: str):
    st.session_state.agent_select = name


def toggle_fav(ws_id: str):
    favs = st.session_state.favs
    favs.symmetric_difference_update({ws_id})


def list_workspaces() -> list[dict]:
    try:
        return client().list_workspaces()
    except Exception as e:  # noqa: BLE001
        st.session_state.notice = f"Could not load workspaces: {e}"
        return []


# ----------------------------------------------------------------------------- sidebar

def sidebar(workspaces: list[dict]):
    with st.sidebar:
        st.markdown(style.LOGO_SVG, unsafe_allow_html=True)
        with st.container(key="nav"):
            st.button("New chat", icon=":material/add_comment:", on_click=new_chat, key="nav_new")
            st.button("Agents", icon=":material/grid_view:", on_click=go, args=("agents",), key="nav_agents")
            st.button("Tasks", icon=":material/checklist:", on_click=go, args=("tasks",), key="nav_tasks")
            st.button("My favourites", icon=":material/star:", on_click=go, args=("favs",), key="nav_favs")
        with st.container(key="sidetitle"):
            st.markdown(":material/forum: &nbsp;My chats")
        q = st.text_input("Search chats", placeholder="Search chats...", label_visibility="collapsed", key="chat_search")
        with st.container(key="chatlist"):
            shown = util.filter_workspaces(workspaces, q)
            if not shown:
                st.markdown('<div class="side-empty">No chats yet</div>', unsafe_allow_html=True)
            for w in shown:   # the orchestrator returns them newest-updated first
                st.button(util.workspace_title(w), key=f"chat_{w['workspace_id']}", on_click=open_workspace,
                          args=(w["workspace_id"],), icon=":material/chat_bubble_outline:")
        with st.container(key="sidebar_bottom"):
            st.button("Analytics", icon=":material/bar_chart:", on_click=go, args=("analytics",), key="nav_an")
            st.markdown(f'<div class="usercard"><div class="avatar">{USER_INITIALS}</div><div><div class="uname">{USER_NAME}</div>'
                        f'<div class="usub">Demo account</div></div></div>'
                        '<div class="copyright">© 2026 All Rights Reserved by Quantum Integrators</div>', unsafe_allow_html=True)


# ----------------------------------------------------------------------------- home

def local_hour() -> int:
    try:
        return datetime.now(ZoneInfo(st.context.timezone or "UTC")).hour
    except Exception:  # noqa: BLE001
        return datetime.now().hour


def upload_to_workspace(ws_id: str, files: list[tuple[str, bytes]]) -> int:
    """Files -> GCS (content-addressed names) -> POST /workspaces/{id}/files. Returns how many were registered."""
    uris = api_client.upload_workspace_files(ws_id, files)
    client().add_files(ws_id, uris)
    return len(uris)


def view_home():
    st.markdown(f'<div class="greeting">{util.greeting(local_hour(), USER_NAME.split()[0])}</div>', unsafe_allow_html=True)
    with st.container(key="home"):
        with st.form("composer", border=False, clear_on_submit=False):
            text = st.text_area("Message", placeholder="Ask me anything...  or attach your demand and stock files and say 'build the plan'",
                                label_visibility="collapsed", height=90)
            c1, c2, c3 = st.columns([3, 4, 1], vertical_alignment="top")
            with c1:
                st.selectbox("Agent", ["Select an agent", AGENT_NAME], key="agent_select", label_visibility="collapsed")
            with c2:
                files = st.file_uploader("Attach files", type=FILE_TYPES, accept_multiple_files=True, label_visibility="collapsed",
                                         help=f"Accepted: {FORMATS_HELP}. Scanned PDFs and images are not supported.")
            with c3:
                sent = st.form_submit_button("", icon=":material/send:")
        st.markdown('<div class="compliance">ⓘ Data handling &amp; compliance: demand is public US Medicaid data (CMS SDUD); '
                    'stock levels are <b>SIMULATED</b>; transport costs are benchmarks, not quotes.</div>', unsafe_allow_html=True)
    with st.container(key="chips"):
        st.button(AGENT_NAME, icon=":material/fiber_manual_record:", on_click=pick_agent, args=(AGENT_NAME,), key="chip_agent")
    st.markdown('<div class="hint">Pick the agent you want to ask. Your workspace with it starts when you send the first message.</div>',
                unsafe_allow_html=True)
    if st.session_state.notice:
        st.warning(st.session_state.notice)
    if not sent:
        return
    st.session_state.notice = None
    if st.session_state.agent_select == "Select an agent":
        st.session_state.notice = "Select an agent first."
        st.rerun()
    elif not text.strip() and not files:
        st.session_state.notice = "Type a message or attach files."
        st.rerun()
    try:
        title = util.workspace_title_from(text, [f.name for f in files])
        ws = client().create_workspace(title)
        if files:
            upload_to_workspace(ws["workspace_id"], [(f.name, f.getvalue()) for f in files])
        if text.strip() and not files:
            st.session_state.pending = {"ws": ws["workspace_id"], "text": text.strip()}
        open_workspace(ws["workspace_id"], FILES_TAB if files else CHAT_TAB)
    except Exception as e:  # noqa: BLE001
        st.session_state.notice = f"Sorry, that failed: {e}"
    st.rerun()


# ----------------------------------------------------------------------------- workspace: files & summary

@st.cache_data(show_spinner=False, max_entries=64)
def cached_version(_c, ws_id: str, version: int) -> dict:
    """A completed version never changes, so it is fetched once per UI process."""
    return _c.get_version(ws_id, version)


@st.cache_data(show_spinner=False, max_entries=16)
def cached_summary(_c, ws_id: str, version: int) -> bytes:
    return _c.version_summary_bytes(ws_id, version)


def render_timeline(run_id: str):
    """Poll GET /runs/{id}/events once and draw the timeline (called every tick by the refreshing fragment)."""
    ss = st.session_state
    have = ss.run_events.setdefault(run_id, [])
    try:
        ev = client().run_events(run_id, have[-1]["seq"] if have else -1)
    except Exception:  # noqa: BLE001 - e.g. the run is not registered yet; the next tick retries
        ev = None
    if ev is None:
        st.markdown("Building...")
        return
    have[:] = util.merge_events(have, ev.get("events") or [])
    st.markdown(util.timeline_md(ev.get("steps") or [], have, ev.get("llm_calls", 0), ev.get("llm_tokens", 0), RECENT_SUBSTEPS),
                unsafe_allow_html=True)


def render_file_table(ws_id: str, files: list[dict]):
    if not files:
        st.info("No files yet. Add your demand and stock files above.")
        return
    widths = [3, 1, 1.2, 1.3, 1.2, 1.3, 1.5, 1.6, 1.3]
    for col, label in zip(st.columns(widths), ["Name", "Format", "Kind", "States", "Rows loaded", "Quarantined", "Mapping", "Status", ""]):
        col.caption(label)
    for f in files:
        row = util.file_row(f)
        cols = st.columns(widths, vertical_alignment="center")
        for col, key in zip(cols[:8], ["Name", "Format", "Kind", "States", "Rows loaded", "Quarantined", "Mapping", "Status"]):
            col.markdown(f"{row[key]:,}" if isinstance(row[key], int) else str(row[key]))
        cols[8].button("Remove", key=f"rm_{f['file_id']}", icon=":material/delete:",
                       on_click=lambda fid=f["file_id"]: st.session_state.update(confirm_remove=fid))
        if st.session_state.confirm_remove == f["file_id"]:
            st.warning(f"Remove {row['Name']}? The plan will be rebuilt without it.")
            y, n, _ = st.columns([1, 1, 6])
            if y.button("Yes, remove", key=f"rmy_{f['file_id']}", type="primary"):
                st.session_state.confirm_remove = None
                st.session_state[f"was_busy_{ws_id}"] = True
                try:
                    client().remove_file(ws_id, f["file_id"])
                except Exception as e:  # noqa: BLE001
                    st.error(f"Could not remove: {e}")
                st.rerun()
            if n.button("Cancel", key=f"rmn_{f['file_id']}"):
                st.session_state.confirm_remove = None
                st.rerun()
        q = f.get("quality") or {}
        if q or f.get("status") in ("needs_review", "failed"):
            with st.expander(f"Quality report: {row['Name']}"):
                if q.get("message") or f.get("message"):
                    st.markdown(q.get("message") or f.get("message"))
                lines = util.quarantine_lines(f)
                st.markdown("**Quarantined rows by reason**" if lines else "No quarantined rows.")
                for ln in lines:
                    st.markdown(f"- {ln}")
                mrows = util.mapping_rows(f)
                if mrows:
                    st.markdown("**Field mapping**")
                    st.dataframe(mrows, hide_index=True, width="stretch")


def render_diff(diff: dict | None):
    st.markdown(f"**{util.diff_headline(diff)}**")
    counts = util.diff_severity_counts(diff, SEVERITY_ORDER)
    if counts:
        st.markdown(" ".join(util.severity_badge(sev, n) for sev, n in counts))
    for it in util.diff_items(diff):
        st.markdown(util.diff_item_line(it))


def render_summary(ws: dict):
    ws_id, versions = ws["workspace_id"], ws.get("versions") or []
    done = util.completed_versions(versions)
    st.subheader("Current summary")
    if not done:
        st.caption("No completed version yet. The first one appears here once your files are loaded and the plan is built.")
        return
    labels = {v["version"]: util.version_caption(v, DISPLAY_TZ) + (" (current)" if v["version"] == ws.get("current_version") else "") for v in done}
    chosen = st.selectbox("Version", list(labels), format_func=labels.get, key=f"ver_{ws_id}") if len(done) > 1 else done[0]["version"]
    if len(done) == 1:
        st.caption(labels[chosen])
    detail = cached_version(client(), ws_id, chosen)
    try:
        st.download_button("Download summary (.xlsx)", cached_summary(client(), ws_id, chosen),
                           file_name=f"summary_{ws_id}_v{chosen}.xlsx", mime=XLSX_MIME, icon=":material/download:",
                           key=f"dl_{ws_id}_{chosen}")
    except Exception as e:  # noqa: BLE001
        st.warning(f"Summary download is not available: {e}")
    st.markdown('<span class="sim-note">Stock levels are SIMULATED · transport costs: benchmark, US national freight averages '
                '(BTS, CFS 2022), not quotes.</span>', unsafe_allow_html=True)
    st.markdown("##### What changed")
    render_diff(detail.get("diff"))


def files_panel(ws_id: str):
    """Fetches the workspace, draws file table + timeline + summary. When the workspace is busy this body is re-run by
    st.fragment(run_every=...), so only this panel refreshes and the Chat tab / other widgets are never blocked."""
    try:
        ws = client().get_workspace(ws_id)
    except Exception as e:  # noqa: BLE001
        st.error(f"Could not load workspace: {e}")
        return
    busy = util.is_busy(ws)
    st.subheader("Files")
    render_file_table(ws_id, util.active_files(ws))
    run = ws.get("active_run")
    if run and run.get("status") in ("running", "pending"):
        st.markdown(f"**Building a new version** · run `{run['run_id']}`")
        render_timeline(run["run_id"])
    elif ws.get("pending"):
        st.markdown("Changes received. Waiting briefly for more files before rebuilding...")
    elif any(f.get("status") == "pending" for f in ws.get("files") or []):
        st.markdown("Reading your files...")
    render_summary(ws)
    if st.session_state.get(f"was_busy_{ws_id}") != busy:     # busy flag flipped: re-run the page so run_every is re-evaluated
        st.session_state[f"was_busy_{ws_id}"] = busy
        if not st.session_state.get("full_run"):              # fragment tick only (see tab_files)
            st.rerun()


def tab_files(ws_id: str, ws: dict):
    with st.form(f"upload_{ws_id}_{st.session_state.upload_n}", border=False, clear_on_submit=True):
        c1, c2 = st.columns([6, 1], vertical_alignment="bottom")
        files = c1.file_uploader("Add files", type=FILE_TYPES, accept_multiple_files=True, label_visibility="collapsed",
                                         help=f"Accepted: {FORMATS_HELP}. Scanned PDFs and images are not supported.")
        go_ = c2.form_submit_button("Add files", icon=":material/upload:")
    if go_ and files:
        try:
            n = upload_to_workspace(ws_id, [(f.name, f.getvalue()) for f in files])
            st.session_state.upload_n += 1
            st.session_state[f"was_busy_{ws_id}"] = True
            st.toast(f"{n} file(s) added")
        except Exception as e:  # noqa: BLE001
            st.error(f"Upload failed: {e}")
        st.rerun()
    # Dynamic run_every: refresh only while something is in flight, decided from the workspace fetched in THIS run.
    # files_panel re-runs the app when the busy flag flips only during its own fragment ticks: a st.rerun() inside a
    # full run used to drop a chat question submitted in that run (e2e: build started from elsewhere, chat sent).
    busy = util.is_busy(ws)
    st.session_state[f"was_busy_{ws_id}"] = busy
    st.session_state["full_run"] = True
    try:
        st.fragment(run_every=WS_POLL_S if busy else None)(files_panel)(ws_id)
    finally:
        st.session_state["full_run"] = False


# ----------------------------------------------------------------------------- workspace: chat

def ask(ws_id: str, text: str) -> None:
    try:
        client().workspace_ask(ws_id, text)
    except Exception as e:  # noqa: BLE001
        st.session_state.setdefault("chat_errors", {}).setdefault(ws_id, []).append(f"Sorry, that failed: {e}")


def tab_chat(ws_id: str):
    ss = st.session_state
    try:
        history = client().workspace_chat(ws_id)
    except Exception as e:  # noqa: BLE001
        st.error(f"Could not load chat: {e}")
        history = []
    if not history and not ss.pending:
        st.caption("Ask about the plan once a version is ready, for example which drugs need express shipping and why.")
    for m in history:
        with st.chat_message(m["role"], avatar=USER_AVATAR if m["role"] == "user" else style.ASSISTANT_AVATAR):
            st.markdown(m["content"])
            label = util.chat_label(m)
            if label:
                st.caption(label)
    for err in ss.get("chat_errors", {}).get(ws_id, []):
        with st.chat_message("assistant", avatar=style.ASSISTANT_AVATAR):
            st.markdown(err)
    pend = ss.pending
    if pend and pend["ws"] == ws_id:
        # Stays set until the answer is stored, so a rerun that interrupts the call retries it instead of dropping the question.
        with st.chat_message("user", avatar=USER_AVATAR):
            st.markdown(pend["text"])
        with st.chat_message("assistant", avatar=style.ASSISTANT_AVATAR):
            with st.spinner("Thinking..."):
                ask(ws_id, pend["text"])
        ss.pending = ss.queue.pop(0) if ss.queue else None
        st.rerun()
    prompt = st.chat_input("Ask about the plan...", key=f"chat_in_{ws_id}")
    if prompt and prompt.strip():
        item = {"ws": ws_id, "text": prompt.strip()}
        if ss.pending:                       # one still being answered: ask it afterwards
            ss.queue.append(item)
        else:
            ss.pending = item
        st.rerun()


def tab_dashboard(ws_id: str, ws: dict):
    dashboard_view.render(client(), ws_id, ws, util.completed_versions(ws.get("versions") or []), ws.get("current_version"))


def view_workspace():
    ss = st.session_state
    ws_id = ss.current
    try:
        ws = client().get_workspace(ws_id)
    except Exception as e:  # noqa: BLE001
        st.error(f"Could not open this chat: {e}")
        return
    star = "★" if ws_id in ss.favs else "☆"
    h1, h2, h3 = st.columns([12, 1, 1], vertical_alignment="center")
    h1.markdown(f'<div class="chat-head">{html.escape(util.workspace_title(ws))} <span class="agent-badge">● {AGENT_NAME}</span></div>',
                unsafe_allow_html=True)
    h2.button(star, key="fav_btn", on_click=toggle_fav, args=(ws_id,), help="Favourite")
    h3.button("", key="del_btn", icon=":material/delete:", on_click=ask_delete, args=(ws_id,), help="Delete chat")
    if ss.confirm_delete == ws_id:
        st.warning("Delete this chat? It disappears from your list; the underlying data is kept.")
        c1, c2, _ = st.columns([1, 1, 6])
        c1.button("Delete chat", key="del_yes", type="primary", on_click=delete_chat, args=(ws_id,))
        c2.button("Cancel", key="del_no", on_click=ask_delete, args=(None,))
    t_files, t_chat, t_dash = st.tabs([FILES_TAB, CHAT_TAB, DASH_TAB], key=f"tabs_{ws_id}", default=ss.start_tab)
    with t_files:
        tab_files(ws_id, ws)
    with t_chat:
        tab_chat(ws_id)
    with t_dash:
        tab_dashboard(ws_id, ws)


# ----------------------------------------------------------------------------- other views

def view_agents():
    st.markdown('<div class="page-title">Agents</div>', unsafe_allow_html=True)
    st.markdown(f'<div class="card"><h4>● {AGENT_NAME}</h4><p>{AGENT_BLURB}</p></div>', unsafe_allow_html=True)
    st.markdown("**Works as a team of four specialist agents**")
    for name, desc in STAGES:
        st.markdown(f'<div class="card"><h4>{name}</h4><p>{desc}</p></div>', unsafe_allow_html=True)
    st.button("Start a chat", icon=":material/add_comment:", on_click=new_chat, key="agents_start")


def view_tasks(workspaces: list[dict]):
    st.markdown('<div class="page-title">Tasks</div>', unsafe_allow_html=True)
    if not workspaces:
        st.info("No workspaces yet. Start a chat and attach your files.")
    for w in workspaces:
        st.markdown(f'<div class="card"><h4>{html.escape(util.workspace_title(w))}</h4><p>{w.get("file_count", 0)} files · '
                    f'current version {util.version_label({"version": w.get("current_version")})} · updated {util.fmt_ts(w.get("updated_at"), DISPLAY_TZ)}</p></div>',
                    unsafe_allow_html=True)
        st.button("Open", key=f"task_{w['workspace_id']}", on_click=open_workspace, args=(w["workspace_id"],))


def view_favs(workspaces: list[dict]):
    st.markdown('<div class="page-title">My favourites</div>', unsafe_allow_html=True)
    favs = [w for w in workspaces if w["workspace_id"] in st.session_state.favs]
    if not favs:
        st.info("No favourites yet. Open a chat and tap the star.")
    for w in favs:
        st.button(f"★ {util.workspace_title(w)}", key=f"fav_{w['workspace_id']}", on_click=open_workspace, args=(w["workspace_id"],))


def view_analytics(workspaces: list[dict]):
    st.markdown('<div class="page-title">Analytics</div>', unsafe_allow_html=True)
    st.metric("Workspaces", len(workspaces))
    st.metric("Files across workspaces", sum(w.get("file_count", 0) or 0 for w in workspaces))


# ----------------------------------------------------------------------------- main

init_state()
_workspaces = list_workspaces()
sidebar(_workspaces)
_view = st.session_state.view
if _view == "workspace" and not st.session_state.current:
    _view = "home"
{"home": view_home, "workspace": view_workspace, "agents": view_agents, "tasks": lambda: view_tasks(_workspaces),
 "favs": lambda: view_favs(_workspaces), "analytics": lambda: view_analytics(_workspaces)}[_view]()

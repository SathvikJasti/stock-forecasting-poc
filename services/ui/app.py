"""Streamlit UI for the stock planning demo. Presentation only: files go to Cloud Storage, everything else is a call to the
orchestrator REST API (POST /runs, GET /runs/{id}, POST /chat, GET /runs/{id}/summary/download). Single user, no login."""
import os
import time
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import streamlit as st

import api_client
import style
import util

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

def init_state():
    ss = st.session_state
    ss.setdefault("chats", [])
    ss.setdefault("current", None)
    ss.setdefault("view", "home")
    ss.setdefault("agent_select", "Select an agent")
    ss.setdefault("pending", None)
    ss.setdefault("queue", [])
    ss.setdefault("notice", None)
    if "client" not in ss:
        ss.client = api_client.OrchestratorClient()


def current_chat():
    return next((c for c in st.session_state.chats if c["id"] == st.session_state.current), None)


def go(view: str):
    st.session_state.view = view


def new_chat():
    st.session_state.view, st.session_state.current = "home", None
    st.session_state.agent_select = "Select an agent"


def open_chat(chat_id: str):
    st.session_state.view, st.session_state.current = "chat", chat_id


def pick_agent(name: str):
    st.session_state.agent_select = name


def toggle_fav(chat_id: str):
    for c in st.session_state.chats:
        if c["id"] == chat_id:
            c["fav"] = not c["fav"]


# ----------------------------------------------------------------------------- sidebar

def sidebar():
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
            shown = util.filter_chats(st.session_state.chats, q)
            if not shown:
                st.markdown('<div class="side-empty">No chats yet</div>', unsafe_allow_html=True)
            for c in reversed(shown):
                st.button(c["title"], key=f"chat_{c['id']}", on_click=open_chat, args=(c["id"],), icon=":material/chat_bubble_outline:")
        with st.container(key="sidebar_bottom"):
            st.button("Analytics", icon=":material/bar_chart:", on_click=go, args=("analytics",), key="nav_an")
            st.markdown(f'<div class="usercard"><div class="avatar">{USER_INITIALS}</div><div><div class="uname">{USER_NAME}</div>'
                        f'<div class="usub">Demo account</div></div></div>'
                        '<div class="copyright">© 2026 All Rights Reserved by Quantum Integrators</div>', unsafe_allow_html=True)


# ----------------------------------------------------------------------------- views

def local_hour() -> int:
    try:
        return datetime.now(ZoneInfo(st.context.timezone or "UTC")).hour
    except Exception:  # noqa: BLE001
        return datetime.now().hour


def view_home():
    st.markdown(f'<div class="greeting">{util.greeting(local_hour(), USER_NAME.split()[0])}</div>', unsafe_allow_html=True)
    with st.container(key="home"):
        with st.form("composer", border=False, clear_on_submit=False):
            text = st.text_area("Message", placeholder="Ask me anything...  or attach your demand and stock .xlsx files and say 'build the plan'",
                                label_visibility="collapsed", height=90)
            c1, c2, c3 = st.columns([3, 4, 1], vertical_alignment="top")
            with c1:
                st.selectbox("Agent", ["Select an agent", AGENT_NAME], key="agent_select", label_visibility="collapsed")
            with c2:
                files = st.file_uploader("Attach .xlsx files", type=["xlsx"], accept_multiple_files=True, label_visibility="collapsed")
            with c3:
                sent = st.form_submit_button("", icon=":material/send:")
        st.markdown('<div class="compliance">ⓘ Data handling &amp; compliance: demand is public US Medicaid data (CMS SDUD); '
                    'stock levels are <b>SIMULATED</b>; transport costs are benchmarks, not quotes.</div>', unsafe_allow_html=True)
    with st.container(key="chips"):
        st.button(AGENT_NAME, icon=":material/fiber_manual_record:", on_click=pick_agent, args=(AGENT_NAME,), key="chip_agent")
    st.markdown('<div class="hint">Pick the agent you want to ask. Your session with it starts when you send the first message.</div>',
                unsafe_allow_html=True)
    if st.session_state.notice:
        st.warning(st.session_state.notice)
    if sent:
        st.session_state.notice = None
        if st.session_state.agent_select == "Select an agent":
            st.session_state.notice = "Select an agent first."
            st.rerun()
        elif not text.strip() and not files:
            st.session_state.notice = "Type a message or attach .xlsx files."
            st.rerun()
        else:
            chat = {"id": uuid.uuid4().hex[:8], "title": util.title_from(text, [f.name for f in files]), "agent": AGENT_NAME,
                    "run_id": None, "messages": [], "fav": False, "session_id": None, "summary": None}
            st.session_state.chats.append(chat)
            st.session_state.current, st.session_state.view = chat["id"], "chat"
            st.session_state.pending = {"text": text.strip(), "files": [(f.name, f.getvalue()) for f in files]}
            st.rerun()


def render_run_message(m: dict, chat: dict):
    ok = m["status"] == "completed"
    st.markdown(f"**{'Your stock plan is ready' if ok else 'The run did not complete'}** · run `{m['run_id']}`")
    for s in m["steps"]:
        blurb = util.result_blurb(s) if s["status"] == "done" else (s.get("message") or "")
        st.markdown(f'<div class="step-row">{util.step_line(s)} <small>{blurb}</small></div>', unsafe_allow_html=True)
    if ok and chat.get("summary"):
        st.download_button("Download summary (.xlsx)", chat["summary"], file_name=f"summary_{m['run_id']}.xlsx",
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                           icon=":material/download:", key=f"dl_{m['run_id']}")
        st.markdown('<span class="sim-note">Stock levels are SIMULATED · transport costs are benchmarks, not quotes. '
                    'Ask me which drugs need express shipping and why.</span>', unsafe_allow_html=True)


MAX_RUN_WAIT_S = 600   # a normal run takes 1.5-3.5 minutes


def summary_with_retry(client, run_id: str, tries: int = 5) -> bytes:
    """The summary endpoint answers 409 until the run record says completed; that can trail the last step briefly."""
    for i in range(tries):
        try:
            return client.summary_bytes(run_id)
        except RuntimeError as e:
            if not str(e).startswith("409") or i == tries - 1:
                raise
            time.sleep(2)


def run_pipeline(chat: dict, files: list[tuple[str, bytes]]):
    """Upload files, start the run, show live per-step progress from GET /runs/{id}. Returns the message to store."""
    client = st.session_state.client
    run_id = util.new_run_id()
    with st.chat_message("assistant", avatar=style.ASSISTANT_AVATAR):
        box = st.status("Uploading files...", expanded=True)
        holder = box.empty()
        try:
            api_client.upload_raw(run_id, files)
            client.create_run(run_id)
            chat["run_id"] = run_id
            box.update(label="Building your stock plan...")
            deadline = time.monotonic() + MAX_RUN_WAIT_S
            while True:
                run = client.get_run(run_id)
                holder.markdown("\n\n".join(util.step_line(s) for s in run["steps"]) or "Starting...")
                outcome = util.run_outcome(run)
                if outcome:
                    break
                if time.monotonic() > deadline:
                    raise TimeoutError(f"no result after {MAX_RUN_WAIT_S // 60} minutes (run {run_id})")
                time.sleep(2)
            if outcome == "completed":
                chat["summary"] = summary_with_retry(client, run_id)
            box.update(label="Plan ready" if outcome == "completed" else "Run failed",
                       state="complete" if outcome == "completed" else "error")
            return {"role": "assistant", "kind": "run", "run_id": run_id, "status": outcome, "steps": run["steps"]}
        except Exception as e:  # noqa: BLE001 - show it in the chat instead of a stack trace
            box.update(label="Something went wrong", state="error")
            return {"role": "assistant", "kind": "text", "text": f"Sorry, that failed: {e}"}


def view_chat():
    chat = current_chat()
    if not chat:
        return new_chat()
    star = "★" if chat["fav"] else "☆"
    h1, h2 = st.columns([12, 1], vertical_alignment="center")
    h1.markdown(f'<div class="chat-head">{chat["title"]} <span class="agent-badge">● {chat["agent"]}</span></div>', unsafe_allow_html=True)
    h2.button(star, key="fav_btn", on_click=toggle_fav, args=(chat["id"],), help="Favourite")
    for m in chat["messages"]:
        with st.chat_message(m["role"], avatar=USER_AVATAR if m["role"] == "user" else style.ASSISTANT_AVATAR):
            if m.get("kind") == "run":
                render_run_message(m, chat)
            else:
                st.markdown(m["text"])
    pend = st.session_state.pending
    if pend:
        # The pending item stays set until its answer is stored, so a rerun that interrupts the call retries it
        # instead of leaving a question without an answer.
        names = [n for n, _ in pend["files"]]
        user_text = pend["text"] or ("Attached: " + ", ".join(names))
        if pend["text"] and names:
            user_text += "\n\n📎 " + ", ".join(names)
        if not pend.get("shown"):
            pend["shown"] = True
            chat["messages"].append({"role": "user", "kind": "text", "text": user_text})
            with st.chat_message("user", avatar=USER_AVATAR):
                st.markdown(user_text)
        if names:
            st.session_state.pending = None        # a pipeline run must not be retried automatically
            chat["messages"].append(run_pipeline(chat, pend["files"]))
        elif not chat["run_id"]:
            chat["messages"].append({"role": "assistant", "kind": "text",
                                     "text": "Attach your demand and stock .xlsx files first, and I will build the plan. "
                                             "Then you can ask me questions about it."})
        else:
            with st.chat_message("assistant", avatar=style.ASSISTANT_AVATAR):
                with st.spinner("Thinking..."):
                    try:
                        r = st.session_state.client.chat(chat["run_id"], pend["text"], chat["session_id"])
                        chat["session_id"] = r["session_id"]
                        chat["messages"].append({"role": "assistant", "kind": "text", "text": r["reply"] or "(no answer)"})
                    except Exception as e:  # noqa: BLE001
                        chat["messages"].append({"role": "assistant", "kind": "text", "text": f"Sorry, that failed: {e}"})
        queue = st.session_state.queue
        st.session_state.pending = queue.pop(0) if queue else None
        st.rerun()
    prompt = st.chat_input("Ask about the plan, or attach new .xlsx files...", accept_file="multiple", file_type=["xlsx"])
    if prompt:
        item = {"text": (prompt.text or "").strip(), "files": [(f.name, f.getvalue()) for f in prompt.files]}
        if st.session_state.pending:              # one still being answered: ask it afterwards
            st.session_state.queue.append(item)
        else:
            st.session_state.pending = item
        st.rerun()


def view_agents():
    st.markdown('<div class="page-title">Agents</div>', unsafe_allow_html=True)
    st.markdown(f'<div class="card"><h4>● {AGENT_NAME}</h4><p>{AGENT_BLURB}</p></div>', unsafe_allow_html=True)
    st.markdown("**Works as a team of four specialist agents**")
    for name, desc in STAGES:
        st.markdown(f'<div class="card"><h4>{name}</h4><p>{desc}</p></div>', unsafe_allow_html=True)
    st.button("Start a chat", icon=":material/add_comment:", on_click=new_chat, key="agents_start")


def view_tasks():
    st.markdown('<div class="page-title">Tasks</div>', unsafe_allow_html=True)
    runs = [(c, m) for c in st.session_state.chats for m in c["messages"] if m.get("kind") == "run"]
    if not runs:
        st.info("No runs yet. Start a chat and attach your files.")
    for c, m in reversed(runs):
        total = sum(s.get("seconds") or 0 for s in m["steps"])
        st.markdown(f'<div class="card"><h4>{c["title"]}</h4><p>run <code>{m["run_id"]}</code> · {m["status"]} · {total:.0f}s</p></div>',
                    unsafe_allow_html=True)
        st.button("Open chat", key=f"task_{m['run_id']}", on_click=open_chat, args=(c["id"],))


def view_favs():
    st.markdown('<div class="page-title">My favourites</div>', unsafe_allow_html=True)
    favs = [c for c in st.session_state.chats if c["fav"]]
    if not favs:
        st.info("No favourites yet. Open a chat and tap the star.")
    for c in favs:
        st.button(f"★ {c['title']}", key=f"fav_{c['id']}", on_click=open_chat, args=(c["id"],))


def view_analytics():
    st.markdown('<div class="page-title">Analytics</div>', unsafe_allow_html=True)
    runs = [m for c in st.session_state.chats for m in c["messages"] if m.get("kind") == "run"]
    if not runs:
        st.info("No runs in this session yet.")
        return
    last = runs[-1]
    st.markdown(f"Step timings for the latest run `{last['run_id']}` (seconds, as reported by the orchestrator)")
    st.bar_chart({s["label"]: s.get("seconds") or 0 for s in last["steps"]}, horizontal=True)
    st.metric("Runs this session", len(runs))


# ----------------------------------------------------------------------------- main

init_state()
sidebar()
{"home": view_home, "chat": view_chat, "agents": view_agents, "tasks": view_tasks, "favs": view_favs,
 "analytics": view_analytics}[st.session_state.view]()

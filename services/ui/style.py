"""Look and feel: modelled on the AskAI enterprise chat screen (rounded cards on a light-blue page, left rail, centred
greeting, composer card with agent selector, agent chips)."""

BLUE = "#1F5FD6"
LOGO_SVG = f"""
<div class="askai-logo">
  <svg width="40" height="40" viewBox="0 0 40 40" fill="none" xmlns="http://www.w3.org/2000/svg">
    <circle cx="18" cy="18" r="13" stroke="{BLUE}" stroke-width="3.2"/>
    <path d="M27.5 27.5 L35 35" stroke="{BLUE}" stroke-width="3.6" stroke-linecap="round"/>
    <rect x="10.5" y="12.5" width="15" height="11" rx="4" fill="#1B2A52"/>
    <circle cx="15" cy="18" r="1.7" fill="#7FE0FF"/><circle cx="21" cy="18" r="1.7" fill="#7FE0FF"/>
    <path d="M30 6 l1 2.4 2.4 1 -2.4 1 -1 2.4 -1 -2.4 -2.4 -1 2.4 -1z" fill="#F5A524"/>
  </svg>
  <div>
    <div class="askai-word">Ask<span>AI</span></div>
    <div class="askai-tag">INTELLIGENCE, UNIFIED FOR ENTERPRISE</div>
  </div>
</div>
"""

CSS = f"""
<style>
@import url('https://fonts.googleapis.com/css2?family=Outfit:wght@300;400;500;600&display=swap');
html, body, .stApp, .stApp p, .stApp span, .stApp div, .stApp label, .stApp button, .stApp input, .stApp textarea {{ font-family: 'Outfit', 'Segoe UI', sans-serif; }}
/* keep Streamlit's icon font (the rule above would turn icons into words) */
[data-testid="stIconMaterial"], .material-symbols-rounded, [class*="material-symbols"] {{ font-family: 'Material Symbols Rounded' !important; }}
.stApp {{ background: #E9EFFA; }}
header[data-testid="stHeader"], footer, #MainMenu, [data-testid="stToolbar"], [data-testid="stDecoration"] {{ display: none !important; }}

/* ---- main white card ---- */
[data-testid="stMainBlockContainer"] {{
  background: #FFFFFF; border-radius: 20px; margin: 10px 10px 10px 0; padding: 2rem 3rem 5rem 3rem;
  max-width: none; min-height: calc(100vh - 20px);
  flex-shrink: 0;   /* Streamlit >=1.5x lays the scroll area out as a flex column: without this the card stays one screen tall,
                       long chats overflow it and the sticky chat input is stranded mid-page */
}}
/* chat input bar: pinned to the bottom of the white card, opaque so messages scroll underneath it */
[data-testid="stBottom"] {{ background: transparent; }}
[data-testid="stBottomBlockContainer"] {{
  background: #FFFFFF; margin: 0 10px 10px 0; padding: .75rem 3rem 1rem 3rem; max-width: none;
  width: calc(100% - 10px); border-radius: 0 0 20px 20px;
}}
/* on chat pages the card and the input bar read as one white card */
[data-testid="stMainBlockContainer"]:has([data-testid="stChatMessage"]) {{
  margin-bottom: 0; border-radius: 20px 20px 0 0; padding-bottom: 1rem; min-height: calc(100vh - 108px);
}}
[data-testid="stMain"] {{ background: transparent; }}

/* ---- sidebar card ---- */
section[data-testid="stSidebar"] {{ background: transparent; width: 268px !important; min-width: 268px !important; }}
section[data-testid="stSidebar"] > div:first-child {{
  background: #F4F7FD; border-radius: 20px; margin: 10px 0 10px 10px; height: calc(100vh - 20px);
  border: 1px solid #E3EAF8;
}}
section[data-testid="stSidebar"] > div:first-child {{ position: relative; }}
section[data-testid="stSidebar"] [data-testid="stSidebarUserContent"] {{ padding: 1rem 0.7rem 0.6rem 0.7rem !important; }}
section[data-testid="stSidebar"] [data-testid="stSidebarContent"] {{ padding: 0 !important; }}
.st-key-nav [data-testid="stVerticalBlock"], .st-key-chatlist [data-testid="stVerticalBlock"] {{ gap: 0.15rem; }}
[data-testid="stSidebarHeader"] {{ display: none; }}
.st-key-sidebar_bottom {{ position: fixed; bottom: 22px; left: 20px; width: 232px; }}
.st-key-chatlist {{ min-height: 28px; max-height: 38vh; overflow-y: auto; }}

.askai-logo {{ display: flex; align-items: center; gap: 8px; padding: 2px 4px 14px 4px; }}
.askai-word {{ font-size: 21px; font-weight: 600; color: #1B2333; line-height: 1; }}
.askai-word span {{ color: {BLUE}; }}
.askai-tag {{ font-size: 5.6px; letter-spacing: .6px; color: #5B6783; margin-top: 3px; }}

/* nav items */
.st-key-nav button, .st-key-chatlist button, .st-key-sidebar_bottom button {{
  justify-content: flex-start; border: none; background: transparent; box-shadow: none; color: #1B2333;
  font-size: 16px; font-weight: 400; padding: .55rem .5rem; border-radius: 10px; width: 100%;
}}
.st-key-nav button:hover, .st-key-chatlist button:hover, .st-key-sidebar_bottom button:hover {{ background: #E6EDFB; color: {BLUE}; }}
.st-key-nav button p, .st-key-chatlist button p, .st-key-sidebar_bottom button p {{ text-align: left; }}
.side-title {{ display: flex; align-items: center; gap: 10px; font-size: 16px; color: #1B2333; padding: 6px 6px 8px 6px;
  border-top: 1px solid #E1E8F6; margin-top: 8px; }}
.side-title .grow {{ flex: 1; }}
.st-key-sidetitle {{ border-top: 1px solid #E1E8F6; margin-top: 10px; padding: 10px 6px 0 6px; }}
.st-key-sidetitle p {{ font-size: 16px; color: #1B2333; margin: 0; }}
.side-empty {{ color: #6B7794; font-size: 13px; padding: 4px 8px; }}
section[data-testid="stSidebar"] input {{ border-radius: 10px; background: #FFFFFF; font-size: 14px; }}

.usercard {{ display: flex; align-items: center; gap: 10px; background: #E9EFFB; border-radius: 14px; padding: 9px 10px; margin-top: 6px; }}
.avatar {{ flex: none; width: 38px; height: 38px; border-radius: 50%; background: #1B2A52; color: #fff; display: flex; align-items: center;
  justify-content: center; font-size: 13px; font-weight: 600; }}
.uname {{ font-size: 15px; font-weight: 500; color: #1B2333; line-height: 1.1; }}
.usub {{ font-size: 11.5px; color: #6B7794; }}
.copyright {{ font-size: 9.5px; color: #7B86A0; padding: 8px 2px 0 2px; }}

/* ---- greeting + composer ---- */
.greeting {{ text-align: center; font-size: 46px; font-weight: 400; color: #151B2B; margin: 9vh 0 26px 0; letter-spacing: -.5px; }}
.st-key-home [data-testid="stForm"] {{
  max-width: 900px; margin: 0 auto; background: #EEF3FD; border: 1px solid #D9E4F8; border-radius: 22px; padding: 12px;
}}
.st-key-home textarea {{ background: #FFFFFF !important; border-radius: 16px !important; border: 1px solid #E3EAF8 !important;
  min-height: 74px; font-size: 15px; }}
.st-key-home [data-testid="stSelectbox"] > div > div {{ border: 1px dashed #B9C8E6; background: #FFFFFF; border-radius: 10px; min-height: 36px; }}
.st-key-home [data-testid="stFileUploaderDropzone"] {{ padding: 4px 8px; background: #FFFFFF; border-radius: 10px; border: 1px dashed #B9C8E6; min-height: 36px; }}
.st-key-home [data-testid="stFileUploaderDropzone"] button {{ padding: .15rem .8rem; font-size: 14px; }}
.st-key-home [data-testid="stFileUploaderDropzoneInstructions"] {{ display: none; }}
.st-key-home [data-testid="stFileUploader"] section {{ padding: 0; }}
.st-key-home .stFormSubmitButton button, .send-btn button {{
  background: #DCE8FB; color: {BLUE}; border: none; border-radius: 12px; height: 44px; width: 52px; }}
.st-key-home .stFormSubmitButton button:hover {{ background: #C9DCF8; color: {BLUE}; }}
.st-key-chips {{ max-width: 900px; margin: 14px auto 0 auto; }}
.st-key-chips button {{ border-radius: 999px; background: #FFFFFF; border: 1px solid #DCE5F5; color: #1B2333; font-weight: 500; padding: .35rem 1rem; }}
.st-key-chips button:hover {{ border-color: {BLUE}; color: {BLUE}; }}
.st-key-chips [data-testid="stIconMaterial"] {{ color: #1FA45B; font-size: 14px; }}
.hint {{ max-width: 900px; margin: 10px auto 0 auto; font-size: 13px; color: #5B6783; }}
.compliance {{ max-width: 900px; margin: 6px auto 0 auto; font-size: 12px; color: #34415E; padding-left: 8px; }}

/* ---- chat ---- */
.chat-head {{ display: flex; align-items: center; gap: 10px; font-size: 22px; font-weight: 500; color: #151B2B; margin-bottom: 6px; }}
.agent-badge {{ font-size: 12px; background: #E8F7EE; color: #1B7F4A; border-radius: 999px; padding: 2px 10px; }}
[data-testid="stChatMessage"] {{ background: transparent; padding: .4rem 0; max-width: 980px; }}
[data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"]) {{ flex-direction: row-reverse; text-align: right; }}
[data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"]) [data-testid="stChatMessageContent"] {{
  background: #EEF3FD; border-radius: 16px; padding: .6rem 1rem; margin-left: auto; max-width: 70%; }}
[data-testid="stChatInput"] {{ border-radius: 18px; border: 1px solid #D9E4F8; background: #EEF3FD; }}
.step-row {{ font-size: 15px; padding: 2px 0; color: #1B2333; }}
.step-row small {{ color: #6B7794; }}
.page-title {{ font-size: 30px; font-weight: 500; color: #151B2B; margin-bottom: 14px; }}
.card {{ border: 1px solid #E1E8F6; border-radius: 16px; padding: 16px 18px; background: #FBFCFF; margin-bottom: 12px; }}
.card h4 {{ margin: 0 0 4px 0; font-size: 17px; font-weight: 500; }}
.card p {{ margin: 0; color: #4A5876; font-size: 14px; }}
.sim-note {{ font-size: 12px; background: #FFF6DB; color: #7A5B00; border-radius: 8px; padding: 4px 10px; display: inline-block; }}
</style>
"""


import base64 as _b64


def _avatar(bg: str, inner: str) -> str:
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" viewBox="0 0 64 64"><circle cx="32" cy="32" r="32" fill="{bg}"/>'
           f'{inner}</svg>')
    return "data:image/svg+xml;base64," + _b64.b64encode(svg.encode()).decode()


def user_avatar(initials: str) -> str:
    return _avatar("#1B2A52", '<text x="32" y="40" text-anchor="middle" font-family="Arial" font-size="24" font-weight="700" '
                              f'fill="#fff">{initials}</text>')
ASSISTANT_AVATAR = _avatar("#EAF1FF", '<circle cx="29" cy="29" r="14" fill="none" stroke="#1F5FD6" stroke-width="4"/>'
                           '<path d="M39 39 L50 50" stroke="#1F5FD6" stroke-width="5" stroke-linecap="round"/>'
                           '<rect x="21" y="23" width="16" height="12" rx="4" fill="#1B2A52"/><circle cx="26" cy="29" r="2" fill="#7FE0FF"/>'
                           '<circle cx="32" cy="29" r="2" fill="#7FE0FF"/>')

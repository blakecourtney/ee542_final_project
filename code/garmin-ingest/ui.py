"""Relay! look and feel: theme CSS and small HTML building blocks for the Streamlit pages.

Presentation only. Nothing here reads or writes the databases.
"""
import re
from datetime import datetime
from html import escape
from typing import Iterable, List, Optional

import streamlit as st

# ---------------------------------------------------------------------------
# Palette. Surfaces are tinted plum instead of slate grey.
# ---------------------------------------------------------------------------
INK = "#0F0B22"          # page background
SURFACE = "#1B1538"      # cards, inputs
SURFACE_2 = "#251C4A"    # raised / hover
LINE = "#3A2D6B"         # borders
TEXT = "#F5F1FF"
MUTED = "#B9AEE0"        # lavender instead of grey
VIOLET = "#A78BFA"       # Relay! AI
VIOLET_DEEP = "#7C4DFF"  # primary actions
MINT = "#5EEAD4"         # human coach

# Readiness zones (load ratio = last 7 days / usual week)
ZONES = {
    "build":  {"color": "#60A5FA", "label": "Room to build"},
    "steady": {"color": "#34D399", "label": "Steady"},
    "ease":   {"color": "#FBBF24", "label": "Ease off"},
    "rest":   {"color": "#FB7185", "label": "Rest"},
}

# Sport identity: Material Symbols icon name + colour
SPORTS = [
    (("run",), "directions_run", "#FF8A65"),
    (("indoor_cycling", "virtual_ride", "spin"), "pedal_bike", "#7DD3FC"),
    (("bik", "cycl", "ride"), "directions_bike", "#7DD3FC"),
    (("walk",), "directions_walk", "#A3E635"),
    (("hik",), "hiking", "#A3E635"),
    (("swim", "pool"), "pool", "#22D3EE"),
    (("strength", "weight", "lift"), "fitness_center", "#F0ABFC"),
    (("yoga", "pilates", "breath"), "self_improvement", "#C4B5FD"),
]


def sport_style(activity_type: Optional[str]):
    t = (activity_type or "").lower()
    for keys, icon_name, color in SPORTS:
        if any(k in t for k in keys):
            return icon_name, color
    return "bolt", "#E9D5FF"


def icon(name: str, size: int = 20, color: Optional[str] = None) -> str:
    style = f"font-size:{size}px;" + (f"color:{color};" if color else "")
    return f'<span class="relay-icon" style="{style}">{escape(name)}</span>'


def sport_badge(activity_type: Optional[str], size: int = 44) -> str:
    name, color = sport_style(activity_type)
    return (f'<span class="relay-sport" style="--c:{color};width:{size}px;height:{size}px">'
            f'{icon(name, int(size * .52), color)}</span>')


def nice_date(value, with_time: bool = False) -> str:
    """'2026-12-04T16:36:00' -> 'Fri, Dec 4' (or 'Fri, Dec 4 · 4:36 PM')."""
    try:
        d = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return str(value or "")[:10]
    out = f"{d:%a}, {d:%b} {d.day}"
    if d.year != datetime.now().year:
        out += f", {d.year}"
    if with_time:
        out += f" · {d.strftime('%I:%M %p').lstrip('0')}"
    return out


def relative_day(value) -> str:
    try:
        d = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return ""
    days = (datetime.now().date() - d.date()).days
    if days <= 0:
        return "Today"
    if days == 1:
        return "Yesterday"
    if days < 7:
        return f"{days} days ago"
    return nice_date(d)


# ---------------------------------------------------------------------------
# Light markdown -> HTML (bold, bullet lists, paragraphs). Input is escaped first.
# ---------------------------------------------------------------------------
def _inline(text: str) -> str:
    t = escape(text.strip())
    t = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", t)
    t = re.sub(r"\[(\d+(?:,\s*\d+)*)\]", r'<sup class="relay-cite">\1</sup>', t)
    return t


def md_html(text: str) -> str:
    out, bullets = [], []

    def flush():
        if bullets:
            out.append("<ul>" + "".join(f"<li>{b}</li>" for b in bullets) + "</ul>")
            bullets.clear()

    for line in (text or "").splitlines():
        s = line.strip()
        if not s:
            flush()
            continue
        if re.match(r"^[*\-•]\s+", s):
            bullets.append(_inline(re.sub(r"^[*\-•]\s+", "", s)))
        else:
            flush()
            out.append(f"<p>{_inline(s)}</p>")
    flush()
    return "".join(out)


_SECTION = re.compile(r"^\s*\**\s*(recommendation|why|next step)\s*\**\s*:\s*\**\s*", re.I)


def parse_coaching(text: str) -> Optional[dict]:
    """Split 'Recommendation / Why / Next step' answers into parts. None if not in that shape."""
    parts, current = {}, None
    for line in (text or "").splitlines():
        m = _SECTION.match(line)
        if m:
            current = m.group(1).lower()
            parts[current] = [line[m.end():]]
        elif current:
            parts[current].append(line)
    if "recommendation" not in parts:
        return None
    return {k: "\n".join(v).strip() for k, v in parts.items()}


def coaching_body(text: str, compact: bool = False) -> str:
    """HTML for a coaching message. Structured answers get a highlighted next step."""
    p = parse_coaching(text)
    if not p:
        return f'<div class="relay-prose">{md_html(text)}</div>'
    html = f'<div class="relay-prose relay-lead">{md_html(p["recommendation"])}</div>'
    if p.get("why") and not compact:
        html += (f'<details class="relay-why"><summary>Why this helps</summary>'
                 f'<div class="relay-prose">{md_html(p["why"])}</div></details>')
    if p.get("next step"):
        html += (f'<div class="relay-nextstep">{icon("flag", 18)}'
                 f'<div><strong>Next step</strong><div>{_inline(p["next step"])}</div></div></div>')
    return html


# ---------------------------------------------------------------------------
# Components
# ---------------------------------------------------------------------------
def html(markup: str, target=None) -> None:
    (target or st).markdown(markup, unsafe_allow_html=True)


def page_header(title: str, subtitle: str = "", aside: str = "") -> None:
    html(f'<header class="relay-head"><div><h1>{escape(title)}</h1>'
         f'{f"<p>{escape(subtitle)}</p>" if subtitle else ""}</div>'
         f'{f"<div class=relay-head-aside>{aside}</div>" if aside else ""}</header>')


def section(title: str, note: str = "") -> None:
    html(f'<div class="relay-section"><h3>{escape(title)}</h3>'
         f'{f"<span>{escape(note)}</span>" if note else ""}</div>')


def coach_chip(trainer: str, img_src: Optional[str] = None) -> str:
    face = (f'<img src="{img_src}" alt="">' if img_src
            else f'<span>{escape(trainer[:1].upper())}</span>')
    return (f'<div class="relay-coachchip">{face}<div><small>Your coach</small>'
            f'<strong>{escape(trainer)}</strong></div></div>')


def spark(values: List[float], color: str, labels: Optional[List[str]] = None, unit: str = "") -> str:
    """Tiny bar sparkline as inline SVG. Each bar has a hover tooltip."""
    vals = [max(0.0, float(v or 0)) for v in values] or [0.0]
    n, top = len(vals), max(vals) or 1.0
    w, h, gap = 100.0, 28.0, 100.0 / len(vals) * .28
    bw = 100.0 / n - gap
    bars = []
    for i, v in enumerate(vals):
        bh = max(1.5, v / top * h) if v else 1.5
        tip = f"{labels[i]}: " if labels else ""
        tip += f"{v:,.1f}{unit}" if v % 1 else f"{v:,.0f}{unit}"
        bars.append(f'<rect x="{i * (bw + gap):.2f}" y="{h - bh:.2f}" width="{bw:.2f}" height="{bh:.2f}" '
                    f'rx="1" fill="{color}" opacity="{1 if v else .25}"><title>{escape(tip)}</title></rect>')
    return f'<svg class="relay-spark" viewBox="0 0 {w} {h}" preserveAspectRatio="none">{"".join(bars)}</svg>'


def stat_tile(label: str, value: str, delta: Optional[str] = None, direction: int = 0,
              sparkline: str = "", icon_name: Optional[str] = None, color: str = VIOLET) -> str:
    arrow = {1: "arrow_upward", -1: "arrow_downward"}.get(direction, "")
    d = ""
    if delta:
        d = f'<span class="relay-delta">{icon(arrow, 14) if arrow else ""}{escape(delta)}</span>'
    ic = icon(icon_name, 18, color) if icon_name else ""
    return (f'<div class="relay-tile" style="--c:{color}"><div class="relay-tile-label">{ic}{escape(label)}</div>'
            f'<div class="relay-tile-value">{escape(value)}</div>{d}{sparkline}</div>')


def tiles(items: Iterable[str], cols: int = 4) -> None:
    html(f'<div class="relay-tiles" style="--cols:{cols}">{"".join(items)}</div>')


def readiness_card(advice: dict, ratio: Optional[float]) -> str:
    zone = ZONES.get(advice.get("level"), {"color": MUTED, "label": "Unknown"})
    color = zone["color"]
    meter = ""
    if ratio is not None:
        # scale 0 .. 2.0x the usual week; zone edges at 0.8 / 1.3 / 1.5
        pos = min(max(ratio, 0), 2.0) / 2.0 * 100
        meter = (
            '<div class="relay-meter">'
            '<div class="relay-meter-track">'
            f'<i style="width:40%;background:{ZONES["build"]["color"]}"></i>'
            f'<i style="width:25%;background:{ZONES["steady"]["color"]}"></i>'
            f'<i style="width:10%;background:{ZONES["ease"]["color"]}"></i>'
            f'<i style="width:25%;background:{ZONES["rest"]["color"]}"></i>'
            f'<b style="left:{pos:.1f}%"><em>{ratio:.2f}×</em></b></div>'
            '<div class="relay-meter-scale"><span>Lighter than usual</span><span>Your usual week</span>'
            '<span>Much heavier</span></div></div>'
        )
    reasons = "".join(f"<li>{escape(r)}</li>" for r in advice.get("reasons", []))
    return (
        f'<div class="relay-ready" style="--c:{color}">'
        f'<div class="relay-ready-top"><span class="relay-ready-dot"></span>'
        f'<h2>{escape(advice["headline"])}</h2></div>'
        f'<p>{escape(advice["advice"])}</p>{meter}'
        f'{f"<ul class=relay-reasons>{reasons}</ul>" if reasons else ""}'
        '</div>'
    )


def workout_row(w: dict, metrics: str, reviewed: bool, pretty: str) -> str:
    chip = ('<span class="relay-chip relay-chip-done">' + icon("check", 14) + 'Reviewed</span>' if reviewed
            else '<span class="relay-chip">' + icon("schedule", 14) + 'Awaiting coach</span>')
    return (f'<div class="relay-row">{sport_badge(w.get("activity_type"), 40)}'
            f'<div class="relay-row-main"><strong>{escape(pretty)}</strong>'
            f'<span>{escape(nice_date(w.get("start_time_local")))} · {escape(metrics)}</span></div>{chip}</div>')


def message_card(body_html: str, who: str, when: str, kind: str = "coach", about: str = "") -> str:
    """kind: 'coach' (human, mint) or 'ai' (violet)."""
    label = {"coach": "Coach", "ai": "Relay! AI"}.get(kind, "")
    return (f'<article class="relay-msg relay-msg-{kind}"><div class="relay-msg-meta">'
            f'<span class="relay-msg-who">{escape(who)}</span><span class="relay-msg-tag">{label}</span>'
            f'<span class="relay-msg-when">{escape(when)}</span></div>{body_html}'
            f'{f"<div class=relay-msg-about>{escape(about)}</div>" if about else ""}</article>')


def bubble(text: str, mine: bool, who: str, when: str) -> str:
    side = "mine" if mine else "theirs"
    return (f'<div class="relay-bubble-row relay-{side}"><div class="relay-bubble">'
            f'{md_html(text)}<small>{escape(who)} · {escape(when)}</small></div></div>')


def sidebar_profile(name: str, trainer: Optional[str], role: str, status: Optional[str], syncing: bool) -> None:
    initials = "".join(p[0].upper() for p in name.split()[:2]) or "?"
    sub = f"Coached by {escape(trainer)}" if trainer else ("Trainer" if role == "trainer" else "")
    pill = ""
    if status:
        cls = "relay-sync relay-sync-on" if syncing else (
            "relay-sync relay-sync-warn" if "Couldn't" in status else "relay-sync")
        pill = f'<div class="{cls}"><i></i>{escape(status)}</div>'
    html(
        '<div class="relay-brand">Relay<span>!</span></div>'
        f'<div class="relay-me"><span class="relay-avatar">{escape(initials)}</span>'
        f'<div><strong>{escape(name)}</strong><small>{sub}</small></div></div>{pill}',
        st.sidebar,
    )


# ---------------------------------------------------------------------------
# Theme
# ---------------------------------------------------------------------------
THEME_CSS = f"""
<style>
@import url('https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:opsz,wght@12..96,500;12..96,700;12..96,800&display=swap');
:root {{
  --ink:{INK}; --surface:{SURFACE}; --surface2:{SURFACE_2}; --line:{LINE};
  --text:{TEXT}; --muted:{MUTED}; --lilac:#EEE8FF; --lilac-2:#E1D6FF; --lilac-line:#C7B6FF; --ink-text:#1C1438; --violet:{VIOLET}; --violet-deep:{VIOLET_DEEP}; --mint:{MINT};
  --display:'Bricolage Grotesque', 'Source Sans 3', 'Source Sans Pro', sans-serif;
  color-scheme: dark;
}}
.stApp {{
  background:
    radial-gradient(900px 500px at 100% -10%, #3B1F7A55 0%, transparent 60%),
    radial-gradient(700px 400px at -10% 110%, #0E5E5633 0%, transparent 60%),
    var(--ink);
  color: var(--text);
}}
[data-testid="stHeader"] {{ background: transparent; }}
.block-container {{ max-width: 1180px; padding-top: 2.6rem; padding-bottom: 4rem; }}
h1, h2, h3 {{ font-family: var(--display) !important; color: var(--text) !important; letter-spacing: -.02em; }}
p, li {{ color: var(--text); }}
[data-testid="stCaptionContainer"], [data-testid="stCaptionContainer"] p {{ color: var(--muted) !important; }}
a {{ color: var(--violet) !important; }}
.relay-icon {{ font-family: 'Material Symbols Rounded'; font-weight: normal; font-style: normal; line-height: 1;
  letter-spacing: normal; text-transform: none; display: inline-block; white-space: nowrap;
  font-feature-settings: 'liga'; -webkit-font-smoothing: antialiased; vertical-align: -0.2em; }}

/* ---------- sidebar ---------- */
[data-testid="stSidebar"] {{ background: linear-gradient(180deg, #160F30 0%, #120C27 100%); border-right: 1px solid var(--line); }}
[data-testid="stSidebar"] [data-testid="stMarkdownContainer"] p {{ color: var(--muted); }}
.relay-brand {{ font-family: var(--display); font-size: 2.1rem; font-weight: 800; font-style: italic;
  letter-spacing: -.05em; color: #EDE5FF; line-height: 1; margin: 0 0 22px; }}
.relay-brand span {{ color: var(--violet); }}
.relay-me {{ display: flex; gap: 12px; align-items: center; padding: 12px; border-radius: 16px;
  background: var(--surface); border: 1px solid var(--line); }}
.relay-me strong {{ display: block; color: var(--text); font-size: 1rem; }}
.relay-me small {{ color: var(--muted); font-size: .82rem; }}
.relay-avatar {{ width: 40px; height: 40px; border-radius: 50%; display: grid; place-items: center; flex-shrink: 0;
  background: linear-gradient(135deg, var(--violet-deep), #C084FC); color: white; font-weight: 700; }}
.relay-sync {{ display: flex; align-items: center; gap: 8px; margin: 10px 2px 4px; font-size: .8rem; color: var(--muted); }}
.relay-sync i {{ width: 8px; height: 8px; border-radius: 50%; background: #34D399; flex-shrink: 0; }}
.relay-sync-warn i {{ background: #FBBF24; }}
.relay-sync-on i {{ background: var(--violet); animation: relay-pulse 1.2s ease-in-out infinite; }}
@keyframes relay-pulse {{ 50% {{ opacity: .3; }} }}
@media (prefers-reduced-motion: reduce) {{ .relay-sync-on i {{ animation: none; }} }}

/* nav: the radio becomes a menu */
[data-testid="stSidebar"] [role="radiogroup"] {{ gap: 2px; }}
[data-testid="stSidebar"] [data-testid="stRadioOption"] {{ padding: 9px 12px; border-radius: 12px; margin: 0; width: 100%;
  border: 1px solid transparent; transition: background .15s; }}
[data-testid="stSidebar"] [data-testid="stRadioOption"]:hover {{ background: var(--surface); }}
[data-testid="stSidebar"] [data-testid="stRadioOption"] > div > div:first-child:not([data-testid]) {{ display: none; }}
[data-testid="stSidebar"] [data-testid="stRadioOption"] p {{ display: flex; align-items: center; gap: 10px; }}
[data-testid="stSidebar"] [data-testid="stRadioOption"] p span[role=img] {{ font-size: 1.2rem; }}
[data-testid="stSidebar"] [data-testid="stRadioOption"][data-selected="true"] p span[role=img] {{ color: var(--violet); }}
[data-testid="stSidebar"] [data-testid="stRadioOption"] p {{ color: var(--muted) !important; font-size: 1rem; }}
[data-testid="stSidebar"] [data-testid="stRadioOption"][data-selected="true"] {{
  background: linear-gradient(90deg, #7C4DFF40, #7C4DFF14); border-color: #7C4DFF66; }}
[data-testid="stSidebar"] [data-testid="stRadioOption"][data-selected="true"] p {{ color: var(--text) !important; font-weight: 600; }}
[data-testid="stSidebar"] [data-testid="stRadioOption"]:has(input:focus-visible) {{ outline: 2px solid var(--violet); }}
[data-testid="stSidebar"] hr {{ border-color: var(--line); }}

/* ---------- Streamlit widgets: no grey ---------- */
[data-testid="stMetric"] {{ background: var(--surface); border: 1px solid var(--line); border-radius: 16px; padding: 14px 14px; }}
[data-testid="stMetricLabel"] p {{ color: var(--muted) !important; }}
[data-testid="stMetricValue"] {{ font-family: var(--display); color: var(--text); font-size: clamp(1.05rem, 1.55vw, 1.6rem) !important; }}
[data-testid="stVerticalBlockBorderWrapper"], [data-testid="stForm"],
[data-testid="stVerticalBlock"][style*="border"], [data-testid="stMain"] [data-testid="stVerticalBlock"].st-emotion-cache-6aiq73 {{
  border-color: var(--line) !important; border-radius: 18px !important; background: #1B153899; }}
[data-testid="stExpander"] details {{ background: var(--surface); border: 1px solid var(--line) !important; border-radius: 14px; }}
[data-testid="stExpander"] summary:hover {{ color: var(--violet); }}
[data-testid="stBottom"] > div, [data-testid="stBottomBlockContainer"] {{ background: transparent !important; }}
.stButton button, .stFormSubmitButton button, .stDownloadButton button {{
  border-radius: 999px; font-weight: 600; border: 1px solid var(--line); background: var(--surface); color: var(--text); }}
.stButton button:hover, .stFormSubmitButton button:hover {{ border-color: var(--violet); color: #EDE5FF; background: var(--surface2); }}
button[kind="primary"], button[kind="primaryFormSubmit"] {{
  background: linear-gradient(135deg, var(--violet-deep), #A855F7) !important; color: white !important; border: 0 !important; }}
[data-testid="stAlert"] {{ border-radius: 14px; }}
[data-testid="stAlertContainer"] {{ background: #7C4DFF1F !important; border: 1px solid #7C4DFF4D; color: #E4DAFF !important; }}
[data-testid="stAlertContainer"] p {{ color: #E4DAFF !important; }}
[data-testid="stAlertContentSuccess"] p {{ color: #C6F7EA !important; }}
div[data-testid="stAlertContainer"]:has([data-testid="stAlertContentSuccess"]) {{ background: #5EEAD41A !important; border-color: #5EEAD44D; }}
div[data-testid="stAlertContainer"]:has([data-testid="stAlertContentError"]) {{ background: #FB71851A !important; border-color: #FB71854D; }}
div[data-testid="stAlertContainer"]:has([data-testid="stAlertContentWarning"]) {{ background: #FBBF241A !important; border-color: #FBBF244D; }}
[data-testid="stTabs"] button[aria-selected="true"] p {{ color: var(--violet); }}
[data-testid="stChatMessage"] {{ background: transparent; padding: 4px 0; }}

/* ---------- widget armor ----------
   Streamlit may run in its built-in Light theme (saved browser preference, or the
   theme file not found). These rules pin every widget surface and text colour so the
   app looks the same either way. */
/* checkboxes and radios in the page body */
[data-testid="stCheckbox"] label > span:first-of-type, [data-testid="stCheckbox"] label > div:first-of-type:not([data-testid]) {{
  background: var(--surface2) !important; border-color: var(--line) !important; }}
[data-testid="stCheckbox"] label:has(input:checked) > span:first-of-type,
[data-testid="stCheckbox"] label:has(input:checked) > div:first-of-type:not([data-testid]) {{
  background: var(--violet-deep) !important; border-color: var(--violet-deep) !important; }}
[data-testid="stMain"] [data-testid="stRadioOption"] > div > div:first-child:not([data-testid]) {{
  background: var(--surface2) !important; border-color: var(--line) !important; }}
[data-testid="stMain"] [data-testid="stRadioOption"][data-selected="true"] > div > div:first-child:not([data-testid]) {{
  background: var(--violet-deep) !important; border-color: var(--violet-deep) !important; }}

/* metrics, expanders, plain text, toolbars, icons */
[data-testid="stMetricDelta"] {{ background: #7C4DFF1F !important; color: #D9CCFF !important; }}
[data-testid="stMetricDelta"] div, [data-testid="stMetricDelta"] svg {{ color: #D9CCFF !important; }}
[data-testid="stExpander"] summary {{ background: transparent !important; color: var(--text) !important; }}
[data-testid="stExpander"] summary * {{ color: inherit !important; }}
[data-testid="stExpander"] summary:hover {{ background: var(--surface2) !important; }}
[data-testid="stExpanderDetails"] {{ background: transparent !important; }}
[data-testid="stText"], [data-testid="stText"] * {{ color: #DCD3FA !important; }}
[data-testid="stElementToolbarButtonContainer"] {{ background: var(--surface) !important; }}
[data-testid="stElementToolbar"] * {{ color: var(--muted) !important; }}
[data-testid="stSidebarCollapseButton"] *, [data-testid="stSidebarCollapsedControl"] *, [data-testid="stHeader"] [data-testid="stIconMaterial"] {{
  color: var(--muted) !important; }}
[data-testid="stWidgetLabel"] p, [data-testid="stWidgetLabel"] {{ color: var(--text) !important; }}
[data-testid="stTabs"] button p {{ color: var(--muted); }}
[data-testid="stProgress"] [role="progressbar"] > div > div {{ background: var(--violet) !important; }}
[data-testid="stSpinner"] * {{ color: var(--muted) !important; }}


/* bordered containers (Streamlit 1.4x+ draws the border on the block itself) */
[data-testid="stMain"] [data-testid="stVerticalBlock"] {{ border-color: var(--line) !important; }}
[data-testid="stExpander"] details, [data-testid="stExpander"] summary {{ border-color: var(--line) !important; }}

/* ---------- light layer ----------
   Lilac surfaces with dark ink mark the places you act: typing, choosing, uploading,
   and the coach's next step. Everything you only read stays on the dark plum. */
[data-testid="stTextInputRootElement"], [data-testid="stTextAreaRootElement"], [data-testid="stNumberInputContainer"],
[data-testid="stDateInputField"], [data-baseweb="input"], [data-baseweb="base-input"], [data-baseweb="textarea"],
[data-testid="stSelectbox"] [role="group"], [data-testid="stMultiSelect"] [role="group"],
[data-baseweb="select"] > div, [data-testid="stChatInput"] > div {{
  background: var(--lilac) !important; border: 1px solid var(--lilac-line) !important; border-radius: 12px !important; }}
[data-testid="stTextInputRootElement"]:focus-within, [data-testid="stTextAreaRootElement"]:focus-within,
[data-testid="stSelectbox"] [role="group"]:focus-within, [data-testid="stMultiSelect"] [role="group"]:focus-within,
[data-testid="stChatInput"] > div:focus-within {{
  border-color: var(--violet-deep) !important; box-shadow: 0 0 0 3px #A78BFA66 !important; }}
[data-testid="stMain"] input:not([type=radio]):not([type=checkbox]), [data-testid="stMain"] textarea,
[data-testid="stBottom"] textarea, [data-testid="stChatInputTextArea"], [data-testid="stSelectbox"] input,
[data-testid="stMultiSelect"] input {{
  color: var(--ink-text) !important; -webkit-text-fill-color: var(--ink-text) !important; caret-color: var(--violet-deep);
  background: transparent !important; font-weight: 500; }}
input::placeholder, textarea::placeholder, [data-testid="stChatInputTextArea"]::placeholder {{
  color: #6E62A3 !important; -webkit-text-fill-color: #6E62A3 !important; opacity: 1 !important; font-weight: 400; }}
[data-testid="stSelectbox"] svg, [data-testid="stMultiSelect"] svg, [data-baseweb="select"] svg,
[data-testid="stTextInputRootElement"] button, [data-testid="stTextInputRootElement"] button * {{
  color: #5B4A9A !important; fill: #5B4A9A !important; background: transparent !important; }}
[data-baseweb="select"] div, [data-baseweb="select"] span {{ color: var(--ink-text) !important; }}
/* read-only text (e.g. the AI draft) stays dark so it reads as "not editable" */
textarea:disabled {{ color: #E4DCFF !important; -webkit-text-fill-color: #E4DCFF !important; opacity: 1 !important; cursor: default; }}
[data-testid="stTextAreaRootElement"]:has(textarea:disabled) {{ background: #140E2C !important; border-color: var(--line) !important; }}
::selection {{ background: #7C4DFF; color: #fff; -webkit-text-fill-color: #fff; }}

/* dropdown lists */
[data-baseweb="popover"] [data-baseweb="menu"], [data-baseweb="popover"] ul, [data-baseweb="popover"] [role="listbox"],
[role="listbox"] {{ background: #F6F2FF !important; border: 1px solid var(--lilac-line) !important; border-radius: 12px !important; }}
[data-baseweb="popover"] li, [role="listbox"] [role="option"] {{ color: var(--ink-text) !important; background: transparent !important; }}
[data-baseweb="popover"] li *, [role="listbox"] [role="option"] * {{ color: var(--ink-text) !important; }}
[data-baseweb="popover"] li:hover, [role="listbox"] [role="option"]:hover, [role="listbox"] [role="option"][data-focused],
[role="listbox"] [aria-selected="true"] {{ background: var(--lilac-2) !important; }}
[data-baseweb="tag"], [data-testid="stMultiSelect"] [data-rac] [role="row"] {{ background: #7C4DFF !important; border: 0 !important; }}
[data-baseweb="tag"] span, [data-baseweb="tag"] svg {{ color: #fff !important; }}

/* pill toggles */
[data-testid="stButtonGroup"] button {{ background: var(--lilac) !important; color: #3D2F7A !important;
  border-color: var(--lilac-line) !important; font-weight: 600; }}
[data-testid="stButtonGroup"] button p {{ color: inherit !important; }}
[data-testid="stButtonGroup"] button:hover {{ background: var(--lilac-2) !important; color: var(--ink-text) !important; }}
[data-testid="stButtonGroup"] button[data-testid$="Active"], [data-testid="stButtonGroup"] button[aria-checked="true"],
[data-testid="stButtonGroup"] button[aria-pressed="true"] {{
  background: var(--violet-deep) !important; color: #fff !important; border-color: var(--violet-deep) !important; }}

/* AI chat starter questions read as tappable light chips */
[class*="st-key-relay-starters"] .stButton button {{ background: var(--lilac) !important; color: #3D2F7A !important; border: 1px solid var(--lilac-line) !important; }}
[class*="st-key-relay-starters"] .stButton button p {{ color: inherit !important; }}
[class*="st-key-relay-starters"] .stButton button:hover {{ background: var(--lilac-2) !important; color: var(--ink-text) !important; }}

/* chat bars: send button */
[data-testid="stChatInput"] button {{ background: var(--violet-deep) !important; color: #fff !important; border-radius: 10px !important; }}
[data-testid="stChatInput"] button svg {{ color: #fff !important; background: transparent !important; }}
[data-testid="InputInstructions"], [data-testid="InputInstructions"] * {{ color: #5B4F8F !important; background: transparent !important; }}
[data-testid="stChatInput"] button:disabled {{ background: #B9A6F2 !important; }}

/* file upload */
[data-testid="stFileUploaderDropzone"] {{ background: var(--lilac) !important; border: 1.5px dashed #9C86E6 !important;
  border-radius: 14px !important; }}
[data-testid="stFileUploaderDropzoneInstructions"] *, [data-testid="stFileUploader"] small {{ color: #4A3D86 !important; }}
[data-testid="stFileUploaderFile"] * {{ color: var(--muted) !important; }}
[data-testid="stFileUploaderDropzone"] button {{ background: var(--violet-deep) !important; color: #fff !important;
  border: 0 !important; border-radius: 999px !important; }}
[data-testid="stFileUploaderDropzone"] button * {{ color: #fff !important; }}

/* ---------- page header ---------- */
.relay-head {{ display: flex; justify-content: space-between; align-items: flex-end; gap: 24px; margin: 0 0 28px; }}
.relay-head h1 {{ font-size: clamp(2rem, 3.6vw, 3rem); font-weight: 800; line-height: 1.02; margin: 0; padding: 0; }}
.relay-head p {{ color: var(--muted); margin: 10px 0 0; font-size: 1.05rem; max-width: 60ch; }}
.relay-coachchip {{ display: flex; gap: 10px; align-items: center; padding: 6px 14px 6px 6px; border-radius: 999px;
  background: #5EEAD414; border: 1px solid #5EEAD440; white-space: nowrap; }}
.relay-coachchip img, .relay-coachchip > span {{ width: 34px; height: 34px; border-radius: 50%; object-fit: cover;
  display: grid; place-items: center; background: #0E5E56; color: var(--mint); font-weight: 700; }}
.relay-coachchip small {{ display: block; color: var(--mint); font-size: .72rem; line-height: 1.1; }}
.relay-coachchip strong {{ color: var(--text); font-size: .95rem; }}
.relay-section {{ display: flex; align-items: baseline; justify-content: space-between; gap: 12px; margin: 34px 0 12px; }}
.relay-section h3 {{ margin: 0; padding: 0; font-size: 1.5rem !important; font-weight: 700; }}
.relay-section > span {{ color: var(--muted); font-size: .88rem; }}
.relay-section h3 span, .relay-head h1 span, .relay-ready h2 span, .relay-hero-workout h2 span {{ font-size: inherit !important; color: inherit !important; }}
.relay-section [data-testid="stHeaderActionElements"], .relay-head [data-testid="stHeaderActionElements"], .relay-ready [data-testid="stHeaderActionElements"], .relay-hero-workout [data-testid="stHeaderActionElements"] {{ display: none; }}
[data-testid="stVerticalBlockBorderWrapper"] .relay-section, [data-testid="stColumn"] .relay-section {{ margin-top: 4px; }}

/* ---------- readiness (the signature piece) ---------- */
.relay-ready {{ position: relative; padding: 26px 28px 22px; border-radius: 22px; overflow: hidden;
  background: linear-gradient(135deg, color-mix(in srgb, var(--c) 18%, var(--surface)) 0%, var(--surface) 65%);
  border: 1px solid color-mix(in srgb, var(--c) 45%, transparent); }}
.relay-ready-top {{ display: flex; align-items: center; gap: 12px; }}
.relay-ready-dot {{ width: 14px; height: 14px; border-radius: 50%; background: var(--c);
  box-shadow: 0 0 0 6px color-mix(in srgb, var(--c) 22%, transparent); }}
.relay-ready h2 {{ margin: 0; padding: 0; font-size: 1.9rem; font-weight: 800; color: var(--c) !important; }}
.relay-ready > p {{ margin: 10px 0 0; max-width: 70ch; font-size: 1.02rem; }}
.relay-meter {{ margin: 26px 0 6px; }}
.relay-meter-track {{ position: relative; display: flex; gap: 3px; height: 10px; }}
.relay-meter-track i {{ display: block; height: 100%; border-radius: 6px; opacity: .85; }}
.relay-meter-track b {{ position: absolute; top: -7px; width: 4px; height: 24px; margin-left: -2px; background: white;
  border-radius: 3px; box-shadow: 0 0 0 3px var(--ink); animation: relay-slide .9s cubic-bezier(.2,.8,.2,1); }}
.relay-meter-track b em {{ position: absolute; bottom: 30px; left: 50%; transform: translateX(-50%); font-style: normal;
  font-family: var(--display); font-weight: 800; font-size: 1rem; color: var(--text); white-space: nowrap;
  background: var(--ink); padding: 2px 8px; border-radius: 8px; }}
@keyframes relay-slide {{ from {{ left: 0; }} }}
@media (prefers-reduced-motion: reduce) {{ .relay-meter-track b {{ animation: none; }} }}
.relay-meter-scale {{ display: flex; justify-content: space-between; font-size: .78rem; color: var(--muted); margin-top: 8px; }}
.relay-reasons {{ margin: 14px 0 0; padding-left: 18px; color: var(--muted); font-size: .9rem; }}
.relay-reasons li {{ color: var(--muted); }}
.relay-fineprint {{ color: var(--muted); font-size: .8rem; margin: 10px 2px 0; max-width: 90ch; }}

/* ---------- coaching message ---------- */
.relay-msg {{ padding: 22px 24px; border-radius: 20px; background: var(--surface); border: 1px solid var(--line); margin-bottom: 14px; }}
.relay-msg-coach {{ border-left: 4px solid var(--mint); }}
.relay-msg-ai {{ border-left: 4px solid var(--violet); }}
.relay-msg-meta {{ display: flex; align-items: center; gap: 10px; margin-bottom: 12px; flex-wrap: wrap; }}
.relay-msg-who {{ font-weight: 700; color: var(--text); }}
.relay-msg-tag {{ font-size: .72rem; font-weight: 700; padding: 2px 9px; border-radius: 999px; }}
.relay-msg-coach .relay-msg-tag {{ background: #5EEAD41F; color: var(--mint); }}
.relay-msg-ai .relay-msg-tag {{ background: #A78BFA1F; color: var(--violet); }}
.relay-msg-when {{ color: var(--muted); font-size: .85rem; margin-left: auto; }}
.relay-msg-about {{ color: var(--muted); font-size: .85rem; margin-top: 12px; }}
.relay-prose p {{ margin: 0 0 8px; line-height: 1.6; }}
.relay-prose ul {{ margin: 6px 0 4px; padding-left: 20px; }}
.relay-prose li {{ margin: 4px 0; line-height: 1.55; }}
.relay-lead p {{ font-size: 1.06rem; }}
.relay-cite {{ color: var(--violet); font-size: .7em; margin-left: 1px; }}
.relay-why {{ margin: 6px 0 2px; }}
.relay-why summary {{ cursor: pointer; color: var(--violet); font-weight: 600; font-size: .92rem; list-style: none; }}
.relay-why summary::-webkit-details-marker {{ display: none; }}
.relay-why summary::before {{ content: '+ '; }}
.relay-why[open] summary::before {{ content: '– '; }}
.relay-why .relay-prose {{ margin-top: 8px; color: var(--muted); }}
.relay-why .relay-prose li {{ color: #DCD3FA; }}
.relay-nextstep {{ display: flex; gap: 12px; align-items: flex-start; margin-top: 14px; padding: 14px 18px;
  border-radius: 14px; background: #D9FBF3; color: #0B3B35; }}
.relay-nextstep div {{ color: #0B3B35; font-weight: 500; }}
.relay-nextstep .relay-icon {{ color: #0F766E; margin-top: 2px; }}
.relay-nextstep strong {{ color: #0F766E; font-size: .85rem; display: block; margin-bottom: 2px; }}
.relay-msg-ai .relay-nextstep {{ background: var(--lilac); color: var(--ink-text); }}
.relay-msg-ai .relay-nextstep div {{ color: var(--ink-text); }}
.relay-msg-ai .relay-nextstep strong, .relay-msg-ai .relay-nextstep .relay-icon {{ color: var(--violet-deep); }}

/* ---------- stat tiles ---------- */
.relay-tiles {{ display: grid; grid-template-columns: repeat(var(--cols), minmax(0, 1fr)); gap: 12px; }}
@media (max-width: 900px) {{ .relay-tiles {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }} }}
.relay-tile {{ padding: 16px 16px 12px; border-radius: 18px; background: var(--surface); border: 1px solid var(--line);
  display: flex; flex-direction: column; gap: 4px; min-height: 120px; }}
.relay-tile-label {{ display: flex; gap: 6px; align-items: center; color: var(--muted); font-size: .86rem; }}
.relay-tile-value {{ font-family: var(--display); font-weight: 700; font-size: clamp(1.4rem, 2.2vw, 1.9rem);
  color: var(--text); line-height: 1.1; font-variant-numeric: tabular-nums; white-space: nowrap; }}
.relay-tiles[style*="--cols:6"] .relay-tile-value {{ font-size: clamp(1.1rem, 1.6vw, 1.5rem); }}
.relay-tiles[style*="--cols:6"] .relay-tile {{ min-height: 96px; }}
@media (max-width: 1100px) {{ .relay-tiles[style*="--cols:6"] {{ grid-template-columns: repeat(3, minmax(0, 1fr)); }} }}
.relay-delta {{ display: inline-flex; align-items: center; gap: 2px; font-size: .8rem; color: var(--muted); }}
.relay-spark {{ width: 100%; height: 30px; margin-top: auto; padding-top: 8px; }}
.relay-spark rect:hover {{ opacity: .6; }}

/* ---------- workouts ---------- */
.relay-sport {{ display: grid; place-items: center; border-radius: 14px; flex-shrink: 0;
  background: color-mix(in srgb, var(--c) 16%, transparent); }}
.relay-list {{ border-radius: 18px; background: var(--surface); border: 1px solid var(--line); overflow: hidden; }}
.relay-row {{ display: flex; gap: 14px; align-items: center; padding: 12px 16px; }}
.relay-row + .relay-row {{ border-top: 1px solid #3A2D6B80; }}
.relay-row-main {{ flex: 1; min-width: 0; }}
.relay-row-main strong {{ display: block; color: var(--text); }}
.relay-row-main span {{ color: var(--muted); font-size: .88rem; }}
.relay-chip {{ display: inline-flex; align-items: center; gap: 4px; padding: 4px 10px; border-radius: 999px; font-size: .78rem;
  font-weight: 600; color: #FCD9A0; background: #FBBF241A; white-space: nowrap; }}
.relay-chip-done {{ color: var(--mint); background: #5EEAD41A; }}
.relay-hero-workout {{ display: flex; gap: 18px; align-items: center; margin-bottom: 16px; }}
.relay-hero-workout h2 {{ margin: 0; padding: 0; font-size: 1.7rem; font-weight: 800; }}
.relay-hero-workout p {{ margin: 2px 0 0; color: var(--muted); }}

/* ---------- tables ---------- */
.relay-table-wrap {{ border-radius: 18px; border: 1px solid var(--line); background: var(--surface); overflow-x: auto; }}
.relay-table {{ width: 100%; border-collapse: collapse; font-size: .93rem; border: 0 !important; margin: 0 !important; }}
.relay-table th, .relay-table td {{ border-left: 0 !important; border-right: 0 !important; border-top: 0 !important; }}
.relay-table th {{ text-align: left; font-weight: 700; color: #3D2F7A !important; font-size: .8rem; padding: 12px 14px;
  background: var(--lilac) !important; border-bottom: 0 !important; white-space: nowrap; }}
.relay-week td {{ background: #241B4A !important; color: var(--text) !important; font-family: var(--display); font-weight: 700;
  font-size: .9rem; padding: 9px 14px !important; }}
.relay-week td span {{ font-family: 'Source Sans Pro', sans-serif; font-weight: 400; color: var(--muted); margin-left: 12px; font-size: .84rem; }}
.relay-pending td:first-child {{ box-shadow: inset 3px 0 0 #FBBF24; }}
.relay-load {{ display: flex; align-items: center; gap: 8px; min-width: 110px; }}
.relay-load span {{ width: 30px; text-align: right; font-variant-numeric: tabular-nums; }}
.relay-load i {{ display: block; height: 6px; border-radius: 3px; background: linear-gradient(90deg, #FB923C, #FBBF24); max-width: 70px; }}
.relay-table td {{ padding: 10px 14px; color: var(--text); border-bottom: 1px solid #3A2D6B66; white-space: nowrap; }}
.relay-table tr:last-child td {{ border-bottom: 0; }}
.relay-table tbody tr:hover td {{ background: #7C4DFF14; }}
.relay-table .num {{ text-align: right; font-variant-numeric: tabular-nums; }}
.relay-td-act {{ display: flex; align-items: center; gap: 10px; font-weight: 600; }}
.relay-td-act .relay-sport {{ border-radius: 9px; }}
.relay-td-muted {{ color: var(--muted) !important; }}
.relay-td-date {{ color: #DCD3FA !important; }}

/* ---------- direct messages ---------- */
.relay-thread {{ display: flex; flex-direction: column; gap: 10px; margin-bottom: 12px; }}
.relay-bubble-row {{ display: flex; margin-bottom: 10px; }}
.relay-mine {{ justify-content: flex-end; }}
.relay-bubble {{ max-width: min(72%, 620px); padding: 12px 16px; border-radius: 20px; background: var(--surface2);
  border: 1px solid var(--line); }}
.relay-mine .relay-bubble {{ background: linear-gradient(135deg, #6D3FF0, #9B5CF6); border: 0; border-bottom-right-radius: 6px; }}
.relay-theirs .relay-bubble {{ border-bottom-left-radius: 6px; background: var(--lilac); border: 0; }}
.relay-theirs .relay-bubble p, .relay-theirs .relay-bubble li {{ color: var(--ink-text); }}
.relay-theirs .relay-bubble small {{ color: #5B4F8F; }}
.relay-bubble p {{ margin: 0; line-height: 1.5; }}
.relay-bubble small {{ display: block; margin-top: 6px; font-size: .74rem; color: #E9E2FF99; }}
.relay-empty {{ text-align: center; padding: 48px 20px; border-radius: 20px; border: 1px dashed var(--line); color: var(--muted); }}
.relay-empty .relay-icon {{ color: var(--violet); display: block; margin: 0 auto 10px; }}
.relay-empty strong {{ display: block; color: var(--text); font-size: 1.1rem; margin-bottom: 4px; }}

/* ---------- login ---------- */
.relay-login {{ text-align: center; padding: 40px 12px 18px; }}
.relay-login .relay-brand {{ font-size: 4.4rem; margin-bottom: 8px; }}
.relay-login p {{ color: var(--muted); font-size: 1.15rem; }}
/* kept for the trainer pages */
.relay-hero {{ padding: 4px 0 0; margin: 0 0 22px; }}
.relay-hero h1 {{ font-size: clamp(1.9rem, 3.2vw, 2.7rem); font-weight: 800; margin: 0 0 6px; padding: 0; line-height: 1.1; }}
.relay-hero p {{ color: var(--muted); margin: 0; font-size: 1.02rem; }}
.relay-eyebrow {{ font-size: .85rem; font-weight: 600; color: var(--violet); }}
.relay-tag {{ font-size: .8rem; color: var(--muted); margin: 5px 0 18px; }}
</style>
"""


def apply_theme() -> None:
    st.markdown(THEME_CSS, unsafe_allow_html=True)

"""Streamlit helpers shared by pages: sign-in gate, styling, formatting, charts and editor session state."""
from __future__ import annotations

import html
import json
import os
import re
from contextlib import contextmanager
from typing import Iterator, Optional

import plotly.graph_objects as go
import streamlit as st

from utils import auth
from utils import database as db
from utils import editor

SERIES_COLOR = "#2a78d6"
EDITOR_KEY = "wk"
AUTH_KEY = "auth"
COOKIE = "tracker_session"

# Layout never depends on CSS: rows that must stay on one line are horizontal containers with
# wrap=False. The rules below are cosmetic and use widget keys (st-key-*) and data-testid hooks; if a
# Streamlit upgrade renames a hook, that rule simply stops applying.
_CSS = """
<style>
/* Compact exercise cards (workout) and routine items. */
[class*="st-key-card-"], [class*="st-key-rti-"] {padding: 0.6rem 0.75rem;}
[class*="st-key-set-"] input {padding-left: 0.6rem; padding-right: 0.4rem;}
@media (max-width: 640px) {
  [data-testid="stMain"] h1 {font-size: 1.75rem; line-height: 1.2;}
  /* 16px text stops iOS Safari from zooming in when a field is focused. */
  [data-testid="stMain"] input, [data-testid="stMain"] textarea {font-size: 16px;}
  /* Comfortable touch targets (44px, Apple HIG). */
  [data-testid="stMain"] [data-testid="stButton"] button,
  [data-testid="stMain"] [data-testid="stPopoverButton"] {min-height: 44px;}
}
/* Keep the workout's main action on screen while scrolling through exercises. Streamlit wraps the
   keyed container in a same-height element, so the sticky rule goes on that immediate parent. */
:has(> .st-key-finish-bar), .st-key-finish-bar {position: sticky; bottom: 0.75rem; z-index: 50;}
.st-key-finish-bar button {box-shadow: 0 2px 10px rgba(0, 0, 0, 0.25);}
</style>
"""

# Number keypads on phones: decimal pad for weights/minutes, digits for reps, sets and heart rate.
# Streamlit renders inputs without inputmode, so add it as inputs appear. Workout weights/reps and routine
# targets are plain text inputs (no steppers), recognised by their widget-key classes.
_TEXT_KEYPADS = {"st-key-w-": "decimal", "st-key-r-": "numeric", "st-key-rs-": "numeric",
                 "st-key-rlo-": "numeric", "st-key-rhi-": "numeric", "st-key-rmin-": "decimal",
                 "st-key-rt_max": "numeric"}
_INPUTMODE_JS = """
<script>
(() => {
  if (window.__trackerInputModes) return;
  window.__trackerInputModes = true;
  const keypads = __KEYPADS__;
  const apply = () => {
    document.querySelectorAll('input[type="number"]:not([inputmode])').forEach(el => {
      const step = el.getAttribute('step') || '1';
      const label = (el.getAttribute('aria-label') || '').toLowerCase();
      const decimal = !/^\\d+$/.test(step) || label.includes('lb') || label.includes('minutes');
      el.setAttribute('inputmode', decimal ? 'decimal' : 'numeric');
    });
    document.querySelectorAll('input[type="text"]:not([inputmode])').forEach(el => {
      for (const [prefix, mode] of Object.entries(keypads)) {
        if (el.closest(`[class*="${prefix}"]`)) {
          el.setAttribute('inputmode', mode);
          el.setAttribute('autocomplete', 'off');
          break;
        }
      }
    });
  };
  apply();
  new MutationObserver(apply).observe(document.body, {childList: true, subtree: true});
})();
</script>
"""


def setup_page(require_auth: bool = True) -> Optional[dict]:
    """Styling for every page, then the sign-in gate: pages that need an account stop here without one.
    Returns the signed-in user."""
    st.html(_CSS)
    st.html(_INPUTMODE_JS.replace("__KEYPADS__", json.dumps(_TEXT_KEYPADS)), unsafe_allow_javascript=True)
    _flush_cookie()
    user = current_user()
    if require_auth and user is None:
        from utils import login  # the sign-in screen, shown in place of the page
        login.render()
        st.stop()
    return user


# ---------------------------------------------------------------------------
# Accounts: sign-in state, user-bound connections
# ---------------------------------------------------------------------------
# The browser keeps a random session token in a cookie so a reload stays signed in; the server keeps only its
# digest (utils/auth.py). Streamlit can read cookies (st.context.cookies) but not set them, so the cookie is
# written by a small script on the page. It is SameSite=Strict, Secure on HTTPS, and expires with the session.

_COOKIE_JS = """<script>(() => {
  const secure = location.protocol === 'https:' ? '; Secure' : '';
  document.cookie = __COOKIE__ + '=' + __VALUE__ + '; Path=/; SameSite=Strict' + __AGE__ + secure;
})();</script>"""


def _flush_cookie() -> None:
    pending = st.session_state.pop("_cookie", None)
    if pending is None:
        return
    value, age = pending
    script = (_COOKIE_JS.replace("__COOKIE__", json.dumps(COOKIE)).replace("__VALUE__", json.dumps(value))
              .replace("__AGE__", json.dumps(age)))
    st.html(script, unsafe_allow_javascript=True)


def _cookie_token() -> Optional[str]:
    try:
        value = st.context.cookies.get(COOKIE)
    except Exception:  # no browser request (e.g. headless tests)
        return None
    return value if isinstance(value, str) and value else None


def auth_disabled() -> bool:
    """True when TRACKER_AUTH (environment, else Streamlit secrets) is off/false/0/no/disabled. Sign-in is on
    unless this is set explicitly."""
    value = os.environ.get("TRACKER_AUTH")
    if value is None:
        try:
            value = st.secrets.get("TRACKER_AUTH")
        except Exception:  # no secrets file
            value = None
    return str(value or "").strip().lower() in ("off", "false", "0", "no", "disabled")


def current_user() -> Optional[dict]:
    """The signed-in user, validated against the database on every run (expired or revoked sessions end
    immediately). An active workout or other state left by a different account is dropped. With sign-in
    turned off (TRACKER_AUTH=off), everyone is the administrator."""
    state = st.session_state
    if auth_disabled():
        held = state.get(AUTH_KEY)
        if not (held and held.get("open_access")):
            with db.connect() as conn:
                user = auth.open_access_admin(conn)
            _reset_state()
            state[AUTH_KEY] = {**user, "token": None, "open_access": True}
        return state[AUTH_KEY]
    held = state.get(AUTH_KEY)
    token = held["token"] if held else (None if state.get("_signed_out") else _cookie_token())
    if not token:
        return None
    with db.connect() as conn:
        user = auth.validate_session(conn, token)
    if user is None:
        if held:
            _reset_state()
            state["_signed_out"] = True
        return None
    if held is None or held["id"] != user["id"]:
        _reset_state()
    state[AUTH_KEY] = {**user, "token": token}
    model = state.get(EDITOR_KEY)
    if model is not None and model.get("user_id") != user["id"]:  # never show another account's workout
        _reset_state(keep_auth=True)
    return state[AUTH_KEY]


def _reset_state(keep_auth: bool = False) -> None:
    keep = {k: st.session_state[k] for k in (AUTH_KEY, "_cookie") if keep_auth and k in st.session_state}
    st.session_state.clear()
    st.session_state.update(keep)


def require_user() -> dict:
    user = current_user()
    if user is None:
        raise PermissionError("Sign in required.")
    return user


@contextmanager
def connect() -> Iterator[db.Connection]:
    """A database connection acting for the signed-in user (see utils/database.py on ownership)."""
    with db.connect(user_id=require_user()["id"]) as conn:
        yield conn


def sign_in(user: dict, token: str, remember: bool = True) -> None:
    """Start a fresh session state for this account (nothing from a previous account is kept)."""
    _reset_state()
    st.session_state[AUTH_KEY] = {**user, "token": token}
    st.session_state["_cookie"] = (token, f"; Max-Age={auth.SESSION_DAYS * 86400}" if remember else "")


def sign_out() -> None:
    """End the session on the server, forget every piece of this account's state, and clear the cookie."""
    held = st.session_state.get(AUTH_KEY)
    if held:
        with db.connect() as conn:
            auth.end_session(conn, held["token"])
    _reset_state()
    st.session_state["_signed_out"] = True
    st.session_state["_cookie"] = ("", "; Max-Age=0")


def open_access_warning() -> None:
    """Shown while sign-in is off, so it's never forgotten."""
    if auth_disabled():
        st.warning("Sign-in is off (TRACKER_AUTH = \"off\"): anyone who can open this app has full administrator "
                   "access, including the AI planner and User Management. Remove that setting to turn sign-in "
                   "back on.", icon=":material/lock_open:")


def safe(text) -> str:
    """User-provided text (names) for st.markdown: HTML escaped, Markdown syntax neutralised."""
    return re.sub(r"([\\`*_{}\[\]()#+\-.!|~>:])", r"\\\1", html.escape(str(text), quote=True))


def fmt_lb(x: Optional[float]) -> str:
    if x is None:
        return "-"
    x = float(x)
    return f"{x:g} lb" if x.is_integer() else f"{x:.2f}".rstrip("0").rstrip(".") + " lb"


def fmt_num(x) -> str:
    if x is None:
        return "-"
    x = float(x)
    return f"{x:g}" if x.is_integer() else f"{x:.1f}"


def prescription(ex: dict) -> str:
    """Prescribed sets and reps for a workout card or routine line, e.g. "4 sets × 8–12 reps"."""
    if ex["tracking_type"] == "duration":
        return f"{fmt_num(ex['target_minutes'])} min" if ex.get("target_minutes") else "duration"
    sets = ex.get("target_sets") or 1
    text = f"{sets} set{'s' if sets != 1 else ''}"
    lo, hi = ex.get("min_reps"), ex.get("max_reps")
    if lo and hi:
        text += f" × {lo}–{hi} reps" if lo != hi else f" × {lo} reps"
    elif lo or hi:
        text += f" × {lo or hi} reps"
    return text + (" per side" if ex.get("is_unilateral") else "")


def last_session_text(weights: Optional[list], tracking_type: str) -> str:
    """History label for a workout card, e.g. "Last session: 60, 65 lb" (distinct weights in set order).
    Weights are shown as logged; 0 on a bodyweight exercise reads "bodyweight"."""
    if not weights:
        return "Last session: No history"
    distinct = list(dict.fromkeys(float(w) for w in weights))
    if tracking_type == "bodyweight_reps" and distinct == [0.0]:
        return "Last session: bodyweight"
    parts = ["bodyweight" if w == 0 and tracking_type == "bodyweight_reps" else f"{w:g}" for w in distinct]
    return f"Last session: {', '.join(parts)} lb"


def friend_text(best: dict, tracking_type: str) -> str:
    """A friend's best set for a workout card, e.g. "Marcos: 75 lb × 10 reps" (name made safe)."""
    load = "bodyweight" if tracking_type == "bodyweight_reps" and not best["weight"] else f"{best['weight']:g} lb"
    return f"{safe(best['display_name'])}: {load} × {best['reps']} reps"


def target_text(ex: dict) -> str:
    if ex["tracking_type"] == "duration":
        return f"{fmt_num(ex['target_minutes'])} min" if ex.get("target_minutes") else "duration"
    reps = ""
    if ex.get("min_reps") and ex.get("max_reps"):
        reps = f" × {ex['min_reps']}–{ex['max_reps']}" if ex["min_reps"] != ex["max_reps"] else f" × {ex['min_reps']}"
    return f"{ex['target_sets']}{reps}"


def line_chart(x, y, y_title: str, hover_fmt: str = "%{y:,.1f}", mode: str = "lines+markers",
               height: int = 260) -> go.Figure:
    """Single-series line: one hue, recessive grid, unified hover, no legend."""
    fig = go.Figure(go.Scatter(
        x=x, y=y, mode=mode, line=dict(color=SERIES_COLOR, width=2), marker=dict(size=8, color=SERIES_COLOR),
        hovertemplate=f"%{{x|%b %d, %Y}}<br>{hover_fmt}<extra></extra>",
    ))
    return _layout(fig, y_title, height)


def bar_chart(x, y, y_title: str, hover_fmt: str = "%{y}", height: int = 240, horizontal: bool = False,
              x_is_date: bool = True) -> go.Figure:
    if horizontal:
        trace = go.Bar(x=y, y=x, orientation="h", marker=dict(color=SERIES_COLOR, cornerradius=4),
                       hovertemplate="%{y}: %{x}<extra></extra>")
    else:
        head = "%{x|%b %d}" if x_is_date else "%{x}"
        trace = go.Bar(x=x, y=y, marker=dict(color=SERIES_COLOR, cornerradius=4),
                       hovertemplate=f"{head}<br>{hover_fmt}<extra></extra>")
    fig = _layout(go.Figure(trace), y_title, height)
    fig.update_layout(bargap=0.25)
    if horizontal:
        fig.update_layout(xaxis_title=y_title, yaxis_title=None, yaxis=dict(autorange="reversed"))
    return fig


def _layout(fig: go.Figure, y_title: str, height: int) -> go.Figure:
    fig.update_layout(
        height=height, margin=dict(l=8, r=8, t=8, b=8), showlegend=False, hovermode="closest",
        yaxis_title=y_title, xaxis_title=None, plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
    )
    fig.update_xaxes(showgrid=False)
    fig.update_yaxes(gridcolor="rgba(128,128,128,0.18)", zeroline=False)
    return fig


def show_chart(fig: go.Figure) -> None:
    st.plotly_chart(fig, config={"displayModeBar": False})


# ---------------------------------------------------------------------------
# Editor state
# ---------------------------------------------------------------------------

def _load_editor(model: dict) -> None:
    st.session_state[EDITOR_KEY] = model
    st.session_state["wk_date"] = db.to_date(model["date"])
    st.session_state["wk_notes"] = model["notes"]


def load_workout(model: dict) -> None:
    """Open an in-memory workout model (e.g. from the AI planner) in the workout editor. Nothing is saved."""
    _load_editor(model)


def open_editor(session_id: int) -> None:
    """Load a paused or completed session into the workout editor (reads only). Call from a callback or
    before editor widgets render."""
    with connect() as conn:
        _load_editor(editor.build_model(conn, session_id))


def close_editor() -> None:
    for k in (EDITOR_KEY, "wk_date", "wk_notes"):
        st.session_state.pop(k, None)


def start_workout(routine_id: Optional[int], workout_date=None, item_ids: Optional[list[int]] = None) -> None:
    """Start a workout in memory. Nothing is written until it is finished or paused."""
    with connect() as conn:
        _load_editor(editor.new_model(conn, routine_id, workout_date or db.today_local(), item_ids))


def workout_active() -> bool:
    return EDITOR_KEY in st.session_state


def request_workout(request: dict) -> bool:
    """Start or open a workout, unless one is already active: then the request waits and the Workout page
    asks whether to continue, finish, pause or discard the current one first. Returns True if it ran now.

    ``request``: {"kind": "start", "routine_id", "label"} or {"kind": "open", "session_id", "label"}.
    """
    if workout_active():
        st.session_state["wk_pending"] = request
        return False
    run_request(request)
    return True


def run_request(request: dict) -> None:
    if request["kind"] == "open":
        open_editor(request["session_id"])
        return
    rid = request["routine_id"]
    with connect() as conn:
        lifts = [i for i in db.get_routine_exercises(conn, rid) if i["tracking_type"] != "duration"]
        limit = db.routine_limit(conn, rid)
    if len(lifts) > limit:
        st.session_state["start_routine_pending"] = rid  # the start screen asks which exercises to do today
    else:
        start_workout(rid, db.today_local())


def run_pending() -> None:
    """After the active workout closes, carry out the start/open request that was waiting for it."""
    request = st.session_state.pop("wk_pending", None)
    if request:
        try:
            run_request(request)
        except ValueError as exc:
            flash(str(exc), "error")


def flash(message: str, kind: str = "success") -> None:
    st.session_state["_flash"] = (kind, message)


def show_flash() -> None:
    item = st.session_state.pop("_flash", None)
    if item:
        getattr(st, item[0])(item[1])

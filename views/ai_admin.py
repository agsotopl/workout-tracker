"""AI Settings (administrator only): planner on/off, model and limits, who may use it, prices, and usage.

The API key itself is never shown or stored here: it comes from ANTHROPIC_API_KEY (environment or
.streamlit/secrets.toml). Every change is also checked in utils/planner/config.py.
"""
import pandas as pd
import streamlit as st

from utils import auth
from utils.planner import config, usage
from utils.ui import connect, flash, setup_page, show_flash

ST = st.session_state
user = setup_page()
st.title("AI Settings")
if not user["is_admin"]:
    st.error("This page is only for the administrator.", icon=":material/lock:")
    st.stop()
show_flash()

with connect() as conn:
    settings = config.load_settings(conn)
    accounts = [a for a in auth.list_users(conn) if not a["is_admin"]]
    granted = config.granted_users(conn)

if config.api_key():
    st.success("API key configured (from the environment or Streamlit secrets).", icon=":material/key:")
else:
    st.warning("No API key: set `ANTHROPIC_API_KEY` in the environment or `.streamlit/secrets.toml` and restart. "
               "Until then the planner is off; the rest of the app works as usual.", icon=":material/key_off:")

# --- settings -----------------------------------------------------------------------------------------------------

st.subheader("Planner")
OTHER = "other"
with st.form("ai_settings", border=False):
    enabled = st.toggle("AI Workout Planner on", value=settings.enabled)
    known = list(config.KNOWN_MODELS)
    choice = st.selectbox("Model", known + [OTHER], index=known.index(settings.model) if settings.model in known
                          else len(known), format_func=lambda m: config.KNOWN_MODELS.get(m, "Other model ID…"))
    custom = st.text_input("Other model ID", value="" if settings.model in known else settings.model,
                           help="Used when Model is “Other”. Any current Claude model ID.")
    c1, c2, c3 = st.columns(3)
    max_tokens = c1.number_input("Max tokens", *config.RANGES["max_tokens"], value=settings.max_tokens, step=1000)
    timeout = c2.number_input("Timeout (s)", *config.RANGES["timeout"], value=float(settings.timeout), step=10.0)
    daily = c3.number_input("Requests per user per day", *config.RANGES["daily_limit"], value=settings.daily_limit)
    if st.form_submit_button("Save settings", type="primary"):
        try:
            with connect() as conn:
                config.save_settings(conn, enabled=enabled, model=custom if choice == OTHER else choice,
                                     max_tokens=max_tokens, timeout=timeout, daily_limit=daily)
        except ValueError as exc:
            st.error(str(exc))
        else:
            flash("AI settings saved.")
            st.rerun()

# --- access -------------------------------------------------------------------------------------------------------

st.subheader("Who can use it")
st.caption("You always can. Others use your API key and the limits above; they can't change any of this.")
if not accounts:
    st.caption("No other accounts yet.")
for a in accounts:
    key = f"ai_access-{a['id']}"
    ST[key] = a["id"] in granted
    st.toggle(f"{a['display_name']} (@{a['username']})", key=key, disabled=a["status"] != "active",
              on_change=lambda uid=a["id"], k=key: _set_access(uid, ST[k]))


def _set_access(user_id: int, allowed: bool) -> None:
    with connect() as conn:
        config.set_access(conn, user_id, allowed)


# --- prices -------------------------------------------------------------------------------------------------------

st.subheader("Prices (for cost estimates)")
st.caption("Enter current prices in US$ per million tokens from Anthropic's pricing page; none are built in. "
           "Leave a model blank to skip its cost.")
models = sorted(set(config.KNOWN_MODELS) | set(settings.pricing) | {settings.model})
table = pd.DataFrame([{"Model": m, **{k: settings.pricing.get(m, {}).get(k) for k in
                                      ("input", "output", "cache_write", "cache_read")}} for m in models])
edited = st.data_editor(table, hide_index=True, width="stretch", disabled=["Model"], key="ai_prices",
                        column_config={k: st.column_config.NumberColumn(k.replace("_", " ").capitalize(), min_value=0.0,
                                                                        format="$%.2f")
                                       for k in ("input", "output", "cache_write", "cache_read")})
if st.button("Save prices"):
    pricing = {r["Model"]: {k: r[k] for k in ("input", "output", "cache_write", "cache_read") if pd.notna(r[k])}
               for r in edited.to_dict("records")}
    with connect() as conn:
        config.save_settings(conn, pricing=pricing)
    flash("Prices saved.")
    st.rerun()

# --- usage --------------------------------------------------------------------------------------------------------

st.subheader("AI usage")
with connect() as conn:
    rep = usage.report(conn, settings.pricing)


def cost(b: dict) -> str:
    if not b["requests"]:
        return "–"
    return f"${b['cost']:.2f}" + ("" if b["cost_complete"] else " +?")


t = rep["total"]
c1, c2, c3 = st.columns(3)
c1.metric("Requests", t["requests"], help=f"{t['succeeded']} succeeded")
c2.metric("Tokens in / out", f"{t['input_tokens'] + t['cache_creation_tokens'] + t['cache_read_tokens']:,} / "
                             f"{t['output_tokens']:,}")
c3.metric("Estimated cost", cost(t), help="From the prices above. “+?”: some usage has no price.")


def rows(buckets: dict, label: str) -> pd.DataFrame:
    return pd.DataFrame([{label: k, "Requests": b["requests"], "OK": b["succeeded"], "In": b["input_tokens"],
                          "Cache write": b["cache_creation_tokens"], "Cache read": b["cache_read_tokens"],
                          "Out": b["output_tokens"], "Cost": cost(b)} for k, b in buckets.items()])


for title, key, label in (("By user", "by_user", "User"), ("Daily (last 14 days)", "by_day", "Day"),
                          ("Monthly", "by_month", "Month")):
    if rep[key]:
        st.markdown(f"**{title}**")
        st.table(rows(rep[key], label).style.hide(axis="index"))
if not t["requests"]:
    st.caption("No requests yet.")

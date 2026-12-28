"""Your account: display name, password and performance sharing."""
import streamlit as st

from utils import auth
from utils import database as db
from utils.ui import AUTH_KEY, connect, flash, open_access_warning, safe, setup_page, show_flash

user = setup_page()
st.title("Account")
open_access_warning()
show_flash()
st.markdown(f"Signed in as **{safe(user['display_name'])}** (`{safe(user['username'])}`)"
            + (" · administrator" if user["is_admin"] else ""))

st.subheader("Display name")
with st.form("display-name", border=False):
    name = st.text_input("Display name", value=user["display_name"], max_chars=40,
                         help="What your friends see on workout cards and leaderboards.")
    if st.form_submit_button("Save name"):
        try:
            with db.connect() as conn:
                new = auth.update_display_name(conn, user["id"], name)
        except auth.AuthError as exc:
            st.error(str(exc))
        else:
            st.session_state[AUTH_KEY]["display_name"] = new
            flash("Display name saved.")
            st.rerun()

st.subheader("Training goals")
with connect() as conn:
    goals = db.get_preferences(conn).get("training_goals") or ""
with st.form("goals", border=False):
    new_goals = st.text_area("Your goals", value=goals, max_chars=500, height=90,
                             placeholder="e.g. build upper-body size; keep legs to one day a week",
                             help="Used by the AI Workout Planner when you ask it for workouts.")
    if st.form_submit_button("Save goals"):
        with connect() as conn:
            db.set_preferences(conn, training_goals=" ".join(new_goals.split())[:500])
        flash("Goals saved.")
        st.rerun()

st.subheader("Sharing")
with connect() as conn:
    sharing = bool(db.get_preferences(conn)["share_performance"])
share = st.toggle("Share my best sets with friends", value=sharing, key="acct_share",
                  help="Accepted friends see your best set per exercise (weight × reps and date) on their workout "
                       "cards and leaderboards. Notes and workout details are never shared.")
if share != sharing:
    with connect() as conn:
        db.set_preferences(conn, share_performance=int(share))
    flash("Sharing turned on." if share else "Sharing turned off.")
    st.rerun()

st.subheader("Password")
with st.form("password", border=False, clear_on_submit=True):
    current = st.text_input("Current password", type="password", autocomplete="current-password")
    new = st.text_input("New password", type="password", autocomplete="new-password", help="At least 10 characters.")
    confirm = st.text_input("Confirm new password", type="password", autocomplete="new-password")
    if st.form_submit_button("Change password"):
        try:
            if new != confirm:
                raise auth.AuthError("The new passwords don't match.")
            with db.connect() as conn:
                auth.change_password(conn, user["id"], current, new, keep_token=user["token"])
        except auth.AuthError as exc:
            st.error(str(exc))
        else:
            st.success("Password changed. Other devices have been signed out.")

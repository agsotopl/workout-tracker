"""User Management (administrator only): create accounts, edit names, reset passwords, disable or reactivate.

Every action is also checked in utils/auth.py (an administrator connection is required), so this page being
hidden from the navigation is not what protects it. Passwords are only ever set, never shown.
"""
from datetime import datetime

import pandas as pd
import streamlit as st

from utils import auth
from utils.ui import connect, flash, safe, setup_page, show_flash

ST = st.session_state
user = setup_page()
st.title("User Management")
if not user["is_admin"]:
    st.error("This page is only for the administrator.", icon=":material/lock:")
    st.stop()
show_flash()


def when(value, with_time: bool = True) -> str:
    """Compact local date (and time), e.g. "Dec 14 20:08"; "never" when missing."""
    if not value:
        return "never"
    t = datetime.fromisoformat(value)
    return f"{t:%b} {t.day} {t:%H:%M}" if with_time else f"{t:%b} {t.day}, {t:%Y}"


with connect() as conn:
    accounts = auth.list_users(conn)

table = pd.DataFrame([{
    "Username": a["username"] + (" (admin)" if a["is_admin"] else ""),
    "Display name": a["display_name"],
    "Status": a["status"].capitalize(),
    "Created": when(a["created_at"], with_time=False),
    "Last sign-in": when(a["last_login_at"]),
} for a in accounts])
st.table(table.style.hide(axis="index"))

# --- create -------------------------------------------------------------------------------------------------------

if not ST.get("um_creating"):
    st.button("Create user", type="primary", icon=":material/person_add:", width="stretch", key="um_create",
              on_click=lambda: ST.update(um_creating=True))
else:
    with st.container(border=True):
        st.markdown("**New user**")
        with st.form("um_new", border=False):
            username = st.text_input("Username", max_chars=32, autocomplete="off",
                                     help="3–32 characters: letters, digits, '.', '_' or '-'.")
            display = st.text_input("Display name", max_chars=40)
            password = st.text_input("Password", type="password", autocomplete="new-password", max_chars=128,
                                     help="At least 10 characters. Give it to them privately; they can change it.")
            confirm = st.text_input("Confirm password", type="password", autocomplete="new-password", max_chars=128)
            c1, c2 = st.columns(2)
            create = c1.form_submit_button("Create", type="primary", width="stretch")
            cancel = c2.form_submit_button("Cancel", width="stretch")
        if cancel:
            ST["um_creating"] = False
            st.rerun()
        if create:
            try:
                if password != confirm:
                    raise auth.AuthError("The passwords don't match.")
                with connect() as conn:
                    auth.create_user(conn, username, display, password)
            except auth.AuthError as exc:
                st.error(str(exc))
            else:
                ST["um_creating"] = False
                flash(f"Created {safe(username.strip())}. They start with the default routines and no history.")
                st.rerun()

# --- manage an account --------------------------------------------------------------------------------------------

st.subheader("Manage an account")
names = {a["id"]: f"{a['username']} · {a['display_name']}" for a in accounts}
chosen = st.selectbox("Account", list(names), index=None, format_func=names.get, key="um_pick",
                      placeholder="Choose an account…")
if chosen:
    account = next(a for a in accounts if a["id"] == chosen)
    with st.form(f"um_edit-{chosen}", border=False):
        new_username = st.text_input("Username", value=account["username"], max_chars=32)
        new_display = st.text_input("Display name", value=account["display_name"], max_chars=40)
        if st.form_submit_button("Save names"):
            try:
                with connect() as conn:
                    auth.update_user(conn, chosen, new_username, new_display)
            except auth.AuthError as exc:
                st.error(str(exc))
            else:
                if chosen == user["id"]:
                    ST["auth"].update(username=new_username.strip(), display_name=" ".join(new_display.split()))
                flash("Saved.")
                st.rerun()

    with st.form(f"um_reset-{chosen}", border=False, clear_on_submit=True):
        new_password = st.text_input("New password", type="password", autocomplete="new-password", max_chars=128)
        new_confirm = st.text_input("Confirm new password", type="password", autocomplete="new-password",
                                    max_chars=128)
        if st.form_submit_button("Reset password"):
            try:
                if new_password != new_confirm:
                    raise auth.AuthError("The passwords don't match.")
                with connect() as conn:
                    auth.reset_password(conn, chosen, new_password)
            except auth.AuthError as exc:
                st.error(str(exc))
            else:
                if chosen == user["id"]:  # your own sessions end too: sign in again with the new password
                    st.rerun()
                st.success("Password reset. They've been signed out everywhere.")

    if account["is_admin"]:
        st.caption("The administrator account can't be disabled.")
    elif account["status"] == "active":
        if st.button("Disable account", icon=":material/block:", key=f"um_disable-{chosen}"):
            with connect() as conn:
                auth.set_account_active(conn, chosen, False)
            flash(f"Disabled {safe(account['username'])}: signed out and can't sign in. Their records are kept.")
            st.rerun()
    else:
        if st.button("Reactivate account", icon=":material/check_circle:", key=f"um_enable-{chosen}"):
            with connect() as conn:
                auth.set_account_active(conn, chosen, True)
            flash(f"Reactivated {safe(account['username'])}.")
            st.rerun()

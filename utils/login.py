"""The sign-in screen: username, password, sign in. There is no registration (the administrator creates
accounts). Every page shows it in place of its content while nobody is signed in (utils/ui.setup_page), so a
bookmarked page opens after signing in."""
import streamlit as st

from utils import auth
from utils import database as db
from utils.ui import show_flash, sign_in


def client_ip():
    """The visitor's address for throttling (None when Streamlit can't tell, e.g. behind some proxies)."""
    try:
        ip = st.context.ip_address
    except Exception:
        return None
    return ip if isinstance(ip, str) else None


def render() -> None:
    st.title("Hypertrophy Tracker")
    show_flash()
    with st.form("signin", border=False):
        username = st.text_input("Username", autocomplete="username", max_chars=32)
        password = st.text_input("Password", type="password", autocomplete="current-password", max_chars=128)
        if st.form_submit_button("Sign in", type="primary", width="stretch"):
            try:
                with db.connect() as conn:
                    user = auth.authenticate(conn, username, password, client_ip())
                    token = auth.create_session(conn, user["id"])
            except auth.AuthError as exc:
                st.error(str(exc))
            else:
                sign_in(user, token)
                st.rerun()

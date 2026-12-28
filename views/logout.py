"""Sign out. A workout in progress is finished, paused, discarded, or kept (cancel) first, so nothing of
this account's unsaved state is left for whoever signs in next on this browser."""
import sqlite3

import streamlit as st

from utils import editor
from utils.ui import EDITOR_KEY, auth_disabled, close_editor, connect, safe, setup_page, sign_out, workout_active

user = setup_page()
st.title("Sign out")
if auth_disabled():
    st.info("Sign-in is turned off (TRACKER_AUTH = \"off\"), so there is nothing to sign out of.")
    st.stop()


def leave(action: str) -> None:
    model = st.session_state[EDITOR_KEY]
    try:
        with connect() as conn:
            {"finish": editor.finish, "pause": editor.pause, "discard": editor.discard}[action](conn, model)
    except (ValueError, PermissionError, sqlite3.Error) as exc:
        st.session_state["logout_error"] = str(exc)
        return
    close_editor()
    sign_out()


if workout_active():
    model = st.session_state[EDITOR_KEY]
    n = editor.logged_count(model)
    st.warning(f"**{safe(model['routine_name'])}** is still in progress ({n} logged) and isn't saved. "
               "What should happen to it before you sign out?")
    error = st.session_state.pop("logout_error", None)
    if error:
        st.error(f"Could not save the workout: {error}")
    finish = "Finish workout and sign out" if n else "Discard (nothing logged) and sign out"
    st.button(finish, type="primary", width="stretch", on_click=leave, args=("finish",), key="logout-finish")
    st.button("Pause & save, then sign out", width="stretch", on_click=leave, args=("pause",), key="logout-pause")
    st.button("Discard workout and sign out", width="stretch", on_click=leave, args=("discard",),
              key="logout-discard")
    if st.button("Cancel", width="stretch", key="logout-cancel"):
        st.switch_page("views/workout.py")
else:
    st.write(f"Signed in as **{safe(user['display_name'])}**.")
    st.button("Sign out", type="primary", width="stretch", on_click=sign_out, key="logout-confirm")

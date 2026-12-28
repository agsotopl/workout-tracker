"""Hypertrophy Tracker - Streamlit entry point.

Run with:  streamlit run app.py
Signed-out visitors only ever get the sign-in page; every other page also checks the session itself
(utils/ui.setup_page) and reads data through a connection bound to the signed-in user.
"""
import streamlit as st

from utils import database as db
from utils.planner import config as planner_config
from utils.ui import (EDITOR_KEY, auth_disabled, connect, current_user, fmt_num, open_access_warning, safe, setup_page,
                      show_flash, workout_active)

st.set_page_config(page_title="Hypertrophy Tracker", page_icon="🏋️", layout="centered")

# Creates tables and seeds defaults only on first launch; existing records are never reset.
db.init_db()


def copy_split() -> None:
    with connect() as conn:
        db.copy_default_split(conn)
    st.session_state["_flash"] = ("success", "Copied the default routines. Edit them on the Routines page.")


def home() -> None:
    user = setup_page()
    st.title("Hypertrophy Tracker")
    st.caption(f"Hi, {safe(user['display_name'])}.")
    open_access_warning()
    show_flash()
    today = db.today_local()
    with connect() as conn:
        paused = db.list_paused(conn)
        latest = db.latest_completed_session(conn)
        latest_detail = db.get_session(conn, latest["id"]) if latest else None
        has_routines = bool(db.list_routines(conn, include_archived=True))

    if not has_routines:
        st.info("You don't have any routines yet. Start from the default five-day split (you can change "
                "everything), build your own on the Routines page, or log a custom workout.")
        st.button("Copy the default split", on_click=copy_split, width="stretch", key="home-copy-split")

    if workout_active():  # in memory only until it is finished or paused
        st.info(f"Workout in progress: **{safe(st.session_state[EDITOR_KEY]['routine_name'])}**. "
                "It isn't saved until you finish it or use Pause & save.")
        if st.button("Continue workout", type="primary", width="stretch"):
            st.switch_page("views/workout.py")
    elif paused:
        n = len(paused)
        st.info(f"{n} paused workout{'s' if n != 1 else ''}: **{safe(paused[0]['routine_name'])}** "
                f"({paused[0]['workout_date']}){' and more' if n > 1 else ''}.")
    if not workout_active() and st.button("Resume or start a workout" if paused else "Start a workout",
                                          type="primary", width="stretch"):
        st.switch_page("views/workout.py")  # paused workouts are listed there; choose any routine and date

    st.subheader("Latest workout")
    if not latest_detail:
        st.caption("No completed workouts yet.")
        return
    days = (today - db.to_date(latest_detail["workout_date"])).days
    ago = "today" if days == 0 else "yesterday" if days == 1 else f"{days} days ago"
    st.markdown(f"**{safe(latest_detail['routine_name'])}** · {latest_detail['workout_date']} ({ago})")
    lines = []
    for ex in latest_detail["exercises"]:
        if ex["skipped"]:
            lines.append(f"- {ex['name']}: skipped")
        elif ex["sets"]:
            sets = ", ".join(f"{fmt_num(s['weight'])}×{s['reps']}" for s in ex["sets"])
            lines.append(f"- {ex['name']}: {sets}")
        elif ex["activity"]:
            lines.append(f"- {ex['name']}: {fmt_num(ex['activity']['duration_minutes'])} min")
    st.markdown("\n".join(lines) or "_No logged sets._")
    if latest_detail["notes"]:
        st.caption(latest_detail["notes"])


user = current_user()
main_pages = [
    st.Page(home, title="Home", icon=":material/home:", default=True),
    st.Page("views/workout.py", title="Workout", icon=":material/fitness_center:"),
    st.Page("views/history.py", title="History", icon=":material/history:"),
    st.Page("views/progress.py", title="Progress", icon=":material/monitoring:"),
    st.Page("views/routines.py", title="Routines", icon=":material/list_alt:"),
    st.Page("views/exercise_library.py", title="Exercise Library", icon=":material/menu_book:"),
    st.Page("views/friends.py", title="Friends", icon=":material/group:"),
    st.Page("views/leaderboards.py", title="Leaderboards", icon=":material/leaderboard:"),
    st.Page("views/settings.py", title="Settings", icon=":material/settings:"),
]
account_pages = [
    st.Page("views/account.py", title="Account", icon=":material/person:"),
    st.Page("views/logout.py", title="Sign out", icon=":material/logout:"),
]
users_page = st.Page("views/users.py", title="User Management", icon=":material/manage_accounts:")
planner_page = st.Page("views/planner.py", title="AI Planner", icon=":material/auto_awesome:")
ai_settings_page = st.Page("views/ai_admin.py", title="AI Settings", icon=":material/tune:")
if user is None:
    # Every page shows the sign-in screen instead of its content (utils/ui.setup_page); keeping them registered
    # means a bookmarked page opens once you're signed in. No navigation until then.
    st.navigation(main_pages + account_pages + [planner_page, users_page, ai_settings_page], position="hidden").run()
else:
    # The signed-in user's name, unobtrusive in the navigation, holds the account pages.
    # User Management and AI Settings are listed only for the administrator, the AI Planner only for people
    # with access (each page, and the functions behind it, check again).
    with connect() as conn:
        planner_access = planner_config.has_access(conn)
    main = main_pages[:2] + ([planner_page] if planner_access else []) + main_pages[2:]
    mine = ([users_page, ai_settings_page] if user["is_admin"] else []) + account_pages
    if auth_disabled():  # nothing to sign out of
        mine = [p for p in mine if p is not account_pages[1]]
    st.navigation({"": main, user["display_name"]: mine}, position="top").run()

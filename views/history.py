"""Workout history: filter sessions, view details, edit or delete with confirmation."""
from datetime import timedelta

import streamlit as st

from utils import database as db
from utils import plates
from utils.ui import close_editor, connect, flash, fmt_num, request_workout, setup_page, show_flash

setup_page()
st.title("History")
show_flash()

today = db.today_local()
ALL, CUSTOM = "all", "custom"

with connect() as conn:
    routines = db.list_routines(conn, include_archived=True)
    exercises = db.list_exercises(conn, include_archived=True)

with st.expander("Filters", expanded=False, icon=":material/filter_list:"):
    c1, c2 = st.columns(2)
    start = c1.date_input("From", value=today - timedelta(days=90), max_value=today, key="h_start",
                          format="YYYY-MM-DD")
    end = c2.date_input("To", value=today, max_value=today, key="h_end", format="YYYY-MM-DD")
    r_names = {r["id"]: r["name"] for r in routines}
    routine = st.selectbox("Routine", [ALL, CUSTOM] + list(r_names), key="h_routine",
                           format_func=lambda o: {ALL: "All routines", CUSTOM: "Custom workouts"}.get(o) or r_names[o])
    e_names = {e["id"]: e["name"] for e in exercises}
    exercise = st.selectbox("Contains exercise", list(e_names), index=None, key="h_exercise",
                            format_func=e_names.get, placeholder="Any exercise")

with connect() as conn:
    sessions = db.list_sessions(
        conn, start=start, end=end,
        routine_id=routine if routine not in (ALL, CUSTOM) else None,
        custom_only=routine == CUSTOM, exercise_id=exercise,
    )

st.caption(f"{len(sessions)} completed workout(s) from {start} to {end}.")
if not sessions:
    st.info("No workouts match these filters.")


@st.dialog("Delete this workout?")
def confirm_delete(session: dict) -> None:
    st.write(f"**{session['routine_name']}** on {session['workout_date']} and all its logged sets/activities "
             "will be permanently deleted. Other workouts are not affected.")
    c1, c2 = st.columns(2)
    if c1.button("Delete", type="primary", width="stretch"):
        with connect() as conn:
            db.delete_session(conn, session["id"])
        if st.session_state.get("wk", {}).get("session_id") == session["id"]:
            close_editor()
        flash("Workout deleted. Progression recommendations are recalculated from the remaining history.")
        st.rerun()
    if c2.button("Cancel", width="stretch"):
        st.rerun()


def edit(session: dict) -> None:
    """Open a completed workout for editing; an active workout is never replaced without asking."""
    request_workout({"kind": "open", "session_id": session["id"],
                     "label": f"edit {session['routine_name']} ({session['workout_date']})"})


for s in sessions:
    label = f"{s['workout_date']} · {s['routine_name']} · {s['set_count']} sets"
    if s["activity_count"]:
        label += f", {s['activity_count']} activities"
    with st.expander(label):
        with connect() as conn:
            detail = db.get_session(conn, s["id"])
        for ex in detail["exercises"]:
            if ex["skipped"]:
                st.markdown(f"**{ex['name']}** — skipped")
                continue
            if ex["sets"]:
                configs = {plates.describe(x["plate_config"]) for x in ex["sets"]}
                per_set = len(configs) > 1
                parts = []
                for x in ex["sets"]:
                    p = f"{fmt_num(x['weight'])}×{x['reps']}"
                    if x["rir"] is not None:
                        p += f" @{fmt_num(x['rir'])}"
                    if per_set:
                        p += f" ({plates.describe(x['plate_config']) or 'manual'})"
                    parts.append(p)
                text = f"**{ex['name']}**  \n{', '.join(parts)}"
                if not per_set and configs != {""}:
                    text += f"  \nPlates: {configs.pop()}"
                st.markdown(text)
            elif ex["activity"]:
                a = ex["activity"]
                hr = f", avg HR {a['average_heart_rate']}" if a["average_heart_rate"] else ""
                st.markdown(f"**{ex['name']}**  \n{fmt_num(a['duration_minutes'])} min{hr}")
            if ex["notes"]:
                st.caption(ex["notes"])
        if detail["notes"]:
            st.caption(f"Notes: {detail['notes']}")
        st.caption("Format: weight×reps @RIR (lb; per dumbbell for dumbbell lifts).")
        c1, c2 = st.columns(2)
        if c1.button("Edit", key=f"edit-{s['id']}", icon=":material/edit:", width="stretch"):
            edit(s)
            st.switch_page("views/workout.py")
        if c2.button("Delete", key=f"del-{s['id']}", icon=":material/delete:", width="stretch"):
            confirm_delete(s)

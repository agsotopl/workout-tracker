"""Progress analytics: per-exercise trends and PRs, weekly muscle volume, frequency, recovery, bodyweight."""
import streamlit as st

from utils import analytics as an
from utils import database as db
from utils.progression import describe, progress_text, recommend, rule_text
from utils.ui import bar_chart, connect, fmt_lb, line_chart, setup_page, show_chart

setup_page()
st.title("Progress")
today = db.today_local()

tab_ex, tab_muscle, tab_freq, tab_bw = st.tabs(["Exercise", "Muscles", "Frequency", "Bodyweight"])

# ---------------------------------------------------------------------------
with tab_ex:
    with connect() as conn:
        used = conn.execute(
            f"""SELECT DISTINCT e.id, e.name, e.tracking_type, e.equipment,
                      COALESCE(us.weight_multiplier, e.weight_multiplier) AS weight_multiplier
               FROM exercises e JOIN session_exercises se ON se.exercise_id = e.id
               JOIN workout_sessions s ON s.id = se.session_id
               JOIN set_logs l ON l.session_exercise_id = se.id
               {db.settings_join(user="s.user_id")}
               WHERE s.user_id = ? AND s.status = 'completed' ORDER BY e.name COLLATE NOCASE""", (db.uid(conn),)
        ).fetchall()
    if not used:
        st.info("No logged sets yet. Complete a workout to see progress here.")
    else:
        info = {r["id"]: dict(r) for r in used}
        ex_id = st.selectbox("Exercise", list(info), format_func=lambda i: info[i]["name"], key="p_ex")
        ex = info[ex_id]
        with connect() as conn:
            prog = an.exercise_progress(conn, ex_id)
            prs = an.personal_records(conn, ex_id)
            rec = recommend(conn, ex_id, today)
        unit = "lb per dumbbell" if ex["equipment"] == "dumbbell" else "lb"
        c1, c2, c3 = st.columns(3)
        c1.metric("Current load", fmt_lb(rec.current_load))
        c2.metric("Next recommended", fmt_lb(rec.recommended_load))
        c3.metric("Sessions", len(prog))
        progress = progress_text(rec)
        st.caption(f"{describe(rec)}  \n{rule_text(rec)}" + (f" · {progress}" if progress else ""))

        metric = st.segmented_control(
            "Chart", ["Load", "Reps", "Sets", "Volume", "Est. 1RM"], default="Load", required=True, key="p_metric")
        x = prog["workout_date"]
        if metric == "Reps":
            show_chart(line_chart(x, prog["total_reps"], "Total reps", "%{y} reps"))
            st.caption("Total reps across working sets per session (per side for unilateral lifts).")
        elif metric == "Sets":
            show_chart(bar_chart(x, prog["working_sets"], "Working sets", "%{y} sets"))
        elif metric == "Volume":
            show_chart(line_chart(x, prog["volume"], "Volume (lb)", "%{y:,.0f} lb"))
            st.caption(f"Volume = weight × reps × {ex['weight_multiplier']:g} (this exercise's multiplier).")
        elif metric == "Est. 1RM":
            if ex["tracking_type"] != "weight_reps" or prog["best_e1rm"].isna().all():
                st.caption("Estimated 1RM is only shown for weighted exercises.")
            else:
                show_chart(line_chart(x, prog["best_e1rm"], f"Estimated 1RM ({unit})", "%{y:.1f} lb"))
                st.caption("Estimate only (Epley: weight × (1 + reps/30)), best set per session. "
                           "Less reliable above ~10 reps.")
        else:
            show_chart(line_chart(x, prog["load"], f"Load ({unit})", "%{y:g} lb", mode="lines+markers"))
            st.caption("Load = first logged working set of each session (the progression's representative load).")

        if prs:
            st.markdown("**Personal records**")
            st.dataframe(prs, hide_index=True, width="stretch")

        table = prog.assign(workout_date=prog["workout_date"].dt.date).rename(columns={
            "workout_date": "Date", "load": "Load", "top_weight": "Top", "working_sets": "Sets",
            "reps": "Reps", "volume": "Volume", "best_e1rm": "Est. 1RM"}).drop(columns=["session_id", "total_reps"])
        with st.expander("Table"):
            st.dataframe(table.iloc[::-1], hide_index=True, width="stretch",
                         column_config={"Volume": st.column_config.NumberColumn(format="%.0f"),
                                        "Est. 1RM": st.column_config.NumberColumn(format="%.1f")})

# ---------------------------------------------------------------------------
with tab_muscle:
    with connect() as conn:
        counts = an.muscle_set_counts(conn, today)
        recovery = an.recovery_intervals(conn, today)
    st.markdown("**Working sets by primary muscle**")
    if counts[["primary_7d", "primary_30d"]].to_numpy().sum() == 0:
        st.info("No working sets in the last 30 days.")
    else:
        window = st.segmented_control("Window", ["7 days", "30 days"], default="7 days", required=True, key="p_window") or "7 days"
        col = "primary_7d" if window == "7 days" else "primary_30d"
        shown = counts[counts[col] > 0].sort_values(col, ascending=False)
        show_chart(bar_chart(shown["muscle"], shown[col], "Sets", horizontal=True,
                             height=max(160, 28 * len(shown) + 40)))
    st.caption("Each set counts once toward every primary muscle of its exercise. Secondary involvement is "
               "listed separately and never added to the primary count. Windows include today.")
    with st.expander("Table (primary and secondary)"):
        st.dataframe(counts.rename(columns={
            "muscle": "Muscle", "body_region": "Region", "primary_7d": "Primary 7d", "primary_30d": "Primary 30d",
            "secondary_7d": "Secondary 7d", "secondary_30d": "Secondary 30d"}), hide_index=True, width="stretch")

    st.markdown("**Recovery**")
    if recovery.empty:
        st.caption("No training history yet.")
    else:
        st.dataframe(recovery.rename(columns={
            "muscle": "Muscle", "last_trained": "Last trained", "days_since": "Days since",
            "avg_days_between": "Avg days between", "training_days": "Training days"}),
            hide_index=True, width="stretch")
        st.caption("Primary muscles only; days between distinct dates the muscle was trained.")

# ---------------------------------------------------------------------------
with tab_freq:
    with connect() as conn:
        freq = an.workout_frequency(conn, weeks=12, as_of=today)
        gaps = an.days_between_workouts(conn)
    st.markdown("**Workouts per week** (last 12 weeks, weeks start Monday)")
    if freq["sessions"].sum() == 0:
        st.info("No completed workouts in the last 12 weeks.")
    else:
        show_chart(bar_chart(freq["week_start"], freq["sessions"], "Workouts", "%{y} workouts"))
        c1, c2 = st.columns(2)
        c1.metric("Avg per week (12 wk)", f"{freq['sessions'].mean():.1f}")
        valid = gaps["days_since_previous"].dropna()
        c2.metric("Avg days between workouts", f"{valid.mean():.1f}" if len(valid) else "-")

# ---------------------------------------------------------------------------
with tab_bw:
    with st.form("bw_form", clear_on_submit=True, border=False):
        c1, c2 = st.columns(2)
        bw_date = c1.date_input("Date", value=today, max_value=today, format="YYYY-MM-DD")
        bw = c2.number_input("Bodyweight (lb)", min_value=50.0, max_value=900.0, value=None, step=0.1,
                             format="%.1f")
        if st.form_submit_button("Log bodyweight", width="stretch"):
            if bw is None:
                st.error("Enter a weight.")
            else:
                with connect() as conn:
                    db.log_bodyweight(conn, bw_date, bw)
                st.success(f"Logged {bw:.1f} lb for {bw_date}.")
    with connect() as conn:
        bwdf = an.bodyweight_df(conn)
        bw_rows = db.list_bodyweight(conn)
    if bwdf.empty:
        st.caption("Optional: log bodyweight to track a 7-day rolling average.")
    else:
        show_chart(line_chart(bwdf["log_date"], bwdf["rolling_7d"], "7-day average (lb)", "%{y:.1f} lb"))
        st.caption("Rolling mean of the entries logged in each trailing 7-day window; missing days are not "
                   "filled in.")
        with st.expander("Entries"):
            st.dataframe(bwdf.assign(log_date=bwdf["log_date"].dt.date).iloc[::-1].rename(columns={
                "log_date": "Date", "weight": "Weight (lb)", "rolling_7d": "7-day avg"}),
                hide_index=True, width="stretch",
                column_config={"7-day avg": st.column_config.NumberColumn(format="%.1f")})
            labels = {r["id"]: f"{r['log_date']} · {r['weight']:g} lb" for r in bw_rows}
            to_delete = st.selectbox("Delete entry", list(labels), index=None, format_func=labels.get, key="bw_del")
            if to_delete and st.button("Delete selected entry"):
                with connect() as conn:
                    db.delete_bodyweight(conn, to_delete)
                st.rerun()

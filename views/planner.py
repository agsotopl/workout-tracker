"""AI Workout Planner: a short questionnaire, one request to Claude, two workouts to choose from.

The questionnaire is plain Streamlit; nothing is sent until Generate workouts. The chosen workout opens in
the normal workout screen in memory - it is saved only by Finish or Pause & save, like any other workout.
"""
import hashlib
import json
import time

import streamlit as st

from utils import database as db
from utils.planner import client as planner, config, schema, usage
from utils.planner.workout import to_model
from utils.ui import connect, flash, load_workout, safe, setup_page, show_flash, workout_active

ST = st.session_state
user = setup_page()
st.title("AI Workout Planner")
show_flash()

with connect() as conn:
    available, reason = config.availability(conn)
    settings = config.load_settings(conn)
    muscles = [m["name"] for m in db.list_muscle_groups(conn) if m["body_region"] != "Conditioning"]
    used_today = usage.requests_today(conn) if available else 0

if not available:
    if reason == "no_access":
        st.info(planner.USER_MESSAGES["no_access"])
    elif user["is_admin"]:
        st.warning("**The AI planner is off.** " + {
            "no_key": "Set `ANTHROPIC_API_KEY` in the environment or in `.streamlit/secrets.toml`, then restart the "
                      "app. See README → AI Workout Planner.",
            "disabled": "Turn it on in **AI Settings**.",
        }[reason], icon=":material/settings:")
    else:
        st.info(planner.USER_MESSAGES[reason])
    st.caption("You can still choose any routine or a custom workout on the Workout page.")
    st.stop()


# --- questionnaire (local until Generate) -------------------------------------------------------------------------

st.caption("Answer a few questions; Claude suggests two workouts: one for your goals and recovery, one for what "
           "you feel like today. Weights come from your own progression settings.")
focus = st.segmented_control("Today's focus", schema.FOCUS, default="follow_split", key="ai_q_focus", required=True,
                             format_func={"follow_split": "Follow my split", "choose_muscles": "Choose muscles",
                                          "no_preference": "Anything"}.get)
wanted = st.multiselect("Muscles you'd like to train", muscles, key="ai_q_wanted",
                        placeholder="Any") if focus == "choose_muscles" else []
avoid = st.multiselect("Sore or to avoid", muscles, key="ai_q_avoid", placeholder="None")
energy = st.segmented_control("Energy", schema.ENERGY, default="normal", key="ai_q_energy", required=True,
                              format_func=str.capitalize)
minutes = st.slider("Time available (minutes)", 15, 180, 60, step=5, key="ai_q_minutes")
equipment = st.multiselect("Equipment you'd prefer", schema.EQUIPMENT_PREFERENCES, key="ai_q_equipment",
                           format_func=str.capitalize, placeholder="No preference")
cardio = st.toggle("Include cardio or mobility", key="ai_q_cardio")
notes = st.text_area("Anything else? (optional)", key="ai_q_notes", max_chars=300, height=68,
                     placeholder="e.g. short on time, shoulder feels tight")


def answers_now() -> dict:
    return {"focus": ST.get("ai_q_focus") or "follow_split", "muscles_wanted": ST.get("ai_q_wanted") or [],
            "muscles_to_avoid": ST.get("ai_q_avoid") or [], "energy": ST.get("ai_q_energy") or "normal",
            "minutes_available": ST.get("ai_q_minutes", 60), "equipment_preference": ST.get("ai_q_equipment") or [],
            "include_cardio_or_mobility": bool(ST.get("ai_q_cardio")), "notes": ST.get("ai_q_notes") or ""}


def fingerprint(answers: dict) -> str:
    return hashlib.sha256(json.dumps(answers, sort_keys=True).encode()).hexdigest()


def cb_generate() -> None:
    """Queue exactly one request. Repeated clicks, or the same answers again within a few seconds, are ignored
    (the request log also refuses a second request while one is in flight)."""
    answers = answers_now()
    try:
        schema.Questionnaire(**answers)
    except ValueError:
        flash("Check your answers.", "error")
        return
    last = ST.get("ai_last")
    if ST.get("ai_job") or (last and last[0] == fingerprint(answers) and time.time() - last[1] < 10):
        return
    ST.pop("ai_error", None)
    ST["ai_job"] = answers


def cb_start(option: str) -> None:
    if workout_active():
        flash("Finish, pause or discard your current workout first.", "warning")
        return
    with connect() as conn:
        load_workout(to_model(conn, ST["ai_result"][option]))
    ST["ai_go"] = True


remaining = max(settings.daily_limit - used_today, 0)
st.caption(f"Generating sends your answers and relevant training data (goals, routines, recent workouts, "
           f"exercise settings - never notes, names or passwords) to Anthropic. {remaining} of "
           f"{settings.daily_limit} requests left today.")
st.button("Generate workouts", type="primary", icon=":material/auto_awesome:", width="stretch", key="ai_generate",
          on_click=cb_generate, disabled=remaining == 0)

job = ST.pop("ai_job", None)
if job is not None:
    ST["ai_last"] = (fingerprint(job), time.time())
    with st.spinner("Planning your workouts…"):
        try:
            with connect() as conn:
                result = planner.generate(conn, schema.Questionnaire(**job))
            ST["ai_result"] = {"answers": job, "recommended": result.recommended,
                               "preference_based": result.preference_based}
        except planner.PlannerError as exc:
            ST["ai_error"] = (str(exc), exc.detail if user["is_admin"] else "")

if ST.pop("ai_go", False):
    st.switch_page("views/workout.py")

if "ai_error" in ST:
    message, detail = ST["ai_error"]
    st.error(message + (f"  \n<small>{safe(detail)}</small>" if detail else ""), icon=":material/error:")
    st.caption("Your answers are kept: try again, or pick a routine on the Workout page.")


# --- results ------------------------------------------------------------------------------------------------------

def show(option: str, label: str) -> None:
    w = ST["ai_result"][option]
    with st.container(border=True, key=f"ai-{option}"):
        st.markdown(f"<small>{label}</small>  \n**{safe(w.title)}**", unsafe_allow_html=True)
        targets = ", ".join(safe(m) for m in w.target_muscle_groups)
        st.caption(f"{w.intensity.capitalize()} · about {w.estimated_minutes} min" + (f" · {targets}" if targets else ""))
        if w.rationale:
            st.markdown(f"<small>{safe(w.rationale)}</small>", unsafe_allow_html=True)
        lines = []
        for n, e in enumerate(w.exercises, start=1):
            if e["tracking"] == "duration":
                target = f"{e['duration_minutes']:g} min"
            else:
                reps = f"{e['min_reps']}–{e['max_reps']}" if e["min_reps"] != e["max_reps"] else f"{e['min_reps']}"
                target = f"{e['sets']} × {reps}"
            cue = f" · {safe(e['cue'])}" if e["cue"] else ""
            lines.append(f"{n}. {safe(e['name'])} · {target}{cue}")
        st.markdown("  \n".join(lines))
        for warning in w.warnings:
            st.caption(f":orange[{safe(warning)}]")
        st.button("Start this workout", key=f"ai-start-{option}", icon=":material/play_arrow:", width="stretch",
                  on_click=cb_start, args=(option,), disabled=workout_active())


if "ai_result" in ST:
    if workout_active():
        st.info("You have a workout in progress. Finish, pause or discard it to start one of these.")
    show("recommended", "Recommended")
    show("preference_based", "Your preference")
    st.caption("Starting a workout opens it in the Workout screen. Nothing is saved until you finish or pause it.")

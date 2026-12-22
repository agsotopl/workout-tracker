"""Headless Streamlit smoke tests (streamlit.testing.v1.AppTest) against a temporary database."""
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from utils import database as db

from helpers import USER, app_test, day, ex_id, log, routine_id, start_routine

ROOT = Path(__file__).resolve().parent.parent
PAGES = ["app.py", "views/workout.py", "views/history.py", "views/progress.py", "views/routines.py",
         "views/exercise_library.py", "views/settings.py"]


def run(page: str) -> AppTest:
    at = app_test(page)
    at.run()
    assert not at.exception, [e.message for e in at.exception]
    return at


def button(at: AppTest, label: str):
    return next(b for b in at.button if b.label == label)


@pytest.mark.parametrize("page", PAGES)
def test_pages_render_empty(db_path, page):
    run(page)


@pytest.mark.parametrize("page", PAGES)
def test_pages_render_with_data(db_path, page):
    with db.connect(db_path, user_id=USER) as conn:
        e = ex_id(conn, "Incline Dumbbell Press")
        log(conn, day(0), e, [50, 50])
        log(conn, day(7), e, [55, 55])
        db.log_bodyweight(conn, day(7), 180)
    run(page)


def text_inputs(at: AppTest, prefix: str) -> list:
    return [t for t in at.text_input if str(t.key).startswith(prefix)]


def start_with(at: AppTest, routine: str, picks: list[str] | None = None) -> AppTest:
    """On the Workout start screen, choose a routine (and today's exercises if it is over the limit)."""
    with db.connect(db.get_db_path(), user_id=USER) as conn:
        rid = routine_id(conn, routine)
        items = db.get_routine_exercises(conn, rid)
    at.selectbox(key="start_routine").set_value(rid).run()
    if picks is not None:
        ids = [i["id"] for i in items if i["name"] in picks]
        at.multiselect(key=f"start_items-{rid}").set_value(ids).run()
    button(at, "Start workout").click().run()
    assert not at.exception, [e.message for e in at.exception]
    return at


@pytest.mark.previous_templates
def test_workout_flow_start_log_complete(db_path):
    at = run("views/workout.py")
    assert at.selectbox(key="start_routine").value is not None  # a routine is preselected
    # 5 exercises: today's (up to 4) must be chosen, nothing is picked automatically.
    assert button(at, "Start workout").disabled
    with db.connect(db_path, user_id=USER) as conn:
        rid = at.selectbox(key="start_routine").value
        items = db.get_routine_exercises(conn, rid)
    at.multiselect(key=f"start_items-{rid}").set_value([items[1]["id"], items[3]["id"]]).run()
    button(at, "Start workout").click().run()
    assert not at.exception
    assert at.title[0].value == "Chest & Back (Free Weights)"
    # Weight and reps are plain text fields (no steppers); the only number input is the ⋮ menu's set count.
    assert {n.label for n in at.number_input} == {"Sets"}
    weights, reps = text_inputs(at, "w-"), text_inputs(at, "r-")
    assert len(weights) == len(reps) == 3 + 3  # every prescribed set has a row
    assert [m.value for m in at.markdown if "sets ×" in m.value][:2] == [
        "**Flat Dumbbell Press**  \n<small>:gray[Last session: No history]</small>  \n<small>3 sets × 8–12 reps</small>",
        "**Chest-Supported Dumbbell Row**  \n<small>:gray[Last session: No history]</small>  \n"
        "<small>3 sets × 8–12 reps</small>"]
    weights[0].input("97.5").run()
    text_inputs(at, "r-")[0].input("10").run()
    assert not at.exception

    with db.connect(db_path, user_id=USER) as conn:  # nothing is written while logging
        assert db.table_counts(conn)["workout_sessions"] == 0
        assert len(db.get_routine_exercises(conn, rid)) == 5  # the routine itself is unchanged

    at.button(key="finish").click().run()  # finishing after 1 of 2 exercises is fine
    assert not at.exception
    with db.connect(db_path, user_id=USER) as conn:
        done = db.list_sessions(conn)
        assert len(done) == 1 and done[0]["set_count"] == 1
        sets = db.get_session(conn, done[0]["id"])["exercises"][0]["sets"]
        assert sets == [{"set_number": 1, "weight": 97.5, "reps": 10, "rir": None, "plate_config": None}]
    assert any("Finished" in s.value for s in at.success)


@pytest.mark.previous_templates
def test_invalid_numbers_are_flagged_not_saved(db_path):
    at = start_with(run("views/workout.py"), "Chest & Back (Machines)", ["Incline Machine Chest Press"])
    w, r = text_inputs(at, "w-")[0], text_inputs(at, "r-")[0]
    w.input("abc").run()
    text_inputs(at, "r-")[0].input("8.5").run()
    assert any("weight must be a number" in c.value and "reps must be a whole number" in c.value
               for c in at.caption)
    text_inputs(at, "w-")[0].input("97,5").run()   # decimal comma accepted
    text_inputs(at, "r-")[0].input("8").run()
    assert not any("must be" in c.value for c in at.caption)
    assert at.session_state["wk"]["exercises"][0]["rows"][0]["weight"] == 97.5


@pytest.mark.previous_templates
def test_card_has_only_weight_and_reps(db_path):
    """Plate-loaded exercises: no plate calculator, RIR or progression details; the weight is just typed."""
    with db.connect(db_path, user_id=USER) as conn:
        log(conn, day(0), ex_id(conn, "Leg Press"), [180])
    at = start_with(run("views/workout.py"), "Legs & Core", ["Leg Press", "Leg Extension"])
    keys = [str(w.key) for w in at.button] + [str(w.key) for w in at.text_input]
    assert not any(k.startswith(("pl-", "q-")) for k in keys)
    labels = {t.label for t in at.text_input}
    assert {"Weight (lb)", "Reps"} <= labels and not any("RIR" in lbl for lbl in labels)
    text = " ".join(c.value for c in at.caption) + " ".join(m.value for m in at.markdown)
    for clutter in ("per side", "Plates", "Previous", "Session-based", "Manual", "lb total", "%"):
        assert clutter not in text, clutter
    uid = str(text_inputs(at, "w-")[0].key)[2:-2]
    assert text_inputs(at, "w-")[0].value == "180"  # prefilled with the last working weight
    at.text_input(key=f"w-{uid}-0").input("182.5").run()
    at.text_input(key=f"r-{uid}-0").input("12").run()
    at.button(key="finish").click().run()
    with db.connect(db_path, user_id=USER) as conn:
        row = conn.execute("""SELECT l.weight, l.plate_config, l.rir FROM set_logs l
                              JOIN session_exercises se ON se.id = l.session_exercise_id
                              JOIN workout_sessions s ON s.id = se.session_id
                              WHERE s.workout_date = ? AND se.exercise_id = ?""",
                           (db.today_local().isoformat(), ex_id(conn, "Leg Press"))).fetchone()
    assert (row["weight"], row["plate_config"], row["rir"]) == (182.5, None, None)


@pytest.mark.previous_templates
def test_add_set_and_menu_set_count_agree(db_path):
    at = start_with(run("views/workout.py"), "Chest & Back (Machines)", ["Machine Shrug"])
    uid = str(text_inputs(at, "w-")[0].key)[2:-2]
    text_inputs(at, "w-")[0].input("100").run()
    at.button(key=f"add-set-{uid}").click().run()
    assert len(text_inputs(at, "w-")) == 3
    assert at.text_input(key=f"w-{uid}-2").value == "100"  # new set copies the last weight
    assert at.number_input(key=f"n-{uid}").value == 3      # the ⋮ menu's set count follows
    at.number_input(key=f"n-{uid}").set_value(1).run()     # and the menu still resizes as before
    assert len(text_inputs(at, "w-")) == 1 and not at.exception


@pytest.mark.previous_templates
def test_workout_limited_to_four_exercises(db_path):
    at = start_with(run("views/workout.py"), "Chest & Back (Machines)",
                    ["Incline Machine Chest Press", "Flat Machine Chest Press", "Iso-Lateral High Row"])
    with db.connect(db_path, user_id=USER) as conn:
        shrug, bike = ex_id(conn, "Machine Shrug"), ex_id(conn, "Stationary Bike")
    at.selectbox(key="add_ex").set_value(shrug).run()
    button(at, "Add").click().run()
    assert len([m for m in at.markdown if "sets ×" in m.value]) == 4
    assert not [s for s in at.selectbox if s.key == "add_ex"]  # Add hidden at the limit
    assert any("4 exercises is the maximum" in c.value for c in at.caption)
    # Substituting keeps the count; removing frees a slot.
    uid = str(text_inputs(at, "w-")[0].key)[2:-2]
    at.button(key=f"rm-{uid}").click().run()
    at.selectbox(key="add_ex").set_value(bike).run()  # cardio never counts toward the limit
    button(at, "Add").click().run()
    assert at.selectbox(key="add_ex") is not None and not at.exception


@pytest.mark.previous_templates
def test_workout_resume_draft(db_path):
    with db.connect(db_path, user_id=USER) as conn:
        sid = start_routine(conn, day(0), "Legs & Core")
    at = run("views/workout.py")
    resume = [b for b in at.button if str(b.key) == f"resume-{sid}"]
    assert resume
    resume[0].click().run()
    assert not at.exception
    assert at.title[0].value == "Legs & Core"


@pytest.mark.previous_templates
def test_recommendation_is_one_short_line(db_path):
    with db.connect(db_path, user_id=USER) as conn:
        press, face = ex_id(conn, "Machine Shoulder Press"), ex_id(conn, "Cable Face Pull")
        for n in (0, 3):
            log(conn, day(n), press, [90, 90])
        for n in (0, 3, 6):
            log(conn, day(n), face, [40])
    at = start_with(run("views/workout.py"), "Shoulders & Arms (Machines)",
                    ["Machine Shoulder Press", "Cable Face Pull"])
    captions = [c.value for c in at.caption]
    assert captions.count("Recommended: 47.5 lb (+7.5 lb)") == 1  # face pull: 3 of 3 sessions
    assert not any("Recommended" in c and "90" in c for c in captions)  # press: 2 of 3, stays quiet
    weights = text_inputs(at, "w-")
    assert [w.value for w in weights] == ["90", "90", "90", "47.5", "47.5", "47.5"]
    weights[3].input("45").run()  # the recommendation is just a prefill
    assert text_inputs(at, "w-")[3].value == "45" and not at.exception


@pytest.mark.previous_templates
def test_save_workout_changes_to_routine_only_when_asked(db_path):
    at = start_with(run("views/workout.py"), "Chest & Back (Machines)",
                    ["Incline Machine Chest Press", "Machine Shrug"])
    uid = str(text_inputs(at, "w-")[0].key)[2:-2]
    at.button(key=f"rm-{uid}").click().run()  # a change for today only
    with db.connect(db_path, user_id=USER) as conn:
        rid = routine_id(conn, "Chest & Back (Machines)")
        assert len(db.get_routine_exercises(conn, rid)) == 6
    at.text_input(key="save_routine_name").input("Shrug day").run()
    at.button(key="save-as-routine").click().run()
    assert not at.exception
    with db.connect(db_path, user_id=USER) as conn:
        new = routine_id(conn, "Shrug day")
        assert [i["name"] for i in db.get_routine_exercises(conn, new)] == ["Machine Shrug"]
        assert len(db.get_routine_exercises(conn, rid)) == 6  # the original is still untouched


def test_exercise_library_progression_rules(db_path):
    with db.connect(db_path, user_id=USER) as conn:
        e = ex_id(conn, "EZ-Bar Curl")
    at = run("views/exercise_library.py")
    at.segmented_control(key="lib_mode").set_value("Edit exercise").run()
    at.selectbox(key="lib_edit").set_value(e).run()
    p = f"edit-{e}"
    assert at.segmented_control(key=f"{p}-rule").value == "time"
    assert (at.number_input(key=f"{p}-inc").value, at.number_input(key=f"{p}-pdays").value) == (10, 14)

    at.selectbox(key=f"{p}-preset").set_value("ez_bar_20").run()  # 20 lb steps: manual with review
    assert at.segmented_control(key=f"{p}-rule").value == "manual"
    assert at.toggle(key=f"{p}-review").value is True and at.number_input(key=f"{p}-inc").value == 20
    button(at, "Save changes").click().run()
    assert not at.exception
    with db.connect(db_path, user_id=USER) as conn:
        ex = db.get_exercise(conn, e)
    assert (ex["progression_mode"], ex["weight_increment"], ex["progression_days"], ex["progression_review"]) == \
        ("manual", 20, 14, 1)

    at.segmented_control(key=f"{p}-rule").set_value("sessions").run()
    at.number_input(key=f"{p}-psess").set_value(4).run()
    at.number_input(key=f"{p}-inc").set_value(12.5).run()
    button(at, "Save changes").click().run()
    with db.connect(db_path, user_id=USER) as conn:
        ex = db.get_exercise(conn, e)
    assert (ex["progression_mode"], ex["progression_basis"], ex["progression_sessions"], ex["weight_increment"],
            ex["progression_review"]) == ("auto", "sessions", 4, 12.5, 0)


def test_exercise_library_plate_loading_points(db_path):
    with db.connect(db_path, user_id=USER) as conn:
        e = ex_id(conn, "Standing Calf Raise")
    at = run("views/exercise_library.py")
    at.segmented_control(key="lib_mode").set_value("Edit exercise").run()
    at.selectbox(key="lib_edit").set_value(e).run()
    p = f"edit-{e}"
    assert at.segmented_control(key=f"{p}-rule").value == "manual" and at.number_input(key=f"{p}-inc").value == 5
    at.radio(key=f"{p}-layout").set_value("symmetric").run()
    assert at.number_input(key=f"{p}-inc").value == 10  # mirrored points: one 5 lb plate per side
    button(at, "Save changes").click().run()
    with db.connect(db_path, user_id=USER) as conn:
        ex = db.get_exercise(conn, e)
    assert (ex["plate_layout"], ex["weight_increment"], ex["progression_mode"]) == ("symmetric", 10, "manual")

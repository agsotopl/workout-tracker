"""'Last session' weights on workout cards: a read-only history reference, by exercise ID."""
from pathlib import Path

from streamlit.testing.v1 import AppTest

from utils import database as db, editor
from utils.progression import last_session_weights
from utils.ui import last_session_text

from helpers import USER, app_test, day, ex_id, log, routine_id

ROOT = Path(__file__).resolve().parent.parent


def test_distinct_weights_in_set_order_and_fractions():
    assert last_session_text([60, 65, 65], "weight_reps") == "Last session: 60, 65 lb"
    assert last_session_text([97.5, 97.5, 97.5], "weight_reps") == "Last session: 97.5 lb"
    assert last_session_text([102.25], "weight_reps") == "Last session: 102.25 lb"
    assert last_session_text([65, 60, 65], "weight_reps") == "Last session: 65, 60 lb"  # order as performed
    assert last_session_text(None, "weight_reps") == last_session_text([], "weight_reps") == "Last session: No history"
    assert last_session_text([0, 0], "bodyweight_reps") == "Last session: bodyweight"
    assert last_session_text([0, 25], "bodyweight_reps") == "Last session: bodyweight, 25 lb"


def test_most_recent_completed_session_before_the_workout(conn):
    e = ex_id(conn, "Incline Dumbbell Press")
    log(conn, day(0), e, [60, 65, 65])
    log(conn, day(5), e, [65, 70])
    assert last_session_weights(conn, [e], day(3)) == {e: [60, 65, 65]}
    assert last_session_weights(conn, [e], day(10)) == {e: [65, 70]}
    assert last_session_weights(conn, [e], day(0)) == {e: [60, 65, 65]}  # earlier the same day counts
    assert last_session_weights(conn, [e], day(-1)) == {}


def test_excludes_paused_skipped_empty_and_the_current_workout(conn):
    e = ex_id(conn, "EZ-Bar Curl")
    real = log(conn, day(0), e, [60])
    # Paused with a performed set: not history.
    model = editor.new_model(conn, None, day(1))
    model["exercises"].append(editor.new_entry(conn, e, day(1), None))
    model["exercises"][0]["rows"][0].update(weight=99, reps=8)
    editor.pause(conn, model)
    # Completed, but the exercise was skipped (save_session keeps skipped rows) or left without sets.
    for skipped in (True, False):
        sid = db.create_session(conn, day(2))
        db.save_session(conn, sid, day(2), "", [
            {"exercise_id": e, "skipped": skipped, "sets": []},
            {"exercise_id": ex_id(conn, "Leg Press"), "sets": [{"weight": 200, "reps": 10}]}], complete=True)
    # Discarded: deleted.
    gone = log(conn, day(3), e, [88])
    db.delete_session(conn, gone)
    assert last_session_weights(conn, [e], day(4)) == {e: [60]}
    # Editing a completed workout never shows its own sets as the previous session.
    later = log(conn, day(5), e, [70])
    assert last_session_weights(conn, [e], day(5), later) == {e: [60]}
    assert real < later


def test_by_exercise_id_across_routines_and_renames(conn):
    e = ex_id(conn, "Seated Cable Row")
    log(conn, day(0), e, [100], routine=routine_id(conn, "Chest & Back (Machines)"))
    mine = db.save_routine(conn, None, "Pull", [{"exercise_id": e, "target_sets": 3}])
    model = editor.new_model(conn, mine, day(1))  # a different routine, same exercise
    assert last_session_weights(conn, [x["exercise_id"] for x in model["exercises"]], day(1)) == {e: [100]}
    conn.execute("UPDATE exercises SET name = 'Low Cable Row' WHERE id = ?", (e,))
    assert last_session_weights(conn, [e], day(1)) == {e: [100]}


def test_one_batched_query(conn):
    names = ("Iso-Lateral Chest Press", "Iso-Lateral Back Row", "Seated Cable Row", "Leg Press")
    ids = [ex_id(conn, n) for n in names]
    for n, e in enumerate(ids):
        log(conn, day(n), e, [100 + n])
    seen = []
    conn.set_trace_callback(seen.append)
    result = last_session_weights(conn, ids, day(10))
    conn.set_trace_callback(None)
    assert result == {e: [100.0 + n] for n, e in enumerate(ids)}
    assert len(seen) == 1 and seen[0].lstrip().upper().startswith("WITH")


# --- on the workout page ----------------------------------------------------------------------------------------

def headers(at: AppTest) -> dict[str, str]:
    """Card header lines by exercise: [history, prescription]."""
    out = {}
    for m in at.markdown:
        if m.value.startswith("**") and "<small>" in m.value:
            name, *rest = m.value.split("  \n")
            out[name.strip("*")] = rest
    return out


def test_cards_show_last_session_under_the_name(db_path):
    with db.connect(db_path, user_id=USER) as conn:
        arms = routine_id(conn, "Arms")
        ez, tbar = ex_id(conn, "EZ-Bar Curl"), ex_id(conn, "Cable T-Bar Triceps Pushdown")
        log(conn, day(0), ez, [60, 65, 65])
        for n in (0, 2, 4):  # 3 sessions at 47.5: an increase is due
            log(conn, day(n), tbar, [47.5])
    at = app_test("views/workout.py")
    at.run()
    at.selectbox(key="start_routine").set_value(arms).run()
    next(b for b in at.button if b.label == "Start workout").click().run()
    assert not at.exception
    h = headers(at)
    assert h["Cable T-Bar Curl"] == ["<small>:gray[Last session: No history]</small>", "<small>4 sets × 8–12 reps</small>"]
    assert h["Cable T-Bar Triceps Pushdown"][0] == "<small>:gray[Last session: 47.5 lb]</small>"
    assert h["EZ-Bar Curl"][0] == "<small>:gray[Last session: 60, 65 lb]</small>"
    # The recommendation stays a separate line and is not mixed into the history label.
    assert [c.value for c in at.caption if c.value.startswith("Recommended")] == [
        "Recommended: 55 lb (+7.5 lb)", "Recommended: 70 lb (+10 lb)"]  # pushdown: 3 sessions; EZ bar: 14+ days
    assert not any("Recommended" in " ".join(v) for v in h.values())


def test_label_follows_substitutions_and_added_exercises(db_path):
    with db.connect(db_path, user_id=USER) as conn:
        arms = routine_id(conn, "Arms")
        cable_curl, hammer = ex_id(conn, "Cable Curl"), ex_id(conn, "Dumbbell Hammer Curl")
        log(conn, day(0), cable_curl, [42.5, 50])
        log(conn, day(1), hammer, [30])
    at = app_test("views/workout.py")
    at.run()
    at.selectbox(key="start_routine").set_value(arms).run()
    next(b for b in at.button if b.label == "Start workout").click().run()
    uid = next(str(t.key)[2:-2] for t in at.text_input if str(t.key).startswith("w-"))  # Cable T-Bar Curl
    at.selectbox(key=f"sub-{uid}").set_value(cable_curl).run()
    assert headers(at)["Cable Curl"][0] == "<small>:gray[Last session: 42.5, 50 lb]</small>"
    at.selectbox(key="add_ex").set_value(hammer).run()
    next(b for b in at.button if b.label == "Add").click().run()
    assert not at.exception
    assert headers(at)["Dumbbell Hammer Curl"][0] == "<small>:gray[Last session: 30 lb]</small>"


def test_resumed_workout_does_not_count_its_own_sets(db_path):
    with db.connect(db_path, user_id=USER) as conn:
        e = ex_id(conn, "Leg Press")
        log(conn, day(0), e, [180])
        model = editor.new_model(conn, routine_id(conn, "Legs"), day(1))
        press = next(x for x in model["exercises"] if x["exercise_id"] == e)
        press["rows"][0].update(weight=200, reps=10)
        sid = editor.pause(conn, model)
    at = app_test("views/workout.py")
    at.run()
    at.button(key=f"resume-{sid}").click().run()
    assert not at.exception
    h = headers(at)
    assert h["Leg Press"][0] == "<small>:gray[Last session: 180 lb]</small>"
    assert h["Machine Hip Abduction"][0] == "<small>:gray[Last session: No history]</small>"

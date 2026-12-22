"""Exercise archiving and deletion: anything a workout (recorded, paused or open) or routine depends on is
archived, never deleted; archived exercises are hidden from pickers, kept everywhere else, and restorable."""
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from utils import database as db, editor

from helpers import USER, app_test, day, ex_id, log

ROOT = Path(__file__).resolve().parent.parent


def custom_exercise(conn, name: str = "Landmine Press") -> int:
    muscles = {m["name"]: m["id"] for m in db.list_muscle_groups(conn)}
    fields = dict(name=name, equipment="barbell", exercise_type="compound", tracking_type="weight_reps",
                  weight_increment=5, default_sets=2, min_reps=8, max_reps=12, default_minutes=None,
                  weight_multiplier=1, is_unilateral=False, notes="")
    return db.create_exercise(conn, fields, [muscles["Front Delts"]])


def pause_with(conn, exercise_id: int, weight=95, reps=8) -> tuple[int, dict]:
    model = editor.new_model(conn, None, day(0))
    model["exercises"].append(editor.new_entry(conn, exercise_id, day(0), None))
    model["exercises"][0]["rows"][0].update(weight=weight, reps=reps)
    return editor.pause(conn, model), model


def ok(at: AppTest) -> AppTest:
    assert not at.exception, [e.message for e in at.exception]
    return at


def test_paused_workout_blocks_deletion(conn):
    e = custom_exercise(conn)
    sid, _ = pause_with(conn, e)
    assert db.exercise_references(conn, e) == {"workouts": 0, "paused": 1, "routines": 0}
    with pytest.raises(ValueError, match="archive it instead"):
        db.delete_exercise(conn, e)
    assert db.get_exercise(conn, e) is not None
    db.delete_session(conn, sid)  # once the paused workout is discarded, nothing depends on it
    db.delete_exercise(conn, e)
    assert db.get_exercise(conn, e) is None


@pytest.mark.parametrize("use", ["history", "routine"])
def test_history_and_routines_block_deletion(conn, use):
    e = custom_exercise(conn)
    if use == "history":
        log(conn, day(0), e, [95])
    else:
        db.save_routine(conn, None, "Delts", [{"exercise_id": e, "target_sets": 3, "min_reps": 8, "max_reps": 12}])
    refs = db.exercise_references(conn, e)
    assert refs[{"history": "workouts", "routine": "routines"}[use]] == 1
    before = db.table_counts(conn)
    with pytest.raises(ValueError):
        db.delete_exercise(conn, e)
    assert db.table_counts(conn) == before


def test_unreferenced_exercise_can_be_deleted(conn):
    e = custom_exercise(conn)
    assert not db.exercise_is_referenced(conn, e)
    db.delete_exercise(conn, e)
    assert db.get_exercise(conn, e) is None


def test_archived_exercise_in_paused_workout_resumes_and_finishes(conn):
    e = custom_exercise(conn)
    sid, _ = pause_with(conn, e, weight=97.5, reps=9)
    db.set_exercise_active(conn, e, False)                      # archive
    assert e not in {x["id"] for x in db.list_exercises(conn)}  # hidden from pickers
    assert e not in {x["id"] for x in db.list_exercises(conn, available=True)}
    resumed = editor.build_model(conn, sid)
    assert [(x["exercise_id"], x["rows"][0]["weight"], x["rows"][0]["reps"]) for x in resumed["exercises"]] == [
        (e, 97.5, 9)]
    assert editor.finish(conn, resumed) == sid
    s = db.get_session(conn, sid)
    assert s["status"] == "completed" and s["exercises"][0]["name"] == "Landmine Press"
    db.set_exercise_active(conn, e, True)                       # restore
    assert e in {x["id"] for x in db.list_exercises(conn)}
    assert db.get_session(conn, sid)["exercises"][0]["sets"][0]["weight"] == 97.5


def test_library_explains_uses_and_archives_or_restores(db_path):
    with db.connect(db_path, user_id=USER) as conn:
        e = custom_exercise(conn)
        pause_with(conn, e)
        log(conn, day(1), e, [100])
    at = ok(app_test("views/exercise_library.py").run())
    at.segmented_control(key="lib_mode").set_value("Edit exercise").run()
    at.selectbox(key="lib_edit").set_value(e).run()
    assert any("Used by 1 recorded workout, 1 paused workout" in c.value for c in at.caption)
    assert not [b for b in at.button if b.key == "lib_delete"]
    at.toggle(key=f"edit-{e}-active").set_value(False).run()   # archive
    next(b for b in at.button if b.label == "Save changes").click().run()
    ok(at)
    with db.connect(db_path, user_id=USER) as conn:
        assert db.get_exercise(conn, e)["active"] == 0 and db.exercise_references(conn, e)["paused"] == 1
    at.selectbox(key="lib_edit").set_value(e).run()
    assert "Landmine Press (archived)" in at.selectbox(key="lib_edit").options
    at.toggle(key=f"edit-{e}-active").set_value(True).run()    # restore
    next(b for b in at.button if b.label == "Save changes").click().run()
    with db.connect(db_path, user_id=USER) as conn:
        assert db.get_exercise(conn, e)["active"] == 1


def test_library_deletes_only_unused_exercises(db_path):
    with db.connect(db_path, user_id=USER) as conn:
        e = custom_exercise(conn)
    at = ok(app_test("views/exercise_library.py").run())
    at.segmented_control(key="lib_mode").set_value("Edit exercise").run()
    at.selectbox(key="lib_edit").set_value(e).run()
    at.button(key="lib_delete").click().run()
    ok(at)
    with db.connect(db_path, user_id=USER) as conn:
        assert db.get_exercise(conn, e) is None


def test_open_unsaved_workout_blocks_deletion_in_library(db_path):
    with db.connect(db_path, user_id=USER) as conn:
        e = custom_exercise(conn)
        model = editor.new_model(conn, None, db.today_local())
        model["exercises"].append(editor.new_entry(conn, e, db.today_local(), None))
    at = app_test("views/exercise_library.py")
    at.session_state["wk"] = model  # in memory only, as during a workout
    ok(at.run())
    at.segmented_control(key="lib_mode").set_value("Edit exercise").run()
    at.selectbox(key="lib_edit").set_value(e).run()
    assert any("Used by 1 open workout" in c.value for c in at.caption)
    assert not [b for b in at.button if b.key == "lib_delete"]


def test_archived_exercise_hidden_from_workout_picker_but_kept_in_resumed_workout(db_path):
    with db.connect(db_path, user_id=USER) as conn:
        e = custom_exercise(conn)
        sid, _ = pause_with(conn, e, weight=95, reps=8)
        db.set_exercise_active(conn, e, False)
    at = app_test("app.py")
    at.run()
    at.switch_page("views/workout.py").run()
    at.button(key=f"resume-{sid}").click().run()
    ok(at)
    assert any("**Landmine Press**" in m.value for m in at.markdown)
    uid = next(str(t.key)[2:-2] for t in at.text_input if str(t.key).startswith("w-"))
    assert (at.text_input(key=f"w-{uid}-0").value, at.text_input(key=f"r-{uid}-0").value) == ("95", "8")
    assert "Landmine Press" not in at.selectbox(key="add_ex").options
    at.button(key="finish").click().run()
    ok(at)
    with db.connect(db_path, user_id=USER) as conn:
        assert [s["id"] for s in db.list_sessions(conn)] == [sid]

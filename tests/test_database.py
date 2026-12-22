import sqlite3
from datetime import timedelta

import pytest

from utils import database as db
from utils import editor

from helpers import D0, USER, day, ex_id, log, routine_id, start_routine

# The personal five-day split (installed by the personal_split_v1 migration) plus Cardio & Mobility.
EXPECTED_ROUTINES = {
    "Chest & Back (Machines)": [
        ("Iso-Lateral Chest Press", 4, 8, 12), ("Iso-Lateral Back Row", 4, 8, 12), ("Seated Cable Row", 3, 8, 12)],
    "Arms": [
        ("Cable T-Bar Curl", 4, 8, 12), ("Cable T-Bar Triceps Pushdown", 4, 10, 15), ("EZ-Bar Curl", 3, 8, 12)],
    "Shoulders": [
        ("Seated Dumbbell Shoulder Press", 4, 6, 10), ("EZ-Bar Upright Row", 3, 10, 12),
        ("Cable Face Pull", 4, 12, 20)],
    "Chest & Back (Dumbbells)": [
        ("Incline Dumbbell Press", 4, 6, 10), ("Dumbbell Pullover", 3, 10, 12), ("Single-Arm Dumbbell Row", 4, 8, 12)],
    "Legs": [
        ("Machine Hip Abduction", 3, 12, 15), ("Machine Hip Adduction", 3, 12, 15), ("Leg Press", 4, 8, 12),
        ("Machine Hip Thrust", 3, 8, 12), ("Standing Calf Raise", 3, 12, 20), ("Seated Hamstring Curl", 3, 10, 15),
        ("Leg Extension", 3, 10, 15)],
    "Cardio & Mobility": [
        ("Incline Treadmill Walk", 1, None, None), ("Hip Mobility", 1, None, None),
        ("Shoulder Mobility", 1, None, None), ("Thoracic Mobility", 1, None, None),
        ("Ankle Mobility", 1, None, None), ("General Flexibility", 1, None, None)],
}
CARDIO_MINUTES = [40, 5, 5, 5, 5, 10]


# --- initialization ----------------------------------------------------------

def test_init_twice_is_idempotent_and_preserves_data(db_path):
    with db.connect(db_path, user_id=USER) as conn:
        first = db.table_counts(conn)
        log(conn, day(0), ex_id(conn, "Leg Press"), [200])
        conn.execute("UPDATE routines SET name = 'Push A' WHERE sequence_order = 1 AND user_id = ?", (USER,))
        conn.commit()
    db.init_db(db_path)
    db.init_db(db_path)
    with db.connect(db_path, user_id=USER) as conn:
        after = db.table_counts(conn)
        assert after["exercises"] == first["exercises"]
        assert after["routines"] == first["routines"]  # renamed routine is not re-seeded
        assert after["workout_sessions"] == 1 and after["set_logs"] == 1


def test_seed_library(conn):
    exercises = db.list_exercises(conn)
    assert 60 <= len(exercises) <= 90
    assert all(e["primary_muscles"] for e in exercises)
    equipment = {e["equipment"] for e in exercises}
    assert {"barbell", "dumbbell", "machine", "cable", "bodyweight"} <= equipment
    names = {e["name"] for e in exercises}
    for required in ["Barbell Bench Press", "Incline Barbell Press", "Barbell Row", "T-Bar Row", "Pull-Up",
                     "Lat Pulldown", "Dumbbell Pullover", "Military Press", "Incline Dumbbell Curl", "Reverse Curl",
                     "Hack Squat", "Bulgarian Split Squat", "Lying Leg Curl", "Barbell Hip Thrust",
                     "Seated Calf Raise", "Plank", "Stationary Bike", "Elliptical"]:
        assert required in names
    muscles = {m["name"] for m in db.list_muscle_groups(conn)}
    assert len(muscles) == 21 and {"Hip Abductors", "Hip Adductors"} <= muscles


def test_seed_routines_exact(conn):
    routines = db.list_routines(conn)
    assert [r["name"] for r in routines] == list(EXPECTED_ROUTINES)
    assert [r["sequence_order"] for r in routines] == [1, 2, 3, 4, 5, None]  # cardio is outside the split
    assert [r["max_exercises"] for r in routines] == [4, 4, 4, 4, 7, 4]
    for r in routines:
        items = db.get_routine_exercises(conn, r["id"])
        got = [(i["name"], i["target_sets"], i["min_reps"], i["max_reps"]) for i in items]
        assert got == EXPECTED_ROUTINES[r["name"]]
        lowered = " ".join(i["name"].lower() for i in items)
    cardio = db.get_routine_exercises(conn, routine_id(conn, "Cardio & Mobility"))
    assert [i["target_minutes"] for i in cardio] == CARDIO_MINUTES


def test_foreign_keys_enabled(conn):
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO session_exercises(session_id, exercise_id, exercise_order, target_sets) "
                     "VALUES (9999, 1, 1, 3)")


def test_constraints_reject_bad_values(conn):
    sid = db.create_session(conn, day(0))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE workout_sessions SET workout_date = '2026-13-45' WHERE id = ?", (sid,))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE workout_sessions SET status = 'completed' WHERE id = ?", (sid,))  # needs completed_at
    conn.rollback()


# --- sessions ----------------------------------------------------------------

@pytest.mark.parametrize("name", list(EXPECTED_ROUTINES))
def test_every_template_creates_snapshot(conn, name):
    rid = routine_id(conn, name)
    expected = EXPECTED_ROUTINES[name]
    lifts = sum(1 for e in expected if e[2] is not None)
    assert lifts <= db.routine_limit(conn, rid)  # every routine of the split fits its own limit (Legs: 7)
    sid = db.create_session(conn, D0, rid)
    s = db.get_session(conn, sid)
    assert s["status"] == "draft" and s["routine_name"] == name
    assert [(e["name"], e["target_sets"], e["min_reps"], e["max_reps"]) for e in s["exercises"]] == expected
    model = editor.build_model(conn, sid)
    for e in model["exercises"]:
        if e["tracking_type"] == "duration":
            assert e["rows"] == [] and e["activity"]["minutes"] > 0
        else:
            assert len(e["rows"]) == e["target_sets"]


@pytest.mark.previous_templates
def test_template_changes_do_not_alter_history(conn):
    rid = routine_id(conn, "Legs & Core")
    sid = start_routine(conn, D0, "Legs & Core")
    db.replace_routine_exercises(conn, rid, [{"exercise_id": ex_id(conn, "Hack Squat"), "target_sets": 5}])
    assert len(db.get_session(conn, sid)["exercises"]) == 4
    assert [i["name"] for i in db.get_routine_exercises(conn, rid)] == ["Hack Squat"]


def test_future_date_rejected_past_allowed(conn):
    with pytest.raises(ValueError):
        db.create_session(conn, db.today_local() + timedelta(days=1))
    assert db.create_session(conn, db.today_local() - timedelta(days=400))


def test_multiple_sessions_per_date(conn):
    e = ex_id(conn, "Leg Press")
    log(conn, D0, e, [100])
    log(conn, D0, e, [110])
    assert len(db.list_sessions(conn, start=D0, end=D0)) == 2


def test_custom_workout(conn):
    sid = db.create_session(conn, D0, None)
    s = db.get_session(conn, sid)
    assert s["routine_id"] is None and s["routine_name"] == "Custom workout" and s["exercises"] == []
    model = editor.build_model(conn, sid)
    model["exercises"].append(editor.new_entry(conn, ex_id(conn, "Barbell Row"), model["date"], sid))
    model["exercises"][0]["rows"][0].update(weight=135, reps=8)
    editor.finish(conn, model)
    assert db.get_session(conn, sid)["exercises"][0]["sets"] == [
        {"set_number": 1, "weight": 135.0, "reps": 8, "rir": None, "plate_config": None}]


@pytest.mark.previous_templates
def test_draft_resume_round_trip(conn):
    sid = start_routine(conn, D0, "Chest & Back (Free Weights)")
    model = editor.build_model(conn, sid)
    first = model["exercises"][0]
    first["rows"][0].update(weight=50, reps=10, rir=2)
    first["rows"][1].update(weight=50, reps=9)
    model["exercises"][1]["skipped"] = True
    model["notes"] = "felt good"
    first["rows"][2].update(weight=55)  # entered but not performed yet: kept as is
    editor.pause(conn, model)
    s = db.get_session(conn, sid)
    assert s["status"] == "draft" and s["exercises"] == []  # no set records: nothing reaches history

    resumed = editor.build_model(conn, sid)
    rows = resumed["exercises"][0]["rows"]
    assert len(rows) == 4
    assert rows[0] == {"weight": 50, "reps": 10, "rir": 2, "plates": None}
    assert rows[1]["reps"] == 9
    assert rows[2] == {"weight": 55, "reps": None, "rir": None, "plates": None}
    assert [e["name"] for e in resumed["exercises"]] == [e["name"] for e in model["exercises"]]
    assert resumed["exercises"][1]["skipped"] is True
    assert resumed["notes"] == "felt good"
    assert [d["id"] for d in db.list_sessions(conn, status="draft")] == [sid]


@pytest.mark.previous_templates
def test_saves_are_idempotent(conn):
    sid = start_routine(conn, D0, "Legs & Core")
    model = editor.build_model(conn, sid)
    model["exercises"][0]["rows"][0].update(weight=135, reps=8)
    for _ in range(3):
        assert editor.pause(conn, model) == sid
    assert db.table_counts(conn)["workout_sessions"] == 1 and db.table_counts(conn)["set_logs"] == 0
    for _ in range(2):  # finishing twice (e.g. a repeated tap) updates the same record
        assert editor.finish(conn, model) == sid
    counts = db.table_counts(conn)
    assert (counts["workout_sessions"], counts["set_logs"]) == (1, 1)
    # Only the performed exercise is recorded; the three untouched ones are not.
    assert conn.execute("SELECT COUNT(*) FROM session_exercises WHERE session_id = ?", (sid,)).fetchone()[0] == 1


@pytest.mark.previous_templates
def test_finishing_a_draft_with_nothing_logged_deletes_it(conn):
    sid = start_routine(conn, D0, "Legs & Core")
    model = editor.build_model(conn, sid)
    model["exercises"][0]["rows"][0].update(weight=135, reps=None)  # weight alone is not a set
    assert editor.finish(conn, model) is None
    assert db.get_session(conn, sid) is None and db.table_counts(conn)["workout_sessions"] == 0


@pytest.mark.previous_templates
def test_finishing_a_draft_with_a_set_completes_it(conn):
    sid = start_routine(conn, D0, "Legs & Core")
    model = editor.build_model(conn, sid)
    model["exercises"][0]["rows"][0].update(weight=135, reps=8)
    assert editor.finish(conn, model) == sid
    s = db.get_session(conn, sid)
    assert s["status"] == "completed" and s["completed_at"]


def test_activity_logging(conn):
    sid = start_routine(conn, D0, "Cardio & Mobility")
    model = editor.build_model(conn, sid)
    assert editor.logged_count(model) == 0  # nothing marked done yet
    model["exercises"][0]["activity"].update(done=True, minutes=42, hr=128)
    model["exercises"][1]["activity"]["done"] = True
    assert editor.finish(conn, model) == sid
    s = db.get_session(conn, sid)
    assert s["exercises"][0]["activity"] == {"duration_minutes": 42.0, "average_heart_rate": 128, "notes": ""}
    assert s["exercises"][1]["activity"]["duration_minutes"] == 5
    assert len(s["exercises"]) == 2  # the activity not done is not recorded


@pytest.mark.previous_templates
def test_editor_add_remove_substitute_reorder(conn):
    sid = start_routine(conn, D0, "Legs & Core")
    model = editor.build_model(conn, sid)
    squat_uid = model["exercises"][0]["uid"]
    alts = [a["name"] for a in db.alternative_exercises(conn, ex_id(conn, "Barbell Squat"))]
    assert "Hack Squat" in alts
    editor.substitute(conn, model, squat_uid, ex_id(conn, "Hack Squat"))
    assert model["exercises"][0]["name"] == "Hack Squat" and model["exercises"][0]["target_sets"] == 4
    editor.move(model, model["exercises"][0]["uid"], 1)
    assert model["exercises"][1]["name"] == "Hack Squat"
    editor.remove(model, model["exercises"][0]["uid"])
    assert len(model["exercises"]) == 3
    model["exercises"][0]["rows"][0].update(weight=225, reps=8)
    editor.pause(conn, model)
    assert [e["name"] for e in editor.build_model(conn, sid)["exercises"]][0] == "Hack Squat"


@pytest.mark.previous_templates
def test_editor_prefills_recommendation(conn):
    e = ex_id(conn, "Incline Dumbbell Press")
    log(conn, day(0), e, [50])
    sid = start_routine(conn, day(7), "Chest & Back (Free Weights)")
    model = editor.build_model(conn, sid)
    assert [r["weight"] for r in model["exercises"][0]["rows"]] == [55, 55, 55, 55]
    assert model["exercises"][1]["rows"][0]["weight"] is None  # baseline: user enters it


# --- rotation ----------------------------------------------------------------

def _complete_routine(conn, name, when):
    sid = start_routine(conn, when, name)
    model = editor.build_model(conn, sid)
    ex = model["exercises"][0]
    if ex["tracking_type"] == "duration":
        ex["activity"]["done"] = True
    else:
        ex["rows"][0].update(weight=ex["rows"][0]["weight"] or 50, reps=10)
    editor.finish(conn, model)
    return sid


@pytest.mark.previous_templates
def test_rotation(conn):
    names = [r["name"] for r in db.list_routines(conn)]  # the previous release's rotation order
    assert db.next_routine(conn)["name"] == names[0]
    _complete_routine(conn, names[0], day(0))
    assert db.next_routine(conn)["name"] == names[1]
    log(conn, day(1), ex_id(conn, "Leg Press"), [100])  # custom does not advance
    assert db.next_routine(conn)["name"] == names[1]
    start_routine(conn, day(2), names[1])  # drafts do not advance
    assert db.next_routine(conn)["name"] == names[1]
    _complete_routine(conn, names[5], day(3))
    assert db.next_routine(conn)["name"] == names[0]  # wraps around
    _complete_routine(conn, names[2], day(2))  # backdated: latest by date is still routine 6
    assert db.next_routine(conn)["name"] == names[0]
    _complete_routine(conn, names[3], day(3))  # same date, higher id wins
    assert db.next_routine(conn)["name"] == names[4]


@pytest.mark.previous_templates
def test_rotation_skips_archived(conn):
    names = [r["name"] for r in db.list_routines(conn)]  # the previous release's rotation order
    r2 = db.get_routine(conn, routine_id(conn, names[1]))
    db.update_routine(conn, r2["id"], r2["name"], r2["sequence_order"], False)
    _complete_routine(conn, names[0], day(0))
    assert db.next_routine(conn)["name"] == names[2]


# --- history -----------------------------------------------------------------

@pytest.mark.previous_templates
def test_history_filters(conn):
    legs = routine_id(conn, "Legs & Core")
    _complete_routine(conn, "Legs & Core", day(0))
    log(conn, day(5), ex_id(conn, "Barbell Row"), [135])
    _complete_routine(conn, "Chest & Back (Free Weights)", day(10))
    assert len(db.list_sessions(conn)) == 3
    assert len(db.list_sessions(conn, start=day(1), end=day(9))) == 1
    assert [s["routine_id"] for s in db.list_sessions(conn, routine_id=legs)] == [legs]
    assert len(db.list_sessions(conn, custom_only=True)) == 1
    assert len(db.list_sessions(conn, exercise_id=ex_id(conn, "Barbell Row"))) == 1
    assert len(db.list_sessions(conn, exercise_id=ex_id(conn, "Barbell Squat"))) == 1


def test_history_edit_and_delete_cascade_only_session(conn):
    e = ex_id(conn, "Leg Press")
    keep = log(conn, day(0), e, [100, 100])
    gone = log(conn, day(1), e, [110, 110, 110])
    model = editor.build_model(conn, keep)
    model["date"] = day(2).isoformat()
    model["exercises"][0]["rows"][1]["reps"] = 12
    editor.finish(conn, model)
    s = db.get_session(conn, keep)
    assert s["status"] == "completed" and s["workout_date"] == day(2).isoformat()
    assert s["exercises"][0]["sets"][1]["reps"] == 12

    counts = db.table_counts(conn)
    db.delete_session(conn, gone)
    after = db.table_counts(conn)
    assert after["set_logs"] == counts["set_logs"] - 3
    assert after["exercises"] == counts["exercises"] and after["routines"] == counts["routines"]
    assert db.get_session(conn, gone) is None
    assert conn.execute("SELECT COUNT(*) FROM session_exercises WHERE session_id = ?", (gone,)).fetchone()[0] == 0


def test_editing_completed_session_cannot_empty_it(conn):
    sid = log(conn, day(0), ex_id(conn, "Leg Press"), [100])
    model = editor.build_model(conn, sid)
    model["exercises"][0]["rows"][0]["reps"] = None
    with pytest.raises(ValueError):
        editor.finish(conn, model)
    with pytest.raises(ValueError):
        editor.pause(conn, model)  # a completed workout is never turned back into a draft
    assert db.get_session(conn, sid)["exercises"][0]["sets"]


# --- exercise library --------------------------------------------------------

def test_exercise_filters(conn):
    chest = db.list_exercises(conn, region="Chest")
    assert chest and all("Chest" in e["primary_muscles"] for e in chest)
    triceps_id = next(m["id"] for m in db.list_muscle_groups(conn) if m["name"] == "Triceps")
    tri = {e["name"] for e in db.list_exercises(conn, muscle_id=triceps_id)}
    assert {"Cable Triceps Pushdown", "Flat Dumbbell Press"} <= tri  # primary and secondary
    assert all(e["equipment"] == "cable" for e in db.list_exercises(conn, equipment="cable"))
    assert {e["name"] for e in db.list_exercises(conn, search="skull")} == {"EZ-Bar Skull Crusher"}


def test_exercise_create_edit_archive_delete(conn):
    muscles = {m["name"]: m["id"] for m in db.list_muscle_groups(conn)}
    fields = dict(name="Landmine Press", equipment="barbell", exercise_type="compound", tracking_type="weight_reps",
                  weight_increment=2.5, default_sets=3, min_reps=8, max_reps=12, default_minutes=None,
                  weight_multiplier=1, is_unilateral=True, notes="")
    new = db.create_exercise(conn, fields, [muscles["Front Delts"]], [muscles["Triceps"]])
    ex = db.get_exercise(conn, new)
    assert ex["weight_increment"] == 2.5 and ex["is_unilateral"] == 1
    db.update_exercise(conn, new, {**fields, "weight_increment": 5}, [muscles["Chest"]], [])
    assert db.get_exercise(conn, new)["primary_ids"] == [muscles["Chest"]]
    with pytest.raises(ValueError):
        db.create_exercise(conn, {**fields, "name": "X"}, [], [])
    with pytest.raises(sqlite3.IntegrityError):
        db.create_exercise(conn, {**fields, "name": "landmine press"}, [muscles["Chest"]])

    used = ex_id(conn, "Leg Press")
    with pytest.raises(ValueError):
        db.delete_exercise(conn, used)
    db.set_exercise_active(conn, used, False)
    assert "Leg Press" not in {e["name"] for e in db.list_exercises(conn)}
    assert "Leg Press" in {e["name"] for e in db.list_exercises(conn, include_archived=True)}
    db.delete_exercise(conn, new)
    assert db.get_exercise(conn, new) is None


def test_archived_exercise_history_preserved(conn):
    e = ex_id(conn, "Barbell Row")
    sid = log(conn, day(0), e, [135])
    db.set_exercise_active(conn, e, False)
    assert db.get_session(conn, sid)["exercises"][0]["name"] == "Barbell Row"


@pytest.mark.previous_templates
def test_routine_crud(conn):
    rid = db.create_routine(conn, "Arms Day", None)
    db.replace_routine_exercises(conn, rid, [
        {"exercise_id": ex_id(conn, "EZ-Bar Curl"), "target_sets": 3, "min_reps": 8, "max_reps": 12},
        {"exercise_id": ex_id(conn, "Plank"), "target_sets": 1, "target_minutes": 3},
    ])
    items = db.get_routine_exercises(conn, rid)
    assert [i["exercise_order"] for i in items] == [1, 2] and items[1]["target_minutes"] == 3
    assert db.next_routine(conn)["name"] == "Chest & Back (Free Weights)"  # not in rotation
    db.update_routine(conn, rid, "Arms Day", None, False)
    assert "Arms Day" not in {r["name"] for r in db.list_routines(conn)}


def test_bodyweight_upsert(conn):
    db.log_bodyweight(conn, D0, 180)
    db.log_bodyweight(conn, D0, 181.5)
    rows = db.list_bodyweight(conn)
    assert len(rows) == 1 and rows[0]["weight"] == 181.5
    with pytest.raises(ValueError):
        db.log_bodyweight(conn, db.today_local() + timedelta(days=1), 180)

"""The personal five-day split (personal_split_v1): routines, exercise reuse, equipment configuration,
per-routine exercise limits, and the upgrade of an existing database."""
import json
import re
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from utils import database as db, editor
from utils.progression import recommend

from conftest import FIXTURES, use_previous_release
from helpers import USER, app_test, claim, day, ex_id, log, routine_id, single_user_data

ROOT = Path(__file__).resolve().parent.parent
SPLIT = ["Chest & Back (Machines)", "Arms", "Shoulders", "Chest & Back (Dumbbells)", "Legs"]


def exercise(conn, name: str) -> dict:
    return db.get_exercise(conn, ex_id(conn, name))


def rule(e: dict) -> tuple:
    """(loading, rule, increment, interval) as the Progress page would describe it."""
    r = db.progression_rule(e)
    interval = {"sessions": e["progression_sessions"], "time": e["progression_days"], "manual": None}[r]
    return e["loading_type"], r, e["weight_increment"], interval


# --- catalog and configuration ----------------------------------------------------------------------------------

def test_equipment_configuration(conn):
    expected = {
        "Iso-Lateral Chest Press": ("plate_loaded", "manual", 10, None),
        "Iso-Lateral Back Row": ("plate_loaded", "manual", 10, None),
        "Seated Cable Row": ("standard", "sessions", 15, 3),
        "Cable T-Bar Curl": ("standard", "sessions", 7.5, 3),
        "Cable T-Bar Triceps Pushdown": ("standard", "sessions", 7.5, 3),
        "Cable Face Pull": ("standard", "sessions", 7.5, 3),
        "EZ-Bar Curl": ("standard", "time", 10, 14),
        "EZ-Bar Upright Row": ("standard", "time", 10, 14),
        "Seated Dumbbell Shoulder Press": ("standard", "time", 5, 7),
        "Incline Dumbbell Press": ("standard", "time", 5, 7),
        "Dumbbell Pullover": ("standard", "time", 5, 7),
        "Single-Arm Dumbbell Row": ("standard", "time", 5, 7),
        "Leg Press": ("plate_loaded", "manual", 10, None),
        "Machine Hip Thrust": ("plate_loaded", "manual", 10, None),
        "Standing Calf Raise": ("plate_loaded", "manual", 5, None),
    }
    assert {n: rule(exercise(conn, n)) for n in expected} == expected
    assert {exercise(conn, n)["equipment"] for n in ("Seated Cable Row", "Cable T-Bar Curl")} == {"cable"}
    assert exercise(conn, "EZ-Bar Upright Row")["equipment"] == "barbell"  # fixed-weight EZ bar
    assert exercise(conn, "Iso-Lateral Chest Press")["plate_layout"] == "independent"
    pullover, row = exercise(conn, "Dumbbell Pullover"), exercise(conn, "Single-Arm Dumbbell Row")
    assert pullover["weight_multiplier"] == 1                       # one dumbbell, its weight logged
    assert (row["is_unilateral"], row["weight_multiplier"]) == (1, 2)  # per dumbbell, reps per arm
    assert set(db.get_plate_denominations(conn)) >= {5, 10, 25, 35, 45}


def test_unconfirmed_machines_keep_their_configuration(conn):
    """Hip abductor/adductor, leg curl and leg extension: increments not confirmed, so they keep the machine
    defaults (the adductor copies the abductor's) and stay editable in the Exercise Library."""
    abd, add = exercise(conn, "Machine Hip Abduction"), exercise(conn, "Machine Hip Adduction")
    assert rule(add) == rule(abd) == ("standard", "sessions", 7.5, 3)
    for n in ("Seated Hamstring Curl", "Leg Extension"):
        assert rule(exercise(conn, n)) == ("standard", "sessions", 7.5, 3)


def test_muscles(conn):
    def muscles(name):
        rows = conn.execute("""SELECT m.name, x.involvement FROM exercise_muscles x JOIN muscle_groups m
                               ON m.id = x.muscle_id WHERE x.exercise_id = ?""", (ex_id(conn, name),)).fetchall()
        return {r["involvement"]: sorted(x["name"] for x in rows if x["involvement"] == r["involvement"])
                for r in rows}
    assert muscles("Machine Hip Abduction") == {"primary": ["Hip Abductors"], "secondary": ["Glutes"]}
    assert muscles("Machine Hip Adduction")["primary"] == ["Hip Adductors"]
    assert muscles("Seated Hamstring Curl")["primary"] == ["Hamstrings"]
    assert muscles("Leg Extension")["primary"] == ["Quads"]


def test_no_duplicate_exercises(conn):
    dupes = conn.execute("SELECT name FROM exercises GROUP BY name COLLATE NOCASE HAVING COUNT(*) > 1").fetchall()
    assert dupes == []
    names = {e["name"] for e in db.list_exercises(conn, include_archived=True)}
    # Equivalent movements are reused, not added again under the requested wording.
    assert not names & {"Close-Grip Seated Row", "Dumbbell Pullovers", "Hip Abductor Machine", "Hip Adductor Machine",
                        "Machine Calf Raises", "Machine Leg Curls", "Machine Leg Extensions", "Machine Hip Thrusts",
                        "EZ-Bar Curls", "Cable Face Pulls", "Incline Dumbbell Bench Press"}
    assert len(names) == 79 + 1 + 6  # original catalog + machine hip thrust + the six new exercises
    seed = json.loads((FIXTURES / "seed_v2.json").read_text())
    assert {e["name"] for e in seed["exercises"]} - names == {"Close-Grip Seated Row"}  # renamed, same record


# --- exercise limits --------------------------------------------------------------------------------------------

def test_legs_allows_seven_and_the_rest_four(conn):
    legs = routine_id(conn, "Legs")
    model = editor.new_model(conn, legs, day(0))
    assert (len(model["exercises"]), editor.limit(model), editor.can_add(model)) == (7, 7, False)
    for e in model["exercises"]:
        e["rows"][0].update(weight=e["rows"][0]["weight"] or 50, reps=10)
    sid = editor.finish(conn, model)
    assert len(db.get_session(conn, sid)["exercises"]) == 7

    arms = routine_id(conn, "Arms")
    model = editor.new_model(conn, arms, day(1))
    assert (editor.limit(model), editor.can_add(model)) == (4, True)
    model["exercises"].append(editor.new_entry(conn, ex_id(conn, "Cable Curl"), day(1), None))
    assert not editor.can_add(model)
    model["exercises"].append(editor.new_entry(conn, ex_id(conn, "Barbell Curl"), day(1), None))
    for e in model["exercises"]:
        e["rows"][0].update(weight=50, reps=10)
    with pytest.raises(ValueError, match="at most 4"):
        editor.finish(conn, model)
    # Partial workouts are fine: one exercise of seven.
    model = editor.new_model(conn, legs, day(2))
    model["exercises"][2]["rows"][0].update(weight=200, reps=10)
    assert editor.finish(conn, model)


def test_limits_are_configurable(conn):
    arms = routine_id(conn, "Arms")
    items = [{"exercise_id": i["exercise_id"], "target_sets": i["target_sets"], "min_reps": i["min_reps"],
              "max_reps": i["max_reps"]} for i in db.get_routine_exercises(conn, arms)]
    extra = [{"exercise_id": ex_id(conn, n), "target_sets": 3, "min_reps": 8, "max_reps": 12}
             for n in ("Cable Curl", "Barbell Curl")]
    with pytest.raises(ValueError, match="at most 4"):
        db.save_routine(conn, arms, "Arms", items + extra)
    db.save_routine(conn, arms, "Arms", items + extra, max_exercises=5)
    assert db.routine_limit(conn, arms) == 5
    db.save_routine(conn, arms, "Arms", items)                     # limit kept when not given
    assert db.routine_limit(conn, arms) == 5
    for bad in (0, 21):
        with pytest.raises(ValueError, match="between 1 and 20"):
            db.save_routine(conn, arms, "Arms", items, max_exercises=bad)
    copy = db.duplicate_routine(conn, routine_id(conn, "Legs"))
    assert db.routine_limit(conn, copy) == 7
    assert db.routine_limit(conn, None) == db.MAX_EXERCISES == 4   # custom workouts


def test_routine_editor_limit_field(db_path):
    with db.connect(db_path, user_id=USER) as conn:
        arms = routine_id(conn, "Arms")
    at = app_test("views/routines.py")
    at.run()
    at.button(key=f"edit-{arms}").click().run()
    assert at.text_input(key="rt_max").value == "4"
    assert any(c.value.startswith("3 of 4 exercises") for c in at.caption)
    at.text_input(key="rt_max").input("x").run()
    assert next(b for b in at.button if b.label == "Save routine").disabled
    at.text_input(key="rt_max").input("3").run()                   # now at the limit: no more adding
    assert not [b for b in at.button if b.label == "Add exercise"]
    at.text_input(key="rt_max").input("6").run()
    assert [b for b in at.button if b.label == "Add exercise"]
    next(b for b in at.button if b.label == "Save routine").click().run()
    assert not at.exception
    with db.connect(db_path, user_id=USER) as conn:
        assert db.routine_limit(conn, arms) == 6


def test_legs_editing_and_swapping_still_work(db_path):
    with db.connect(db_path, user_id=USER) as conn:
        legs, lying = routine_id(conn, "Legs"), ex_id(conn, "Lying Leg Curl")
    at = app_test("views/routines.py")
    at.run()
    at.button(key=f"edit-{legs}").click().run()
    assert at.text_input(key="rt_max").value == "7" and any(c.value.startswith("7 of 7") for c in at.caption)
    uids = [str(t.key)[3:] for t in at.text_input if str(t.key).startswith("rs-")]
    at.button(key=f"swap-{uids[5]}").click().run()                 # Seated Hamstring Curl -> Lying Leg Curl
    at.selectbox(key="rt_choice").set_value(lying).run()
    at.button(key=f"dn-{uids[0]}").click().run()                   # reorder
    next(b for b in at.button if b.label == "Save routine").click().run()
    assert not at.exception
    with db.connect(db_path, user_id=USER) as conn:
        names = [i["name"] for i in db.get_routine_exercises(conn, legs)]
    assert names == ["Machine Hip Adduction", "Machine Hip Abduction", "Leg Press", "Machine Hip Thrust",
                     "Standing Calf Raise", "Lying Leg Curl", "Leg Extension"]


def test_workout_from_legs_logs_in_memory_and_shows_no_plate_tools(db_path, monkeypatch):
    with db.connect(db_path, user_id=USER) as conn:
        legs = routine_id(conn, "Legs")
    seen = []
    real = db.open_connection

    def tracing(path=None, user_id=None):
        c = real(path, user_id)
        c.set_trace_callback(lambda sql: seen.append(sql) if re.match(r"\s*(INSERT|UPDATE|DELETE)", sql, re.I)
                             and not re.search(r"auth_sessions|login_attempts", sql) else None)
        return c
    monkeypatch.setattr(db, "open_connection", tracing)
    at = app_test("views/workout.py")
    at.run()
    at.selectbox(key="start_routine").set_value(legs).run()
    assert not [m for m in at.multiselect]                         # 7 of 7: nothing to trim
    next(b for b in at.button if b.label == "Start workout").click().run()
    assert not at.exception and at.title[0].value == "Legs"
    weights = [t for t in at.text_input if str(t.key).startswith("w-")]
    assert len(weights) == 3 + 3 + 4 + 3 + 3 + 3 + 3
    weights[6].input("180").run()                                  # leg press, typed directly
    [t for t in at.text_input if str(t.key).startswith("r-")][6].input("10").run()
    keys = [str(w.key) for w in at.button] + [str(w.key) for w in at.text_input]
    assert not any(k.startswith(("pl-", "q-")) for k in keys)       # no plate calculator
    assert seen == []                                              # deferred writes are unchanged
    at.button(key="finish").click().run()
    with db.connect(db_path, user_id=USER) as conn:
        assert [(s["routine_name"], s["set_count"]) for s in db.list_sessions(conn)] == [("Legs", 1)]


# --- progression --------------------------------------------------------------------------------------------------

def test_seated_cable_row_steps_15_every_three_sessions(conn):
    e = ex_id(conn, "Seated Cable Row")
    for n in (0, 2):
        log(conn, day(n), e, [100])
    assert recommend(conn, e, day(3)).status == "hold"
    log(conn, day(4), e, [100])
    rec = recommend(conn, e, day(5))
    assert (rec.status, rec.recommended_load) == ("increase", 115)


def test_cable_t_bar_steps_7_5(conn):
    e = ex_id(conn, "Cable T-Bar Curl")
    for n in (0, 2, 4):
        log(conn, day(n), e, [40])
    assert recommend(conn, e, day(5)).recommended_load == 47.5


def test_ez_bar_10_every_14_days_without_accumulating(conn):
    e = ex_id(conn, "EZ-Bar Upright Row")
    log(conn, day(0), e, [60])
    assert recommend(conn, e, day(13)).status == "hold"
    assert recommend(conn, e, day(14)).recommended_load == 70
    assert recommend(conn, e, day(60)).recommended_load == 70     # missed increases never pile up
    log(conn, day(15), e, [65])                                    # overridden by hand: counted from here
    rec = recommend(conn, e, day(20))
    assert (rec.status, rec.current_load) == ("hold", 65)


def test_dumbbells_5_every_7_days(conn):
    e = ex_id(conn, "Single-Arm Dumbbell Row")
    log(conn, day(0), e, [50])
    assert recommend(conn, e, day(7)).recommended_load == 55


def test_plate_loaded_machines_stay_manual(conn):
    for n in ("Iso-Lateral Chest Press", "Iso-Lateral Back Row", "Leg Press", "Machine Hip Thrust",
              "Standing Calf Raise"):
        e = ex_id(conn, n)
        log(conn, day(0), e, [180])
        rec = recommend(conn, e, day(60))
        assert (rec.status, rec.recommended_load) == ("manual", 180), n


# --- upgrading an existing database -------------------------------------------------------------------------------

def make_previous_release_db(path: Path, monkeypatch) -> dict:
    """A database on the release before the split, with history, a paused workout, a custom routine and an
    edited old default."""
    with monkeypatch.context() as m:
        use_previous_release(m)
        db.init_db(path)
        with single_user_data(path) as conn:
            conn.execute("UPDATE routines SET user_id = ? WHERE user_id IS NULL", (conn.user_id,))
            conn.commit()
            old = _write_previous_release_data(conn)
    with db.connect(path) as conn:
        old["before"] = {t: rows_without_owner(conn, t)
                         for t in ("workout_sessions", "session_exercises", "set_logs", "exercises")}
    return old


def rows_without_owner(conn, table: str) -> list[tuple]:
    """Rows as tuples, leaving out user_id (filled in by the accounts migration)."""
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})") if r[1] != "user_id"]
    return [tuple(r) for r in conn.execute(f"SELECT {', '.join(cols)} FROM {table} ORDER BY id")]


def _write_previous_release_data(conn) -> dict:
    if True:
        leg_press, seated_row = ex_id(conn, "Leg Press"), ex_id(conn, "Close-Grip Seated Row")
        machines = routine_id(conn, "Chest & Back (Machines)")
        item = next(i["id"] for i in db.get_routine_exercises(conn, machines) if i["exercise_id"] == seated_row)
        sid = db.create_session(conn, day(0), machines, item_ids=[item])
        db.save_session(conn, sid, day(0), "", [{"exercise_id": seated_row, "target_sets": 2,
                                                 "sets": [{"weight": 100, "reps": 10}] * 2}], complete=True)
        log(conn, day(2), leg_press, [270])
        model = editor.new_model(conn, routine_id(conn, "Legs & Core"), day(3), [
            i["id"] for i in db.get_routine_exercises(conn, routine_id(conn, "Legs & Core"))][:3])
        model["exercises"][2]["rows"][0].update(weight=275, reps=9)
        paused = editor.pause(conn, model)
        mine = db.save_routine(conn, None, "My Pull Day", [{"exercise_id": seated_row, "target_sets": 5}])
        legs_core = routine_id(conn, "Legs & Core")
        db.save_routine(conn, legs_core, "Legs & Core", [{"exercise_id": leg_press, "target_sets": 6}])
    return {"paused": paused, "mine": mine, "legs_core": legs_core, "seated_row": seated_row}


def test_upgrade_existing_database(tmp_path, monkeypatch):
    path = tmp_path / "w.db"
    old = make_previous_release_db(path, monkeypatch)
    db.init_db(path)
    backups = list((tmp_path / "backups").glob("pre-migration-*.db"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as b:  # the backup is the database exactly as it was
        assert b.execute("SELECT COUNT(*) FROM routines WHERE name = 'Legs'").fetchone()[0] == 0
    with db.connect(path, user_id=claim(path)) as conn:
        active = [(r["name"], r["sequence_order"], r["max_exercises"]) for r in db.list_routines(conn)]
        assert active == [("Chest & Back (Machines)", 1, 4), ("Arms", 2, 4), ("Shoulders", 3, 4),
                          ("Chest & Back (Dumbbells)", 4, 4), ("Legs", 5, 7), ("Cardio & Mobility", None, 4),
                          ("My Pull Day", None, 4)]
        retired = {r["name"]: r for r in db.list_routines(conn, include_archived=True) if not r["active"]}
        assert set(retired) == {f"{n} (previous default)" for n in db.PREVIOUS_DEFAULT_ROUTINES}
        # Your edits to an old default are kept with it.
        assert [(i["name"], i["target_sets"]) for i in db.get_routine_exercises(conn, old["legs_core"])] == [
            ("Leg Press", 6)]
        assert [i["target_sets"] for i in db.get_routine_exercises(conn, old["mine"])] == [5]
        # History row for row (sessions keep their routine link and name snapshot); exercise IDs unchanged.
        for table in ("workout_sessions", "session_exercises", "set_logs"):
            assert rows_without_owner(conn, table) == old["before"][table], table
        assert {r[0] for r in conn.execute("SELECT DISTINCT user_id FROM workout_sessions")} == {conn.user_id}
        assert exercise(conn, "Seated Cable Row")["id"] == old["seated_row"]  # renamed in place
        assert db.list_sessions(conn)[-1]["routine_name"] == "Chest & Back (Machines)"
        # The paused workout resumes with what was entered.
        model = editor.build_model(conn, old["paused"])
        assert model["exercises"][2]["rows"][0]["weight"] == 275 and model["exercises"][2]["rows"][0]["reps"] == 9
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_relaunch_never_resets_your_routines(tmp_path, monkeypatch):
    path = tmp_path / "w.db"
    make_previous_release_db(path, monkeypatch)
    db.init_db(path)
    with db.connect(path, user_id=claim(path)) as conn:
        legs = routine_id(conn, "Legs")
        db.save_routine(conn, legs, "Leg Day", [{"exercise_id": ex_id(conn, "Leg Press"), "target_sets": 5}],
                        max_exercises=6)
        db.delete_routine(conn, routine_id(conn, "Arms"))
        conn.execute("UPDATE exercises SET weight_increment = 12.5 WHERE name = 'Seated Cable Row'")
        conn.commit()
        before = {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY id")]
                  for t in ("routines", "routine_exercises", "exercises")}
    for _ in range(2):
        db.init_db(path)
    with db.connect(path, user_id=claim(path)) as conn:
        for table, rows in before.items():
            assert [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY id")] == rows, table
    assert len(list((tmp_path / "backups").glob("pre-migration-*.db"))) == 1


def test_your_routine_with_a_split_name_is_kept(tmp_path, monkeypatch):
    path = tmp_path / "w.db"
    with monkeypatch.context() as m:
        use_previous_release(m)
        db.init_db(path)
        with single_user_data(path) as conn:
            mine = db.save_routine(conn, None, "Arms", [{"exercise_id": ex_id(conn, "Barbell Curl"),
                                                        "target_sets": 5}])
    db.init_db(path)
    with db.connect(path, user_id=claim(path)) as conn:
        assert [i["name"] for i in db.get_routine_exercises(conn, mine)] == ["Barbell Curl"]
        assert db.get_routine(conn, mine)["name"] == "Arms"
        new = routine_id(conn, "Arms 2")
        assert [i["name"] for i in db.get_routine_exercises(conn, new)][0] == "Cable T-Bar Curl"


def test_upgrade_from_first_release(tmp_path):
    """All migrations in a row, from the very first schema and seed."""
    from test_equipment_progression import make_v1_db
    path = tmp_path / "v1.db"
    before = make_v1_db(path)
    db.init_db(path)
    with db.connect(path, user_id=claim(path)) as conn:
        assert [r["name"] for r in db.list_routines(conn)][:5] == SPLIT
        for table, rows in before["history"].items():
            width = len(rows[0])
            assert [tuple(r)[:width] for r in conn.execute(f"SELECT * FROM {table} ORDER BY id")] == rows
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert rule(exercise(conn, "Cable Face Pull")) == ("standard", "sessions", 7.5, 3)


def test_backup_even_without_workouts(tmp_path, monkeypatch):
    """An existing database with no workouts yet (only routines and settings) is still backed up."""
    path = tmp_path / "w.db"
    with monkeypatch.context() as m:
        use_previous_release(m)
        db.init_db(path)
    db.init_db(path)
    assert len(list((tmp_path / "backups").glob("pre-migration-*.db"))) == 1


def test_any_routine_on_any_date(conn):
    for n, name in enumerate(SPLIT + ["Cardio & Mobility"]):
        when = db.today_local() - timedelta(days=n * 3)
        model = editor.new_model(conn, routine_id(conn, name), when)
        assert model["routine_name"] == name and model["date"] == when.isoformat()

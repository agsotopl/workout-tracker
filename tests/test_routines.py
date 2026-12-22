"""Routine builder, the four-exercise limit, gym availability, and history safety."""
import json
import sqlite3
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from utils import database as db
from utils import editor
from utils.progression import recommend

from conftest import make_user
from helpers import D0, USER, app_test, day, ex_id, log, routine_id, start_routine

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).parent / "fixtures"


def items(conn, *names, sets=3, lo=8, hi=12):
    return [{"exercise_id": ex_id(conn, n), "target_sets": sets, "min_reps": lo, "max_reps": hi} for n in names]


def names_of(conn, rid):
    return [i["name"] for i in db.get_routine_exercises(conn, rid)]


def history(conn):
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY id")]
            for t in ("workout_sessions", "session_exercises", "set_logs", "activity_logs")}


# --- database rules ----------------------------------------------------------

def test_create_routine_from_scratch_with_targets(conn):
    rid = db.save_routine(conn, None, "  Push A ", [
        {"exercise_id": ex_id(conn, "Incline Machine Chest Press"), "target_sets": 4, "min_reps": 8, "max_reps": 12},
        {"exercise_id": ex_id(conn, "Machine Lateral Raise"), "target_sets": 3, "min_reps": 12, "max_reps": 20},
    ])
    r = db.get_routine(conn, rid)
    assert r["name"] == "Push A" and r["sequence_order"] is None  # not tied to any template or rotation
    assert [(i["name"], i["target_sets"], i["min_reps"], i["max_reps"]) for i in db.get_routine_exercises(conn, rid)] \
        == [("Incline Machine Chest Press", 4, 8, 12), ("Machine Lateral Raise", 3, 12, 20)]


@pytest.mark.previous_templates
def test_routine_validation(conn):
    four = items(conn, "Leg Press", "Leg Extension", "Seated Hamstring Curl", "Standing Calf Raise")
    with pytest.raises(ValueError, match="at most 4"):
        db.save_routine(conn, None, "Too long", four + items(conn, "Hack Squat"))
    with pytest.raises(ValueError, match="name"):
        db.save_routine(conn, None, "  ", four)
    with pytest.raises(ValueError, match="already exists"):
        db.save_routine(conn, None, "legs & core", four)  # names are case-insensitive
    with pytest.raises(ValueError, match="Max reps"):
        db.save_routine(conn, None, "Bad reps", items(conn, "Leg Press", lo=12, hi=8))
    # Cardio and mobility don't count toward the limit.
    cardio = [{"exercise_id": ex_id(conn, n), "target_sets": 1, "target_minutes": 10}
              for n in ("Stationary Bike", "Hip Mobility")]
    rid = db.save_routine(conn, None, "Legs + cardio", four + cardio)
    assert len(names_of(conn, rid)) == 6
    assert db.save_routine(conn, None, "Mobility", cardio * 3)  # duration-only routines have no limit


def test_replace_in_place_keeps_position_and_history(conn):
    rid = db.save_routine(conn, None, "Pull", items(conn, "Lat Pulldown", "Chest-Supported Machine Row",
                                                     "Cable Face Pull"))
    sid = db.create_session(conn, day(0), rid)
    model = editor.build_model(conn, sid)
    model["exercises"][0]["rows"][0].update(weight=120, reps=10)
    editor.finish(conn, model)
    before = history(conn)

    current = db.get_routine_exercises(conn, rid)
    current[0] = {**current[0], "exercise_id": ex_id(conn, "Pull-Up"), "target_sets": 4}  # any muscle/equipment
    current[1], current[2] = current[2], current[1]
    db.save_routine(conn, rid, "Pull (gym B)", current)

    assert names_of(conn, rid) == ["Pull-Up", "Cable Face Pull", "Chest-Supported Machine Row"]
    assert db.get_routine_exercises(conn, rid)[0]["target_sets"] == 4
    assert history(conn) == before  # recorded workout untouched, including its routine name snapshot
    assert db.get_session(conn, sid)["routine_name"] == "Pull"


@pytest.mark.previous_templates
def test_duplicate(conn):
    rid = routine_id(conn, "Chest & Back (Machines)")
    copy = db.duplicate_routine(conn, rid)
    again = db.duplicate_routine(conn, rid)
    assert db.get_routine(conn, copy)["name"] == "Chest & Back (Machines) (copy)"
    assert db.get_routine(conn, again)["name"] == "Chest & Back (Machines) (copy 2)"
    assert names_of(conn, copy) == names_of(conn, rid)
    db.save_routine(conn, copy, "Copy", items(conn, "Leg Press"))
    assert len(names_of(conn, rid)) == 6  # independent


def test_delete_unused_routine(conn):
    rid = db.save_routine(conn, None, "Temp", items(conn, "Leg Press"))
    db.delete_routine(conn, rid)
    assert db.get_routine(conn, rid) is None
    assert conn.execute("SELECT COUNT(*) FROM routine_exercises WHERE routine_id = ?", (rid,)).fetchone()[0] == 0


def test_delete_used_routine_never_touches_workouts(conn):
    rid = routine_id(conn, "Chest & Back (Machines)")
    sid = start_routine(conn, day(0), "Chest & Back (Machines)")
    model = editor.build_model(conn, sid)
    model["exercises"][0]["rows"][0].update(weight=100, reps=10)
    editor.finish(conn, model)
    before = history(conn)
    db.delete_routine(conn, rid)
    assert history(conn) == before  # same routine_id link and name snapshot
    assert rid not in [r["id"] for r in db.list_routines(conn)]  # gone from the app
    assert db.get_session(conn, sid)["routine_name"] == "Chest & Back (Machines)"
    assert db.save_routine(conn, None, "Chest & Back (Machines)", items(conn, "Leg Press"))  # name reusable
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.previous_templates
def test_four_exercise_limit_on_workouts(conn):
    rid = routine_id(conn, "Legs & Core")  # 8 exercises: kept, flagged, and never trimmed automatically
    assert next(r for r in db.list_routines(conn) if r["id"] == rid)["resistance_count"] == 8
    with pytest.raises(ValueError, match="choose up to 4"):
        db.create_session(conn, D0, rid)
    picks = [i["id"] for i in db.get_routine_exercises(conn, rid)][2:7]
    with pytest.raises(ValueError):
        db.create_session(conn, D0, rid, item_ids=picks)  # 5 chosen
    sid = db.create_session(conn, D0, rid, item_ids=picks[:2])  # fewer than 4 is fine
    assert [e["name"] for e in db.get_session(conn, sid)["exercises"]] == ["Leg Press", "Leg Extension"]
    assert len(names_of(conn, rid)) == 8

    custom = db.create_session(conn, D0)
    five = [{"exercise_id": e, "target_sets": 1, "sets": [{"weight": 50, "reps": 10}]}
            for e in [ex_id(conn, n) for n in ("Leg Press", "Leg Extension", "Seated Hamstring Curl",
                                               "Standing Calf Raise", "Hack Squat")]]
    db.save_session(conn, custom, D0, "", five)  # a draft may be over while you rearrange
    with pytest.raises(ValueError, match="at most 4"):
        db.save_session(conn, custom, D0, "", five, complete=True)
    five[4]["skipped"] = True
    db.save_session(conn, custom, D0, "", five, complete=True)
    five[4]["skipped"] = False  # editing recorded history is never blocked
    db.save_session(conn, custom, D0, "", five)
    assert db.get_session(conn, custom)["status"] == "completed"


def test_progression_independent_of_routine(conn):
    e = ex_id(conn, "Machine Shoulder Press")
    a = db.save_routine(conn, None, "A", items(conn, "Machine Shoulder Press"))
    b = db.save_routine(conn, None, "B", items(conn, "Machine Shoulder Press", "Leg Press"))
    for n, rid in enumerate([a, None, b]):  # routine A, a custom workout, routine B
        sid = db.create_session(conn, day(n), rid)
        if rid is None:
            db.save_session(conn, sid, day(n), "", [{"exercise_id": e, "target_sets": 1,
                                                    "sets": [{"weight": 90, "reps": 10}]}], complete=True)
            continue
        model = editor.build_model(conn, sid)
        model["exercises"][0]["rows"][0].update(weight=90, reps=10)
        editor.finish(conn, model)
    assert recommend(conn, e, day(5)).recommended_load == 97.5  # all three sessions count
    db.save_routine(conn, a, "A", items(conn, "Leg Press"))  # swapping it out of a routine changes nothing
    db.delete_routine(conn, b)
    assert recommend(conn, e, day(5)).recommended_load == 97.5


def test_availability(conn):
    rpd = ex_id(conn, "Reverse Pec Deck")
    log(conn, day(0), rpd, [70])
    before = history(conn)
    db.set_exercise_available(conn, rpd, False)
    assert rpd not in [e["id"] for e in db.list_exercises(conn, available=True)]
    assert rpd in [e["id"] for e in db.list_exercises(conn, available=False)]
    assert rpd in [e["id"] for e in db.list_exercises(conn)]  # full catalog
    assert history(conn) == before and recommend(conn, rpd, day(1)).current_load == 70
    # A routine may still hold it, and workouts from it still start.
    rid = db.save_routine(conn, None, "Rear delts", items(conn, "Reverse Pec Deck"))
    assert db.create_session(conn, day(2), rid)
    db.set_exercise_available(conn, rpd, True)
    assert rpd in [e["id"] for e in db.list_exercises(conn, available=True)]
    ex = db.get_exercise(conn, rpd)
    db.update_exercise(conn, rpd, {**ex, "available": 0}, ex["primary_ids"], ex["secondary_ids"])
    assert db.get_exercise(conn, rpd)["available"] == 0


def test_availability_migration_keeps_everything(tmp_path, previous_release):
    """A first-release database gains the availability column (everything available) after a backup;
    oversize templates are kept whole."""
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript((FIXTURES / "schema_v1.sql").read_text())
        db.seed_database(conn, json.loads((FIXTURES / "seed_v1.json").read_text()))
        conn.execute("INSERT INTO workout_sessions(routine_id, routine_name, workout_date, created_at, updated_at, "
                     "completed_at, status) VALUES (3, 'Legs & Core', ?, 'x', 'x', 'x', 'completed')",
                     (day(0).isoformat(),))
        templates = [tuple(r) for r in conn.execute("SELECT * FROM routine_exercises ORDER BY id")]
    db.init_db(path)
    db.init_db(path)
    with db.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM exercises WHERE available != 1").fetchone()[0] == 0
        after = [tuple(r) for r in conn.execute(
            "SELECT re.* FROM routine_exercises re JOIN routines r ON r.id = re.routine_id "
            "WHERE r.user_id IS NOT NULL ORDER BY re.id")]  # the owner's; shared templates are new
        assert len(after) == len(templates)  # only the documented face-pull swap differs
        assert sum(1 for x, y in zip(templates, after) if x != y) == 1
        assert conn.execute("SELECT routine_name FROM workout_sessions").fetchone()[0] == "Legs & Core"
    assert len(list((tmp_path / "backups").glob("pre-migration-*.db"))) == 1


def test_backup_before_column_only_migration(tmp_path):
    """Even a migration that only adds a column backs up a database with history first."""
    path = tmp_path / "cur.db"
    db.init_db(path)
    with db.connect(path, user_id=make_user(path)) as conn:
        log(conn, D0, ex_id(conn, "Leg Press"), [100])
        conn.execute("ALTER TABLE exercises DROP COLUMN available")
        conn.commit()
    db.init_db(path)
    backups = list((tmp_path / "backups").glob("pre-migration-*.db"))
    assert len(backups) == 1 and db.validate_backup(backups[0])[0]
    with sqlite3.connect(backups[0]) as b:
        assert "available" not in {r[1] for r in b.execute("PRAGMA table_info(exercises)")}
    with db.connect(path) as conn:
        assert db.table_counts(conn)["set_logs"] == 1


# --- Routines page -----------------------------------------------------------

def page() -> AppTest:
    at = app_test("views/routines.py")
    at.run()
    assert not at.exception
    return at


def btn(at, label):
    return next(b for b in at.button if b.label == label)


def choose(at, exercise_id):
    at.selectbox(key="rt_choice").set_value(exercise_id).run()
    assert not at.exception, [e.message for e in at.exception]


@pytest.mark.previous_templates
def test_page_lists_routines_with_actions(db_path):
    at = page()
    cards = [m.value for m in at.markdown if m.value.startswith("**")]
    assert "**Shoulders & Arms (Machines)**  \n<small>7 exercises</small>" in cards
    assert sum("More than its limit of 4 exercises" in c.value for c in at.caption) == 5  # flagged, not trimmed
    assert "<small>Machine Shoulder Press · 3 sets × 8–12 reps</small>" in " ".join(m.value for m in at.markdown)
    assert len([b for b in at.button if b.label == "Edit"]) == 6
    assert len([b for b in at.button if b.label == "Start workout"]) == 6
    assert btn(at, "Create routine")


@pytest.mark.previous_templates
def test_build_routine_from_scratch(db_path):
    at = page()
    btn(at, "Create routine").click().run()
    assert at.title[0].value == "New routine" and not [k for k in at.text_input if str(k.key).startswith("rs-")]
    at.text_input(key="rt_name").input("Upper A").run()
    with db.connect(db_path, user_id=USER) as conn:
        press, row = ex_id(conn, "Incline Machine Chest Press"), ex_id(conn, "Chest-Supported Machine Row")
    btn(at, "Add exercise").click().run()
    at.selectbox(key="rt_equipment").set_value("machine").run()
    with db.connect(db_path, user_id=USER) as conn:
        machines = {e["name"] for e in db.list_exercises(conn, equipment="machine")}
    assert set(at.selectbox(key="rt_choice").options) == machines  # filtered by equipment
    choose(at, press)
    btn(at, "Add exercise").click().run()
    choose(at, row)
    uid = str(next(t for t in at.text_input if str(t.key).startswith("rs-")).key)[3:]
    at.text_input(key=f"rs-{uid}").input("4").run()
    at.text_input(key=f"rlo-{uid}").input("6").run()
    at.text_input(key=f"rhi-{uid}").input("10").run()
    btn(at, "Save routine").click().run()
    assert not at.exception
    with db.connect(db_path, user_id=USER) as conn:
        rid = routine_id(conn, "Upper A")
        got = [(i["name"], i["target_sets"], i["min_reps"], i["max_reps"]) for i in db.get_routine_exercises(conn, rid)]
    assert got == [("Incline Machine Chest Press", 4, 6, 10), ("Chest-Supported Machine Row", 3, 8, 12)]
    assert at.title[0].value == "Routines"


@pytest.mark.previous_templates
def test_replace_reorder_and_limit_in_editor(db_path):
    with db.connect(db_path, user_id=USER) as conn:
        rid = db.save_routine(conn, None, "Arms", items(conn, "Machine Preacher Curl", "Cable Hammer Curl",
                                                        "Cable Triceps Pushdown", "Overhead Cable Triceps Extension"))
        squat = ex_id(conn, "Hack Squat")
    at = page()
    next(b for b in at.button if b.key == f"edit-{rid}").click().run()
    assert not [b for b in at.button if b.label == "Add exercise"]  # 4 of 4
    uids = [str(t.key)[3:] for t in at.text_input if str(t.key).startswith("rs-")]
    at.text_input(key=f"rs-{uids[1]}").input("5").run()
    at.button(key=f"swap-{uids[1]}").click().run()           # Replace: picker opens in place
    choose(at, squat)                                          # any muscle group or equipment
    new_uids = [str(t.key)[3:] for t in at.text_input if str(t.key).startswith("rs-")]
    assert at.text_input(key=f"rs-{new_uids[1]}").value == "5"  # sets kept for the slot
    at.button(key=f"up-{new_uids[1]}").click().run()           # reorder
    at.button(key=f"rm-{new_uids[3]}").click().run()           # remove frees a slot
    assert btn(at, "Add exercise")
    btn(at, "Save routine").click().run()
    with db.connect(db_path, user_id=USER) as conn:
        assert names_of(conn, rid) == ["Hack Squat", "Machine Preacher Curl", "Cable Triceps Pushdown"]
        assert db.get_routine_exercises(conn, rid)[0]["target_sets"] == 5


@pytest.mark.previous_templates
def test_oversize_routine_must_be_trimmed_by_user(db_path):
    with db.connect(db_path, user_id=USER) as conn:
        rid = routine_id(conn, "Chest & Back (Free Weights)")
    at = page()
    next(b for b in at.button if b.key == f"edit-{rid}").click().run()
    assert any("Remove 1 or raise the limit to save it" in w.value for w in at.warning)
    assert btn(at, "Save routine").disabled
    uids = [str(t.key)[3:] for t in at.text_input if str(t.key).startswith("rs-")]
    at.button(key=f"rm-{uids[2]}").click().run()  # the user picks which one goes
    btn(at, "Save routine").click().run()
    with db.connect(db_path, user_id=USER) as conn:
        assert names_of(conn, rid) == ["Incline Dumbbell Press", "Flat Dumbbell Press",
                                       "Chest-Supported Dumbbell Row", "Dumbbell Shrug"]


def test_picker_shows_available_by_default(db_path):
    with db.connect(db_path, user_id=USER) as conn:
        rpd = ex_id(conn, "Reverse Pec Deck")
        db.set_exercise_available(conn, rpd, False)
    at = page()
    btn(at, "Create routine").click().run()
    btn(at, "Add exercise").click().run()
    assert rpd not in at.selectbox(key="rt_choice").options
    at.toggle(key="rt_all").set_value(True).run()
    assert "Reverse Pec Deck (unavailable)" in at.selectbox(key="rt_choice").options


def test_invalid_targets_block_save(db_path):
    at = page()
    btn(at, "Create routine").click().run()
    at.text_input(key="rt_name").input("X").run()
    btn(at, "Add exercise").click().run()
    with db.connect(db_path, user_id=USER) as conn:
        choose(at, ex_id(conn, "Leg Press"))
    uid = str([t for t in at.text_input if str(t.key).startswith("rs-")][0].key)[3:]
    at.text_input(key=f"rlo-{uid}").input("15").run()
    at.text_input(key=f"rhi-{uid}").input("10").run()
    assert any("max reps is below min reps" in c.value for c in at.caption)
    assert btn(at, "Save routine").disabled


def test_duplicate_from_editor(db_path):
    with db.connect(db_path, user_id=USER) as conn:
        rid = routine_id(conn, "Cardio & Mobility")
    at = page()
    next(b for b in at.button if b.key == f"edit-{rid}").click().run()
    btn(at, "Duplicate").click().run()
    assert not at.exception and at.text_input(key="rt_name").value == "Cardio & Mobility (copy)"
    with db.connect(db_path, user_id=USER) as conn:
        assert len(names_of(conn, routine_id(conn, "Cardio & Mobility (copy)"))) == 6


def test_library_availability_toggle(db_path):
    with db.connect(db_path, user_id=USER) as conn:
        e = ex_id(conn, "Hack Squat")
    at = app_test("views/exercise_library.py")
    at.run()
    at.segmented_control(key="lib_mode").set_value("Edit exercise").run()
    at.selectbox(key="lib_edit").set_value(e).run()
    at.toggle(key=f"edit-{e}-avail").set_value(False).run()
    next(b for b in at.button if b.label == "Save changes").click().run()
    assert not at.exception
    with db.connect(db_path, user_id=USER) as conn:
        assert db.get_exercise(conn, e)["available"] == 0
    at.segmented_control(key="lib_avail").set_value("Unavailable").run()
    assert any("1 exercise(s)" in c.value for c in at.caption)

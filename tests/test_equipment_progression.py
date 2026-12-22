"""Equipment-specific progression (time / session / manual), its migration, and cable face pulls."""
import json
import sqlite3
from pathlib import Path

import pytest

from utils import database as db
from utils import editor
from utils.progression import describe, progress_text, recommend, rule_text

from helpers import claim, day, ex_id, log, routine_id, start_routine

FIXTURES = Path(__file__).parent / "fixtures"
SELECTORIZED = "Machine Shoulder Press"
CABLE = "Cable Triceps Pushdown"
DUMBBELL = "Incline Dumbbell Press"
EZ = "EZ-Bar Curl"


def configure(conn, name: str, **fields) -> int:
    """Change this user's own settings for an exercise (as the Exercise Library does)."""
    e = ex_id(conn, name)
    db.save_exercise_settings(conn, e, fields)
    return e


def log_many(conn, e: int, loads, start: int = 0, step: int = 2) -> list[int]:
    """One completed session per load, ``step`` days apart, each with three sets at that load."""
    return [log(conn, day(start + i * step), e, [w, w, w]) for i, w in enumerate(loads)]


# --- defaults ------------------------------------------------------------------

def test_equipment_defaults_on_new_database(conn):
    expected = {
        DUMBBELL: ("time", 5, 7), "Dumbbell Lateral Raise": ("time", 5, 7),
        EZ: ("time", 10, 14), "EZ-Bar Skull Crusher": ("time", 10, 14),
        SELECTORIZED: ("sessions", 7.5, 3), CABLE: ("sessions", 7.5, 3), "Leg Extension": ("sessions", 7.5, 3),
        "Barbell Bench Press": ("manual", 10, None), "Barbell Hip Thrust": ("manual", 10, None),
        "Leg Press": ("manual", 10, None), "Incline Machine Chest Press": ("manual", 10, None),
        "Flat Machine Chest Press": ("manual", 10, None), "Machine Hip Thrust": ("manual", 10, None),
        "Standing Calf Raise": ("manual", 5, None), "Seated Calf Raise": ("manual", 5, None),
        "Pull-Up": ("manual", 0, None), "Hanging Knee Raise": ("manual", 0, None),
    }
    for name, (rule, inc, interval) in expected.items():
        ex = db.get_exercise(conn, ex_id(conn, name))
        assert db.progression_rule(ex) == rule, name
        assert ex["weight_increment"] == inc, name
        if rule == "time":
            assert ex["progression_days"] == interval, name
        if rule == "sessions":
            assert ex["progression_sessions"] == interval, name
    for name in ("Machine Hip Thrust", "Barbell Hip Thrust", "Incline Machine Chest Press", "Flat Machine Chest Press",
                 "Standing Calf Raise", "Seated Calf Raise"):
        assert ex_id(conn, name)
    assert db.get_exercise(conn, ex_id(conn, "Barbell Hip Thrust"))["loading_type"] == "standard"
    for name in ("Incline Machine Chest Press", "Flat Machine Chest Press", "Standing Calf Raise",
                 "Seated Calf Raise", "Machine Hip Thrust"):
        assert db.get_exercise(conn, ex_id(conn, name))["loading_type"] == "plate_loaded", name


def test_presets_fill_every_rule(conn):
    ex = db.get_exercise(conn, ex_id(conn, "Leg Press"))
    assert db.preset_fields("plate_machine", {"plate_layout": "symmetric"})["weight_increment"] == 10
    assert db.preset_fields("plate_machine", {"plate_layout": "single"})["weight_increment"] == 5
    ez20 = db.preset_fields("ez_bar_20", ex)
    assert (ez20["weight_increment"], ez20["progression_mode"], ez20["progression_days"],
            ez20["progression_review"]) == (20, "manual", 14, 1)
    # Each preset round-trips through the Exercise Library save path.
    for key in db.PROGRESSION_PRESETS:
        fields = {**ex, **db.preset_fields(key, ex)}
        db.update_exercise(conn, ex["id"], fields, ex["primary_ids"], ex["secondary_ids"])
        saved = db.get_exercise(conn, ex["id"])
        assert all(saved[k] == v for k, v in db.preset_fields(key, ex).items()), key


def test_rule_validation(conn):
    ex = db.get_exercise(conn, ex_id(conn, SELECTORIZED))
    for bad in ({"progression_basis": "weeks"}, {"progression_sessions": 0}, {"progression_days": 61}):
        with pytest.raises(ValueError):
            db.update_exercise(conn, ex["id"], {**ex, **bad}, ex["primary_ids"])


# --- session-based -------------------------------------------------------------

def test_session_example_90_90_90_then_97_5(conn):
    e = ex_id(conn, SELECTORIZED)
    assert recommend(conn, e, day(0)).status == "baseline"
    log_many(conn, e, [90])
    one = recommend(conn, e, day(1))
    assert (one.status, one.recommended_load, one.progress) == ("hold", 90, 1)
    log_many(conn, e, [90, 90], start=2)
    two = recommend(conn, e, day(3))
    assert (two.status, two.progress, progress_text(two)) == ("hold", 2, "2 of 3 sessions")
    four = recommend(conn, e, day(10))
    assert (four.status, four.recommended_load, four.next_available) == ("increase", 97.5, 97.5)
    assert progress_text(four) == "3 of 3 sessions · increase due"
    assert rule_text(four) == "Session-based · every 3 sessions"
    assert four.next_increase_on is None


def test_sessions_ignore_calendar_time(conn):
    e = ex_id(conn, SELECTORIZED)
    log(conn, day(0), e, [90])
    assert recommend(conn, e, day(60)).status == "hold"  # 60 days, still 1 session
    log(conn, day(60), e, [90])
    log(conn, day(60), e, [90])  # two same-day workouts are two distinct sessions
    assert recommend(conn, e, day(61)).recommended_load == 97.5


def test_multiple_sets_and_duplicate_entries_count_once(conn):
    e = ex_id(conn, SELECTORIZED)
    sid = db.create_session(conn, day(0))
    db.save_session(conn, sid, day(0), "", [
        {"exercise_id": e, "target_sets": 4, "sets": [{"weight": 90, "reps": 10}] * 4},
        {"exercise_id": e, "target_sets": 2, "sets": [{"weight": 90, "reps": 8}] * 2},
    ], complete=True)
    assert recommend(conn, e, day(1)).progress == 1


def test_sessions_without_the_exercise_do_not_count(conn):
    e, other = ex_id(conn, SELECTORIZED), ex_id(conn, CABLE)
    log(conn, day(0), e, [90])
    for n in range(1, 6):
        log(conn, day(n), other, [50])
    sid = db.create_session(conn, day(6))  # performed but skipped
    db.save_session(conn, sid, day(6), "", [
        {"exercise_id": e, "target_sets": 1, "skipped": True, "sets": [{"weight": 90, "reps": 10}]},
        {"exercise_id": other, "target_sets": 1, "sets": [{"weight": 50, "reps": 10}]}], complete=True)
    log(conn, day(7), e, [90], complete=False)  # draft
    rec = recommend(conn, e, day(8))
    assert (rec.status, rec.progress) == ("hold", 1)
    assert recommend(conn, other, day(8)).progress == 6  # the other exercise counted independently


def test_counter_resets_only_on_a_different_weight(conn):
    e = ex_id(conn, SELECTORIZED)
    log_many(conn, e, [90, 90, 90, 97.5])
    rec = recommend(conn, e, day(10))
    assert (rec.status, rec.current_load, rec.progress, rec.recommended_load) == ("hold", 97.5, 1, 97.5)
    assert rec.established_on == day(6)
    log_many(conn, e, [97.5, 97.5], start=10)
    assert recommend(conn, e, day(15)).recommended_load == 105
    log(conn, day(16), e, [90])  # going down is a different weight too
    down = recommend(conn, e, day(17))
    assert (down.current_load, down.progress, down.status) == (90, 1, "hold")


def test_holding_after_eligible_keeps_the_recommendation(conn):
    e = ex_id(conn, SELECTORIZED)
    log_many(conn, e, [90, 90, 90, 90, 90])
    rec = recommend(conn, e, day(20))
    assert (rec.status, rec.recommended_load, rec.sessions_at_load) == ("increase", 97.5, 5)
    assert progress_text(rec) == "3 of 3 sessions · increase due"
    assert "5 sessions" in describe(rec)


def test_working_weight_is_the_first_set(conn):
    e = ex_id(conn, SELECTORIZED)
    log(conn, day(0), e, [90, 82.5, 75])  # back-off sets don't change the working weight
    log(conn, day(2), e, [90, 97.5])
    log(conn, day(4), e, [90])
    assert recommend(conn, e, day(5)).recommended_load == 97.5


def test_custom_session_interval(conn):
    e = configure(conn, CABLE, progression_sessions=1, weight_increment=2.5)
    log(conn, day(0), e, [40])
    rec = recommend(conn, e, day(1))
    assert (rec.recommended_load, progress_text(rec)) == (42.5, "1 of 1 session · increase due")


# --- time-based ----------------------------------------------------------------

def test_time_based_dumbbell_and_ez_bar_progress(conn):
    db_press, ez = ex_id(conn, DUMBBELL), ex_id(conn, EZ)
    log(conn, day(0), db_press, [50])
    log(conn, day(0), ez, [60])
    five = recommend(conn, db_press, day(5))
    assert (five.status, progress_text(five), rule_text(five)) == ("hold", "5 of 7 days", "Time-based · every 7 days")
    assert five.next_increase_on == day(7) and five.next_available == 55
    assert recommend(conn, db_press, day(7)).recommended_load == 55
    ten = recommend(conn, ez, day(10))
    assert (ten.status, ten.recommended_load, progress_text(ten)) == ("hold", 60, "10 of 14 days")
    fourteen = recommend(conn, ez, day(14))
    assert (fourteen.status, fourteen.recommended_load) == ("increase", 70)
    assert progress_text(fourteen) == "14 of 14 days · increase due"


def test_sessions_do_not_matter_for_time_rule(conn):
    e = ex_id(conn, DUMBBELL)
    for n in range(6):
        log(conn, day(n), e, [50])
    assert recommend(conn, e, day(6)).status == "hold"


# --- manual --------------------------------------------------------------------

def test_manual_with_review_reminder(conn):
    e = configure(conn, EZ, **db.preset_fields("ez_bar_20", {}))
    log(conn, day(0), e, [60])
    early = recommend(conn, e, day(10))
    assert (early.status, early.recommended_load, progress_text(early)) == ("manual", 60, "10 of 14 days")
    assert rule_text(early) == "Manual · review every 14 days"
    due = recommend(conn, e, day(20))
    assert (due.status, due.recommended_load, due.next_available) == ("review", 60, 80)
    assert progress_text(due) == "14 of 14 days · review due" and "consider 80 lb" in describe(due)


def test_manual_plate_loaded_increments_only_when_automatic(conn):
    calf = ex_id(conn, "Standing Calf Raise")
    log(conn, day(0), calf, [90])
    rec = recommend(conn, calf, day(60))
    assert (rec.status, rec.recommended_load, rec.next_available, progress_text(rec)) == ("manual", 90, 95, "")
    assert rule_text(rec) == "Manual"
    configure(conn, "Standing Calf Raise", progression_mode="auto", progression_basis="sessions")
    log(conn, day(61), calf, [90])
    log(conn, day(62), calf, [90])
    assert recommend(conn, calf, day(63)).recommended_load == 95  # single point: +5
    press = configure(conn, "Incline Machine Chest Press", progression_mode="auto")
    log(conn, day(0), press, [90])
    assert recommend(conn, press, day(7)).recommended_load == 100  # mirrored points: +10


@pytest.mark.previous_templates
def test_manual_override_is_recorded_as_typed(conn):
    e = ex_id(conn, SELECTORIZED)
    log_many(conn, e, [90, 90, 90])
    sid = start_routine(conn, day(10), "Shoulders & Arms (Machines)")
    model = editor.build_model(conn, sid)
    entry = next(x for x in model["exercises"] if x["exercise_id"] == e)
    assert [r["weight"] for r in entry["rows"]] == [97.5] * 3  # prefilled with the recommendation
    for r in entry["rows"]:
        r["weight"], r["reps"] = 95, 10  # the user chooses something else
    editor.finish(conn, model)
    stored = conn.execute("""SELECT l.weight FROM set_logs l JOIN session_exercises se ON se.id = l.session_exercise_id
                             WHERE se.session_id = ? AND se.exercise_id = ?""", (sid, e)).fetchall()
    assert [r[0] for r in stored] == [95] * 3
    rec = recommend(conn, e, day(11))
    assert (rec.current_load, rec.progress, rec.recommended_load) == (95, 1, 95)


def test_recommendations_never_write(conn):
    e = ex_id(conn, SELECTORIZED)
    log_many(conn, e, [90, 90, 90])
    before, changes = db.table_counts(conn), conn.total_changes
    for when in range(0, 30):
        recommend(conn, e, day(when))
    assert db.table_counts(conn) == before and conn.total_changes == changes


# --- fractional increments -----------------------------------------------------

def test_fractional_increments_stay_exact(conn):
    e = ex_id(conn, SELECTORIZED)
    load, when = 90.0, 0
    for _ in range(10):  # 90 -> 165 in 7.5 lb steps, three sessions each
        for _ in range(3):
            log(conn, day(when), e, [load])
            when += 1
        load = recommend(conn, e, day(when)).recommended_load
    assert load == 165
    c = configure(conn, CABLE, weight_increment=1.25, progression_sessions=1)
    log(conn, day(0), c, [42.5])
    assert recommend(conn, c, day(1)).recommended_load == 43.75


def test_fractional_working_weights_compare_by_value(conn):
    e = ex_id(conn, SELECTORIZED)
    log(conn, day(0), e, [97.5])
    log(conn, day(1), e, [97.50])
    log(conn, day(2), e, [97.5000001])  # float noise from the UI is the same weight
    assert recommend(conn, e, day(3)).recommended_load == 105


# --- historical edits ----------------------------------------------------------

def test_editing_history_recounts(conn):
    e = ex_id(conn, SELECTORIZED)
    sessions = log_many(conn, e, [90, 90, 90])
    assert recommend(conn, e, day(10)).status == "increase"
    db.save_session(conn, sessions[1], day(2), "", [{"exercise_id": e, "target_sets": 1,
                                                     "sets": [{"weight": 85, "reps": 10}]}])
    rec = recommend(conn, e, day(10))  # 90, 85, 90: the last change restarts the count
    assert (rec.status, rec.current_load, rec.progress) == ("hold", 90, 1)
    db.delete_session(conn, sessions[1])
    assert recommend(conn, e, day(10)).progress == 2
    backdated = log(conn, day(1), e, [90])  # backdated session between the remaining two
    assert recommend(conn, e, day(10)).status == "increase"
    # A session dated before the later ones only sees what came before it.
    assert recommend(conn, e, day(1), session_id=backdated).progress == 1


def test_completing_a_draft_counts_it(conn):
    e = ex_id(conn, SELECTORIZED)
    log_many(conn, e, [90, 90])
    draft = log(conn, day(5), e, [90], complete=False)
    assert recommend(conn, e, day(6)).progress == 2
    db.save_session(conn, draft, day(5), "", [{"exercise_id": e, "target_sets": 1,
                                               "sets": [{"weight": 90, "reps": 10}]}], complete=True)
    assert recommend(conn, e, day(6)).status == "increase"


def test_changing_the_rule_applies_to_existing_history(conn):
    e = ex_id(conn, DUMBBELL)
    log_many(conn, e, [50, 50, 50], step=1)
    assert recommend(conn, e, day(3)).status == "hold"  # 3 of 7 days
    configure(conn, DUMBBELL, progression_basis="sessions")
    assert recommend(conn, e, day(3)).recommended_load == 55
    configure(conn, DUMBBELL, progression_mode="manual")
    assert recommend(conn, e, day(3)).recommended_load == 50


# --- cable face pulls ----------------------------------------------------------

def _muscles(conn, exercise_id: int) -> dict:
    rows = conn.execute("""SELECT m.name, x.involvement FROM exercise_muscles x JOIN muscle_groups m
                           ON m.id = x.muscle_id WHERE x.exercise_id = ?""", (exercise_id,)).fetchall()
    return {inv: sorted(r[0] for r in rows if r[1] == inv) for inv in ("primary", "secondary")}


@pytest.mark.previous_templates
def test_face_pull_on_new_database(conn):
    rows = conn.execute("SELECT * FROM exercises WHERE name LIKE '%face pull%'").fetchall()
    assert len(rows) == 1
    fp = dict(rows[0])
    assert (fp["name"], fp["equipment"], fp["default_sets"], fp["min_reps"], fp["max_reps"]) == \
        ("Cable Face Pull", "cable", 3, 12, 20)
    assert (db.progression_rule(fp), fp["weight_increment"], fp["progression_sessions"]) == ("sessions", 7.5, 3)
    assert _muscles(conn, fp["id"]) == {"primary": ["Rear Delts"],
                                        "secondary": ["External Rotators", "Rhomboids", "Traps"]}
    items = db.get_routine_exercises(conn, routine_id(conn, "Shoulders & Arms (Machines)"))
    assert [(i["name"], i["target_sets"], i["min_reps"], i["max_reps"]) for i in items][2] == \
        ("Cable Face Pull", 3, 12, 20)
    assert "Reverse Pec Deck" not in [i["name"] for i in items]
    for name in ("Reverse Pec Deck", "Bent-Over Rear Delt Raise"):  # alternatives stay in the catalog
        ex = db.get_exercise(conn, ex_id(conn, name))
        assert ex["active"] == 1
    alts = [a["name"] for a in db.alternative_exercises(conn, fp["id"])]
    assert {"Reverse Pec Deck", "Bent-Over Rear Delt Raise"} <= set(alts)


def make_v1_db(path: Path, customize: bool = True) -> dict:
    """A first-release database with face pull and reverse pec deck history and one custom increment."""
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript((FIXTURES / "schema_v1.sql").read_text())
        db.seed_database(conn, json.loads((FIXTURES / "seed_v1.json").read_text()))
        ids = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM exercises")}
        if customize:
            conn.execute("UPDATE exercises SET weight_increment = 2.5 WHERE name = 'Cable Curl'")
        rid = conn.execute("SELECT id FROM routines WHERE name = 'Shoulders & Arms (Machines)'").fetchone()[0]
        for sid, (ago, weight) in enumerate([(9, 40), (5, 40)], start=1):
            conn.execute("""INSERT INTO workout_sessions(id, routine_id, routine_name, workout_date, created_at,
                                updated_at, completed_at, status) VALUES (?, ?, 'Shoulders & Arms (Machines)', ?,
                                'x', 'x', 'x', 'completed')""", (sid, rid, day(ago).isoformat()))
            for order, name in enumerate(["Reverse Pec Deck", "Face Pull"], start=1):
                cur = conn.execute("INSERT INTO session_exercises(session_id, exercise_id, exercise_order, "
                                   "target_sets) VALUES (?, ?, ?, 3)", (sid, ids[name], order))
                conn.execute("INSERT INTO set_logs(session_exercise_id, set_number, weight, reps) "
                             "VALUES (?, 1, ?, 15)", (cur.lastrowid, weight))
        conn.commit()
        snapshot = {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY id")]
                    for t in ("workout_sessions", "session_exercises", "set_logs")}
        muscles = [tuple(r) for r in conn.execute("SELECT * FROM muscle_groups ORDER BY id")]
    return {"ids": ids, "history": snapshot, "muscles": muscles}


def test_migration_from_first_release(tmp_path, previous_release):
    path = tmp_path / "old.db"
    before = make_v1_db(path)
    db.init_db(path)
    with db.connect(path, user_id=claim(path)) as conn:
        ids = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM exercises")}
        # IDs preserved; the face pull keeps its ID under its new name; no duplicates.
        assert ids["Cable Face Pull"] == before["ids"]["Face Pull"] and "Face Pull" not in ids
        assert all(ids[n] == i for n, i in before["ids"].items() if n != "Face Pull")
        assert set(ids) - set(before["ids"]) == {"Cable Face Pull", "Machine Hip Thrust"}
        # History identical, row for row.
        for table, rows in before["history"].items():
            width = len(rows[0])  # later releases only append columns (user_id: the owner, see below)
            assert [tuple(r)[:width] for r in conn.execute(f"SELECT * FROM {table} ORDER BY id")] == rows, table
        # Existing muscle groups unchanged; two added at the end.
        groups = [tuple(r) for r in conn.execute("SELECT * FROM muscle_groups ORDER BY id")]
        assert groups[:len(before["muscles"])] == before["muscles"]
        assert [g[1] for g in groups[len(before["muscles"]):]] == ["Rhomboids", "External Rotators"]

        fp = db.get_exercise(conn, ids["Cable Face Pull"])
        assert (db.progression_rule(fp), fp["weight_increment"], fp["progression_sessions"]) == ("sessions", 7.5, 3)
        assert _muscles(conn, fp["id"])["secondary"] == ["External Rotators", "Rhomboids", "Traps"]
        items = db.get_routine_exercises(conn, routine_id(conn, "Shoulders & Arms (Machines)"))
        assert [i["name"] for i in items][2] == "Cable Face Pull"
        # Equipment defaults replace the untouched weekly rule; customized and plate-loaded rules stay.
        rules = {n: (db.progression_rule(e := db.get_exercise(conn, ids[n])), e["weight_increment"])
                 for n in (DUMBBELL, EZ, SELECTORIZED, "Reverse Pec Deck", "Cable Curl", "Barbell Squat",
                           "Barbell Hip Thrust", "Leg Press", "Seated Calf Raise", "Pull-Up")}
        assert rules == {DUMBBELL: ("time", 5), EZ: ("time", 10), SELECTORIZED: ("sessions", 7.5),
                         "Reverse Pec Deck": ("sessions", 7.5), "Cable Curl": ("time", 2.5),
                         "Barbell Squat": ("manual", 10), "Barbell Hip Thrust": ("manual", 10),
                         "Leg Press": ("manual", 10), "Seated Calf Raise": ("manual", 5), "Pull-Up": ("manual", 0)}
        # Face pull history continues under the new rule: 2 sessions at 40 lb.
        rec = recommend(conn, fp["id"], db.today_local())
        assert (rec.current_load, rec.progress, rec.status) == (40, 2, "hold")
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    assert len(list((tmp_path / "backups").glob("pre-migration-*.db"))) == 1


def test_migration_from_previous_release_respects_edits(tmp_path, monkeypatch):
    """A database already on the plate-loaded release, where the user customized some rules."""
    path = tmp_path / "prev.db"
    make_v1_db(path, customize=False)
    all_but_split = [m for m in db.DATA_MIGRATIONS if m[0] != "personal_split_v1"]  # it sets its own rules
    monkeypatch.setattr(db, "DATA_MIGRATIONS", db.DATA_MIGRATIONS[:1])
    db.init_db(path)
    with db.connect(path) as conn:
        conn.execute("UPDATE exercises SET progression_days = 10 WHERE name = 'Machine Shrug'")
        conn.execute("UPDATE exercises SET progression_mode = 'manual' WHERE name = 'Dumbbell Shrug'")
        conn.execute("UPDATE exercises SET progression_mode = 'auto' WHERE name = 'Leg Press'")
        conn.commit()
    monkeypatch.setattr(db, "DATA_MIGRATIONS", all_but_split)
    db.init_db(path)
    db.init_db(path)  # idempotent
    with db.connect(path, user_id=claim(path)) as conn:
        get = lambda n: db.get_exercise(conn, ex_id(conn, n))  # noqa: E731
        assert (db.progression_rule(get("Machine Shrug")), get("Machine Shrug")["progression_days"]) == ("time", 10)
        assert db.progression_rule(get("Dumbbell Shrug")) == "manual"
        assert db.progression_rule(get("Leg Press")) == "time"
        assert db.progression_rule(get("Leg Extension")) == "sessions"
        assert conn.execute("SELECT COUNT(*) FROM exercises WHERE name LIKE '%face pull%'").fetchone()[0] == 1
        items = db.get_routine_exercises(conn, routine_id(conn, "Shoulders & Arms (Machines)"))
        assert [i["name"] for i in items].count("Cable Face Pull") == 1
    assert len(list((tmp_path / "backups").glob("pre-migration-*.db"))) == 2  # one per migration run


def test_face_pull_migration_when_already_in_template(tmp_path, previous_release):
    """If the user already put face pulls in the template, the reverse pec deck row is left alone."""
    path = tmp_path / "old.db"
    make_v1_db(path)
    with sqlite3.connect(path) as conn:
        rid = conn.execute("SELECT id FROM routines WHERE name = 'Shoulders & Arms (Machines)'").fetchone()[0]
        fp = conn.execute("SELECT id FROM exercises WHERE name = 'Face Pull'").fetchone()[0]
        conn.execute("INSERT INTO routine_exercises(routine_id, exercise_id, exercise_order, target_sets, min_reps, "
                     "max_reps) VALUES (?, ?, 8, 4, 15, 20)", (rid, fp))
    db.init_db(path)
    with db.connect(path, user_id=claim(path)) as conn:
        names = [i["name"] for i in db.get_routine_exercises(conn, routine_id(conn, "Shoulders & Arms (Machines)"))]
        assert names.count("Cable Face Pull") == 1 and "Reverse Pec Deck" in names

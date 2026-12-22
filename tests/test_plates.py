import json
import sqlite3
from pathlib import Path

import pytest

from utils import database as db
from utils import editor, plates
from utils.progression import last_plate_config, recommend

from helpers import D0, claim, day, ex_id, log, routine_id, start_routine

FIXTURES = Path(__file__).resolve().parent / "fixtures"
PLATE_LOADED = ["Incline Machine Chest Press", "Flat Machine Chest Press", "Leg Press", "Standing Calf Raise",
                "Seated Calf Raise", "Machine Hip Thrust"]


def cfg(layout, *sides, base=0, included=False):
    c = plates.empty(layout, base, included)
    c["sides"] = [{plates.plate_key(p): n for p, n in s.items()} for s in sides]
    return c


# --- plate math --------------------------------------------------------------

def test_symmetric_totals_per_side():
    c = cfg("symmetric", {45: 2, 25: 1})
    assert plates.plates_total(c) == 230 and plates.recorded_weight(c) == 230
    assert plates.per_side(c) == [115, 115]
    assert plates.describe(c) == "2×45 + 25 /side"


def test_independent_and_single():
    ind = cfg("independent", {45: 1, 10: 1}, {45: 1})
    assert plates.recorded_weight(ind) == 100 and plates.per_side(ind) == [55, 45]
    assert plates.describe(ind) == "L 45 + 10 · R 45"
    single = cfg("single", {45: 1, 35: 1})
    assert plates.recorded_weight(single) == 80 and plates.per_side(single) is None


def test_base_resistance_only_counted_when_configured():
    assert plates.recorded_weight(cfg("symmetric", {45: 1}, base=75)) == 90
    included = cfg("symmetric", {45: 1}, base=75, included=True)
    assert plates.recorded_weight(included) == 165 and plates.plates_total(included) == 90
    assert plates.describe(included).endswith("+ 75 machine")


def test_adjust_never_negative_and_is_pure():
    c = plates.empty("symmetric")
    c2 = plates.adjust(c, 0, 45, 1)
    assert c["sides"] == [{}] and c2["sides"] == [{"45": 1}]
    assert plates.adjust(c2, 0, 45, -5)["sides"] == [{}]
    assert plates.adjust(c2, 0, 2.5, 1)["sides"] == [{"45": 1, "2.5": 1}]


def test_change_absolute_and_percent():
    assert plates.change(200, 220) == (20, 10.0)
    assert plates.change(200, 190) == (-10, -5.0)
    assert plates.change(None, 100) is None
    assert plates.change(0, 50) == (50, None)


def test_layout_change_starts_empty_and_settings_follow_exercise():
    old = cfg("symmetric", {45: 2})
    assert plates.with_exercise_settings(old, "single", 0, False) == plates.empty("single")
    kept = plates.with_exercise_settings(old, "symmetric", 50, True)
    assert kept["sides"] == old["sides"] and kept["base"] == 50 and kept["base_included"] is True
    assert old["base"] == 0  # input untouched


def test_json_round_trip_and_bad_input():
    c = cfg("independent", {45: 1}, {25: 2})
    assert plates.loads(plates.dumps(c)) == c
    assert plates.loads(None) is None and plates.loads("not json") is None and plates.loads('{"x": 1}') is None


def test_parse_denominations():
    assert plates.parse_denominations("5, 10,25 ,35,45") == [45, 35, 25, 10, 5]
    with pytest.raises(ValueError):
        plates.parse_denominations("45, -5")


# --- migration of an existing (v1) database ----------------------------------

def make_v1_db(path: Path) -> dict:
    """A database exactly as the first release created it, with some history."""
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript((FIXTURES / "schema_v1.sql").read_text())
        db.seed_database(conn, json.loads((FIXTURES / "seed_v1.json").read_text()))
        ids = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM exercises")}
        legs = conn.execute("SELECT id FROM routines WHERE name = 'Legs & Core'").fetchone()["id"]
        conn.execute("""INSERT INTO workout_sessions(id, routine_id, routine_name, workout_date, created_at,
                            updated_at, completed_at, status) VALUES (1, ?, 'Legs & Core', ?, 'x', 'x', 'x',
                            'completed')""", (legs, day(0).isoformat()))
        for order, (name, weight) in enumerate([("Leg Press", 270), ("Standing Calf Raise", 135),
                                                ("Incline Machine Chest Press", 140), ("Leg Extension", 100)], 1):
            cur = conn.execute("INSERT INTO session_exercises(session_id, exercise_id, exercise_order, target_sets) "
                               "VALUES (1, ?, ?, 3)", (ids[name], order))
            for n in (1, 2):
                conn.execute("INSERT INTO set_logs(session_exercise_id, set_number, weight, reps) VALUES (?, ?, ?, 10)",
                             (cur.lastrowid, n, weight))
        conn.commit()
        templates = [tuple(r) for r in conn.execute("SELECT * FROM routine_exercises ORDER BY id")]
    return {"ids": ids, "templates": templates}


def columns(conn, table):
    return [tuple(r)[1:5] for r in conn.execute(f"PRAGMA table_info({table})")]


def test_migrates_existing_database_in_place(tmp_path, previous_release):
    path = tmp_path / "old.db"
    before = make_v1_db(path)
    sets_before = sqlite3.connect(path).execute(
        "SELECT id, session_exercise_id, set_number, weight, reps FROM set_logs ORDER BY id").fetchall()

    db.init_db(path)

    with db.connect(path, user_id=claim(path)) as conn:
        after_ids = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM exercises")}
        after_ids["Face Pull"] = after_ids["Cable Face Pull"]  # renamed in place by face_pull_v1
        assert {n: after_ids[n] for n in before["ids"]} == before["ids"]  # IDs preserved
        assert len(after_ids) == len(before["ids"]) + 2  # Machine Hip Thrust, plus the "Face Pull" alias above
        for name in PLATE_LOADED:
            ex = db.get_exercise(conn, after_ids[name])
            assert ex["loading_type"] == "plate_loaded" and ex["progression_mode"] == "manual", name
            assert ex["base_resistance"] == 0 and ex["include_base_resistance"] == 0
        assert db.get_exercise(conn, after_ids["Standing Calf Raise"])["plate_layout"] == "single"
        assert db.get_exercise(conn, after_ids["Leg Press"])["plate_layout"] == "symmetric"
        for name in ["Machine Shoulder Press", "Incline Dumbbell Press", "EZ-Bar Curl", "Leg Extension",
                     "Barbell Hip Thrust"]:
            assert db.get_exercise(conn, after_ids[name])["loading_type"] == "standard", name
        # History and templates untouched; legacy sets have no inferred plates.
        assert [tuple(r) for r in conn.execute("SELECT id, session_exercise_id, set_number, weight, reps "
                                               "FROM set_logs ORDER BY id")] == sets_before
        assert conn.execute("SELECT COUNT(*) FROM set_logs WHERE plate_config IS NOT NULL").fetchone()[0] == 0
        # Templates untouched except the face pull replacing the reverse pec deck (same row and order).
        expected = [tuple(after_ids["Face Pull"] if (i == 2 and t[2] == before["ids"]["Reverse Pec Deck"]) else v
                          for i, v in enumerate(t)) for t in before["templates"]]
        assert [tuple(r) for r in conn.execute(
            "SELECT re.* FROM routine_exercises re JOIN routines r ON r.id = re.routine_id "
            "WHERE r.user_id IS NOT NULL ORDER BY re.id")] == expected  # the owner's; shared templates are new
        assert expected != before["templates"]
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        migrated_cols = {t: columns(conn, t) for t in ("exercises", "set_logs")}

    backups = list((tmp_path / "backups").glob("pre-migration-*.db"))
    assert len(backups) == 1 and db.validate_backup(backups[0])[0]

    # Same columns as a freshly created database.
    fresh = tmp_path / "fresh.db"
    db.init_db(fresh)
    with db.connect(fresh) as conn:
        assert {t: columns(conn, t) for t in ("exercises", "set_logs")} == migrated_cols
        assert conn.execute("SELECT loading_type FROM exercises WHERE name = 'Leg Press'").fetchone()[0] \
            == "plate_loaded"


def test_migration_runs_once_and_respects_later_edits(tmp_path):
    path = tmp_path / "old.db"
    make_v1_db(path)
    db.init_db(path)
    with db.connect(path) as conn:
        conn.execute("UPDATE exercises SET loading_type = 'standard', progression_mode = 'auto' "
                     "WHERE name = 'Seated Calf Raise'")
        conn.commit()
        count = conn.execute("SELECT COUNT(*) FROM exercises").fetchone()[0]
    db.init_db(path)
    db.init_db(path)
    with db.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM exercises").fetchone()[0] == count
        assert conn.execute("SELECT loading_type FROM exercises WHERE name = 'Seated Calf Raise'").fetchone()[0] \
            == "standard"
    assert len(list((tmp_path / "backups").glob("pre-migration-*.db"))) == 1


def test_legacy_weights_keep_progression_history(tmp_path, previous_release):
    path = tmp_path / "old.db"
    make_v1_db(path)
    db.init_db(path)
    with db.connect(path, user_id=claim(path)) as conn:
        lp = ex_id(conn, "Leg Press")
        rec = recommend(conn, lp, day(30))
        assert (rec.status, rec.current_load, rec.recommended_load) == ("manual", 270, 270)
        assert last_plate_config(conn, lp, day(30)) is None
        sid = start_routine(conn, day(30), "Legs & Core")
        entry = next(e for e in editor.build_model(conn, sid)["exercises"] if e["name"] == "Leg Press")
        assert entry["loader"] is None  # no plates inferred from 270 lb
        assert entry["rows"][0]["weight"] == 270 and entry["rows"][0]["plates"] is None


# --- progression -------------------------------------------------------------

def test_plate_loaded_manual_by_default_with_optional_auto(conn):
    lp = ex_id(conn, "Leg Press")
    log(conn, day(0), lp, [270])
    rec = recommend(conn, lp, day(60))
    assert (rec.status, rec.recommended_load) == ("manual", 270)
    db.save_exercise_settings(conn, lp, {"progression_mode": "auto", "progression_days": 14})
    assert recommend(conn, lp, day(13)).recommended_load == 270
    assert recommend(conn, lp, day(14)).recommended_load == 280  # migrated increment: 5 lb plate per side


def test_other_equipment_uses_its_own_rule(conn):
    for name, when, load in [("Incline Dumbbell Press", 7, 55), ("EZ-Bar Curl", 14, 60)]:
        e = ex_id(conn, name)
        log(conn, day(0), e, [50])
        assert recommend(conn, e, day(when - 1)).recommended_load == 50, name
        assert recommend(conn, e, day(when)).recommended_load == load, name
    machine = ex_id(conn, "Machine Shoulder Press")
    for n in range(3):
        log(conn, day(n), machine, [50])
    assert recommend(conn, machine, day(3)).recommended_load == 57.5


# --- workout editor ----------------------------------------------------------
# Weights are typed directly; the editor no longer builds plates. Plates recorded earlier stay intact.

def _plated_session(conn, when, rir=2) -> int:
    """A completed Leg Press session logged with the plate calculator (3 sets, 2×45 + 25 per side)."""
    sid = db.create_session(conn, when)
    plated = cfg("symmetric", {45: 2, 25: 1})
    db.save_session(conn, sid, when, "", [{"exercise_id": ex_id(conn, "Leg Press"), "target_sets": 3, "sets": [
        {"weight": 230, "reps": 12, "rir": rir, "plate_config": plated} for _ in range(3)]}], complete=True)
    return sid


def test_editing_history_keeps_plates_and_rir(conn):
    sid = _plated_session(conn, day(0))
    model = editor.build_model(conn, sid)
    rows = model["exercises"][0]["rows"]
    assert model["exercises"][0]["loader"] is None
    assert [plates.describe(r["plates"]) for r in rows] == ["2×45 + 25 /side"] * 3
    rows[1]["reps"] = 11            # an unrelated edit
    rows[2]["weight"] = 225         # a typed change: no longer the recorded plates
    editor.finish(conn, model)
    sets = db.get_session(conn, sid)["exercises"][0]["sets"]
    assert [s["rir"] for s in sets] == [2, 2, 2]
    assert [plates.describe(s["plate_config"]) for s in sets[:2]] == ["2×45 + 25 /side"] * 2
    assert sets[2]["weight"] == 225 and sets[2]["plate_config"] is None


@pytest.mark.previous_templates
def test_new_sets_never_carry_plates(conn):
    _plated_session(conn, day(0))
    sid = start_routine(conn, day(7), "Legs & Core")
    model = editor.build_model(conn, sid)
    lp = next(e for e in model["exercises"] if e["name"] == "Leg Press")
    assert lp["loader"] is None
    assert [r["weight"] for r in lp["rows"]] == [230, 230, 230]  # manual progression: last working weight
    assert all(r["plates"] is None for r in lp["rows"])
    lp["rows"][0]["reps"] = 12
    editor.add_row(lp)
    assert lp["rows"][-1] == {"weight": 230, "reps": None, "rir": None, "plates": None}
    editor.finish(conn, model)
    stored = next(e for e in db.get_session(conn, sid)["exercises"] if e["name"] == "Leg Press")["sets"]
    assert stored == [{"set_number": 1, "weight": 230.0, "reps": 12, "rir": None, "plate_config": None}]


def test_programmatic_loader_still_supported(conn):
    entry = editor.new_entry(conn, ex_id(conn, "Leg Press"), day(0), db.create_session(conn, day(0)))
    changed = editor.apply_loader(entry, cfg("symmetric", {45: 1}))
    assert changed == [0, 1, 2] and entry["rows"][0]["weight"] == 90
    assert editor.to_payload({"exercises": [entry]})[0]["sets"][0]["plate_config"]["sides"]


def test_future_exercises_can_be_plate_loaded(conn):
    muscles = {m["name"]: m["id"] for m in db.list_muscle_groups(conn)}
    new = db.create_exercise(conn, dict(
        name="Plate-Loaded Row", equipment="machine", exercise_type="compound", tracking_type="weight_reps",
        weight_increment=10, default_sets=3, min_reps=8, max_reps=12, default_minutes=None, weight_multiplier=1,
        is_unilateral=False, notes="", loading_type="plate_loaded", plate_layout="independent",
        base_resistance=20, include_base_resistance=False, progression_mode="manual", progression_days=7,
    ), [muscles["Upper Back"]])
    assert db.get_exercise(conn, new)["plate_layout"] == "independent"
    with pytest.raises(ValueError):
        db.create_exercise(conn, dict(name="Bad", equipment="machine", exercise_type="cardio",
                                      tracking_type="duration", weight_increment=0, default_sets=1,
                                      weight_multiplier=1, loading_type="plate_loaded"), [muscles["Cardio"]])

from utils import database as db
from utils.progression import describe, established_load, load_history, recommend

from helpers import D0, day, ex_id, log

INCLINE = "Incline Dumbbell Press"
MACHINE = "Machine Shoulder Press"  # selectorized: keeps the weekly auto rule


def test_first_workout_needs_baseline(conn):
    rec = recommend(conn, ex_id(conn, INCLINE), D0)
    assert rec.status == "baseline"
    assert rec.recommended_load is None and rec.current_load is None
    assert "baseline" in describe(rec)


def test_day_6_holds_and_day_7_increases(conn):
    e = ex_id(conn, INCLINE)
    log(conn, day(0), e, [50, 50, 50])
    six = recommend(conn, e, day(6))
    seven = recommend(conn, e, day(7))
    assert (six.status, six.recommended_load) == ("hold", 50)
    assert six.next_increase_on == day(7)
    assert (seven.status, seven.recommended_load) == ("increase", 55)
    assert seven.current_load == 50  # recommendation and actual load stay distinct


def test_missed_weeks_never_stack(conn):
    e = ex_id(conn, INCLINE)
    log(conn, day(0), e, [50])
    assert recommend(conn, e, day(35)).recommended_load == 55


def test_manual_hold_keeps_clock_running(conn):
    e = ex_id(conn, INCLINE)
    log(conn, day(0), e, [50])
    log(conn, day(8), e, [50])  # increase was due but the user held
    rec = recommend(conn, e, day(9))
    assert rec.established_on == day(0)
    assert (rec.status, rec.recommended_load) == ("increase", 55)


def test_increase_resets_clock(conn):
    e = ex_id(conn, INCLINE)
    log(conn, day(0), e, [50])
    log(conn, day(7), e, [55])
    assert recommend(conn, e, day(13)).recommended_load == 55
    assert recommend(conn, e, day(14)).recommended_load == 60


def test_reduction_resets_clock_and_is_allowed(conn):
    e = ex_id(conn, INCLINE)
    log(conn, day(0), e, [50])
    log(conn, day(10), e, [45])
    rec = recommend(conn, e, day(12))
    assert (rec.status, rec.current_load, rec.recommended_load) == ("hold", 45, 45)
    assert recommend(conn, e, day(17)).recommended_load == 50


def test_weekly_chain(conn):
    e = ex_id(conn, INCLINE)
    load = 40
    for week in range(5):
        rec = recommend(conn, e, day(week * 7))
        if week:
            assert rec.recommended_load == load + 5
            load += 5
        log(conn, day(week * 7), e, [load])
    assert recommend(conn, e, day(35)).current_load == 60


def test_mixed_set_loads_use_first_logged_set(conn):
    e = ex_id(conn, INCLINE)
    log(conn, day(0), e, [50, 45, 40])
    assert recommend(conn, e, day(3)).current_load == 50


def test_first_set_number_wins_even_if_earlier_sets_blank(conn):
    e = ex_id(conn, INCLINE)
    sid = db.create_session(conn, day(0))
    db.save_session(conn, sid, day(0), "", [{"exercise_id": e, "target_sets": 3, "sets": [
        {"weight": 60, "reps": None}, {"weight": 50, "reps": 8}, {"weight": 55, "reps": 8}]}], complete=True)
    assert recommend(conn, e, day(1)).current_load == 50


def test_same_day_sessions_ordered_by_id(conn):
    e = ex_id(conn, INCLINE)
    log(conn, day(0), e, [50])
    first = log(conn, day(7), e, [55])
    second = log(conn, day(7), e, [55])
    # The later same-day session sees the earlier one; the earlier one does not see the later one.
    assert recommend(conn, e, day(7), session_id=second).current_load == 55
    rec_first = recommend(conn, e, day(7), session_id=first)
    assert rec_first.current_load == 50 and rec_first.recommended_load == 55


def test_exercise_ids_progress_independently(conn):
    dbp, machine = ex_id(conn, INCLINE), ex_id(conn, MACHINE)
    log(conn, day(0), dbp, [50])
    log(conn, day(5), machine, [120])
    assert recommend(conn, dbp, day(7)).recommended_load == 55
    rec_m = recommend(conn, machine, day(7))
    assert (rec_m.status, rec_m.recommended_load) == ("hold", 120)


def test_custom_sessions_establish_load(conn):
    e = ex_id(conn, INCLINE)
    log(conn, day(0), e, [50], routine=None)
    assert recommend(conn, e, day(7)).recommended_load == 55


def test_drafts_do_not_establish_load(conn):
    e = ex_id(conn, INCLINE)
    log(conn, day(0), e, [50])
    log(conn, day(7), e, [70], complete=False)
    assert recommend(conn, e, day(8)).current_load == 50


def test_backdated_entry_uses_only_prior_records(conn):
    e = ex_id(conn, INCLINE)
    log(conn, day(0), e, [50])
    log(conn, day(14), e, [55])
    assert recommend(conn, e, day(3)).recommended_load == 50     # future (day 14) ignored
    assert recommend(conn, e, day(10)).recommended_load == 55    # only day 0 visible, increase due
    backdated = log(conn, day(10), e, [55])
    # The day-14 session now sees day 10 as the change date.
    pts = load_history(conn, e, day(14), None)
    assert established_load(pts) == (55, day(10))
    assert backdated in {p.session_id for p in pts}


def test_recompute_after_edit_and_delete(conn):
    e = ex_id(conn, INCLINE)
    s0 = log(conn, day(0), e, [50])
    s7 = log(conn, day(7), e, [55])
    assert recommend(conn, e, day(14)).recommended_load == 60
    db.delete_session(conn, s7)
    assert recommend(conn, e, day(14)).recommended_load == 55
    db.save_session(conn, s0, day(0), "", [{"exercise_id": e, "target_sets": 1,
                                            "sets": [{"weight": 40, "reps": 10}]}])
    assert recommend(conn, e, day(14)).current_load == 40


def test_skipped_exercises_ignored(conn):
    e = ex_id(conn, INCLINE)
    log(conn, day(0), e, [50])
    sid = db.create_session(conn, day(3))
    db.save_session(conn, sid, day(3), "", [
        {"exercise_id": e, "target_sets": 1, "skipped": True, "sets": [{"weight": 80, "reps": 5}]},
        {"exercise_id": ex_id(conn, MACHINE), "target_sets": 1, "sets": [{"weight": 100, "reps": 5}]},
    ], complete=True)
    assert recommend(conn, e, day(4)).current_load == 50


def test_zero_increment_disables_progression(conn):
    e = ex_id(conn, INCLINE)
    db.save_exercise_settings(conn, e, {"weight_increment": 0})
    log(conn, day(0), e, [50])
    rec = recommend(conn, e, day(30))
    assert (rec.status, rec.recommended_load) == ("disabled", 50)


def test_small_increment(conn):
    e = ex_id(conn, "Dumbbell Lateral Raise")
    db.save_exercise_settings(conn, e, {"weight_increment": 2.5})
    log(conn, day(0), e, [15])
    assert recommend(conn, e, day(7)).recommended_load == 17.5


def test_bodyweight_and_duration_do_not_auto_progress(conn):
    knee = ex_id(conn, "Hanging Knee Raise")
    log(conn, day(0), knee, [0], reps=12)
    rec = recommend(conn, knee, day(14))
    assert (rec.status, rec.recommended_load, rec.rule) == ("manual", 0, "manual")
    # Explicitly enabling a time rule with an increment turns on added-load progression.
    db.save_exercise_settings(conn, knee, {"progression_mode": "auto", "weight_increment": 5})
    assert recommend(conn, knee, day(14)).recommended_load == 5
    db.save_exercise_settings(conn, knee, {"weight_increment": 0})
    assert recommend(conn, knee, day(14)).status == "disabled"
    assert recommend(conn, ex_id(conn, "Incline Treadmill Walk"), day(14)).status == "not_applicable"


def test_recommendation_does_not_write(conn):
    e = ex_id(conn, INCLINE)
    log(conn, day(0), e, [50])
    before = db.table_counts(conn)
    total = conn.total_changes
    recommend(conn, e, day(7))
    assert db.table_counts(conn) == before
    assert conn.total_changes == total

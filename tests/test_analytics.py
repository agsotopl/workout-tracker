import math

import pytest

from utils import analytics as an
from utils import database as db

from helpers import D0, day, ex_id, log


def test_empty_data(conn):
    assert an.sets_df(conn).empty
    assert an.exercise_progress(conn, 1).empty
    assert an.personal_records(conn, 1) == []
    assert an.recovery_intervals(conn).empty
    assert an.bodyweight_df(conn).empty
    assert an.days_between_workouts(conn).empty
    counts = an.muscle_set_counts(conn)
    assert counts["primary_7d"].sum() == 0 and len(counts) == 19  # conditioning groups excluded
    assert an.workout_frequency(conn)["sessions"].sum() == 0


def test_epley():
    assert an.epley_1rm(100, 1) == 100
    assert an.epley_1rm(100, 10) == pytest.approx(133.333, rel=1e-4)


def test_volume_multiplier_and_e1rm(conn):
    dbp = ex_id(conn, "Incline Dumbbell Press")      # multiplier 2 (pair of dumbbells)
    row = ex_id(conn, "Single-Arm Dumbbell Row")     # multiplier 2 (reps per side)
    leg = ex_id(conn, "Leg Press")                   # multiplier 1
    knee = ex_id(conn, "Hanging Knee Raise")         # bodyweight
    log(conn, day(0), dbp, [50, 45], reps=10)
    log(conn, day(0), row, [60], reps=8)
    log(conn, day(0), leg, [200], reps=12)
    log(conn, day(0), knee, [0], reps=15)
    df = an.sets_df(conn)
    vol = df.groupby("exercise_name")["volume"].sum()
    assert vol["Incline Dumbbell Press"] == 50 * 10 * 2 + 45 * 10 * 2
    assert vol["Single-Arm Dumbbell Row"] == 60 * 8 * 2
    assert vol["Leg Press"] == 200 * 12
    assert vol["Hanging Knee Raise"] == 0
    knee_e1rm = df.loc[df["exercise_name"] == "Hanging Knee Raise", "e1rm"].iloc[0]
    assert math.isnan(knee_e1rm)


def test_exercise_progress_and_prs(conn):
    e = ex_id(conn, "Incline Dumbbell Press")
    log(conn, day(0), e, [50, 50, 45], reps=10)
    log(conn, day(7), e, [55, 55], reps=8)
    prog = an.exercise_progress(conn, e)
    assert list(prog["load"]) == [50, 55]
    assert list(prog["working_sets"]) == [3, 2]
    assert list(prog["total_reps"]) == [30, 16]
    assert prog["volume"].iloc[0] == (50 + 50 + 45) * 10 * 2
    assert prog["best_e1rm"].iloc[1] == pytest.approx(55 * (1 + 8 / 30))
    prs = {p["record"]: p for p in an.personal_records(conn, e)}
    assert prs["Heaviest set"]["value"] == "55 lb x 8"
    assert prs["Heaviest set"]["date"] == day(7)
    assert prs["Most reps in a set"]["value"] == "10 @ 50 lb"
    assert prs["Best session volume"]["date"] == day(0)


def test_muscle_set_counts_no_double_counting(conn):
    e = ex_id(conn, "Incline Dumbbell Press")  # primary chest; secondary front delts, triceps
    as_of = day(40)
    log(conn, day(40), e, [50, 50, 50])        # in 7d window
    log(conn, day(34), e, [50, 50])            # exactly 7 days inclusive window edge: day 34..40
    log(conn, day(33), e, [50])                # outside 7d, inside 30d
    log(conn, day(5), e, [50])                 # outside both
    sq = ex_id(conn, "Barbell Squat")          # two primaries: quads and glutes
    log(conn, day(39), sq, [135, 135])
    c = an.muscle_set_counts(conn, as_of).set_index("muscle")
    assert c.loc["Chest", "primary_7d"] == 5
    assert c.loc["Chest", "primary_30d"] == 6
    assert c.loc["Chest", "secondary_7d"] == 0
    assert c.loc["Triceps", "primary_7d"] == 0 and c.loc["Triceps", "secondary_7d"] == 5
    assert c.loc["Quads", "primary_7d"] == 2 and c.loc["Glutes", "primary_7d"] == 2


def test_drafts_excluded_from_analytics(conn):
    e = ex_id(conn, "Leg Press")
    log(conn, day(0), e, [200], complete=False)
    assert an.sets_df(conn).empty


def test_workout_frequency_and_gaps(conn):
    e = ex_id(conn, "Leg Press")
    today = db.today_local()
    log(conn, today, e, [100])
    log(conn, today, e, [100])
    log(conn, today.fromordinal(today.toordinal() - 3), e, [100])
    freq = an.workout_frequency(conn, weeks=4, as_of=today)
    assert len(freq) == 4 and freq["sessions"].sum() == 3
    assert freq["week_start"].iloc[-1].weekday() == 0
    gaps = an.days_between_workouts(conn)
    assert list(gaps["days_since_previous"].dropna()) == [3]


def test_recovery_intervals(conn):
    e = ex_id(conn, "Leg Extension")
    log(conn, day(0), e, [100])
    log(conn, day(4), e, [100])
    log(conn, day(10), e, [100])
    r = an.recovery_intervals(conn, as_of=day(12)).set_index("muscle")
    assert r.loc["Quads", "last_trained"] == day(10)
    assert r.loc["Quads", "days_since"] == 2
    assert r.loc["Quads", "avg_days_between"] == 5.0
    assert r.loc["Quads", "training_days"] == 3


def test_bodyweight_rolling_without_invented_values(conn):
    db.log_bodyweight(conn, day(0), 180)
    db.log_bodyweight(conn, day(1), 182)
    db.log_bodyweight(conn, day(10), 190)  # big gap: nothing interpolated
    df = an.bodyweight_df(conn)
    assert len(df) == 3
    assert list(df["rolling_7d"]) == [180, 181, 190]

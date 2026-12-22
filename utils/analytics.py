"""Read-only analytics over completed sessions, returned as pandas DataFrames.

Conventions (also shown in the UI):
* Only the signed-in user's completed sessions with at least one logged set or activity count.
  Paused drafts are ignored.
* Volume = weight x reps x the exercise's weight_multiplier (lb). Loads are logged per dumbbell
  and reps per side for unilateral work, so the multiplier (usually 2 for dumbbell pairs and
  unilateral movements) turns the logged numbers into total pounds moved.
* Estimated 1RM uses Epley: weight x (1 + reps / 30). It is an estimate, computed only for
  weighted (weight_reps) sets with weight > 0, in the logged load convention (per dumbbell).
* Muscle set counts credit each set once to every *primary* muscle of the exercise.
  Secondary involvement is reported in a separate column and never added to the primary count.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Optional

import pandas as pd

from utils import database as db
from utils.database import to_date, today_local

SET_COLUMNS = ["session_id", "workout_date", "routine_name", "exercise_id", "exercise_name", "tracking_type",
               "exercise_order", "set_number", "weight", "reps", "rir", "weight_multiplier"]


def epley_1rm(weight: float, reps: int) -> float:
    if reps <= 1:
        return float(weight)
    return float(weight) * (1 + reps / 30)


def sets_df(conn, exercise_id: Optional[int] = None, start=None, end=None) -> pd.DataFrame:
    """One row per logged set in completed sessions, with volume and e1RM columns."""
    where, params = ["s.user_id = ?", "s.status = 'completed'", "se.skipped = 0"], [db.uid(conn)]
    if exercise_id:
        where.append("se.exercise_id = ?")
        params.append(exercise_id)
    if start:
        where.append("s.workout_date >= ?")
        params.append(to_date(start).isoformat())
    if end:
        where.append("s.workout_date <= ?")
        params.append(to_date(end).isoformat())
    rows = conn.execute(
        f"""SELECT s.id AS session_id, s.workout_date, s.routine_name, e.id AS exercise_id,
                   e.name AS exercise_name, e.tracking_type, se.exercise_order, l.set_number, l.weight, l.reps,
                   l.rir, COALESCE(us.weight_multiplier, e.weight_multiplier) AS weight_multiplier
            FROM set_logs l
            JOIN session_exercises se ON se.id = l.session_exercise_id
            JOIN workout_sessions s ON s.id = se.session_id
            JOIN exercises e ON e.id = se.exercise_id
            {db.settings_join(user="s.user_id")}
            WHERE {" AND ".join(where)}
            ORDER BY s.workout_date, s.id, se.exercise_order, l.set_number""",
        params,
    ).fetchall()
    df = pd.DataFrame([dict(r) for r in rows], columns=SET_COLUMNS)
    df["workout_date"] = pd.to_datetime(df["workout_date"])
    df["weight"] = df["weight"].astype(float)
    df["reps"] = df["reps"].astype(int)
    df["volume"] = df["weight"] * df["reps"] * df["weight_multiplier"].astype(float)
    weighted = (df["tracking_type"] == "weight_reps") & (df["weight"] > 0)
    df["e1rm"] = [epley_1rm(w, r) if ok else float("nan")
                  for w, r, ok in zip(df["weight"], df["reps"], weighted)]
    return df


def exercise_progress(conn, exercise_id: int) -> pd.DataFrame:
    """Per-session summary for one exercise. ``load`` is the representative (first-set) load."""
    df = sets_df(conn, exercise_id=exercise_id)
    cols = ["workout_date", "session_id", "load", "top_weight", "working_sets", "total_reps", "reps",
            "volume", "best_e1rm"]
    if df.empty:
        return pd.DataFrame(columns=cols)
    out = (
        df.groupby(["workout_date", "session_id"], sort=True)
        .agg(load=("weight", "first"), top_weight=("weight", "max"), working_sets=("set_number", "count"),
             total_reps=("reps", "sum"), reps=("reps", lambda r: " / ".join(str(x) for x in r)),
             volume=("volume", "sum"), best_e1rm=("e1rm", "max"))
        .reset_index()
    )
    return out[cols]


def personal_records(conn, exercise_id: int) -> list[dict]:
    """Heaviest set, best estimated 1RM, most reps in a set, best session volume."""
    df = sets_df(conn, exercise_id=exercise_id)
    if df.empty:
        return []
    records = []
    heavy = df.sort_values(["weight", "reps", "workout_date"], ascending=[False, False, True]).iloc[0]
    records.append({"record": "Heaviest set", "value": f"{heavy.weight:g} lb x {heavy.reps}",
                    "date": heavy.workout_date.date()})
    if df["e1rm"].notna().any():
        best = df.loc[df["e1rm"].idxmax()]
        records.append({"record": "Best estimated 1RM (Epley)", "value": f"{best.e1rm:.1f} lb",
                        "date": best.workout_date.date(), "from": f"{best.weight:g} x {best.reps}"})
    most = df.sort_values(["reps", "weight"], ascending=[False, False]).iloc[0]
    records.append({"record": "Most reps in a set", "value": f"{most.reps} @ {most.weight:g} lb",
                    "date": most.workout_date.date()})
    per_session = df.groupby(["session_id", "workout_date"])["volume"].sum().reset_index()
    if per_session["volume"].max() > 0:
        top = per_session.loc[per_session["volume"].idxmax()]
        records.append({"record": "Best session volume", "value": f"{top.volume:,.0f} lb",
                        "date": top.workout_date.date()})
    return records


def muscle_set_counts(conn, as_of: Optional[date] = None, windows=(7, 30)) -> pd.DataFrame:
    """Working sets per muscle over rolling windows ending on ``as_of`` (inclusive).

    A window of N days covers as_of - (N-1) ... as_of. Primary and secondary counts are separate.
    """
    as_of = to_date(as_of or today_local())
    longest = max(windows)
    start = as_of - timedelta(days=longest - 1)
    rows = conn.execute(
        """SELECT s.workout_date, m.name AS muscle, m.body_region, m.id AS muscle_id, x.involvement,
                  COUNT(l.id) AS sets
           FROM set_logs l
           JOIN session_exercises se ON se.id = l.session_exercise_id
           JOIN workout_sessions s ON s.id = se.session_id
           JOIN exercise_muscles x ON x.exercise_id = se.exercise_id
           JOIN muscle_groups m ON m.id = x.muscle_id
           WHERE s.user_id = ? AND s.status = 'completed' AND se.skipped = 0 AND s.workout_date BETWEEN ? AND ?
           GROUP BY s.workout_date, m.id, x.involvement""",
        (db.uid(conn), start.isoformat(), as_of.isoformat()),
    ).fetchall()
    muscles = conn.execute(
        "SELECT id AS muscle_id, name AS muscle, body_region FROM muscle_groups "
        "WHERE body_region != 'Conditioning' ORDER BY id"
    ).fetchall()
    out = pd.DataFrame([dict(m) for m in muscles])
    df = pd.DataFrame([dict(r) for r in rows],
                      columns=["workout_date", "muscle", "body_region", "muscle_id", "involvement", "sets"])
    df["workout_date"] = pd.to_datetime(df["workout_date"])
    for n in windows:
        lo = pd.Timestamp(as_of - timedelta(days=n - 1))
        recent = df[df["workout_date"] >= lo]
        for inv in ("primary", "secondary"):
            counts = recent[recent["involvement"] == inv].groupby("muscle_id")["sets"].sum()
            out[f"{inv}_{n}d"] = out["muscle_id"].map(counts).fillna(0).astype(int)
    return out.drop(columns=["muscle_id"])


def workout_frequency(conn, weeks: int = 12, as_of: Optional[date] = None) -> pd.DataFrame:
    """Completed sessions per week (weeks start Monday), including weeks with zero workouts."""
    as_of = to_date(as_of or today_local())
    this_monday = as_of - timedelta(days=as_of.weekday())
    first = this_monday - timedelta(weeks=weeks - 1)
    rows = conn.execute(
        f"SELECT workout_date FROM workout_sessions s WHERE s.user_id = ? AND status = 'completed' "
        f"AND {db.performed_sql()} AND workout_date BETWEEN ? AND ?",
        (db.uid(conn), first.isoformat(), as_of.isoformat()),
    ).fetchall()
    counts: dict[date, int] = {}
    for r in rows:
        d = to_date(r["workout_date"])
        week = d - timedelta(days=d.weekday())
        counts[week] = counts.get(week, 0) + 1
    week_starts = [first + timedelta(weeks=i) for i in range(weeks)]
    return pd.DataFrame({"week_start": pd.to_datetime(week_starts),
                         "sessions": [counts.get(w, 0) for w in week_starts]})


def recovery_intervals(conn, as_of: Optional[date] = None) -> pd.DataFrame:
    """Per primary muscle: last trained date, days since, and average days between training days."""
    as_of = to_date(as_of or today_local())
    rows = conn.execute(
        """SELECT DISTINCT m.name AS muscle, s.workout_date
           FROM session_exercises se
           JOIN workout_sessions s ON s.id = se.session_id
           JOIN exercise_muscles x ON x.exercise_id = se.exercise_id AND x.involvement = 'primary'
           JOIN muscle_groups m ON m.id = x.muscle_id
           WHERE s.user_id = ? AND s.status = 'completed' AND se.skipped = 0 AND s.workout_date <= ?
             AND (EXISTS (SELECT 1 FROM set_logs l WHERE l.session_exercise_id = se.id)
                  OR EXISTS (SELECT 1 FROM activity_logs a WHERE a.session_exercise_id = se.id))
           ORDER BY m.id, s.workout_date""",
        (db.uid(conn), as_of.isoformat()),
    ).fetchall()
    cols = ["muscle", "last_trained", "days_since", "avg_days_between", "training_days"]
    if not rows:
        return pd.DataFrame(columns=cols)
    df = pd.DataFrame([dict(r) for r in rows])
    df["workout_date"] = pd.to_datetime(df["workout_date"])
    out = []
    for muscle, g in df.groupby("muscle", sort=False):
        dates = g["workout_date"].sort_values()
        gaps = dates.diff().dt.days.dropna()
        out.append({"muscle": muscle, "last_trained": dates.iloc[-1].date(),
                    "days_since": (as_of - dates.iloc[-1].date()).days,
                    "avg_days_between": round(gaps.mean(), 1) if len(gaps) else None,
                    "training_days": len(dates)})
    return pd.DataFrame(out, columns=cols)


def days_between_workouts(conn) -> pd.DataFrame:
    """Rest days between consecutive distinct workout dates."""
    rows = conn.execute(
        f"SELECT DISTINCT workout_date FROM workout_sessions s WHERE s.user_id = ? AND status = 'completed' "
        f"AND {db.performed_sql()} ORDER BY workout_date", (db.uid(conn),)
    ).fetchall()
    dates = pd.to_datetime(pd.Series([r["workout_date"] for r in rows], dtype="object"))
    return pd.DataFrame({"workout_date": dates, "days_since_previous": dates.diff().dt.days})


def bodyweight_df(conn) -> pd.DataFrame:
    """Logged bodyweights with a 7-day rolling mean over the entries that exist (no interpolation)."""
    rows = conn.execute("SELECT log_date, weight FROM bodyweight_logs WHERE user_id = ? ORDER BY log_date",
                        (db.uid(conn),)).fetchall()
    df = pd.DataFrame([dict(r) for r in rows], columns=["log_date", "weight"])
    df["log_date"] = pd.to_datetime(df["log_date"])
    df["weight"] = df["weight"].astype(float)
    if df.empty:
        df["rolling_7d"] = pd.Series(dtype=float)
        return df
    df["rolling_7d"] = df.set_index("log_date")["weight"].rolling("7D", min_periods=1).mean().to_numpy()
    return df

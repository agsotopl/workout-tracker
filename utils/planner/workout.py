"""Turn a validated plan into the app's normal in-memory workout (the same editor model a routine produces).

Nothing is written: the workout is saved only through Finish, Pause & save or Discard, like any other.
Weights come from the user's own progression engine (``editor.new_entry``). For a "light" session the one
deterministic adjustment is one increment below the recommended weight, using that user's increment.
"""
from __future__ import annotations

from utils import database as db
from utils import editor
from utils.planner.validate import CheckedWorkout


def lighten(conn, entry: dict) -> None:
    """One step lighter than the progression engine's weight (that user's increment), never below zero."""
    step = float(db.get_exercise(conn, entry["exercise_id"])["weight_increment"] or 0)
    for row in entry["rows"]:
        if row["weight"] is not None and step > 0 and row["weight"] - step >= 0:
            row["weight"] = round(row["weight"] - step, 2)


def to_model(conn, workout: CheckedWorkout, workout_date=None) -> dict:
    """An editor model for ``workout``: a custom workout titled like the plan, with its exercises, sets and rep
    ranges, the user's prefilled weights, and the plan's exercise limit."""
    model = editor.new_model(conn, None, workout_date or db.today_local())
    model["routine_name"] = workout.title
    model["max_exercises"] = workout.max_exercises
    for e in workout.exercises:
        targets = {"tracking_type": e["tracking"], "target_sets": e["sets"], "min_reps": e["min_reps"],
                   "max_reps": e["max_reps"], "target_minutes": e["duration_minutes"]}
        entry = editor.new_entry(conn, e["exercise_id"], model["date"], None, targets=targets)
        if workout.intensity == "light" and e["tracking"] != "duration":
            lighten(conn, entry)
        model["exercises"].append(entry)
    return model

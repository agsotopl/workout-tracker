"""The training data sent with a planning request: only the signed-in user's own records, read through their
user-bound connection (so another person's data can't be included), and only what planning needs.

Never included: names or any account details, passwords, tokens, keys, workout or exercise notes, friends'
data. Exercise limits and the default split come from the user's own saved routines, not from the prompt.
"""
from __future__ import annotations

import statistics
from collections import Counter
from datetime import timedelta

from utils import analytics, database as db
from utils.planner.schema import Questionnaire

RECENT_DAYS = 30
RECENT_WORKOUTS = 10


def _regions(conn) -> dict[int, str]:
    """Primary body region per exercise (the first primary muscle's region)."""
    rows = conn.execute("""SELECT x.exercise_id, m.body_region FROM exercise_muscles x
                           JOIN muscle_groups m ON m.id = x.muscle_id
                           WHERE x.involvement = 'primary' ORDER BY x.exercise_id, m.id""").fetchall()
    out: dict[int, str] = {}
    for r in rows:
        out.setdefault(r["exercise_id"], r["body_region"])
    return out


def eligible_catalog(conn) -> dict[int, dict]:
    """The exercises Claude may choose from: active in the shared catalog and available at this user's gym."""
    regions = _regions(conn)
    return {e["id"]: {"id": e["id"], "name": e["name"], "equipment": e["equipment"], "type": e["exercise_type"],
                      "tracking": e["tracking_type"], "region": regions.get(e["id"], "Other"),
                      "primary_muscles": e["primary_muscles"] or "", "secondary_muscles": e["secondary_muscles"] or ""}
            for e in db.list_exercises(conn, available=True)}


def _routine_region(conn, routine_id: int, regions: dict[int, str]) -> str:
    items = [i for i in db.get_routine_exercises(conn, routine_id) if i["tracking_type"] != "duration"]
    legs = sum(1 for i in items if regions.get(i["exercise_id"]) == "Legs")
    return "lower_body" if items and legs * 2 > len(items) else "upper_body"


def user_limits(conn) -> dict:
    """Most weight/bodyweight exercises per workout, from this user's own routines: the largest limit among
    their leg routines (lower body) and among the rest (upper body); the app default when they have none.
    Also the typical number of exercises they program, as guidance."""
    regions = _regions(conn)
    limits = {"upper_body": [], "lower_body": []}
    counts = {"upper_body": [], "lower_body": []}
    for r in db.list_routines(conn):
        if not r["resistance_count"]:
            continue
        kind = _routine_region(conn, r["id"], regions)
        limits[kind].append(r["max_exercises"])
        counts[kind].append(r["resistance_count"])
    return {
        "upper_body_max": max(limits["upper_body"], default=db.MAX_EXERCISES),
        "lower_body_max": max(limits["lower_body"], default=db.MAX_EXERCISES),
        "upper_body_typical": round(statistics.median(counts["upper_body"])) if counts["upper_body"] else None,
        "lower_body_typical": round(statistics.median(counts["lower_body"])) if counts["lower_body"] else None,
        "cardio_and_mobility_count_toward_limit": False,
    }


def workout_kind(exercise_ids, catalog: dict[int, dict]) -> str:
    """lower_body when most of a workout's weight/bodyweight exercises are leg exercises."""
    lifts = [catalog[i] for i in exercise_ids if i in catalog and catalog[i]["tracking"] != "duration"]
    legs = sum(1 for e in lifts if e["region"] == "Legs")
    return "lower_body" if lifts and legs * 2 > len(lifts) else "upper_body"


def _split(conn) -> list[dict]:
    split = []
    for r in db.list_routines(conn):
        items = db.get_routine_exercises(conn, r["id"])
        split.append({"name": r["name"], "order_in_rotation": r["sequence_order"],
                      "max_exercises": r["max_exercises"],
                      "exercises": [{"exercise_id": i["exercise_id"], "name": i["name"], "sets": i["target_sets"],
                                     "min_reps": i["min_reps"], "max_reps": i["max_reps"],
                                     "minutes": i["target_minutes"]} for i in items]})
    return split


def _recent_workouts(conn, today) -> list[dict]:
    out = []
    for s in db.list_sessions(conn, start=today - timedelta(days=RECENT_DAYS))[:RECENT_WORKOUTS]:
        detail = db.get_session(conn, s["id"])
        exercises = []
        for ex in detail["exercises"]:
            if ex["skipped"] or not (ex["sets"] or ex["activity"]):
                continue
            entry = {"exercise_id": ex["exercise_id"], "name": ex["name"]}
            if ex["sets"]:
                entry["sets"] = [f"{x['weight']:g} lb x {x['reps']}" for x in ex["sets"]]
            else:
                entry["minutes"] = ex["activity"]["duration_minutes"]
            exercises.append(entry)
        out.append({"date": s["workout_date"], "routine": s["routine_name"], "exercises": exercises})
    return out


def _muscles(conn, today) -> list[dict]:
    sets = analytics.muscle_set_counts(conn, as_of=today)
    recovery = {r["muscle"]: r for r in analytics.recovery_intervals(conn, as_of=today).to_dict("records")}
    out = []
    for r in sets.to_dict("records"):
        rec = recovery.get(r["muscle"])
        out.append({"muscle": r["muscle"], "region": r["body_region"], "primary_sets_7d": int(r["primary_7d"]),
                    "primary_sets_30d": int(r["primary_30d"]),
                    "days_since_trained": int(rec["days_since"]) if rec else None})
    return out


def _volume(conn, today) -> dict:
    df = analytics.sets_df(conn, start=today - timedelta(days=27), end=today)
    week = df[df["workout_date"] >= str(today - timedelta(days=6))]
    return {"working_sets_7d": int(len(week)), "working_sets_28d": int(len(df)),
            "volume_lb_7d": round(float(week["volume"].sum())), "volume_lb_28d": round(float(df["volume"].sum()))}


def _preferred(conn, today, catalog) -> list[str]:
    df = analytics.sets_df(conn, start=today - timedelta(days=90), end=today)
    counts = Counter(df.drop_duplicates(["session_id", "exercise_id"])["exercise_id"])
    return [catalog[i]["name"] for i, _ in counts.most_common(10) if i in catalog]


def build_context(conn, answers: Questionnaire) -> dict:
    """Structured request data for this user and today's answers."""
    today = db.today_local()
    catalog = eligible_catalog(conn)
    muscles = {m["name"] for m in db.list_muscle_groups(conn)}
    nxt = db.next_routine(conn)
    return {
        "today": {"date": today.isoformat(), "weekday": today.strftime("%A")},
        "profile": {
            "training_goals": db.get_preferences(conn).get("training_goals") or "",
            "default_split": _split(conn),
            "next_routine_in_rotation": nxt["name"] if nxt else None,
            "exercise_limits": user_limits(conn),
            "frequently_performed_exercises": _preferred(conn, today, catalog),
        },
        "recent_completed_workouts": _recent_workouts(conn, today),
        "muscle_recovery": _muscles(conn, today),
        "recent_volume": _volume(conn, today),
        "questionnaire": {**answers.model_dump(exclude={"notes"}),
                          "muscles_wanted": [m for m in answers.muscles_wanted if m in muscles],
                          "muscles_to_avoid": [m for m in answers.muscles_to_avoid if m in muscles]},
        "user_notes": answers.notes,
        "exercise_catalog": list(catalog.values()),
    }

"""Equipment-specific load progression, derived purely from completed workout history.

Rules (see README "Progression"):
* Each exercise ID progresses independently. Reps and RIR never affect the recommendation.
* A session's *representative load* (working weight) for an exercise is the weight of its first logged
  set (lowest set number) in that exercise's first occurrence in the session.
* Walking completed sessions chronologically (workout date, then session ID): the first representative
  load is the baseline; any later change (up or down) becomes the new established load and restarts the
  count; the same load continues it. Sessions without the exercise (or with it skipped) never count.
* Three rules, configured per exercise:
  - time: once ``progression_days`` days have passed since the load was established, recommend
    established load + one increment.
  - sessions: once ``progression_sessions`` distinct completed sessions were performed at the established
    load (the first session at a new load is session 1), recommend established load + one increment.
  - manual: always recommend the established load; with a review reminder, flag the exercise once
    ``progression_days`` have passed.
  Never more than one increment however long the gap; holding after becoming eligible keeps the
  increase recommended. Increment 0 disables automatic increases.
* Only sessions strictly before the reference (earlier date, or same date with smaller ID)
  are considered, so backdated entries never see the future, and edits/deletes are picked up
  automatically because nothing is cached or written.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional

from utils import database as db
from utils import plates
from utils.database import to_date

PROGRESSION_DAYS = 7
_FAR_FUTURE_ID = 2 ** 62


@dataclass(frozen=True)
class LoadPoint:
    workout_date: date
    session_id: int
    load: float


@dataclass(frozen=True)
class Recommendation:
    exercise_id: int
    status: str  # baseline | increase | hold | disabled | manual | review | not_applicable
    current_load: Optional[float]      # established load from history (None before first workout)
    recommended_load: Optional[float]  # what to try next; never stored
    increment: float
    established_on: Optional[date]     # date the current load was first used (count start)
    last_load: Optional[float]         # representative load of the most recent prior session
    last_date: Optional[date]
    next_increase_on: Optional[date]   # time rule (and manual review) only
    rule: str = "time"                 # time | sessions | manual
    interval: int = PROGRESSION_DAYS   # days (time, manual review) or sessions
    progress: Optional[int] = None     # days elapsed or sessions completed at the current load
    sessions_at_load: int = 0
    review: bool = False               # manual rule with a review reminder

    @property
    def is_increase(self) -> bool:
        return self.status == "increase"

    @property
    def unit(self) -> str:
        return "sessions" if self.rule == "sessions" else "days"

    @property
    def next_available(self) -> Optional[float]:
        """The next weight step up from the established load (shown even when not yet recommended)."""
        if self.current_load is None or self.increment <= 0:
            return None
        return round(self.current_load + self.increment, 2)


def load_history(conn, exercise_id: int, before_date=None, before_session_id: Optional[int] = None) -> list[LoadPoint]:
    """Representative loads from completed sessions, chronological, strictly before the reference."""
    params: list = [db.uid(conn), exercise_id]
    cutoff = ""
    if before_date is not None:
        ref = to_date(before_date).isoformat()
        sid = before_session_id if before_session_id is not None else _FAR_FUTURE_ID
        cutoff = "AND (s.workout_date < ? OR (s.workout_date = ? AND s.id < ?))"
        params += [ref, ref, sid]
    rows = conn.execute(
        f"""SELECT s.id, s.workout_date, l.weight
            FROM workout_sessions s
            JOIN session_exercises se ON se.session_id = s.id
            JOIN set_logs l ON l.session_exercise_id = se.id
            WHERE s.user_id = ? AND s.status = 'completed' AND se.exercise_id = ? AND se.skipped = 0 {cutoff}
            ORDER BY s.workout_date, s.id, se.exercise_order, l.set_number""",
        params,
    ).fetchall()
    points: list[LoadPoint] = []
    seen: set[int] = set()
    for r in rows:
        if r["id"] in seen:
            continue
        seen.add(r["id"])
        points.append(LoadPoint(to_date(r["workout_date"]), r["id"], float(r["weight"])))
    return points


def established_load(points: list[LoadPoint]) -> tuple[Optional[float], Optional[date]]:
    """Current established load and the date it was first used."""
    current, since, _ = current_run(points)
    return current, since


def current_run(points: list[LoadPoint]) -> tuple[Optional[float], Optional[date], int]:
    """Established load, the date it started and how many sessions have used it (resets on any change)."""
    current: Optional[float] = None
    since: Optional[date] = None
    count = 0
    for p in points:
        if current is None or round(p.load, 2) != round(current, 2):
            current, since, count = p.load, p.workout_date, 0
        count += 1
    return current, since, count


def recommend_from_history(exercise_id: int, points: list[LoadPoint], increment: float, as_of,
                           mode: str = "auto", interval_days: int = PROGRESSION_DAYS, basis: str = "days",
                           interval_sessions: int = 3, review: bool = False) -> Recommendation:
    as_of = to_date(as_of)
    current, since, count = current_run(points)
    last = points[-1] if points else None
    rule = "manual" if mode == "manual" else ("sessions" if basis == "sessions" else "time")
    interval = interval_sessions if rule == "sessions" else interval_days
    common = dict(exercise_id=exercise_id, current_load=current, increment=increment, established_on=since,
                  last_load=last.load if last else None, last_date=last.workout_date if last else None,
                  rule=rule, interval=interval, sessions_at_load=count, review=rule == "manual" and review)
    if current is None:
        return Recommendation(status="baseline", recommended_load=None, next_increase_on=None, **common)
    days = (as_of - since).days
    due_on = since + timedelta(days=interval_days)
    if rule == "manual":
        if not review:
            return Recommendation(status="manual", recommended_load=current, next_increase_on=None, **common)
        return Recommendation(status="review" if days >= interval_days else "manual", recommended_load=current,
                              next_increase_on=due_on, progress=days, **common)
    progress = count if rule == "sessions" else days
    if increment <= 0:
        return Recommendation(status="disabled", recommended_load=current, next_increase_on=None,
                              progress=progress, **common)
    eligible = progress >= interval
    return Recommendation(status="increase" if eligible else "hold",
                          recommended_load=round(current + increment, 2) if eligible else current,
                          next_increase_on=due_on if rule == "time" else None, progress=progress, **common)


def recommend(conn, exercise_id: int, as_of, session_id: Optional[int] = None) -> Recommendation:
    """Recommendation for an exercise in a session dated ``as_of`` (``session_id`` excludes itself
    and any later same-day sessions)."""
    ex = db.get_exercise(conn, exercise_id)  # with this user's own progression settings
    if ex is None:
        raise ValueError(f"Exercise {exercise_id} not found.")
    points = load_history(conn, exercise_id, as_of, session_id)
    if ex["tracking_type"] == "duration":
        return Recommendation(exercise_id, "not_applicable", None, None, 0.0, None, None,
                              points[-1].workout_date if points else None, None, rule="manual")
    # Bodyweight movements only progress external load when the user sets an increment > 0.
    return recommend_from_history(exercise_id, points, float(ex["weight_increment"]), as_of,
                                  ex["progression_mode"], int(ex["progression_days"]), ex["progression_basis"],
                                  int(ex["progression_sessions"]), bool(ex["progression_review"]))


def last_performance(conn, exercise_id: int, before_date, before_session_id: Optional[int] = None) -> Optional[dict]:
    """Sets (or activity) from the most recent completed session before the reference."""
    ref = to_date(before_date).isoformat()
    sid = before_session_id if before_session_id is not None else _FAR_FUTURE_ID
    row = conn.execute(
        """SELECT s.id AS session_id, s.workout_date, se.id AS se_id
           FROM workout_sessions s JOIN session_exercises se ON se.session_id = s.id
           WHERE s.user_id = ? AND s.status = 'completed' AND se.exercise_id = ? AND se.skipped = 0
             AND (s.workout_date < ? OR (s.workout_date = ? AND s.id < ?))
             AND (EXISTS (SELECT 1 FROM set_logs l WHERE l.session_exercise_id = se.id)
                  OR EXISTS (SELECT 1 FROM activity_logs a WHERE a.session_exercise_id = se.id))
           ORDER BY s.workout_date DESC, s.id DESC, se.exercise_order LIMIT 1""",
        (db.uid(conn), exercise_id, ref, ref, sid),
    ).fetchone()
    if row is None:
        return None
    sets = conn.execute("SELECT weight, reps, rir FROM set_logs WHERE session_exercise_id = ? ORDER BY set_number",
                        (row["se_id"],)).fetchall()
    act = conn.execute("SELECT duration_minutes, average_heart_rate FROM activity_logs WHERE session_exercise_id = ?",
                       (row["se_id"],)).fetchone()
    return {"date": to_date(row["workout_date"]), "sets": [dict(s) for s in sets], "activity": dict(act) if act else None}


def last_session_weights(conn, exercise_ids, before_date, before_session_id: Optional[int] = None
                         ) -> dict[int, list[float]]:
    """For each exercise, the weights it was logged with in its most recent completed session before the
    reference (same rule as ``load_history``), in set order. One query for the whole workout.

    Only completed workouts in which the exercise has a logged set count, so paused, discarded, empty and
    the current workout are never used. Exercises without such a session are absent from the result.
    Weights are as recorded (per dumbbell, total plate load, stack weight)."""
    ids = sorted({int(i) for i in exercise_ids})
    if not ids:
        return {}
    ref = to_date(before_date).isoformat()
    sid = before_session_id if before_session_id is not None else _FAR_FUTURE_ID
    rows = conn.execute(
        f"""WITH done AS (
              SELECT se.exercise_id, s.id AS session_id,
                     ROW_NUMBER() OVER (PARTITION BY se.exercise_id
                                        ORDER BY s.workout_date DESC, s.id DESC) AS recency
              FROM workout_sessions s JOIN session_exercises se ON se.session_id = s.id
              WHERE s.user_id = ? AND s.status = 'completed' AND se.skipped = 0
                AND se.exercise_id IN ({", ".join("?" * len(ids))})
                AND (s.workout_date < ? OR (s.workout_date = ? AND s.id < ?))
                AND EXISTS (SELECT 1 FROM set_logs l WHERE l.session_exercise_id = se.id)
              GROUP BY se.exercise_id, s.id)
            SELECT d.exercise_id, l.weight
            FROM done d
            JOIN session_exercises se ON se.session_id = d.session_id AND se.exercise_id = d.exercise_id
            JOIN set_logs l ON l.session_exercise_id = se.id
            WHERE d.recency = 1
            ORDER BY d.exercise_id, se.exercise_order, l.set_number""",
        (db.uid(conn), *ids, ref, ref, sid),
    ).fetchall()
    out: dict[int, list[float]] = {}
    for r in rows:
        out.setdefault(r["exercise_id"], []).append(float(r["weight"]))
    return out


def last_plate_config(conn, exercise_id: int, before_date, before_session_id: Optional[int] = None) -> Optional[dict]:
    """Plates of the most recent completed session's first plate-tracked set (its working load),
    looking only at sessions before the reference."""
    ref = to_date(before_date).isoformat()
    sid = before_session_id if before_session_id is not None else _FAR_FUTURE_ID
    row = conn.execute(
        """SELECT l.plate_config FROM set_logs l
           JOIN session_exercises se ON se.id = l.session_exercise_id
           JOIN workout_sessions s ON s.id = se.session_id
           WHERE s.user_id = ? AND s.status = 'completed' AND se.exercise_id = ? AND l.plate_config IS NOT NULL
             AND (s.workout_date < ? OR (s.workout_date = ? AND s.id < ?))
           ORDER BY s.workout_date DESC, s.id DESC, se.exercise_order, l.set_number LIMIT 1""",
        (db.uid(conn), exercise_id, ref, ref, sid),
    ).fetchone()
    return plates.loads(row["plate_config"]) if row else None


RULE_LABELS = {"time": "Time-based", "sessions": "Session-based", "manual": "Manual"}


def rule_text(rec: Recommendation) -> str:
    """Mode and interval, e.g. 'Session-based · every 3 sessions'."""
    label = RULE_LABELS[rec.rule]
    if rec.rule == "manual":
        return label + (f" · review every {rec.interval} days" if rec.review else "")
    return f"{label} · every {rec.interval} {rec.unit}"


def progress_text(rec: Recommendation) -> str:
    """Progress toward the next increase, e.g. '2 of 3 sessions' ('' when not applicable)."""
    if rec.progress is None or rec.current_load is None or rec.status == "disabled":
        return ""
    unit = rec.unit if rec.interval != 1 else rec.unit[:-1]
    if rec.progress >= rec.interval:
        done = "review due" if rec.status == "review" else "increase due"
        return f"{rec.interval} of {rec.interval} {unit} · {done}"
    return f"{rec.progress} of {rec.interval} {unit}"


def describe(rec: Recommendation) -> str:
    """Short human-readable recommendation line."""
    if rec.status == "not_applicable":
        return "Duration-based: log minutes."
    if rec.status == "baseline":
        return "First time: enter a baseline weight."
    load = f"{_fmt(rec.recommended_load)} lb"
    if rec.status == "increase":
        held = (f"{rec.sessions_at_load} session{'s' if rec.sessions_at_load != 1 else ''}" if rec.rule == "sessions"
                else f"since {rec.established_on:%b %d}")
        return f"Recommended {load} (+{_fmt(rec.increment)} lb; {_fmt(rec.current_load)} lb {held})"
    if rec.status == "disabled":
        return f"Recommended {load} (no increment set)"
    if rec.status == "review":
        nxt = f": consider {_fmt(rec.next_available)} lb" if rec.next_available else ""
        return f"Last working load {load} (review due{nxt})"
    if rec.status == "manual":
        return f"Last working load {load} (manual progression)"
    if rec.rule == "sessions":
        left = rec.interval - (rec.progress or 0)
        return f"Recommended {load} (increase after {left} more session{'s' if left != 1 else ''})"
    return f"Recommended {load} (increase due {rec.next_increase_on:%b %d})"


def _fmt(x: Optional[float]) -> str:
    if x is None:
        return "-"
    return f"{x:g}" if float(x).is_integer() else f"{x:.2f}".rstrip("0").rstrip(".")

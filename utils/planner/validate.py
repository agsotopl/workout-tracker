"""Python validation of a generated plan before anything is shown.

Structured outputs guarantee the JSON shape; this checks the meaning against the user's own data and the
hard rules: catalog membership (active and available at their gym), limits from their routines, sensible
sets/reps/durations, no muscles they asked to avoid. A plan that breaks a rule is rejected, not repaired.
Text fields are only ever displayed (escaped); nothing in a response is executed.
"""
from __future__ import annotations

from dataclasses import dataclass

from utils.planner.context import workout_kind
from utils.planner.schema import PlannedWorkout, Questionnaire, WorkoutPlan

TEXT_LIMITS = {"title": 60, "rationale": 600, "cue": 120, "warning": 200}


class InvalidPlan(ValueError):
    """The response doesn't satisfy the rules; ``problems`` lists why (for the administrator)."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass
class CheckedWorkout:
    title: str
    rationale: str
    target_muscle_groups: list[str]
    intensity: str
    estimated_minutes: int
    warnings: list[str]
    exercises: list[dict]  # exercise_id, name, tracking, sets, min_reps, max_reps, duration_minutes, cue
    max_exercises: int


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def check_workout(label: str, w: PlannedWorkout, catalog: dict[int, dict], limits: dict,
                  answers: Questionnaire, problems: list[str]) -> CheckedWorkout:
    def bad(message: str) -> None:
        problems.append(f"{label}: {message}")

    exercises = sorted(w.exercises, key=lambda e: e.order)
    if not exercises:
        bad("no exercises")
    ids = [e.exercise_id for e in exercises]
    if len(set(ids)) != len(ids):
        bad("an exercise appears more than once")
    avoid = {m.lower() for m in answers.muscles_to_avoid}
    checked = []
    for e in exercises:
        info = catalog.get(e.exercise_id)
        if info is None:
            bad(f"exercise {e.exercise_id} is not in the catalog of available exercises")
            continue
        primary = {m.strip().lower() for m in info["primary_muscles"].split(",") if m.strip()}
        if primary & avoid:
            bad(f"{info['name']} trains a muscle to avoid")
        row = {"exercise_id": e.exercise_id, "name": info["name"], "tracking": info["tracking"], "sets": e.sets,
               "min_reps": e.min_reps, "max_reps": e.max_reps, "duration_minutes": e.duration_minutes,
               "cue": _clip(e.cue, TEXT_LIMITS["cue"])}
        if info["tracking"] == "duration":
            if not answers.include_cardio_or_mobility:
                bad(f"{info['name']} is cardio/mobility, which wasn't requested")
            if e.duration_minutes is None or not 1 <= e.duration_minutes <= 120:
                bad(f"{info['name']} needs a duration of 1-120 minutes")
            row.update(sets=1, min_reps=None, max_reps=None)
        else:
            if not 1 <= e.sets <= 6:
                bad(f"{info['name']} has {e.sets} sets (1-6 allowed)")
            if e.min_reps is None or e.max_reps is None or not 1 <= e.min_reps <= e.max_reps <= 30:
                bad(f"{info['name']} needs a rep range within 1-30 with min <= max")
            row["duration_minutes"] = None
        checked.append(row)
    kind = workout_kind(ids, catalog)
    limit = limits["lower_body_max" if kind == "lower_body" else "upper_body_max"]
    lifts = sum(1 for r in checked if r["tracking"] != "duration")
    if lifts > limit:
        bad(f"{lifts} weight/bodyweight exercises; the limit for this {kind.replace('_', '-')} workout is {limit}")
    if not 5 <= w.estimated_duration_minutes <= 240:
        bad("estimated duration out of range")
    return CheckedWorkout(
        title=_clip(w.title, TEXT_LIMITS["title"]) or "AI workout",
        rationale=_clip(w.rationale, TEXT_LIMITS["rationale"]),
        target_muscle_groups=[_clip(m, 40) for m in w.target_muscle_groups[:8]],
        intensity=w.suggested_intensity, estimated_minutes=w.estimated_duration_minutes,
        warnings=[_clip(x, TEXT_LIMITS["warning"]) for x in w.warnings[:4] if str(x).strip()],
        exercises=checked, max_exercises=limit)


def check_plan(plan: WorkoutPlan, catalog: dict[int, dict], limits: dict,
               answers: Questionnaire) -> tuple[CheckedWorkout, CheckedWorkout]:
    problems: list[str] = []
    recommended = check_workout("recommended", plan.recommended, catalog, limits, answers, problems)
    preference = check_workout("preference_based", plan.preference_based, catalog, limits, answers, problems)
    if problems:
        raise InvalidPlan(problems)
    return recommended, preference

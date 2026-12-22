"""Shapes for the AI Workout Planner: the questionnaire answers we send, and the structured response Claude
must return (enforced with the Messages API's structured outputs, then validated again in validate.py).

The response holds exercise IDs, order, sets, rep ranges, durations and an intensity - never weights. Working
weights always come from the app's own progression engine.
"""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

ENERGY = ("low", "normal", "high")
EQUIPMENT_PREFERENCES = ("machine", "cable", "dumbbell", "barbell", "bodyweight")
FOCUS = ("follow_split", "choose_muscles", "no_preference")


class Questionnaire(BaseModel):
    """Everything the guided questionnaire collects, sent together in one request."""
    focus: Literal["follow_split", "choose_muscles", "no_preference"] = "follow_split"
    muscles_wanted: list[str] = []
    muscles_to_avoid: list[str] = []
    energy: Literal["low", "normal", "high"] = "normal"
    minutes_available: int = Field(60, ge=15, le=180)
    equipment_preference: list[Literal["machine", "cable", "dumbbell", "barbell", "bodyweight"]] = []
    include_cardio_or_mobility: bool = False
    notes: str = Field("", max_length=300)

    @field_validator("notes")
    @classmethod
    def _tidy(cls, v: str) -> str:
        return " ".join(v.split())


# --- response -----------------------------------------------------------------------------------------------------

class PlannedExercise(BaseModel):
    exercise_id: int
    order: int
    sets: int
    min_reps: Optional[int]
    max_reps: Optional[int]
    duration_minutes: Optional[float]
    cue: str


class PlannedWorkout(BaseModel):
    title: str
    rationale: str
    target_muscle_groups: list[str]
    exercises: list[PlannedExercise]
    estimated_duration_minutes: int
    suggested_intensity: Literal["light", "moderate", "hard"]
    warnings: list[str]


class WorkoutPlan(BaseModel):
    """Two options from one request: what's best for your goals and recovery, and what you feel like doing."""
    recommended: PlannedWorkout
    preference_based: PlannedWorkout

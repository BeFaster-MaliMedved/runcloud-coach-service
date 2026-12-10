"""The coach's view of the runner: a compact, structured snapshot built for one message.

Only data the coach needs, in bounded windows, without names, ids of other systems, tokens or
free text from external systems (activity names are left out: untrusted and not needed).
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel

SourceState = Literal["ok", "none", "unavailable", "not_requested"]
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


class Sources(BaseModel):
    profile: SourceState = "not_requested"
    plan: SourceState = "not_requested"
    activities: SourceState = "not_requested"
    feedback: SourceState = "not_requested"


class ProfileContext(BaseModel):
    experience: str | None = None
    training_days: list[str] = []
    long_run_day: str | None = None
    runs_per_week: int | None = None
    unavailable: list[str] = []  # "2026-12-20..2026-12-27"


class RaceContext(BaseModel):
    name: str | None
    distance_km: float
    date: date
    target_time: str
    target_pace: str
    days_to_race: int
    weeks_to_race: float


class WorkoutContext(BaseModel):
    id: str
    date: date
    weekday: str
    type: str
    title: str
    status: Literal["planned", "completed"]
    editable: bool
    missed: bool
    distance_km: float | None = None
    duration_min: float | None = None
    pace: str | None = None
    intensity: str
    description: str = ""
    segments: list[str] = []
    completed_with: str | None = None  # "8.1 km in 44:10 (5:27/km)"


class PlanContext(BaseModel):
    id: str
    version: int
    start_date: date
    end_date: date
    current_week: int | None
    total_weeks: int
    summary: str = ""
    recent_changes: list[str] = []


class ActivityContext(BaseModel):
    id: str
    date: date
    weekday: str
    distance_km: float
    duration: str | None
    pace: str | None
    average_heart_rate: int | None = None
    max_heart_rate: int | None = None
    source: str


class FeedbackContext(BaseModel):
    activity_id: str
    workout_id: str | None
    date: date | None
    perceived_exertion: int
    felt: str
    difficulty: int | None = None
    comment: str | None = None


class CoachContext(BaseModel):
    today: date
    weekday: str
    time_zone: str
    sources: Sources
    profile: ProfileContext | None = None
    race: RaceContext | None = None
    plan: PlanContext | None = None
    workouts: list[WorkoutContext] = []
    activities: list[ActivityContext] = []
    feedback: list[FeedbackContext] = []

    @property
    def editable_ids(self) -> set[str]:
        return {w.id for w in self.workouts if w.editable}

    def workout(self, workout_id: str) -> WorkoutContext | None:
        return next((w for w in self.workouts if w.id == workout_id), None)


class ContextSummary(BaseModel):
    """What the user sees: which context the coach used (no prompts, no raw data)."""

    sources: Sources
    race: str | None = None
    race_date: date | None = None
    weeks_to_race: float | None = None
    plan_id: str | None = None
    plan_version: int | None = None
    current_week: int | None = None
    total_weeks: int | None = None
    upcoming_workouts: int = 0
    recent_activities: int = 0
    last_run: str | None = None
    workout_ids: list[str] = []
    activity_ids: list[str] = []

    @classmethod
    def of(cls, context: CoachContext) -> ContextSummary:
        upcoming = [w for w in context.workouts if w.date >= context.today]
        last = context.activities[0] if context.activities else None
        return cls(
            sources=context.sources,
            race=context.race.name if context.race else None,
            race_date=context.race.date if context.race else None,
            weeks_to_race=context.race.weeks_to_race if context.race else None,
            plan_id=context.plan.id if context.plan else None,
            plan_version=context.plan.version if context.plan else None,
            current_week=context.plan.current_week if context.plan else None,
            total_weeks=context.plan.total_weeks if context.plan else None,
            upcoming_workouts=sum(1 for w in upcoming if w.type != "rest"),
            recent_activities=len(context.activities),
            last_run=f"{last.date}: {last.distance_km} km" if last else None,
            workout_ids=[w.id for w in context.workouts],
            activity_ids=[a.id for a in context.activities],
        )


def fmt_pace(seconds_per_km: float | None) -> str | None:
    if not seconds_per_km:
        return None
    total = round(seconds_per_km)
    return f"{total // 60}:{total % 60:02d}/km"


def fmt_duration(seconds: float | None) -> str | None:
    if not seconds:
        return None
    total = round(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"

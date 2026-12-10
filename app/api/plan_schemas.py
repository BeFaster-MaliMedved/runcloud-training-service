"""Request and response schemas of the training-plan API."""

from __future__ import annotations

import datetime as dt
import uuid
from datetime import date, datetime
from typing import Any

from pydantic import BaseModel, Field

from app.domain.diff import ScheduleDiff
from app.domain.issues import Issue
from app.domain.plan import (
    Intensity,
    PaceRange,
    RaceSnapshot,
    Segment,
    Text,
    Title,
    Week,
    Workout,
    WorkoutType,
)


class JobError(BaseModel):
    code: str
    message: str
    details: list[Any] | None = None


class GenerationJobOut(BaseModel):
    id: uuid.UUID
    status: str
    race_goal_id: uuid.UUID
    attempts: int
    max_attempts: int
    next_attempt_at: datetime | None
    provider: str | None
    model: str | None
    warnings: list[Issue]
    error: JobError | None
    draft_id: uuid.UUID | None
    attempt_log: list[dict[str, Any]] = Field(
        description="Per LLM call: outcome, duration, token usage (no prompts or output)."
    )
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None


class WeekSummary(BaseModel):
    number: int
    start_date: date
    end_date: date
    focus: str | None
    planned_distance_m: float
    completed_distance_m: float
    run_count: int
    completed_count: int


class MatchedActivityOut(BaseModel):
    activity_id: uuid.UUID
    local_date: date
    distance_m: float
    duration_s: float | None
    average_pace_s_per_km: float | None
    source: str


class WorkoutOut(Workout):
    plan_id: uuid.UUID
    week_number: int
    editable: bool = Field(description="Planned, today or later, and not the race.")
    missed: bool = Field(description="Planned run in the past that was not completed.")
    activity: MatchedActivityOut | None = None


class DraftOut(BaseModel):
    id: uuid.UUID
    status: str
    stale_reason: str | None
    job_id: uuid.UUID
    race: RaceSnapshot
    start_date: date
    end_date: date
    time_zone: str
    summary: str
    weeks: list[WeekSummary]
    workouts: list[Workout]
    warnings: list[Issue]
    provider: str
    model: str
    plan_id: uuid.UUID | None
    total_distance_m: float
    created_at: datetime
    expires_at: datetime


class AcceptDraft(BaseModel):
    replace_active_plan: bool = Field(
        default=False,
        description="Required (true) when another plan is active: it is archived, with history.",
    )


class AcceptResult(BaseModel):
    plan_id: uuid.UUID
    version: int
    created: bool


class PlanOut(BaseModel):
    id: uuid.UUID
    status: str
    version: int
    race: RaceSnapshot
    start_date: date
    end_date: date
    time_zone: str
    summary: str
    weeks: list[Week]
    generated_by: dict[str, Any]
    workout_count: int
    completed_count: int
    planned_distance_m: float
    created_at: datetime
    updated_at: datetime


class CalendarOut(BaseModel):
    plan_id: uuid.UUID
    version: int
    date_from: date
    date_to: date
    today: date
    weeks: list[WeekSummary]
    workouts: list[WorkoutOut]


class VersionOut(BaseModel):
    version: int
    event_type: str
    occurred_at: datetime
    description: str
    changed_workout_ids: list[uuid.UUID]


class VersionStateOut(BaseModel):
    plan_id: uuid.UUID
    version: int
    current_version: int
    status: str
    workouts: list[Workout]
    changes_from_previous: ScheduleDiff | None


class CompareOut(BaseModel):
    plan_id: uuid.UUID
    from_version: int
    to_version: int
    diff: ScheduleDiff


class CommandResult(BaseModel):
    plan_id: uuid.UUID
    version: int = Field(description="The plan version after the change (unchanged if dry run).")
    applied: bool
    warnings: list[Issue]
    workout: WorkoutOut | None = None


class WorkoutFields(BaseModel):
    date: dt.date
    type: WorkoutType
    title: Title
    description: Text = ""
    distance_m: float | None = None
    duration_s: int | None = None
    pace: PaceRange | None = None
    intensity: Intensity
    segments: list[Segment] = []


class WorkoutCreate(WorkoutFields):
    expected_version: int = Field(ge=1)


class WorkoutPatch(BaseModel):
    """Only the fields given are changed. Validated as a whole workout and a whole plan."""

    expected_version: int = Field(ge=1)
    date: dt.date | None = None
    type: WorkoutType | None = None
    title: Title | None = None
    description: Text | None = None
    distance_m: float | None = None
    duration_s: int | None = None
    pace: PaceRange | None = None
    intensity: Intensity | None = None
    segments: list[Segment] | None = None


class CompleteWorkout(BaseModel):
    expected_version: int = Field(ge=1)
    note: str | None = Field(default=None, max_length=300)


class VersionedCommand(BaseModel):
    expected_version: int = Field(ge=1)


class RestoreRequest(BaseModel):
    version: int = Field(ge=1, description="The earlier version whose schedule to bring back.")
    expected_version: int = Field(ge=1, description="The current version you are looking at.")


class MatchOut(BaseModel):
    activity_id: uuid.UUID
    status: str
    reason: str
    decided_by: str
    plan_id: uuid.UUID | None
    workout_id: uuid.UUID | None
    candidate_workout_ids: list[uuid.UUID]
    activity: MatchedActivityOut | None
    updated_at: datetime


class ConfirmMatch(BaseModel):
    workout_id: uuid.UUID

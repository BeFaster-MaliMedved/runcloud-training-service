"""Plan-change proposals from the AI Coach Service: a strict, versioned operation schema.

The AI Coach turns a natural-language request into these operations; this service is the only
authority that decides whether they are valid and that applies them (after the user approved).
Operations always reference stable workout ids.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.issues import Issue
from app.domain.plan import (
    MAX_SEGMENTS,
    Intensity,
    PaceRange,
    Segment,
    Text,
    Title,
    Workout,
    WorkoutType,
)

PROPOSAL_SCHEMA_VERSION = 1
MAX_OPERATIONS = 40

# Training-load rules that an AI proposal may not newly break (errors, not warnings). Rules about
# the runner's own day choices (training days, runs per week) stay warnings: the user asked.
AI_STRICT_CODES = frozenset(
    {
        "unavailable_day",
        "back_to_back_hard",
        "weekly_increase",
        "long_run_jump",
        "multiple_long_runs",
        "taper",
        "easy_pace_too_fast",
        "pace_too_aggressive",
    }
)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class WorkoutFields(_Strict):
    """Changeable workout fields (all optional: only given fields change)."""

    type: WorkoutType | None = None
    title: Title | None = None
    description: Text | None = None
    distance_m: float | None = Field(default=None, gt=0, le=100_000)
    duration_s: int | None = Field(default=None, gt=0, le=8 * 3600)
    pace: PaceRange | None = None
    intensity: Intensity | None = None
    segments: list[Segment] | None = Field(default=None, max_length=MAX_SEGMENTS)


class NewWorkout(_Strict):
    date: date
    type: WorkoutType
    title: Title
    description: Text = ""
    distance_m: float | None = Field(default=None, gt=0, le=100_000)
    duration_s: int | None = Field(default=None, gt=0, le=8 * 3600)
    pace: PaceRange | None = None
    intensity: Intensity
    segments: list[Segment] = Field(default_factory=list, max_length=MAX_SEGMENTS)


class Reschedule(_Strict):
    op: Literal["reschedule"]
    workout_id: uuid.UUID
    new_date: date


class Update(_Strict):
    op: Literal["update"]
    workout_id: uuid.UUID
    changes: WorkoutFields

    @model_validator(mode="after")
    def _not_empty(self) -> Update:
        if not self.changes.model_dump(exclude_none=True):
            raise ValueError("an update needs at least one changed field")
        return self


class Replace(_Strict):
    """Replace a workout by an easier session or a rest day (same date unless given)."""

    op: Literal["replace"]
    workout_id: uuid.UUID
    workout: WorkoutFields


class Add(_Strict):
    op: Literal["add"]
    workout: NewWorkout


class Remove(_Strict):
    op: Literal["remove"]
    workout_id: uuid.UUID


Operation = Annotated[Reschedule | Update | Replace | Add | Remove, Field(discriminator="op")]


class Origin(_Strict):
    source: Literal["ai_coach"] = "ai_coach"
    conversation_id: uuid.UUID | None = None
    source_message_id: uuid.UUID | None = None


class ProposalRequest(_Strict):
    schema_version: Literal[1] = PROPOSAL_SCHEMA_VERSION
    proposal_id: uuid.UUID
    plan_id: uuid.UUID
    base_version: int = Field(ge=1)
    operations: list[Operation] = Field(min_length=1, max_length=MAX_OPERATIONS)
    origin: Origin = Origin()


class ApplyRequest(ProposalRequest):
    approved_at: datetime


class ApplyResult(BaseModel):
    proposal_id: uuid.UUID
    plan_id: uuid.UUID
    status: Literal["applied", "already_applied"]
    base_version: int
    applied_version: int
    warnings: list[Issue] = []


class Change(BaseModel):
    """One workout before and after the proposal (None = did not exist / removed)."""

    op: str
    workout_id: uuid.UUID
    before: Workout | None
    after: Workout | None


class ProposalValidation(BaseModel):
    proposal_id: uuid.UUID
    plan_id: uuid.UUID
    base_version: int
    current_version: int
    valid: bool
    errors: list[Issue]
    warnings: list[Issue]
    changes: list[Change]

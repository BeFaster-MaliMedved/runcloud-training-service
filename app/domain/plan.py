"""Training-plan domain model: workouts, segments, weeks and the plan state.

Units are explicit and the same everywhere: distances in metres (`*_m`), durations in seconds
(`*_s`), paces in seconds per kilometre (`*_s_per_km`). Workout dates are local calendar dates
in the plan's time zone. Weeks run Monday to Sunday; week 1 is the week containing the plan's
start date, so it may be partial.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

# Plausibility bounds for paces (2:30 to 15:00 per km) and single-workout sizes.
MIN_PACE_S_PER_KM = 150
MAX_PACE_S_PER_KM = 900
MAX_WORKOUT_DISTANCE_M = 250_000
MAX_WORKOUT_DURATION_S = 24 * 3600
MAX_SEGMENTS = 20

Text = Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)]


class WorkoutType(StrEnum):
    EASY = "easy"
    LONG = "long"
    TEMPO = "tempo"
    INTERVALS = "intervals"
    RECOVERY = "recovery"
    REST = "rest"
    RACE = "race"


RUN_TYPES = frozenset(WorkoutType) - {WorkoutType.REST}
# Demanding sessions that need recovery around them.
HARD_TYPES = frozenset(
    {WorkoutType.LONG, WorkoutType.TEMPO, WorkoutType.INTERVALS, WorkoutType.RACE}
)


class Intensity(StrEnum):
    REST = "rest"
    EASY = "easy"
    MODERATE = "moderate"
    HARD = "hard"
    RACE = "race"


class SegmentType(StrEnum):
    WARMUP = "warmup"
    STEADY = "steady"
    INTERVAL = "interval"
    RECOVERY = "recovery"
    COOLDOWN = "cooldown"
    RACE = "race"


class WorkoutStatus(StrEnum):
    PLANNED = "planned"
    COMPLETED = "completed"


class PlanStatus(StrEnum):
    DRAFT = "draft"
    ACTIVE = "active"
    COMPLETED = "completed"
    ARCHIVED = "archived"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class PaceRange(_Frozen):
    """`min_s_per_km` is the faster end (smaller number), `max_s_per_km` the slower end."""

    min_s_per_km: int = Field(ge=MIN_PACE_S_PER_KM, le=MAX_PACE_S_PER_KM)
    max_s_per_km: int = Field(ge=MIN_PACE_S_PER_KM, le=MAX_PACE_S_PER_KM)

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.min_s_per_km > self.max_s_per_km:
            raise ValueError("pace range: the faster pace must not be slower than the slower pace")
        if self.max_s_per_km - self.min_s_per_km > 180:
            raise ValueError("pace range is wider than 3:00 per km")
        return self


class Segment(_Frozen):
    order: int = Field(ge=1, le=MAX_SEGMENTS)
    type: SegmentType
    distance_m: float | None = Field(default=None, gt=0, le=MAX_WORKOUT_DISTANCE_M)
    duration_s: int | None = Field(default=None, gt=0, le=MAX_WORKOUT_DURATION_S)
    repetitions: int = Field(default=1, ge=1, le=50)
    pace: PaceRange | None = None
    recovery: ShortText | None = Field(default=None, description="Recovery instructions.")

    @model_validator(mode="after")
    def _has_size(self) -> Self:
        if self.distance_m is None and self.duration_s is None:
            raise ValueError("a segment needs a distance or a duration")
        return self


class Completion(_Frozen):
    source: Literal["manual", "activity"]
    completed_at: datetime
    activity_id: uuid.UUID | None = None
    note: ShortText | None = None


class WorkoutSpec(_Frozen):
    """The editable part of a workout (what a user or the LLM may propose)."""

    date: date
    type: WorkoutType
    title: Title
    description: Text = ""
    distance_m: float | None = Field(default=None, gt=0, le=MAX_WORKOUT_DISTANCE_M)
    duration_s: int | None = Field(default=None, gt=0, le=MAX_WORKOUT_DURATION_S)
    pace: PaceRange | None = None
    intensity: Intensity
    segments: tuple[Segment, ...] = Field(default=(), max_length=MAX_SEGMENTS)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.type == WorkoutType.REST:
            if self.distance_m or self.duration_s or self.pace or self.segments:
                raise ValueError("a rest day has no distance, duration, pace or segments")
            if self.intensity != Intensity.REST:
                raise ValueError("a rest day must have intensity 'rest'")
        else:
            if self.distance_m is None and self.duration_s is None:
                raise ValueError(f"a {self.type.value} workout needs a distance or a duration")
            if self.intensity == Intensity.REST:
                raise ValueError("only rest days have intensity 'rest'")
        orders = [segment.order for segment in self.segments]
        if orders != list(range(1, len(orders) + 1)):
            raise ValueError("segments must be numbered 1, 2, 3, ... in order")
        types = [segment.type for segment in self.segments]
        if SegmentType.WARMUP in types[1:]:
            raise ValueError("a warm-up segment can only come first")
        if SegmentType.COOLDOWN in types[:-1]:
            raise ValueError("a cool-down segment can only come last")
        if self.type == WorkoutType.INTERVALS and SegmentType.INTERVAL not in types:
            raise ValueError("an interval workout needs at least one 'interval' segment")
        return self


class Workout(WorkoutSpec):
    id: uuid.UUID
    status: WorkoutStatus = WorkoutStatus.PLANNED
    completion: Completion | None = None

    @property
    def is_run(self) -> bool:
        return self.type in RUN_TYPES

    @property
    def is_completed(self) -> bool:
        return self.status == WorkoutStatus.COMPLETED

    def spec(self) -> WorkoutSpec:
        return WorkoutSpec(**self.model_dump(include=set(WorkoutSpec.model_fields)))


class Week(_Frozen):
    number: int = Field(ge=1)
    start_date: date
    end_date: date
    focus: ShortText | None = None


class RaceSnapshot(_Frozen):
    race_goal_id: uuid.UUID
    name: str | None
    distance_m: float
    race_date: date
    target_time_s: int


class GeneratedBy(_Frozen):
    provider: str
    model: str
    job_id: uuid.UUID | None = None
    draft_id: uuid.UUID | None = None


class DateRange(_Frozen):
    start_date: date
    end_date: date


class PlanConstraints(_Frozen):
    """The user's constraints the plan was generated for; edits are validated against them."""

    training_days: tuple[int, ...]
    long_run_day: int | None
    runs_per_week: int
    unavailability: tuple[DateRange, ...] = ()
    experience: str
    history_weekly_m: float = 0
    history_longest_m: float = 0

    def is_unavailable(self, day: date) -> bool:
        return any(p.start_date <= day <= p.end_date for p in self.unavailability)


class PlanContent(_Frozen):
    """A complete proposed schedule (a validated draft, or the payload of plan.created)."""

    start_date: date
    end_date: date
    time_zone: str
    summary: ShortText = ""
    constraints: PlanConstraints
    weeks: tuple[Week, ...]
    workouts: tuple[Workout, ...]


class PlanState(_Frozen):
    """Authoritative plan state, always the result of replaying the plan's event stream."""

    plan_id: uuid.UUID
    user_key: str
    version: int
    status: PlanStatus
    race: RaceSnapshot
    start_date: date
    end_date: date
    time_zone: str
    summary: str
    constraints: PlanConstraints
    weeks: tuple[Week, ...]
    workouts: dict[uuid.UUID, Workout]
    generated_by: GeneratedBy
    created_at: datetime
    updated_at: datetime

    def sorted_workouts(self) -> list[Workout]:
        return sorted(self.workouts.values(), key=lambda w: (w.date, w.type != WorkoutType.RACE))


# ----------------------------------------------------------------------------- calendar helpers
def monday_of(day: date) -> date:
    return day - timedelta(days=day.weekday())


def week_number(start_date: date, day: date) -> int:
    """Week 1 contains `start_date`; weeks run Monday to Sunday."""
    return (monday_of(day) - monday_of(start_date)).days // 7 + 1


def calendar_weeks(start_date: date, end_date: date) -> list[tuple[int, date, date]]:
    """(number, first day, last day) of every week from start to end, clipped to that range."""
    weeks = []
    monday = monday_of(start_date)
    number = 1
    while monday <= end_date:
        weeks.append((number, max(monday, start_date), min(monday + timedelta(days=6), end_date)))
        monday += timedelta(days=7)
        number += 1
    return weeks


def km(distance_m: float | None) -> float:
    return round((distance_m or 0) / 1000, 2)

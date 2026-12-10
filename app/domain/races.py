"""Race goals: distance, date and target finishing time (stored as a duration in seconds)."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from enum import StrEnum
from typing import Annotated, Self

from pydantic import BaseModel, Field, StringConstraints, model_validator

from app.domain.plan import MAX_PACE_S_PER_KM, MIN_PACE_S_PER_KM


class RaceDistance(StrEnum):
    FIVE_K = "5k"
    TEN_K = "10k"
    HALF_MARATHON = "half_marathon"
    MARATHON = "marathon"
    CUSTOM = "custom"


DISTANCE_METRES: dict[RaceDistance, float] = {
    RaceDistance.FIVE_K: 5000.0,
    RaceDistance.TEN_K: 10000.0,
    RaceDistance.HALF_MARATHON: 21097.5,
    RaceDistance.MARATHON: 42195.0,
}
MIN_CUSTOM_DISTANCE_M = 1000.0
MAX_CUSTOM_DISTANCE_M = 250_000.0
# Minimum preparation (weeks) below which a warning is shown, by distance.
RECOMMENDED_WEEKS = {5000.0: 4, 10000.0: 6, 21097.5: 8, 42195.0: 12}


class ExperienceLevel(StrEnum):
    BEGINNER = "beginner"
    INTERMEDIATE = "intermediate"
    ADVANCED = "advanced"


class RaceStatus(StrEnum):
    ACTIVE = "active"
    COMPLETED = "completed"
    ARCHIVED = "archived"


RaceName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


def recommended_weeks(distance_m: float) -> int:
    for limit, weeks in sorted(RECOMMENDED_WEEKS.items()):
        if distance_m <= limit:
            return weeks
    return 16


def check_target(distance_m: float, target_time_s: int) -> None:
    pace = target_time_s / (distance_m / 1000)
    if pace < MIN_PACE_S_PER_KM:
        raise ValueError(
            f"target time means {pace:.0f} s/km, faster than the plausible limit of "
            f"{MIN_PACE_S_PER_KM} s/km (2:30 per km)"
        )
    if pace > MAX_PACE_S_PER_KM:
        raise ValueError(
            f"target time means {pace:.0f} s/km, slower than {MAX_PACE_S_PER_KM} s/km "
            "(15:00 per km): plans are for running, not walking"
        )


class _DistanceFields(BaseModel):
    distance: RaceDistance
    custom_distance_m: float | None = Field(
        default=None,
        ge=MIN_CUSTOM_DISTANCE_M,
        le=MAX_CUSTOM_DISTANCE_M,
        description="Required (metres) when distance is 'custom'; must be omitted otherwise.",
    )

    def distance_m(self) -> float:
        if self.distance == RaceDistance.CUSTOM:
            assert self.custom_distance_m is not None
            return float(self.custom_distance_m)
        return DISTANCE_METRES[self.distance]


class RaceCreate(_DistanceFields):
    name: RaceName | None = None
    race_date: date = Field(description="Local calendar date of the race.")
    target_time_s: int = Field(gt=0, le=48 * 3600, description="Target finishing time, seconds.")
    experience_override: ExperienceLevel | None = Field(
        default=None, description="Overrides the declared and the inferred experience level."
    )
    replace_active: bool = Field(
        default=False,
        description="Archive the current active race goal. Without it, creating a second "
        "active race goal is refused (409).",
    )

    @model_validator(mode="after")
    def _check(self) -> Self:
        if (self.distance == RaceDistance.CUSTOM) != (self.custom_distance_m is not None):
            raise ValueError("custom_distance_m is required for 'custom' and only for 'custom'")
        check_target(self.distance_m(), self.target_time_s)
        return self


class RaceUpdate(BaseModel):
    name: RaceName | None = None
    distance: RaceDistance | None = None
    custom_distance_m: float | None = Field(
        default=None, ge=MIN_CUSTOM_DISTANCE_M, le=MAX_CUSTOM_DISTANCE_M
    )
    race_date: date | None = None
    target_time_s: int | None = Field(default=None, gt=0, le=48 * 3600)
    experience_override: ExperienceLevel | None = None
    status: RaceStatus | None = Field(
        default=None, description="Only 'completed' or 'archived' (ending an active goal)."
    )


class RaceGoal(BaseModel):
    id: uuid.UUID
    name: str | None
    distance: RaceDistance
    distance_m: float
    race_date: date
    target_time_s: int
    target_pace_s_per_km: float
    experience_override: ExperienceLevel | None
    status: RaceStatus
    created_at: datetime
    updated_at: datetime

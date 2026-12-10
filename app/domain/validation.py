"""Deterministic business-rule validation of a whole plan.

Structural correctness (types, numbers, segment order, pace ranges) is enforced by the Pydantic
models in app.domain.plan. This module checks the schedule as a whole: plan period, race day,
overlaps, training days, unavailability, weekly frequency, recovery, long-run placement, load
progression and taper.

Load progression is deliberately not one fixed percentage: a week may grow by the larger of a
relative step and an absolute step over the higher of the previous two weeks (so cut-back weeks
are allowed) or the runner's baseline. These are configurable guard rails, not an
injury-prevention guarantee.

Mode "generation" (LLM output, activation) treats every rule as blocking except preferences that
can only be met "where possible". Mode "edit" (a user's own change) keeps structural and
scheduling rules blocking but turns training-load and preference rules into warnings: the user
decides about their own schedule, and is told. Issues entirely in the past are ignored in edits.
"""

from __future__ import annotations

import itertools
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal

from app.domain.issues import Issue, Severity
from app.domain.plan import (
    HARD_TYPES,
    PlanConstraints,
    Week,
    Workout,
    WorkoutType,
    calendar_weeks,
    week_number,
)

Mode = Literal["generation", "edit"]

# Weekly volume (km) and longest run (km) assumed when there is no recent history: conservative.
BASE_WEEKLY_KM = {"beginner": 12.0, "intermediate": 22.0, "advanced": 32.0}
BASE_LONG_KM = {"beginner": 6.0, "intermediate": 12.0, "advanced": 16.0}
DEFAULT_PACE_S_PER_KM = 360.0

SOFT_IN_EDIT = frozenset(
    {
        "not_training_day",
        "unavailable_day",
        "too_many_runs",
        "multiple_long_runs",
        "back_to_back_hard",
        "weekly_increase",
        "long_run_jump",
        "taper",
    }
)


@dataclass(frozen=True)
class Rules:
    max_weekly_increase_pct: float = 15.0
    max_weekly_increase_km: float = 6.0
    max_long_run_step_km: float = 3.5
    taper_ratio: float = 0.75
    taper_required_weeks: int = 6
    taper_warning_weeks: int = 4

    @classmethod
    def from_settings(cls, settings: object) -> Rules:
        return cls(
            max_weekly_increase_pct=getattr(settings, "max_weekly_increase_pct", 15.0),
            max_weekly_increase_km=getattr(settings, "max_weekly_increase_km", 6.0),
            max_long_run_step_km=getattr(settings, "max_long_run_step_km", 3.5),
        )


def estimated_km(workout: Workout) -> float:
    if workout.distance_m:
        return workout.distance_m / 1000
    if workout.duration_s:
        pace = (
            (workout.pace.min_s_per_km + workout.pace.max_s_per_km) / 2
            if workout.pace
            else DEFAULT_PACE_S_PER_KM
        )
        return workout.duration_s / pace
    return 0.0


def baseline_weekly_km(constraints: PlanConstraints) -> float:
    if constraints.history_weekly_m > 0:
        return constraints.history_weekly_m / 1000
    return BASE_WEEKLY_KM.get(constraints.experience, BASE_WEEKLY_KM["beginner"])


def baseline_long_km(constraints: PlanConstraints) -> float:
    if constraints.history_longest_m > 0:
        return constraints.history_longest_m / 1000
    return BASE_LONG_KM.get(constraints.experience, BASE_LONG_KM["beginner"])


def weekly_volumes(workouts: Iterable[Workout], start_date: date) -> dict[int, float]:
    """Planned km per week number, race excluded."""
    volumes: dict[int, float] = defaultdict(float)
    for workout in workouts:
        if workout.is_run and workout.type != WorkoutType.RACE:
            volumes[week_number(start_date, workout.date)] += estimated_km(workout)
    return volumes


def validate_plan(
    workouts: list[Workout],
    *,
    start_date: date,
    end_date: date,
    race_distance_m: float,
    target_time_s: int,
    constraints: PlanConstraints,
    rules: Rules,
    mode: Mode = "generation",
    today: date | None = None,
    weeks: tuple[Week, ...] | None = None,
) -> list[Issue]:
    issues: list[Issue] = []

    def add(
        code: str,
        message: str,
        severity: Severity = "error",
        day: date | None = None,
        items: Iterable[Workout] = (),
    ) -> None:
        if mode == "edit" and code in SOFT_IN_EDIT:
            severity = "warning"
        issues.append(
            Issue(
                code=code,
                severity=severity,
                message=message,
                date=day,
                workout_ids=[w.id for w in items],
            )
        )

    ordered = sorted(workouts, key=lambda w: w.date)
    runs = [w for w in ordered if w.is_run]

    # Identity and period.
    seen: set[object] = set()
    for workout in ordered:
        if workout.id in seen:
            add("duplicate_workout_id", f"Workout id {workout.id} is used twice.", items=[workout])
        seen.add(workout.id)
        if workout.date < start_date or workout.date > end_date:
            add(
                "outside_plan_period",
                f"{workout.date}: outside the plan period {start_date} to {end_date} "
                "(nothing may be scheduled after race day).",
                day=workout.date,
                items=[workout],
            )

    # Race day.
    races = [w for w in ordered if w.type == WorkoutType.RACE]
    if len(races) != 1:
        add("race_day", f"The plan must contain exactly one race (found {len(races)}).")
    else:
        race = races[0]
        if race.date != end_date:
            add(
                "race_day",
                f"The race is on {race.date} but the race date is {end_date}.",
                day=race.date,
                items=[race],
            )
        if race.distance_m and abs(race.distance_m - race_distance_m) > 0.02 * race_distance_m:
            add(
                "race_distance",
                f"Race workout distance {race.distance_m / 1000:.2f} km does not match the race "
                f"({race_distance_m / 1000:.2f} km).",
                day=race.date,
                items=[race],
            )

    # Overlaps: one entry per day (a rest day counts as an entry).
    by_date: dict[date, list[Workout]] = defaultdict(list)
    for workout in ordered:
        by_date[workout.date].append(workout)
    for day, items in sorted(by_date.items()):
        if len(items) > 1:
            add(
                "duplicate_date",
                f"{day}: {len(items)} workouts on one day; only one is allowed.",
                day=day,
                items=items,
            )

    # Training days and unavailability (the race itself is exempt: its date is the user's).
    for workout in runs:
        if workout.type == WorkoutType.RACE:
            continue
        if workout.date.isoweekday() not in constraints.training_days:
            add(
                "not_training_day",
                f"{workout.date} ({workout.date.strftime('%A')}) is not one of your training days.",
                day=workout.date,
                items=[workout],
            )
        if constraints.is_unavailable(workout.date):
            add(
                "unavailable_day",
                f"{workout.date} is inside an unavailability period.",
                day=workout.date,
                items=[workout],
            )

    # Week numbering of the proposed week list.
    expected_weeks = calendar_weeks(start_date, end_date)
    if weeks is not None:
        numbers = [w.number for w in weeks]
        if numbers != list(range(1, len(expected_weeks) + 1)):
            add(
                "week_numbering",
                f"Weeks must be numbered 1 to {len(expected_weeks)} for this plan period "
                f"(got {numbers[:5]}{'...' if len(numbers) > 5 else ''}).",
            )

    # Per-week frequency and long runs.
    runs_by_week: dict[int, list[Workout]] = defaultdict(list)
    for workout in runs:
        runs_by_week[week_number(start_date, workout.date)].append(workout)
    for number, items in sorted(runs_by_week.items()):
        if len(items) > constraints.runs_per_week:
            add(
                "too_many_runs",
                f"Week {number}: {len(items)} runs, more than your {constraints.runs_per_week} "
                "per week.",
                day=items[0].date,
                items=items,
            )
        longs = [w for w in items if w.type == WorkoutType.LONG]
        if len(longs) > 1:
            add(
                "multiple_long_runs",
                f"Week {number}: {len(longs)} long runs; at most one per week.",
                day=longs[0].date,
                items=longs,
            )
        for long_run in longs:
            if (
                constraints.long_run_day is not None
                and long_run.date.isoweekday() != constraints.long_run_day
            ):
                add(
                    "long_run_day",
                    f"Week {number}: the long run is not on your preferred long-run day.",
                    "warning",
                    day=long_run.date,
                    items=[long_run],
                )

    # Recovery: no two demanding sessions on consecutive days.
    for previous, current in itertools.pairwise(runs):
        if (
            previous.type in HARD_TYPES
            and current.type in HARD_TYPES
            and current.date - previous.date == timedelta(days=1)
        ):
            add(
                "back_to_back_hard",
                f"{previous.date} and {current.date}: two demanding workouts "
                f"({previous.type.value}, {current.type.value}) on consecutive days.",
                day=current.date,
                items=[previous, current],
            )

    # Load progression.
    volumes = weekly_volumes(runs, start_date)
    race_week = week_number(start_date, end_date)
    baseline = baseline_weekly_km(constraints)
    for number in range(1, race_week):
        reference = max(volumes.get(number - 1, 0.0), volumes.get(number - 2, 0.0), baseline)
        allowed = max(
            reference * (1 + rules.max_weekly_increase_pct / 100),
            reference + rules.max_weekly_increase_km,
        )
        volume = volumes.get(number, 0.0)
        if volume > allowed + 0.05:
            week_runs = runs_by_week.get(number, [])
            add(
                "weekly_increase",
                f"Week {number}: {volume:.1f} km is a bigger jump than allowed "
                f"({allowed:.1f} km from a reference of {reference:.1f} km).",
                day=week_runs[0].date if week_runs else None,
                items=week_runs,
            )

    longest = baseline_long_km(constraints)
    for workout in runs:
        if workout.type == WorkoutType.RACE:
            continue
        distance = estimated_km(workout)
        if distance > longest + rules.max_long_run_step_km + 0.05:
            add(
                "long_run_jump",
                f"{workout.date}: {distance:.1f} km is more than {rules.max_long_run_step_km:g} km "
                f"beyond the longest run so far ({longest:.1f} km).",
                day=workout.date,
                items=[workout],
            )
        longest = max(longest, distance)

    # Taper: the race week is clearly lighter than the peak week.
    if len(expected_weeks) >= rules.taper_warning_weeks:
        peak = max((v for n, v in volumes.items() if n < race_week), default=0.0)
        race_week_volume = volumes.get(race_week, 0.0)
        if peak > 0 and race_week_volume > rules.taper_ratio * peak:
            add(
                "taper",
                f"Race week has {race_week_volume:.1f} km besides the race, more than "
                f"{rules.taper_ratio:.0%} of the peak week ({peak:.1f} km): no taper.",
                "error" if len(expected_weeks) >= rules.taper_required_weeks else "warning",
            )

    # Pace sanity against the goal.
    target_pace = target_time_s / (race_distance_m / 1000)
    for workout in runs:
        if workout.pace is None:
            continue
        if (
            workout.type in (WorkoutType.EASY, WorkoutType.RECOVERY, WorkoutType.LONG)
            and workout.pace.min_s_per_km < target_pace * 0.97
        ):
            add(
                "easy_pace_too_fast",
                f"{workout.date}: {workout.type.value} pace is faster than your goal race pace.",
                "warning",
                day=workout.date,
                items=[workout],
            )
        if workout.pace.min_s_per_km < target_pace * 0.8:
            add(
                "pace_too_aggressive",
                f"{workout.date}: target pace is more than 20% faster than goal race pace.",
                "warning",
                day=workout.date,
                items=[workout],
            )

    if mode == "edit" and today is not None:
        issues = [i for i in issues if i.date is None or i.date >= today]
    return issues

"""Training context: everything plan generation needs, collected before the job is queued.

Preferences come from the User Service, recent runs from the Activity Service (both over their
APIs). The context is validated here and stored on the generation job as an input snapshot, so a
job always runs with exactly the inputs it was accepted with.
"""

from __future__ import annotations

from datetime import date, timedelta

from pydantic import BaseModel, Field

from app.domain.issues import Issue
from app.domain.plan import DateRange, PlanConstraints, RaceSnapshot
from app.domain.races import ExperienceLevel, recommended_weeks


class ActivityRecord(BaseModel):
    """One normalized running activity from the Activity Service (no names or locations)."""

    local_date: date
    distance_m: float = Field(ge=0)
    moving_duration_s: float | None = None
    elapsed_duration_s: float | None = None
    average_pace_s_per_km: float | None = None
    average_heart_rate: int | None = None
    source: str = "unknown"

    @property
    def duration_s(self) -> float | None:
        return self.moving_duration_s or self.elapsed_duration_s


class WeekVolume(BaseModel):
    week_start: date
    distance_m: float
    runs: int


class HistorySummary(BaseModel):
    days: int
    activity_count: int = 0
    total_distance_m: float = 0
    weekly_distance_m: float = Field(default=0, description="Average distance per 7 days.")
    longest_run_m: float = 0
    runs_per_week: float = 0
    average_pace_s_per_km: float | None = None
    average_heart_rate: int | None = None
    last_run_date: date | None = None
    weeks: list[WeekVolume] = []

    @property
    def has_history(self) -> bool:
        return self.activity_count > 0


class Preferences(BaseModel):
    experience_level: ExperienceLevel | None = None
    training_days: list[int] = Field(default=[], description="ISO weekdays, 1 = Monday.")
    long_run_day: int | None = None
    weekly_run_count: int | None = None


class Unavailability(BaseModel):
    start_date: date
    end_date: date


class TrainingContext(BaseModel):
    today: date
    time_zone: str
    start_date: date
    race: RaceSnapshot
    preferences: Preferences
    unavailability: list[Unavailability]
    history: HistorySummary
    declared_experience: ExperienceLevel | None
    inferred_experience: ExperienceLevel | None
    experience: ExperienceLevel
    experience_source: str
    runs_per_week: int
    preparation_days: int
    warnings: list[Issue] = []

    def is_unavailable(self, day: date) -> bool:
        return any(p.start_date <= day <= p.end_date for p in self.unavailability)

    def is_training_day(self, day: date) -> bool:
        return day.isoweekday() in self.preferences.training_days

    def constraints(self) -> PlanConstraints:
        return PlanConstraints(
            training_days=tuple(self.preferences.training_days),
            long_run_day=self.preferences.long_run_day,
            runs_per_week=self.runs_per_week,
            unavailability=tuple(
                DateRange(start_date=p.start_date, end_date=p.end_date) for p in self.unavailability
            ),
            experience=self.experience.value,
            history_weekly_m=self.history.weekly_distance_m,
            history_longest_m=self.history.longest_run_m,
        )


def summarize_history(activities: list[ActivityRecord], today: date, days: int) -> HistorySummary:
    since = today - timedelta(days=days)
    runs = sorted(
        (a for a in activities if since <= a.local_date <= today and a.distance_m > 0),
        key=lambda a: a.local_date,
    )
    summary = HistorySummary(days=days)
    if not runs:
        return summary
    total = sum(a.distance_m for a in runs)
    timed = [a for a in runs if a.duration_s]
    timed_distance = sum(a.distance_m for a in timed)
    heart = [a.average_heart_rate for a in runs if a.average_heart_rate]
    weeks: dict[date, WeekVolume] = {}
    for run in runs:
        start = run.local_date - timedelta(days=run.local_date.weekday())
        week = weeks.setdefault(start, WeekVolume(week_start=start, distance_m=0, runs=0))
        week.distance_m += run.distance_m
        week.runs += 1
    return HistorySummary(
        days=days,
        activity_count=len(runs),
        total_distance_m=round(total, 1),
        weekly_distance_m=round(total / (days / 7), 1),
        longest_run_m=max(a.distance_m for a in runs),
        runs_per_week=round(len(runs) / (days / 7), 2),
        average_pace_s_per_km=(
            round(sum(a.duration_s or 0 for a in timed) / (timed_distance / 1000), 1)
            if timed_distance > 0
            else None
        ),
        average_heart_rate=round(sum(heart) / len(heart)) if heart else None,
        last_run_date=runs[-1].local_date,
        weeks=sorted(weeks.values(), key=lambda w: w.week_start),
    )


def infer_experience(history: HistorySummary) -> ExperienceLevel | None:
    """A rough level from recent volume; only a fallback below the user's own declaration."""
    if not history.has_history:
        return None
    weekly_km = history.weekly_distance_m / 1000
    longest_km = history.longest_run_m / 1000
    if weekly_km >= 40 or longest_km >= 21:
        return ExperienceLevel.ADVANCED
    if weekly_km >= 15 or longest_km >= 10:
        return ExperienceLevel.INTERMEDIATE
    return ExperienceLevel.BEGINNER


def build_context(
    *,
    today: date,
    time_zone: str,
    race: RaceSnapshot,
    experience_override: ExperienceLevel | None,
    preferences: Preferences,
    unavailability: list[Unavailability],
    activities: list[ActivityRecord],
    history_days: int,
    max_plan_weeks: int,
) -> tuple[TrainingContext | None, list[Issue]]:
    """Validate the inputs. Returns (context, issues); context is None if any issue is an error.

    Nothing is silently ignored: every constraint that cannot be met is reported.
    """
    issues: list[Issue] = []

    def error(code: str, message: str) -> None:
        issues.append(Issue(code=code, severity="error", message=message))

    def warning(code: str, message: str) -> None:
        issues.append(Issue(code=code, severity="warning", message=message))

    if race.race_date <= today:
        error("race_date_not_future", "The race date must be after today to generate a plan.")
    elif race.race_date > today + timedelta(weeks=max_plan_weeks):
        error(
            "race_too_far",
            f"The race is more than {max_plan_weeks} weeks away. Generate the plan later, "
            "or pick a nearer race.",
        )

    days = sorted(set(preferences.training_days))
    if not days:
        error(
            "no_training_days",
            "No training days are set. Choose at least one day in your running preferences.",
        )
    if any(day < 1 or day > 7 for day in days):
        error("invalid_training_days", "Training days must be ISO weekdays 1 (Mon) to 7 (Sun).")
    if preferences.long_run_day is not None and preferences.long_run_day not in days:
        error(
            "long_run_day_not_training_day",
            "The preferred long-run day is not one of your training days.",
        )
    if preferences.weekly_run_count is not None and preferences.weekly_run_count > len(days):
        error(
            "too_many_runs_per_week",
            f"You asked for {preferences.weekly_run_count} runs per week but have only "
            f"{len(days)} training day(s).",
        )
    for period in unavailability:
        if period.start_date <= race.race_date <= period.end_date:
            error(
                "race_during_unavailability",
                f"The race date {race.race_date} falls inside an unavailability period "
                f"({period.start_date} to {period.end_date}). Change one of them.",
            )

    start_date = min(today + timedelta(days=1), race.race_date)
    preparation_days = (race.race_date - start_date).days
    if days and race.race_date > today:
        usable = [
            start_date + timedelta(days=offset)
            for offset in range(preparation_days)
            if (start_date + timedelta(days=offset)).isoweekday() in days
            and not any(
                p.start_date <= start_date + timedelta(days=offset) <= p.end_date
                for p in unavailability
            )
        ]
        if preparation_days >= 7 and not usable:
            error(
                "no_available_days",
                "Your training days and unavailability periods leave no day to train before "
                "the race.",
            )
        elif preparation_days >= 14 and len(usable) < preparation_days / 7:
            warning(
                "little_availability",
                f"Only {len(usable)} training day(s) are available before the race; the plan "
                "will be light.",
            )
        recommended = recommended_weeks(race.distance_m)
        weeks = preparation_days / 7
        if weeks < 2:
            warning(
                "very_short_preparation",
                f"Only {preparation_days} day(s) until the race: the plan can only keep you "
                "fresh, not build fitness.",
            )
        elif weeks < recommended:
            warning(
                "short_preparation",
                f"{weeks:.0f} week(s) is short for this distance (at least {recommended} "
                "recommended). The plan stays conservative and may not reach your target.",
            )

    history = summarize_history(activities, today, history_days)
    declared = preferences.experience_level
    inferred = infer_experience(history)
    if experience_override is not None:
        experience, source = experience_override, "override"
    elif declared is not None:
        experience, source = declared, "declared"
    elif inferred is not None:
        experience, source = inferred, "inferred"
    else:
        experience, source = ExperienceLevel.BEGINNER, "default"
        warning(
            "experience_unknown",
            "No experience level and no recent runs: the plan assumes a beginner.",
        )
    if not history.has_history:
        warning(
            "no_recent_history",
            f"No runs in the last {history_days} days were found; the plan starts from your "
            "declared experience and stays conservative.",
        )

    target_pace = race.target_time_s / (race.distance_m / 1000)
    if history.average_pace_s_per_km and race.race_date > today:
        gap = (history.average_pace_s_per_km - target_pace) / history.average_pace_s_per_km
        if gap > 0.25 or (gap > 0.15 and preparation_days < 8 * 7):
            warning(
                "ambitious_target",
                f"Your target pace ({_pace(target_pace)}/km) is much faster than your recent "
                f"average ({_pace(history.average_pace_s_per_km)}/km). The plan will not force "
                "it; consider a more realistic target.",
            )
    if (
        race.distance_m >= 42000
        and experience == ExperienceLevel.BEGINNER
        and history.weekly_distance_m < 15000
        and preparation_days < 16 * 7
    ):
        warning(
            "ambitious_distance",
            "A marathon in under 16 weeks from little running is risky; consider a shorter race.",
        )

    runs_per_week = preferences.weekly_run_count or len(days)
    if any(issue.severity == "error" for issue in issues):
        return None, issues
    context = TrainingContext(
        today=today,
        time_zone=time_zone,
        start_date=start_date,
        race=race,
        preferences=preferences.model_copy(update={"training_days": days}),
        unavailability=sorted(unavailability, key=lambda p: p.start_date),
        history=history,
        declared_experience=declared,
        inferred_experience=inferred,
        experience=experience,
        experience_source=source,
        runs_per_week=runs_per_week,
        preparation_days=preparation_days,
        warnings=issues,
    )
    return context, issues


def _pace(seconds: float) -> str:
    total = round(seconds)
    return f"{total // 60}:{total % 60:02d}"

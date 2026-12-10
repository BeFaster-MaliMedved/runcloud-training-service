"""Prompts for plan generation. They contain the training context only: no user identity,
no names, no credentials. Prompts are never logged, stored or published."""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any

from app.domain.context import TrainingContext
from app.domain.plan import calendar_weeks
from app.domain.validation import Rules
from app.providers.base import Message

WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

SYSTEM_PROMPT = """You are an experienced running coach who writes structured training plans.
Return ONLY JSON that matches the provided schema. Units: distance_km in kilometres,
duration_min in minutes, paces in seconds per kilometre (pace_fast_s_per_km is the faster,
smaller number). Dates are YYYY-MM-DD local dates.

Hard rules (the plan is rejected if any is broken):
- Schedule only between plan_start_date and race_date (inclusive). Nothing after race day.
- Exactly one workout of type "race" on race_date, with the race distance.
- At most one workout per date.
- Runs only on the dates listed in each week's run_dates (these already exclude
  non-training days and unavailability), plus the race on race_date. Other dates: no workout
  or a rest day.
- No more runs per week (Monday to Sunday) than runs_per_week; the race counts as a run.
- At most one "long" run per week. Never two demanding sessions (long, tempo, intervals, race)
  on consecutive days.
- Weekly volume grows gradually from the runner's baseline: no week may exceed the larger of
  (previous two weeks' maximum or baseline) x (1 + max_weekly_increase_pct/100) and that
  reference + max_weekly_increase_km. Cut-back weeks are encouraged.
- No single run may exceed the longest run so far (starting from baseline_longest_run_km) by
  more than max_long_run_step_km.
- Taper: if the plan has 4 or more weeks, race-week volume besides the race must be at most 75%
  of the peak week.
- Weeks are numbered 1..N where week 1 is the (possibly partial) week containing
  plan_start_date; give one entry in "weeks" per week.
- "intervals" workouts contain at least one segment of type "interval". Segments are numbered
  1..n; a warmup can only be first and a cooldown only last. Rest days have no distance,
  duration, pace or segments and intensity "rest".

Coaching guidance:
- Individualize paces from the target time AND the recent history; easy, long and recovery runs
  must be clearly slower than goal race pace. Do not use one universal pace table.
- Use the preferred long-run day for long runs where possible.
- With little or no history, stay conservative.
- If the goal looks unrealistic for the preparation time or history, say so in "warnings"
  instead of writing an aggressive plan.
- Never invent past activities; the history below is all there is.
"""


def run_dates(context: TrainingContext, first: date, last: date) -> list[str]:
    """Dates in [first, last] on which a run may be scheduled, e.g. "2027-01-12 (Tuesday)"."""
    allowed = set(context.preferences.training_days)
    result = []
    day = first
    while day <= last:
        unavailable = any(p.start_date <= day <= p.end_date for p in context.unavailability)
        if day < context.race.race_date and day.isoweekday() in allowed and not unavailable:
            result.append(f"{day.isoformat()} ({WEEKDAYS[day.isoweekday() - 1]})")
        day += timedelta(days=1)
    return result


def context_payload(context: TrainingContext, rules: Rules) -> dict[str, Any]:
    race = context.race
    history = context.history
    prefs = context.preferences
    weeks = calendar_weeks(context.start_date, race.race_date)
    return {
        "current_date": context.today.isoformat(),
        "plan_start_date": context.start_date.isoformat(),
        "race_date": race.race_date.isoformat(),
        "race_distance_km": round(race.distance_m / 1000, 4),
        "target_finish_time_s": race.target_time_s,
        "target_pace_s_per_km": round(race.target_time_s / (race.distance_m / 1000), 1),
        "preparation_weeks": len(weeks),
        "weeks": [
            {
                "week_number": n,
                "first_day": first.isoformat(),
                "last_day": last.isoformat(),
                # Spelled out so the model never has to work out weekdays from dates itself.
                "run_dates": run_dates(context, first, last),
            }
            for n, first, last in weeks
        ],
        "experience": context.experience.value,
        "experience_source": context.experience_source,
        "training_days": [WEEKDAYS[d - 1] for d in prefs.training_days],
        "preferred_long_run_day": (
            WEEKDAYS[prefs.long_run_day - 1] if prefs.long_run_day else None
        ),
        "runs_per_week": context.runs_per_week,
        "unavailability": [
            {"from": p.start_date.isoformat(), "to": p.end_date.isoformat()}
            for p in context.unavailability
        ],
        "recent_history": {
            "days": history.days,
            "runs": history.activity_count,
            "weekly_volume_km": round(history.weekly_distance_m / 1000, 1),
            "longest_run_km": round(history.longest_run_m / 1000, 1),
            "runs_per_week": history.runs_per_week,
            "average_pace_s_per_km": history.average_pace_s_per_km,
            "average_heart_rate": history.average_heart_rate,
            "weeks": [
                {
                    "week_start": w.week_start.isoformat(),
                    "km": round(w.distance_m / 1000, 1),
                    "runs": w.runs,
                }
                for w in history.weeks
            ],
        },
        "limits": {
            "max_weekly_increase_pct": rules.max_weekly_increase_pct,
            "max_weekly_increase_km": rules.max_weekly_increase_km,
            "max_long_run_step_km": rules.max_long_run_step_km,
            "baseline_weekly_km": round(
                (history.weekly_distance_m / 1000) if history.has_history else 0, 1
            )
            or None,
            "baseline_longest_run_km": round(history.longest_run_m / 1000, 1) or None,
        },
        "known_warnings": [w.message for w in context.warnings if w.severity == "warning"],
    }


def initial_messages(context: TrainingContext, rules: Rules) -> list[Message]:
    payload = json.dumps(context_payload(context, rules), indent=1)
    return [
        Message("system", SYSTEM_PROMPT),
        Message("user", f"Write the complete training plan for this runner:\n{payload}"),
    ]


def repair_messages(initial: list[Message], problems: list[str]) -> list[Message]:
    """Ask again, telling the model what was wrong with its previous plan.

    The previous answer is deliberately NOT sent back: it is as long as the prompt itself, and
    resending it roughly doubles every repair request (and grows with each repair). With the
    token-per-minute limits of hosted models (e.g. 8000 TPM on Groq's free tier) that makes the
    repair request fail. The rules are in the prompt; the list of violations is enough feedback.
    """
    listed = "\n".join(f"- {problem}" for problem in problems[:40])
    return [
        *initial,
        Message(
            "user",
            "A previous plan for exactly this request was rejected by validation because of "
            "the problems below. Write a new complete plan as JSON that follows every hard "
            f"rule and avoids all of these problems:\n{listed}",
        ),
    ]

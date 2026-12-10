"""Deterministic mock LLM: a rule-based planner that returns a proposal in exactly the JSON
format the real model must produce. It costs nothing, needs no network and always returns the
same plan for the same input, so local development and tests never call a paid API.

It is a real (simple) planner, not a canned file: weekly volume starts from recent history or
the declared experience, grows in small steps with a cut-back week every fourth week, tapers
before the race, keeps demanding sessions apart, puts the long run on the preferred day, and
derives individual paces from the target time (Riegel's formula) blended with recent paces.
"""

from __future__ import annotations

import json
import math
from datetime import date, timedelta
from typing import Any

from app.domain.context import TrainingContext
from app.domain.plan import MAX_PACE_S_PER_KM, MIN_PACE_S_PER_KM, calendar_weeks
from app.domain.validation import BASE_LONG_KM, BASE_WEEKLY_KM
from app.providers.base import GenerationRequest, ProviderResult

MOCK_MODEL = "runcloud-mock-planner-v1"

# Peak weekly km and longest-run cap by race distance bucket and experience.
PEAK_KM = {
    "5k": {"beginner": 20, "intermediate": 32, "advanced": 45},
    "10k": {"beginner": 25, "intermediate": 38, "advanced": 55},
    "half": {"beginner": 30, "intermediate": 45, "advanced": 62},
    "marathon": {"beginner": 40, "intermediate": 56, "advanced": 75},
}
LONG_CAP_KM = {"5k": 10, "10k": 14, "half": 19, "marathon": 32}
LONG_SHARE = {"5k": 0.28, "10k": 0.30, "half": 0.35, "marathon": 0.40}
MIN_RUN_KM = 3.0
LONG_STEP_KM = 3.0  # stays below the validator's default of 3.5 km


class MockProvider:
    name = "mock"

    def __init__(self) -> None:
        self.model = MOCK_MODEL

    def generate(self, request: GenerationRequest) -> ProviderResult:
        proposal = build_proposal(request.context)
        return ProviderResult(
            text=json.dumps(proposal),
            provider=self.name,
            model=self.model,
            finish_reason="stop",
            usage={"prompt_tokens": 0, "completion_tokens": 0},
        )


def bucket(distance_m: float) -> str:
    if distance_m <= 7500:
        return "5k"
    if distance_m <= 15000:
        return "10k"
    if distance_m <= 30000:
        return "half"
    return "marathon"


def _riegel_pace(target_s: float, race_m: float, distance_m: float) -> float:
    return target_s * (distance_m / race_m) ** 1.06 / (distance_m / 1000)


def _range(fast: float, slow: float) -> tuple[int, int]:
    fast_i = min(max(round(fast), MIN_PACE_S_PER_KM), MAX_PACE_S_PER_KM - 10)
    slow_i = min(max(round(slow), fast_i + 10), MAX_PACE_S_PER_KM, fast_i + 170)
    return fast_i, slow_i


def pace_zones(context: TrainingContext) -> dict[str, tuple[int, int]]:
    race = context.race
    target_pace = race.target_time_s / (race.distance_m / 1000)
    p5, p10, half, marathon = (
        _riegel_pace(race.target_time_s, race.distance_m, d) for d in (5000, 10000, 21097.5, 42195)
    )
    zones = {
        "easy": [marathon * 1.10, marathon * 1.22],
        "long": [marathon * 1.06, marathon * 1.18],
        "recovery": [marathon * 1.22, marathon * 1.35],
        "tempo": [p10, half * 1.02],
        "intervals": [p5 * 0.98, p5 * 1.03],
        "race": [target_pace - 3, target_pace + 3],
    }
    # Individualize: easy running is never faster than the runner's recent average pace allows,
    # even if the target is ambitious.
    recent = context.history.average_pace_s_per_km
    if recent:
        for name in ("easy", "long", "recovery"):
            zones[name][0] = max(zones[name][0], recent * 0.97)
            zones[name][1] = max(zones[name][1], zones[name][0] + 20)
    # Easy-type running stays slower than goal race pace.
    for name in ("easy", "long", "recovery"):
        zones[name][0] = max(zones[name][0], target_pace * 1.0)
        zones[name][1] = max(zones[name][1], zones[name][0] + 20)
    return {name: _range(*values) for name, values in zones.items()}


def _round_down(value: float) -> float:
    return math.floor(value * 2) / 2


def _spread(days: list[date], count: int, keep: date | None) -> list[date]:
    """Pick `count` days, as evenly spread as possible, always including `keep`."""
    chosen = [keep] if keep in days else []
    while len(chosen) < min(count, len(days)):
        best = max(
            (d for d in days if d not in chosen),
            key=lambda d: (min((abs((d - c).days) for c in chosen), default=99), -d.toordinal()),
        )
        chosen.append(best)
    return sorted(chosen)


def build_proposal(context: TrainingContext) -> dict[str, Any]:
    race = context.race
    start, race_day = context.start_date, race.race_date
    weeks = calendar_weeks(start, race_day)
    total_weeks = len(weeks)
    kind = bucket(race.distance_m)
    level = context.experience.value
    prefs = context.preferences
    zones = pace_zones(context)

    base = (
        context.history.weekly_distance_m / 1000
        if context.history.has_history
        else BASE_WEEKLY_KM[level]
    )
    peak_target = max(PEAK_KM[kind][level], base)
    longest = (
        context.history.longest_run_m / 1000
        if context.history.longest_run_m > 0
        else BASE_LONG_KM[level]
    )
    long_cap = min(LONG_CAP_KM[kind], max(race.distance_m / 1000 * 0.8, 8.0))

    def available(first: date, last: date) -> list[date]:
        days = []
        day = first
        while day <= last:
            if (
                day < race_day - timedelta(days=1)
                and day.isoweekday() in prefs.training_days
                and not context.is_unavailable(day)
            ):
                days.append(day)
            day += timedelta(days=1)
        return days

    # Pass 1: which days run, and the long-run dates (needed to keep hard days apart).
    plan_weeks = []
    for number, first, last in weeks:
        is_race_week = number == total_weeks
        days = available(first, last)
        slots = context.runs_per_week - (1 if is_race_week else 0)
        long_day = None
        if not is_race_week and days:
            preferred = [d for d in days if d.isoweekday() == prefs.long_run_day]
            long_day = preferred[0] if preferred else days[-1]
            if long_day >= race_day - timedelta(days=2):
                long_day = None
        run_days = _spread(days, max(slots, 0), long_day)
        plan_weeks.append((number, first, last, run_days, long_day))
    hard_days = {d for *_, long_day in plan_weeks if long_day for d in [long_day]}
    hard_days.add(race_day)

    workouts: list[dict[str, Any]] = []
    weeks_out: list[dict[str, Any]] = []
    volumes: list[float] = []
    level_km = base
    for number, _first, _last, run_days, long_day in plan_weeks:
        is_race_week = number == total_weeks
        is_pre_taper = total_weeks >= 3 and number == total_weeks - 1
        is_cutback = number % 4 == 0 and not is_race_week and not is_pre_taper
        if number > 1 and not is_cutback and not is_race_week and not is_pre_taper:
            level_km = min(peak_target, max(level_km * 1.08, level_km + 2.0))
        peak = max(volumes, default=base)
        if is_race_week:
            target = 0.45 * peak
            focus = "Race week: stay fresh"
        elif is_pre_taper:
            target = 0.75 * peak
            focus = "Taper: less volume, keep some speed"
        elif is_cutback:
            target = 0.8 * level_km
            focus = "Cut-back week: absorb the training"
        else:
            target = level_km
            focus = "Base building" if number <= max(2, total_weeks // 3) else "Build: race fitness"
        reference = max(volumes[-1] if volumes else 0, volumes[-2] if len(volumes) > 1 else 0, base)
        target = min(target, max(reference * 1.13, reference + 5.0))
        week_share = len(run_days) / max(context.runs_per_week, 1)
        target *= min(1.0, week_share + (0.2 if is_race_week else 0))

        quality_count = 0
        if not is_race_week and len(run_days) >= 3:
            quality_count = 1 if level == "beginner" or len(run_days) == 3 else 2
            if is_cutback or is_pre_taper or (level == "beginner" and number <= 2):
                quality_count = min(quality_count, 1 if number > 2 else 0)
        quality: list[date] = []
        for day in run_days:
            if len(quality) >= quality_count or day == long_day:
                continue
            if any(abs((day - h).days) <= 1 for h in hard_days | set(quality)):
                continue
            quality.append(day)
        hard_days.update(quality)

        types: dict[date, str] = {}
        for index, day in enumerate(quality):
            short = kind in ("5k", "10k")
            intervals_first = (number + index) % 2 == (0 if short else 1)
            types[day] = "intervals" if intervals_first and level != "beginner" else "tempo"
        if long_day in run_days:
            types[long_day] = "long"
        for day in run_days:
            if day not in types:
                after_long = long_day is not None and day == long_day + timedelta(days=1)
                types[day] = "recovery" if after_long else "easy"

        # Distances: long first, quality next, the rest shared by easy runs.
        distances: dict[date, float] = {}
        if long_day in types:
            distances[long_day] = min(target * LONG_SHARE[kind], long_cap)
        for day in quality:
            distances[day] = min(max(target * 0.2, 5.0), 14.0)
        easy_days = [d for d in run_days if d not in distances]
        while easy_days:
            share = (target - sum(distances.values())) / len(easy_days)
            if share >= MIN_RUN_KM:
                break
            easy_days.pop()  # fewer, longer easy runs rather than many tiny ones
        for day in easy_days:
            share = (target - sum(distances.values())) / max(len(easy_days), 1)
            factor = 0.7 if types[day] == "recovery" else 1.0
            distances[day] = max(MIN_RUN_KM, share * factor)
        if long_day in distances:
            # The long run stays the longest run of the week.
            for day in distances:
                if day != long_day:
                    distances[day] = min(distances[day], distances[long_day] * 0.8)
        volume = 0.0
        for day in sorted(distances):
            distance = max(MIN_RUN_KM, _round_down(min(distances[day], longest + LONG_STEP_KM)))
            longest = max(longest, distance)
            distances[day] = distance
            volume += distance
        volumes.append(volume)

        for day in sorted(distances):
            workouts.append(_workout(day, types[day], distances[day], zones, level))
        weeks_out.append({"week_number": number, "focus": focus})

    if race_day - timedelta(days=1) >= start:
        workouts.append(_rest(race_day - timedelta(days=1)))
    workouts.append(_race(race_day, race.distance_m, zones))
    total_km = sum(volumes)
    return {
        "summary": (
            f"{total_weeks}-week plan to race day, {total_km:.0f} km in total, "
            f"built for a {level} runner on {len(prefs.training_days)} training days a week."
        ),
        "warnings": [],
        "weeks": weeks_out,
        "workouts": workouts,
    }


def _segment(
    order: int,
    kind: str,
    distance_km: float,
    pace: tuple[int, int] | None,
    repetitions: int = 1,
    recovery: str | None = None,
) -> dict[str, Any]:
    return {
        "order": order,
        "type": kind,
        "distance_km": round(distance_km, 2),
        "duration_min": None,
        "repetitions": repetitions,
        "pace_fast_s_per_km": pace[0] if pace else None,
        "pace_slow_s_per_km": pace[1] if pace else None,
        "recovery": recovery,
    }


def _workout(
    day: date, kind: str, distance: float, zones: dict[str, tuple[int, int]], level: str
) -> dict[str, Any]:
    pace = zones[kind]
    segments: list[dict[str, Any]] = []
    titles = {
        "easy": "Easy run",
        "long": "Long run",
        "recovery": "Recovery run",
        "tempo": "Tempo run",
        "intervals": "Intervals",
    }
    descriptions = {
        "easy": "Conversational pace. You should be able to talk in full sentences.",
        "long": "Steady and relaxed; the goal is time on your feet, not speed.",
        "recovery": "Very easy and short, to loosen up after the long run.",
        "tempo": "Comfortably hard, sustained effort after an easy warm-up.",
        "intervals": "Fast repetitions with easy jogging in between.",
    }
    warmup = 1.0 if distance < 6 else 2.0
    cooldown = 1.0 if distance < 6 else 1.5
    if kind == "tempo":
        main = max(distance - warmup - cooldown, 1.0)
        segments = [
            _segment(1, "warmup", warmup, zones["easy"]),
            _segment(2, "steady", main, zones["tempo"]),
            _segment(3, "cooldown", cooldown, zones["easy"]),
        ]
    elif kind == "intervals":
        rep_m = {"beginner": 400, "intermediate": 800, "advanced": 1000}[level]
        reps = min(max(round((distance - warmup - cooldown) * 600 / rep_m), 3), 12)
        segments = [
            _segment(1, "warmup", warmup, zones["easy"]),
            _segment(
                2, "interval", rep_m / 1000, zones["intervals"], reps, "90 s easy jog between reps"
            ),
            _segment(3, "cooldown", cooldown, zones["easy"]),
        ]
    return {
        "key": f"{day.isoformat()}-{kind}",
        "date": day.isoformat(),
        "type": kind,
        "title": titles[kind],
        "description": descriptions[kind],
        "distance_km": distance,
        "duration_min": round(distance * (pace[0] + pace[1]) / 2 / 60, 1),
        "pace_fast_s_per_km": pace[0],
        "pace_slow_s_per_km": pace[1],
        "intensity": {"tempo": "hard", "intervals": "hard", "long": "moderate"}.get(kind, "easy"),
        "segments": segments,
    }


def _rest(day: date) -> dict[str, Any]:
    return {
        "key": f"{day.isoformat()}-rest",
        "date": day.isoformat(),
        "type": "rest",
        "title": "Rest day",
        "description": "Rest before the race. Short walk at most.",
        "distance_km": None,
        "duration_min": None,
        "pace_fast_s_per_km": None,
        "pace_slow_s_per_km": None,
        "intensity": "rest",
        "segments": [],
    }


def _race(day: date, distance_m: float, zones: dict[str, tuple[int, int]]) -> dict[str, Any]:
    distance_km = round(distance_m / 1000, 4)
    pace = zones["race"]
    return {
        "key": f"{day.isoformat()}-race",
        "date": day.isoformat(),
        "type": "race",
        "title": "Race day",
        "description": "Start controlled, settle into goal pace, finish strong.",
        "distance_km": distance_km,
        "duration_min": round(distance_km * (pace[0] + pace[1]) / 2 / 60, 1),
        "pace_fast_s_per_km": pace[0],
        "pace_slow_s_per_km": pace[1],
        "intensity": "race",
        "segments": [_segment(1, "race", distance_km, pace)],
    }
